"""Durable session bindings and account/model availability."""
import hashlib
import logging
import sqlite3
import time
from pathlib import Path

from codebuddy_proxy.session_context import SESSION_HEADERS, text

INACTIVE_BINDING_SECONDS = 30 * 24 * 3600


class SessionRoutingError(ValueError):
    pass


def session_key(body, headers):
    metadata = body.get('metadata') if isinstance(body.get('metadata'), dict) else {}
    headers = {k.lower(): text(v) for k, v in (headers or {}).items()}
    value = (text(metadata.get('conversation_id')) or text(metadata.get('conversationId'))
             or text(body.get('session_id')) or text(metadata.get('session_id'))
             or text(metadata.get('sessionId'))
             or next((headers[key] for key in SESSION_HEADERS if headers.get(key)), '')
             or text(body.get('conversation_id')) or text(body.get('prompt_cache_key')))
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
        db.execute('CREATE TABLE IF NOT EXISTS bindings (session TEXT NOT NULL, model TEXT NOT NULL, provider TEXT NOT NULL, account TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY(session,model))')
        db.execute('CREATE TABLE IF NOT EXISTS availability (model TEXT NOT NULL, provider TEXT NOT NULL, account TEXT NOT NULL, failures INTEGER NOT NULL DEFAULT 0, blocked_until REAL NOT NULL DEFAULT 0, reason TEXT, PRIMARY KEY(model,provider,account))')
        db.execute('CREATE TABLE IF NOT EXISTS assignment_exclusions (model TEXT NOT NULL, provider TEXT NOT NULL, account TEXT NOT NULL, PRIMARY KEY(model,provider,account))')
        return db

    def resolve(self, session, model, options, catalog_incomplete=False, known_accounts=None, attempted=None, switch_order=None):
        now = time.time()
        eligible = {(o['provider'], o['account_id']) for o in options}
        db = self.connect()
        try:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM bindings WHERE updated<?', (now - INACTIVE_BINDING_SECONDS,))
            row = db.execute('SELECT provider,account FROM bindings WHERE session=? AND model=?', (session, model)).fetchone()
            blocked_details = {(p, a): (until, reason) for p, a, until, reason in db.execute(
                'SELECT provider,account,blocked_until,reason FROM availability WHERE model=? AND blocked_until>?', (model, now))}
            blocked = set(blocked_details)
            excluded = {tuple(r) for r in db.execute('SELECT provider,account FROM assignment_exclusions WHERE model=?', (model,))}
            excluded.update(attempted or ())
            if row and row not in blocked and row not in excluded and row in eligible:
                db.execute('UPDATE bindings SET updated=? WHERE session=? AND model=?', (now, session, model))
                db.commit()
                return {'provider': row[0], 'account_id': row[1]}
            if (row and row not in blocked and row not in excluded and catalog_incomplete
                    and known_accounts is not None and row in known_accounts):
                db.rollback()
                self.log_event('session_assignment_failed', session_hash=session, model=model,
                               reason='bound_catalog_unavailable', previous_provider=row[0], previous_account_id=row[1])
                raise SessionRoutingError('当前绑定账号的模型列表不可用，无法确认是否支持该模型')
            candidates = eligible - blocked - excluded
            if not candidates:
                db.rollback()
                self.log_event('session_assignment_failed', session_hash=session, model=model,
                               reason='no_candidates', eligible_count=len(eligible),
                               blocked_count=len(eligible & blocked), excluded_count=len(eligible & excluded),
                               catalog_incomplete=bool(catalog_incomplete),
                               previous_provider=row[0] if row else None, previous_account_id=row[1] if row else None)
                if eligible and not (eligible - blocked - excluded):
                    if eligible - excluded and not (eligible - excluded - blocked):
                        raise SessionRoutingError('该模型没有可用的候选账号：允许使用的账号均在冷却中，请稍后重试')
                raise SessionRoutingError('该模型没有可用的候选账号')
            loads = {(p, a): count for p, a, count in db.execute('SELECT provider,account,COUNT(*) FROM bindings WHERE model=? GROUP BY provider,account', (model,))}
            if row and switch_order is not None:
                ranks = {(item['provider'], item['account_id']): i for i, item in enumerate(switch_order)}
                provider, account = min(candidates, key=lambda pair: (ranks.get(pair, len(ranks)), pair))
            else:
                provider, account = min(candidates, key=lambda pair: (loads.get(pair, 0), pair[0] != 'workbuddy', pair))
            db.execute('INSERT INTO bindings(session,model,provider,account,updated) VALUES(?,?,?,?,?) ON CONFLICT(session,model) DO UPDATE SET provider=excluded.provider,account=excluded.account,updated=excluded.updated', (session, model, provider, account, now))
            db.commit()
            reason = ('initial' if not row else 'blocked' if row in blocked else
                      'excluded' if row in excluded else 'not_eligible')
            self.log_event('session_binding_changed', session_hash=session, model=model, reason=reason,
                           previous_provider=row[0] if row else None, previous_account_id=row[1] if row else None,
                           provider=provider, account_id=account, candidate_count=len(candidates),
                           previous_blocked_until=blocked_details[row][0] if row in blocked else None,
                           previous_block_reason=blocked_details[row][1] if row in blocked else None)
            return {'provider': provider, 'account_id': account}
        finally:
            db.close()

    def record(self, model, target, outcome, switch_errors, session=None, cooldown=None):
        provider, account, now = target['provider'], target['account_id'], time.time()
        db = self.connect()
        try:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT failures,blocked_until FROM availability WHERE model=? AND provider=? AND account=?', (model, provider, account)).fetchone()
            failures, until = row or (0, 0)
            if until > now:
                db.commit()
                return
            if until:
                failures, until = 0, 0
            if outcome == 'success':
                failures, until, reason = 0, 0, None
            elif outcome == 'quota':
                failures, until, reason = 0, now + (cooldown if cooldown is not None else 3600), 'quota'
            elif outcome == 'auth' and switch_errors:
                failures, until, reason = 0, now + (cooldown if cooldown is not None else 300), 'auth'
            elif outcome == 'temporary' and switch_errors:
                failures, until, reason = 0, now + (cooldown if cooldown is not None else 10), 'temporary'
            elif outcome == 'error' and switch_errors:
                failures += 1
                until, reason = (now + 60, 'errors') if failures >= 5 else (0, None)
            else:
                db.commit()
                return
            db.execute('INSERT INTO availability(model,provider,account,failures,blocked_until,reason) VALUES(?,?,?,?,?,?) ON CONFLICT(model,provider,account) DO UPDATE SET failures=excluded.failures,blocked_until=excluded.blocked_until,reason=excluded.reason', (model, provider, account, failures, until, reason))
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

    def clear_bindings(self, model):
        db = self.connect()
        try:
            db.execute('DELETE FROM bindings WHERE model=?', (model,))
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
                    db.execute('DELETE FROM bindings WHERE model=? AND provider=? AND account=?', (model, provider, account))
                    db.execute('DELETE FROM availability WHERE model=? AND provider=? AND account=?', (model, provider, account))
            db.commit()
        finally:
            db.close()

    def binding_counts(self):
        db = self.connect()
        try:
            result = {}
            for model, provider, account, count in db.execute('SELECT model,provider,account,COUNT(*) FROM bindings GROUP BY model,provider,account'):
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
