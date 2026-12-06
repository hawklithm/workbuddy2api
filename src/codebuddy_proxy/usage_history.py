"""Durable proxy counts and read-only imports of local client usage records."""
import datetime as dt
import copy
from contextlib import contextmanager
import functools
import json
import os
from pathlib import Path
import sqlite3
import threading
import time


INPUT = ('input_tokens', 'inputTokens', 'prompt_tokens', 'promptTokens')
OUTPUT = ('output_tokens', 'outputTokens', 'completion_tokens', 'completionTokens')
WRITE = ('cache_write_input_tokens', 'cacheWriteInputTokens', 'cache_creation_input_tokens', 'prompt_cache_write_tokens')
FIELDS = ('input_tokens', 'output_tokens', 'cache_write_tokens', 'records', 'estimated_records', 'incomplete_records')


def number(obj, keys):
    for key in keys:
        value = obj.get(key)
        if type(value) is int and 0 <= value <= 2**63 - 1:
            return value
    return None


def day_of(value):
    try:
        if isinstance(value, str) and not value.strip().isdigit():
            return dt.datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone().date().isoformat()
        if type(value) not in (int, float, str):
            return None
        stamp = float(value)
        if stamp > 100_000_000_000:
            stamp /= 1000
        return dt.datetime.fromtimestamp(stamp).date().isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def valid_day(value):
    try:
        return dt.date.fromisoformat(value).isoformat() == value
    except (ValueError, TypeError):
        return False


def counts(usage, estimated=False):
    if not isinstance(usage, dict):
        return None
    inp, out = number(usage, INPUT), number(usage, OUTPUT)
    if inp is None and out is None:
        return None
    return [inp or 0, out or 0, number(usage, WRITE) or 0, 1, int(estimated), int(inp is None or out is None)]


def merge(groups, day, account, model, values):
    key = (day, str(account or 'unknown')[:256], str(model or 'unknown')[:256])
    dest = groups.setdefault(key, [0] * len(FIELDS))
    for i, value in enumerate(values):
        dest[i] += value


def rows_of(groups):
    return [dict(day=day, account_id=account, model=model, **dict(zip(FIELDS, values)))
            for (day, account, model), values in sorted(groups.items())]


def client_record(value):
    """BuddySwitch precedence; cached reads are already part of input."""
    if not isinstance(value, dict):
        return None
    message = value.get('message') if isinstance(value.get('message'), dict) else {}
    provider = value.get('providerData') if isinstance(value.get('providerData'), dict) else {}
    candidates = [message.get('usage'), provider.get('usage'), value.get('usage')]
    usage = next((u for u in candidates if isinstance(u, dict) and number(u, INPUT) is not None), None)
    values = counts(usage)
    if values is None:
        return None
    # Some clients keep cache creation counts only in rawUsage.
    if not values[2]:
        values[2] = next((number(u, WRITE) for u in [*candidates, provider.get('rawUsage')]
                          if isinstance(u, dict) and number(u, WRITE)), 0)
    return (day_of(value.get('timestamp', value.get('ts'))),
            provider.get('model') or value.get('model') or message.get('model'), values)


class UsageHistory:
    def __init__(self, root, *, home=None, buddy_home=None):
        self.root = Path(root)
        self.home = Path(home) if home is not None else Path.home()
        override = Path(os.environ.get('BUDDY_SWITCH_HOME', ''))
        self.buddy = Path(buddy_home) if buddy_home is not None else (
            override if override.is_absolute() and override.is_dir() else self.home) / '.buddy-switch'
        self.path = self.root / 'token-history.sqlite3'
        self.lock = threading.RLock()
        self.updated_at = 0
        self.imports = []
        self.clock = time.monotonic
        self.query_ttl = 30
        self.scan_ttl = 60
        self.scanned_at = None
        self.query_cache = {}

    @contextmanager
    def connect(self):
        self.root.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=20)
        try:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, day TEXT, provider TEXT, account TEXT, model TEXT, input INTEGER, output INTEGER, source TEXT)')
            db.execute('CREATE INDEX IF NOT EXISTS requests_day ON requests(day)')
            db.execute('CREATE TABLE IF NOT EXISTS scans (path TEXT PRIMARY KEY, stamp TEXT, payload TEXT)')
            with db:
                yield db
        finally:
            db.close()

    def record(self, activity):
        # No prompt, response, credential or client session title is persisted.
        with self.connect() as db:
            inserted = db.execute('INSERT OR IGNORE INTO requests VALUES (?,?,?,?,?,?,?,?)', (
                activity.id, day_of(activity.started_at), activity.provider, activity.account_id,
                activity.model, *activity.counts, activity.source())).rowcount
        if inserted:
            with self.lock:
                self.query_cache.clear()

    def cached(self, path, parse):
        stat = path.stat()
        stamp = f'v1:{stat.st_mtime_ns}:{stat.st_size}'
        wal = path.with_name(path.name + '-wal')
        if wal.is_file():
            wal_stat = wal.stat()
            stamp += f':{wal_stat.st_mtime_ns}:{wal_stat.st_size}'
        with self.connect() as db:
            cached = db.execute('SELECT stamp,payload FROM scans WHERE path=?', (str(path),)).fetchone()
        if cached and cached[0] == stamp:
            return json.loads(cached[1])
        result = parse(path)
        # A live append during scanning invalidates this entry on the next pass.
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO scans VALUES (?,?,?)', (str(path), stamp, json.dumps(result)))
        return result

    def client_file(self, path):
        groups, skipped = {}, 0
        with path.open('rb') as stream:
            while line := stream.readline(16 * 1024 * 1024):
                if not line.endswith(b'\n'):
                    # Bound a corrupt/very large record without splitting it into fake records.
                    if len(line) == 16 * 1024 * 1024:
                        while line and not line.endswith(b'\n'):
                            line = stream.readline(16 * 1024 * 1024)
                        skipped += 1
                        continue
                try:
                    record = client_record(json.loads(line))
                except (ValueError, UnicodeError, RecursionError):
                    skipped += 1
                    continue
                if record:
                    day, model, values = record
                    if day:
                        merge(groups, day, 'unknown', model, values)
                    else:
                        skipped += 1
        return {'rows': rows_of(groups), 'skipped': skipped}

    def source(self, source_id, provider, kind, rows, *, status='ok', files=0, skipped=0, reason=None, partial=False):
        if partial and status == 'ok':
            status = 'partial'
        return dict(id=source_id, provider=provider, kind=kind, rows=rows, status=status,
                    files=files, skipped=skipped, reason=reason, partial=partial)

    def clients(self, name, provider):
        root = self.home / name / 'projects'
        rows, files, skipped, errors = [], 0, 0, 0
        if not root.is_dir():
            return self.source(name, provider, 'client', [], status='missing', reason='no_client_logs')
        def walk_error(exc):
            nonlocal errors
            errors += 1
        for directory, dirs, names in os.walk(root, followlinks=False, onerror=walk_error):
            dirs[:] = [d for d in dirs if d != 'subagents' and not (Path(directory) / d).is_symlink()]
            for name in names:
                if not name.endswith('.jsonl'):
                    continue
                path = Path(directory) / name
                if path.is_symlink():
                    continue
                try:
                    parsed = self.cached(path, self.client_file)
                    rows.extend(parsed['rows']); skipped += parsed['skipped']; files += 1
                except (OSError, ValueError):
                    errors += 1
        return self.source(root.parent.name, provider, 'client', rows, files=files, skipped=skipped,
                           status='partial' if errors or skipped else 'ok', partial=bool(errors or skipped),
                           reason='unreadable_records' if errors or skipped else None)

    def buddy_daily(self, global_mode=False):
        path = self.buddy / ('token_daily.global.json' if global_mode else 'token_daily.json')
        groups = {}
        partial = False
        source_id = 'buddy-workbuddy-global' if global_mode else 'buddy-workbuddy'
        provider = 'workbuddy-global' if global_mode else 'workbuddy'
        if not path.is_file():
            return self.source(source_id, provider, 'buddy_gateway', [], status='missing', reason='no_buddy_ledger')
        try:
            payload = json.loads(path.read_text('utf-8-sig'))
            for day, value in payload.get('days', {}).items():
                if not valid_day(day) or not isinstance(value, dict):
                    continue
                partial |= bool(value.get('gatewayTruncated'))
                for account, entry in value.get('accounts', {}).items():
                    usage = entry.get('gateway', {})
                    values = counts({'input_tokens': usage.get('input'), 'output_tokens': usage.get('output')})
                    if values:
                        # Old ledgers don't retain a request count or joint account/model dimensions.
                        values[3] = number(usage, ('requests',)) or 0
                        merge(groups, day, account, 'unknown', values)
            return self.source(source_id, provider, 'buddy_gateway', rows_of(groups), files=1,
                               partial=partial, reason='ledger_no_model_or_request_count')
        except (OSError, ValueError, AttributeError, TypeError):
            return self.source(source_id, provider, 'buddy_gateway', [], status='error', reason='invalid_buddy_ledger')

    def trae_gateway(self):
        path = self.buddy / 'trae/api_gateway_logs.json'
        groups, skipped = {}, 0
        if not path.is_file():
            return self.source('buddy-trae', 'trae', 'buddy_gateway', [], status='missing', reason='no_trae_gateway_logs')
        try:
            logs = json.loads(path.read_text('utf-8-sig'))
            if not isinstance(logs, list):
                raise ValueError('invalid log')
            for row in logs:
                if not isinstance(row, dict):
                    skipped += 1; continue
                day = day_of(row.get('ts'))
                values = counts(row)
                if day and values:
                    merge(groups, day, row.get('accountUid') or 'unknown', row.get('model'), values)
                else:
                    skipped += 1
            return self.source('buddy-trae', 'trae', 'buddy_gateway', rows_of(groups), files=1,
                               skipped=skipped, partial=True, reason='ring_log_limited')
        except (OSError, ValueError, TypeError):
            return self.source('buddy-trae', 'trae', 'buddy_gateway', [], status='error', reason='invalid_gateway_logs')

    def trae_client(self):
        path = self.buddy / 'trae/client_plain/database.db'
        config = self.buddy / 'trae/client_import.json'
        try:
            if config.is_file():
                configured = json.loads(config.read_text('utf-8-sig')).get('path')
                if isinstance(configured, str) and configured.strip():
                    path = Path(configured)
            if not path.is_file():
                return self.source('trae-client', 'trae', 'client', [], status='unavailable', reason='trae_plaintext_required')
            with path.open('rb') as stream:
                if stream.read(16) != b'SQLite format 3\x00':
                    return self.source('trae-client', 'trae', 'client', [], status='unavailable', reason='trae_database_encrypted')
            parsed = self.cached(path, self.scan_trae_db)
            return self.source('trae-client', 'trae', 'client', parsed['rows'], files=1,
                               skipped=parsed['skipped'], partial=True, reason='trae_client_schema_limited',
                               status='partial' if parsed['rows'] else 'unavailable')
        except (OSError, ValueError, sqlite3.Error):
            return self.source('trae-client', 'trae', 'client', [], status='error', reason='invalid_trae_database')

    def scan_trae_db(self, path):
        """Inspect exported SQLite read-only; count one JSON usage object per row."""
        groups, skipped = {}, 0
        def quote(name):
            return '"' + name.replace('"', '""') + '"'
        with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True) as db:
            tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
            candidates = []
            for table in tables:
                if 'fts' in table.lower():
                    continue
                cols = [r[1] for r in db.execute(f'PRAGMA table_info({quote(table)})')]
                time_col = next((c for c in cols if c.lower() in ('timestamp', 'ts', 'created_at', 'createdat', 'createtime', 'create_time')), None)
                if not time_col:
                    continue
                text_cols = [c for c in cols if c.lower() in ('data', 'content', 'message', 'value', 'usage', 'tokenusage', 'token_usage', 'json', 'metadata')]
                if text_cols:
                    candidates.append((table, time_col, text_cols))
            # Multiple tables can mirror the same messages; use the table with most valid usage rows.
            best = {}
            for table, time_col, text_cols in candidates:
                current = {}
                query = f'SELECT {",".join(quote(c) for c in [time_col, *text_cols])} FROM {quote(table)} LIMIT 200001'
                for index, row in enumerate(db.execute(query)):
                    if index == 200000:
                        skipped += 1; break
                    day = day_of(row[0])
                    if not day:
                        continue
                    for raw in row[1:]:
                        if not isinstance(raw, str) or len(raw) > 16 * 1024 * 1024:
                            continue
                        try:
                            value = json.loads(raw)
                        except ValueError:
                            continue
                        found = find_usage(value)
                        if found:
                            for model, values in found:
                                merge(current, day, 'unknown', model, values)
                            break
                if sum(v[3] for v in current.values()) > sum(v[3] for v in best.values()):
                    best = current
            groups.update(best)
        db.close()
        return {'rows': rows_of(groups), 'skipped': skipped}

    def refresh(self):
        self.imports = [self.clients('.workbuddy', 'workbuddy'), self.clients('.workbuddy-ai', 'workbuddy-global'),
                        self.clients('.codebuddy', 'codebuddy'), self.buddy_daily(), self.buddy_daily(True),
                        self.trae_gateway(), self.trae_client()]
        self.updated_at = time.time()
        self.scanned_at = self.clock()
        self.query_cache.clear()

    def snapshot(self, start, end, source=None, provider=None, refresh=False):
        if not valid_day(start) or not valid_day(end) or start > end:
            raise ValueError('invalid date range')
        if (dt.date.fromisoformat(end) - dt.date.fromisoformat(start)).days > 365:
            raise ValueError('date range exceeds 366 days')
        with self.lock:
            key = (start,end,source or 'all',provider or None)
            now = self.clock()
            scan_due = not self.updated_at or self.scanned_at is None or now-self.scanned_at>=self.scan_ttl
            self.query_cache = {k:v for k,v in self.query_cache.items() if now-v['at']<self.query_ttl}
            cached = self.query_cache.get(key)
            if not refresh and not scan_due and cached is not None:
                return {**copy.deepcopy(cached['payload']),'cache_hit':True}
            if refresh or scan_due:
                self.refresh()
            sources = []
            with self.connect() as db:
                proxy_rows = db.execute('SELECT day,provider,account,model,SUM(input),SUM(output),COUNT(*),SUM(source != \'upstream\') FROM requests GROUP BY day,provider,account,model').fetchall()
            for name in sorted({r[1] for r in proxy_rows} | {'workbuddy', 'trae', 'loomy', 'dumate', 'codearts'}):
                rows = [dict(day=r[0], account_id=r[2], model=r[3], **dict(zip(FIELDS, [r[4], r[5], 0, r[6], r[7], 0]))) for r in proxy_rows if r[1] == name]
                sources.append(self.source('proxy-' + name, name, 'proxy', rows))
            sources.extend(self.imports)
            metadata = []
            for item in sources:
                days = sorted({r['day'] for r in item['rows']})
                metadata.append({k: v for k, v in item.items() if k != 'rows'} | {
                    'coverage_start': days[0] if days else None, 'coverage_end': days[-1] if days else None,
                    'range_tokens': sum(r['input_tokens'] + r['output_tokens'] + r['cache_write_tokens'] for r in item['rows'] if start <= r['day'] <= end),
                    'available_tokens': sum(r['input_tokens'] + r['output_tokens'] + r['cache_write_tokens'] for r in item['rows'])})
            choices = [m for m in metadata if (not provider or m['provider'] == provider)]
            selected = 'all' if not source or source=='all' else next((m['id'] for m in choices if m['id']==source),None)
            included = [m['id'] for m in choices if (selected=='all' or m['id']==selected) and m['status'] in ('ok','partial')]
            groups, accounts, models = {}, {}, {}
            totals = dict.fromkeys(FIELDS, 0)
            for item in sources:
                if item['id'] not in included:
                    continue
                for row in item['rows']:
                    if not start <= row['day'] <= end:
                        continue
                    for dest in (totals, groups.setdefault(row['day'], dict.fromkeys(FIELDS, 0)),
                                 accounts.setdefault((item['provider'],row['account_id']), dict.fromkeys(FIELDS, 0)),
                                 models.setdefault(row['model'], dict.fromkeys(FIELDS, 0))):
                        for field in FIELDS:
                            dest[field] += row[field]
            totals['total_tokens'] = totals['input_tokens'] + totals['output_tokens'] + totals['cache_write_tokens']
            cursor, series = dt.date.fromisoformat(start), []
            while cursor <= dt.date.fromisoformat(end):
                day = cursor.isoformat()
                series.append(dict(day=day, **groups.get(day, dict.fromkeys(FIELDS, 0))))
                cursor += dt.timedelta(days=1)
            generated = time.time()
            result = dict(start=start, end=end, source=selected, sources=metadata, included_sources=included,
                          potential_overlap=selected=='all' and sum(m['range_tokens']>0 for m in choices if m['id'] in included)>1,
                          totals=totals, series=series,accounts=[dict(provider=k[0],account_id=k[1], **v) for k, v in accounts.items()],
                          models=[dict(model=k, **v) for k, v in models.items()], updated_at=self.updated_at,
                          generated_at=generated,cache_expires_at=generated+self.query_ttl,cache_ttl_seconds=self.query_ttl,cache_hit=False)
            self.query_cache[key] = {'at':self.clock(),'payload':copy.deepcopy(result)}
            while len(self.query_cache)>16:
                self.query_cache.pop(next(iter(self.query_cache)))
            return result


def find_usage(value, depth=0):
    if depth > 10 or not isinstance(value, (dict, list)):
        return []
    if isinstance(value, dict):
        record = client_record(value)
        if record:
            return [(record[1], record[2])]
        values = counts(value)
        if values:
            return [(value.get('model'), values)]
        children = value.values()
    else:
        children = value
    return [record for child in children for record in find_usage(child, depth + 1)]


@functools.lru_cache(maxsize=8)
def history_for(root):
    return UsageHistory(root)
