"""Durable session bindings and account/model availability."""
import hashlib
import logging
import math
import sqlite3
import time
from pathlib import Path

from codebuddy_proxy.session_context import explicit_session, text
from codebuddy_proxy.dsh_compact import ensure_schema, switch_requested
from codebuddy_proxy.routing_limits import ERROR_THRESHOLD, ERROR_WINDOW_SECONDS, MAX_SESSION_SWITCHES, SWITCH_WINDOW_SECONDS

INACTIVE_BINDING_SECONDS = 30 * 24 * 3600
ACTIVE_BINDING_SECONDS = 5 * 60
DENIAL_SECONDS = 60


class SessionAccessRejected(Exception):
    """同一会话的短时拒绝，不进入候选切换或等待重试逻辑。"""


class SessionRoutingError(ValueError):
    def __init__(self, message, *, retry_at=None, excluded_count=None):
        self.excluded_count = excluded_count
        self.headers = {}
        if retry_at is not None:
            seconds = max(1, math.ceil(retry_at - time.time()))
            self.headers['Retry-After'] = str(seconds)
            message += f'（{seconds} 秒后可重试）'
        super().__init__(message)
        self.retry_at = retry_at


def cooldown_summary(reasons):
    labels = {'quota_window': '额度窗口限制', 'quota': '额度不足', 'restricted': '账号受限',
              'access_rejected': 'Trae 拒绝访问 (4011 U002)', 'auth': '认证失败',
              'temporary': '临时限流', 'errors': '连续错误'}
    return '、'.join(sorted({labels.get(reason, '冷却中') for reason in reasons}))


def session_key(body, headers):
    """Persist only a hash of the same explicit identity used by upstream requests."""
    value = explicit_session(body, {k.lower(): text(v) for k, v in (headers or {}).items()})
    if not value or len(value) > 512:
        raise SessionRoutingError('自动分配需要客户端提供稳定的 session ID（例如 X-Session-Id 请求头）')
    return hashlib.sha256(('session-routing-v1|' + value).encode()).hexdigest()


class SessionRouting:
    def __init__(self, root, event_logger=None):
        self.path = Path(root) / 'session-routing.sqlite3'
        self.event_logger = event_logger

    def log_event(self, event, **fields):
        if self.event_logger is not None:
            try:
                self.event_logger(event, **fields)
            except Exception:
                logging.getLogger(__name__).warning('Failed to log session routing event', exc_info=True)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.execute('PRAGMA busy_timeout=10000')
        db.execute('CREATE TABLE IF NOT EXISTS workbuddy_relogin (account TEXT PRIMARY KEY, revision INTEGER NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS bindings (session TEXT NOT NULL, model TEXT NOT NULL, provider TEXT NOT NULL, account TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY(session,model))')
        db.execute('CREATE TABLE IF NOT EXISTS availability (model TEXT NOT NULL, provider TEXT NOT NULL, account TEXT NOT NULL, failures INTEGER NOT NULL DEFAULT 0, blocked_until REAL NOT NULL DEFAULT 0, reason TEXT, PRIMARY KEY(model,provider,account))')
        columns = {row[1] for row in db.execute('PRAGMA table_info(availability)')}
        if 'failure_window_start' not in columns:
            try:
                db.execute('ALTER TABLE availability ADD COLUMN failure_window_start REAL NOT NULL DEFAULT 0')
            except sqlite3.OperationalError as exc:
                if 'duplicate column name' not in str(exc).lower():
                    db.close()
                    raise
        db.execute('CREATE TABLE IF NOT EXISTS assignment_exclusions (model TEXT NOT NULL, provider TEXT NOT NULL, account TEXT NOT NULL, PRIMARY KEY(model,provider,account))')
        db.execute('CREATE TABLE IF NOT EXISTS switch_events (session TEXT NOT NULL, model TEXT NOT NULL, changed REAL NOT NULL)')
        # A loop is evidence about this conversation, not an account outage.
        db.execute("""CREATE TABLE IF NOT EXISTS loop_rotation (
            session TEXT, model TEXT, PRIMARY KEY(session, model))""")
        for operation, trigger in (('DELETE', 'unbind'), ('UPDATE OF provider,account', 'rebind')):
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS loop_{trigger} AFTER {operation} ON bindings
                BEGIN DELETE FROM loop_rotation WHERE session=OLD.session AND model=OLD.model; END""")
        db.execute("""CREATE TABLE IF NOT EXISTS session_denials (
            session TEXT, model TEXT, provider TEXT, account TEXT, expires REAL NOT NULL,
            PRIMARY KEY(session, model))""")
        db.execute("CREATE INDEX IF NOT EXISTS session_denial_expiry ON session_denials(expires)")
        ensure_schema(db)
        return db

    def check_denial(self, session, model, connection=None):
        """目录查询前快速检查，也支持在绑定事务内复查。"""
        # 1. 只读检查不会延长截止时间。
        db = connection if connection is not None else self.connect()
        try:
            row = db.execute('SELECT expires FROM session_denials WHERE session=? AND model=?',
                             (session, model)).fetchone()
            remaining = math.ceil(row[0] - time.time()) if row else 0
            if remaining > 0:
                raise SessionAccessRejected(remaining)
        finally:
            if connection is None:
                db.close()

    def resolve(self, session, model, options, *, failed_accounts=(), auto_switch=False, attempted=None,
                switch_order=None, live_loads=None):
        now = time.time()
        eligible = {(o['provider'], o['account_id']) for o in options}
        db = self.connect()
        try:
            db.execute('BEGIN IMMEDIATE')
            # 1. 重复请求不延长拒绝窗口，也不重新分配账号。
            db.execute('DELETE FROM session_denials WHERE expires<=?', (now,))
            self.check_denial(session, model, db)
            db.execute('DELETE FROM bindings WHERE updated<?', (now - INACTIVE_BINDING_SECONDS,))
            # A new session assignment supersedes the last model-level attempt.
            db.execute('DELETE FROM compact_targets WHERE session=? AND model=?', (session, model))
            row = db.execute('SELECT provider,account FROM bindings WHERE session=? AND model=?', (session, model)).fetchone()
            blocked_details = {(p, a): (until, reason) for p, a, until, reason in db.execute(
                'SELECT provider,account,blocked_until,reason FROM availability WHERE model=? AND blocked_until>?', (model, now))}
            blocked = set(blocked_details)
            excluded = {tuple(r) for r in db.execute('SELECT provider,account FROM assignment_exclusions WHERE model=?', (model,))}
            allowed = eligible - excluded
            excluded.update(attempted or ())
            candidates = eligible - blocked - excluded
            can_rotate = row in candidates and len(candidates) > 1
            loop = can_rotate and auto_switch and db.execute(
                'SELECT 1 FROM loop_rotation WHERE session=? AND model=?', (session, model)).fetchone() is not None
            rotate = can_rotate and (loop or switch_requested(db, session, model, row))
            if rotate:
                candidates.remove(row)
            if row in candidates:
                db.execute('UPDATE bindings SET updated=? WHERE session=? AND model=?', (now, session, model))
                db.commit()
                return {'provider': row[0], 'account_id': row[1]}
            # A successful catalog that no longer contains the model invalidates the binding.
            # A failed lookup leaves support unknown, so switching requires explicit opt-in.
            bound_unavailable = row in failed_accounts and row not in blocked and row not in excluded
            if bound_unavailable and (not auto_switch or not candidates):
                db.rollback()
                self.log_event('session_assignment_failed', session_hash=session, model=model,
                               reason='bound_catalog_unavailable', previous_provider=row[0], previous_account_id=row[1],
                               candidate_count=len(candidates), auto_switch=auto_switch,
                               blocked_count=len(eligible & blocked), excluded_count=len(eligible & excluded))
                raise SessionRoutingError('当前绑定账号的模型列表不可用，无法确认是否支持该模型')
            if not candidates:
                db.rollback()
                self.log_event('session_assignment_failed', session_hash=session, model=model,
                               reason='no_candidates', eligible_count=len(eligible),
                               blocked_count=len(eligible & blocked), excluded_count=len(eligible & excluded),
                               catalog_incomplete=bool(failed_accounts),
                               previous_provider=row[0] if row else None, previous_account_id=row[1] if row else None)
                if allowed and allowed <= blocked:
                    retry_at = min(blocked_details[pair][0] for pair in allowed)
                    reasons = cooldown_summary(blocked_details[pair][1] for pair in allowed)
                    raise SessionRoutingError(f'该模型没有可用的候选账号：允许使用的账号均在冷却中，可用 0/{len(allowed)}，{reasons}',
                                              retry_at=retry_at)
                raise SessionRoutingError('该模型没有可用的候选账号', excluded_count=len(eligible & excluded))
            loads = {(p, a): count for p, a, count in db.execute('SELECT provider,account,COUNT(*) FROM bindings WHERE model=? AND updated>=? GROUP BY provider,account', (model, now - ACTIVE_BINDING_SECONDS))}
            db.execute('DELETE FROM switch_events WHERE changed<=?', (now - SWITCH_WINDOW_SECONDS,))
            if row:
                switches, oldest = db.execute('SELECT COUNT(*),MIN(changed) FROM switch_events WHERE session=? AND model=?', (session, model)).fetchone()
                if switches >= MAX_SESSION_SWITCHES:
                    db.commit()
                    if rotate:
                        # A voluntary move must not interrupt a still usable session.
                        return {'provider': row[0], 'account_id': row[1]}
                    self.log_event('session_assignment_failed', session_hash=session, model=model,
                                   reason='switch_budget', switches=switches, window_seconds=SWITCH_WINDOW_SECONDS)
                    retry_at = oldest + SWITCH_WINDOW_SECONDS
                    detail = ''
                    if row in blocked and row in allowed:
                        retry_at = min(retry_at, blocked_details[row][0])
                        detail = '，当前账号' + cooldown_summary([blocked_details[row][1]])
                    raise SessionRoutingError('会话账号切换过于频繁，请稍后重试' + detail,
                                              retry_at=retry_at)
            ranks = {(item['provider'], item['account_id']): i for i, item in enumerate(switch_order or ())}
            live_loads = live_loads or {}
            def pressure(pair):
                data = live_loads.get(pair, {})
                active = max(0, int(data.get('inflight', 0)))
                recent = max(0, int(data.get('recent_429', 0)))
                return active + min(recent, 2)
            provider, account = min(candidates, key=lambda pair: (pressure(pair), loads.get(pair, 0), ranks.get(pair, len(ranks)), pair[0] != 'workbuddy', pair))
            db.execute('INSERT INTO bindings(session,model,provider,account,updated) VALUES(?,?,?,?,?) ON CONFLICT(session,model) DO UPDATE SET provider=excluded.provider,account=excluded.account,updated=excluded.updated', (session, model, provider, account, now))
            if row:
                db.execute('INSERT INTO switch_events(session,model,changed) VALUES(?,?,?)', (session, model, now))
            db.commit()
            reason = ('initial' if not row else 'reasoning_loop' if loop else 'compact_success' if rotate else 'blocked' if row in blocked else
                      'excluded' if row in excluded else 'bound_catalog_unavailable' if bound_unavailable else 'not_eligible')
            self.log_event('session_binding_changed', session_hash=session, model=model, reason=reason,
                           previous_provider=row[0] if row else None, previous_account_id=row[1] if row else None,
                           provider=provider, account_id=account, candidate_count=len(candidates),
                           selected_load=loads.get((provider, account), 0), selection_basis='live_pressure_then_bindings',
                           selected_inflight=live_loads.get((provider, account), {}).get('inflight', 0),
                           selected_recent_429=live_loads.get((provider, account), {}).get('recent_429', 0),
                           previous_blocked_until=blocked_details[row][0] if row in blocked else None,
                           previous_block_reason=blocked_details[row][1] if row in blocked else None)
            return {'provider': provider, 'account_id': account}
        finally:
            db.close()

    def reject_binding(self, session, model, target):
        """原子解除命中拒绝的绑定，其他会话及账号健康记录保持不变。"""
        db = self.connect()
        try:
            # 1. 迟到的错误不能清除已经换到其他账号的绑定。
            db.execute('BEGIN IMMEDIATE')
            key = (session, model, target['provider'], target['account_id'])
            removed = db.execute("""DELETE FROM bindings
                WHERE session=? AND model=? AND provider=? AND account=?""", key).rowcount
            if removed:
                # 2. 只保存路由键和截止时间，不保存请求或上游原文。
                db.execute('INSERT INTO session_denials VALUES (?,?,?,?,?)', (*key, time.time() + DENIAL_SECONDS))
            db.commit()
            return bool(removed)
        finally:
            db.close()

    def record(self, model, target, outcome, switch_errors, session=None, cooldown=None):
        provider, account, now = target['provider'], target['account_id'], time.time()
        db = self.connect()
        try:
            db.execute('BEGIN IMMEDIATE')
            if session and outcome in ('success', 'reasoning_loop'):
                if outcome == 'reasoning_loop':
                    if switch_errors:
                        db.execute("""INSERT OR IGNORE INTO loop_rotation
                            SELECT session,model FROM bindings WHERE session=? AND model=? AND provider=? AND account=?""",
                                   (session, model, provider, account))
                    db.commit()
                    return
                db.execute("""DELETE FROM loop_rotation WHERE session=? AND model=? AND EXISTS
                    (SELECT 1 FROM bindings WHERE session=? AND model=? AND provider=? AND account=?)""",
                           (session, model, session, model, provider, account))
            row = db.execute('SELECT failures,blocked_until,failure_window_start FROM availability WHERE model=? AND provider=? AND account=?', (model, provider, account)).fetchone()
            failures, until, window_start = row or (0, 0, 0)
            if until > now:
                db.commit()
                return
            if until:
                failures, until, window_start = 0, 0, 0
            if outcome == 'success':
                failures, until, reason, window_start = 0, 0, None, 0
            elif outcome in ('quota', 'quota_window'):
                failures, until, reason = 0, now + (cooldown if cooldown is not None else 3600), outcome
            elif outcome in ('auth', 'restricted') and switch_errors:
                failures, until, reason = 0, now + (cooldown if cooldown is not None else (86400 if outcome == 'restricted' else 300)), outcome
            elif outcome == 'temporary' and switch_errors:
                failures, until, reason = 0, now + (cooldown if cooldown is not None else 10), 'temporary'
            elif outcome == 'error' and switch_errors:
                if not failures or now - window_start > ERROR_WINDOW_SECONDS:
                    failures, window_start = 0, now
                failures += 1
                until, reason = (now + 60, 'errors') if failures >= ERROR_THRESHOLD else (0, None)
            else:
                db.commit()
                return
            db.execute('INSERT INTO availability(model,provider,account,failures,blocked_until,reason,failure_window_start) VALUES(?,?,?,?,?,?,?) ON CONFLICT(model,provider,account) DO UPDATE SET failures=excluded.failures,blocked_until=excluded.blocked_until,reason=excluded.reason,failure_window_start=excluded.failure_window_start', (model, provider, account, failures, until, reason, window_start))
            db.commit()
            if outcome != 'success':
                self.log_event('session_account_outcome', session_hash=session, model=model,
                               provider=provider, account_id=account, outcome=outcome,
                               failures=failures, blocked_until=until or None, reason=reason)
        finally:
            db.close()

    def model_status(self, model):
        if not self.path.exists():
            return [], []
        db = sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True,timeout=10)
        try:
            db.execute('BEGIN')
            rows = [{'provider':p,'account_id':a,'failures':f,'blocked_until':u,'reason':r}
                    for p,a,f,u,r in db.execute('SELECT provider,account,failures,blocked_until,reason FROM availability WHERE model=?',(model,))]
            excluded = list(db.execute('SELECT provider,account FROM assignment_exclusions WHERE model=?',(model,)))
            return rows, excluded
        finally:
            db.close()

    def clear_quota(self, model, provider, account):
        if not self.path.exists():
            return 0
        db = self.connect()
        try:
            return db.execute('DELETE FROM availability WHERE model=? AND provider=? AND account=? AND reason=?',
                              (model, provider, account, 'quota')).rowcount
        finally:
            db.close()

    def require_login(self, client, account, authorization):
        """Ignore late rejections of a credential already replaced by login."""
        path = self.path.parent / f'account-{account}.json'
        if path != client.session_file or not path.is_file():
            return False
        revision = path.stat().st_mtime_ns
        if not client.authorization_status(authorization)['matches_disk']:
            return False
        db = self.connect()
        try:
            db.execute('BEGIN IMMEDIATE')
            if path.stat().st_mtime_ns != revision:
                return False
            db.execute('INSERT OR REPLACE INTO workbuddy_relogin VALUES(?,?)', (account, revision))
            db.commit()
            return True
        finally:
            db.close()

    def login_required(self):
        """Forget stale login requirements after a credential update or account removal."""
        if not self.path.exists():
            return set()
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='workbuddy_relogin'").fetchone():
                return set()
            blocked = set()
            for account, revision in db.execute('SELECT account,revision FROM workbuddy_relogin').fetchall():
                path = self.path.parent / f'account-{account}.json'
                try:
                    unchanged = path.stat().st_mtime_ns == revision
                except FileNotFoundError:
                    unchanged = False
                if unchanged:
                    blocked.add(account)
                else:
                    db.execute('BEGIN IMMEDIATE')
                    if db.execute('DELETE FROM workbuddy_relogin WHERE account=? AND revision=?',
                                  (account, revision)).rowcount:
                        db.execute("DELETE FROM availability WHERE provider='workbuddy' AND account=? AND reason='auth'", (account,))
                        from codebuddy_proxy.model_routing import failover_state
                        failover_state.clear_auth(self.path.parent, 'workbuddy', account)
                    db.commit()
            return blocked
        finally:
            db.close()

    def clear_auth(self, provider, account):
        if not self.path.exists():
            return 0
        db = self.connect()
        try:
            if provider == 'workbuddy':
                db.execute('DELETE FROM workbuddy_relogin WHERE account=?', (account,))
            return db.execute('DELETE FROM availability WHERE provider=? AND account=? AND reason=?',
                              (provider, account, 'auth')).rowcount
        finally:
            db.close()

    def clear_bindings(self, model):
        db = self.connect()
        try:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM switch_events WHERE model=?', (model,))
            db.execute('DELETE FROM session_denials WHERE model=?', (model,))
            db.execute('DELETE FROM bindings WHERE model=?', (model,))
            db.execute('DELETE FROM compact_targets WHERE model=?', (model,))
            db.commit()
        finally:
            db.close()

    def clear_mapping_state(self, models, provider, accounts):
        if not accounts:
            return
        db = self.connect()
        try:
            db.execute('BEGIN IMMEDIATE')
            for model in models:
                for account in accounts:
                    db.execute('DELETE FROM switch_events WHERE model=? AND session IN (SELECT session FROM bindings WHERE model=? AND provider=? AND account=?)', (model, model, provider, account))
                    db.execute('DELETE FROM bindings WHERE model=? AND provider=? AND account=?', (model, provider, account))
                    db.execute('DELETE FROM session_denials WHERE model=? AND provider=? AND account=?', (model, provider, account))
                    db.execute('DELETE FROM compact_targets WHERE model=? AND provider=? AND account=?', (model, provider, account))
                    db.execute('DELETE FROM availability WHERE model=? AND provider=? AND account=?', (model, provider, account))
            db.commit()
        finally:
            db.close()

    def binding_counts(self):
        db = self.connect()
        try:
            result = {}
            for model, provider, account, count in db.execute('SELECT model,provider,account,COUNT(*) FROM bindings WHERE updated>=? GROUP BY model,provider,account', (time.time() - ACTIVE_BINDING_SECONDS,)):
                result.setdefault(model, []).append({'provider': provider, 'account_id': account, 'count': count})
            return result
        finally:
            db.close()

    def assignment_exclusions(self):
        db = self.connect()
        try:
            result = {}
            for model, provider, account in db.execute('SELECT model,provider,account FROM assignment_exclusions'):
                result.setdefault(model, []).append({'provider': provider, 'account_id': account})
            return result
        finally:
            db.close()

    def set_assignment_excluded(self, model, provider, account, excluded):
        db = self.connect()
        try:
            db.execute('BEGIN IMMEDIATE')
            if excluded:
                db.execute('INSERT OR IGNORE INTO assignment_exclusions(model,provider,account) VALUES(?,?,?)', (model, provider, account))
            else:
                db.execute('DELETE FROM assignment_exclusions WHERE model=? AND provider=? AND account=?', (model, provider, account))
            db.commit()
        finally:
            db.close()
