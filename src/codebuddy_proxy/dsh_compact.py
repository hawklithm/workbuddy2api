"""Per-account Harness compaction policy and short, route-scoped leases."""
import asyncio
import math
import secrets
import time
from contextlib import closing
from pathlib import Path

from buddy_agent_auth.providers.codebuddy.account_store import _restore_file
from buddy_agent_auth.providers.codebuddy.session_security import secure_session_file

LEASE_SECONDS = 300
RETRY_SECONDS = 60


async def wait_for_temporary_route(retry_at, trace):
    """Let a short compaction cooldown expire before the next Harness dispatch."""
    if retry_at is None:
        return False
    delay = max(0, retry_at - time.time())
    if delay > 10:
        return False
    trace.emit('dsh_route_wait', reason='temporary_cooldown', delay_seconds=delay)
    await asyncio.sleep(delay + .05)
    return True


def ensure_schema(db):
    # Model-level routing has no binding. Remember its actual target for the
    # plugin without adding a routing preference or contributing to load.
    db.execute("""CREATE TABLE IF NOT EXISTS compact_targets (
        session TEXT, model TEXT, provider TEXT NOT NULL, account TEXT NOT NULL,
        updated REAL NOT NULL, PRIMARY KEY(session,model))""")
    db.execute("""CREATE TABLE IF NOT EXISTS compact_settings (
        provider TEXT, account TEXT, threshold REAL NOT NULL, switch_after INTEGER NOT NULL,
        PRIMARY KEY(provider, account))""")
    db.execute("""CREATE TABLE IF NOT EXISTS compact_events (
        session TEXT, model TEXT, provider TEXT, account TEXT, event_id TEXT UNIQUE,
        state TEXT NOT NULL, until REAL NOT NULL, PRIMARY KEY(session, model, provider, account))""")
    db.execute("""CREATE TABLE IF NOT EXISTS compact_balances (
        provider TEXT, account TEXT, remaining REAL NOT NULL, observed_ns INTEGER NOT NULL,
        PRIMARY KEY(provider, account))""")
    # Seed existing successes once. A session hold outlives its model binding and switch receipt.
    db.execute("""CREATE TABLE IF NOT EXISTS compact_holds AS
        SELECT DISTINCT session,provider,account FROM compact_events WHERE state IN ('done','switch')""")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS compact_hold_session ON compact_holds(session,provider,account)")
    db.execute("CREATE INDEX IF NOT EXISTS compact_hold_account ON compact_holds(provider,account)")
    db.execute("""CREATE INDEX IF NOT EXISTS compact_leases ON compact_events(provider, account, state, until)""")
    # Replacement, mapping reset, manual clear and expiry must invalidate outstanding receipts.
    db.execute("""CREATE TRIGGER IF NOT EXISTS compact_forget_target AFTER DELETE ON compact_targets
        BEGIN DELETE FROM compact_events WHERE session=OLD.session AND model=OLD.model; END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS compact_unbind AFTER DELETE ON bindings
        BEGIN DELETE FROM compact_events WHERE session=OLD.session AND model=OLD.model; END""")
    # Consume the switch request even if the session later returns to this account.
    db.execute("""CREATE TRIGGER IF NOT EXISTS compact_rebind AFTER UPDATE OF provider,account ON bindings
        WHEN OLD.provider != NEW.provider OR OLD.account != NEW.account
        BEGIN
            DELETE FROM compact_events WHERE session=OLD.session AND model=OLD.model AND state='running';
            UPDATE compact_events SET state='done' WHERE session=OLD.session AND model=OLD.model AND state='switch';
        END""")


def switch_requested(db, session, model, pair):
    return db.execute("""SELECT 1 FROM compact_events WHERE session=? AND model=?
                         AND provider=? AND account=? AND state='switch'""", (session, model, *pair)).fetchone() is not None


def valid_threshold(value):
    return type(value) in (float, int) and 0 < value <= 1_000_000_000


def complete_balance(data):
    """Only accept complete balances representable by SQLite REAL values."""
    if (not isinstance(data, dict) or data.get('partial') or
            data.get('status') in ('error', 'partial', 'unknown', 'unavailable')):
        return None
    n = data.get('remaining')
    if type(n) not in (float, int) or n < 0:
        return None
    try:
        return n if math.isfinite(n) else None
    except OverflowError:
        return None


class CompactStore:
    def __init__(self, root):
        from codebuddy_proxy.session_routing import SessionRouting
        self.routes = SessionRouting(root)
        self.key_path = Path(root) / 'dsh-compact.key'

    def authorized(self, key):
        if not key or not key.isascii() or len(key) != 64 or self.key_path.is_symlink():
            return False
        try:
            return secrets.compare_digest(self.key_path.read_text(encoding='ascii').strip(), key)
        except (OSError, ValueError):
            return False

    def settings(self):
        if not self.routes.path.exists():
            return []
        with closing(self.routes.connect()) as db:
            return [dict(provider=p, account_id=a, threshold=t, switch_after=bool(s))
                    for p, a, t, s in db.execute('SELECT provider,account,threshold,switch_after FROM compact_settings')]

    def _ensure_key(self):
        """Create the plugin key atomically under the settings write lock."""
        # 1. Harden existing installations without changing the shared key.
        if self.key_path.is_symlink():
            raise ValueError('Invalid compaction key path')
        if self.key_path.exists():
            secure_session_file(self.key_path)
            if self.key_path.stat().st_size:
                return
        # 2. Use the credential store's protected byte writer, including Windows ACLs.
        _restore_file(self.key_path, secrets.token_hex(32).encode('ascii'))

    def configure(self, provider, account, threshold, switch_after):
        """Invalidate in-flight receipts on a policy change, preserving completed holds."""
        with closing(self.routes.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if threshold is None:
                db.execute('DELETE FROM compact_settings WHERE provider=? AND account=?', (provider, account))
            else:
                self._ensure_key()
                db.execute('INSERT OR REPLACE INTO compact_settings VALUES (?,?,?,?)',
                           (provider, account, threshold, int(switch_after)))
            db.execute('DELETE FROM compact_events WHERE provider=? AND account=?', (provider, account))

    def record_target(self, session, model, provider, account):
        from codebuddy_proxy.session_routing import INACTIVE_BINDING_SECONDS
        if not self.key_path.is_file():
            return
        now = time.time()
        with closing(self.routes.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM compact_targets WHERE updated<?', (now - INACTIVE_BINDING_SECONDS,))
            previous = db.execute('SELECT provider,account FROM compact_targets WHERE session=? AND model=?',
                                  (session, model)).fetchone()
            if previous != (provider, account):
                # A late receipt must stay invalid even after A -> B -> A.
                db.execute("""DELETE FROM compact_events WHERE session=? AND model=?
                              AND state IN ('running','switch')""", (session, model))
            db.execute("""INSERT INTO compact_targets VALUES (?,?,?,?,?)
                          ON CONFLICT(session,model) DO UPDATE SET provider=excluded.provider,
                          account=excluded.account,updated=excluded.updated""", (session, model, provider, account, now))

    @staticmethod
    def _lookup(db, session, model):
        # Choose the route before looking up settings. A disabled new target
        # must never fall through to a previous session binding.
        return db.execute("""SELECT t.provider,t.account,s.threshold,s.switch_after,t.scope FROM (
            SELECT provider,account,'model' AS scope,0 AS priority FROM compact_targets WHERE session=?1 AND model=?2
            UNION ALL
            SELECT provider,account,'session',1 FROM bindings WHERE session=?1 AND model=?2
            ORDER BY priority LIMIT 1
        ) t LEFT JOIN compact_settings s USING(provider,account)""", (session, model)).fetchone()

    def lookup(self, session, model):
        with closing(self.routes.connect()) as db:
            return self._lookup(db, session, model)

    def policy(self, session, model):
        row = self.lookup(session, model)
        return row if row and row[2] is not None else None

    @staticmethod
    def _observe(db, provider, account, remaining, observed_ns):
        previous = db.execute("""SELECT remaining,observed_ns FROM compact_balances
                                 WHERE provider=? AND account=?""", (provider, account)).fetchone()
        if previous and observed_ns <= previous[1]:
            return remaining == previous[0]
        if previous and remaining > previous[0]:
            db.execute('DELETE FROM compact_holds WHERE provider=? AND account=?', (provider, account))
        db.execute('INSERT OR REPLACE INTO compact_balances VALUES (?,?,?,?)',
                   (provider, account, remaining, observed_ns))
        return True

    def observe(self, provider, account, remaining, observed_ns):
        """Include fresh routing and manual queries, even after a session switched away."""
        if not self.key_path.is_file() or not self.routes.path.is_file():
            return
        with closing(self.routes.connect()) as db, db:
            if not db.execute("""SELECT 1 FROM compact_holds WHERE provider=? AND account=?
                                 UNION ALL SELECT 1 FROM compact_settings WHERE provider=? AND account=?
                                 LIMIT 1""", (provider, account, provider, account)).fetchone():
                return
            db.execute('BEGIN IMMEDIATE')
            self._observe(db, provider, account, remaining, observed_ns)

    def claim(self, session, model, policy, remaining, observed_ns=None):
        return self.try_claim(session, model, policy, remaining, observed_ns)[0]

    def try_claim(self, session, model, policy, remaining, observed_ns=None):
        """Atomically revalidate the route and lease one compaction per session and account."""
        provider, account, threshold, _, _ = policy
        now = time.time()
        with closing(self.routes.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            # 1. A balance query can race with rule edits and account changes.
            if self._lookup(db, session, model) != policy:
                return None, 'route_or_rule_changed'
            if not self._observe(db, provider, account, remaining, observed_ns or time.time_ns()):
                return None, 'stale_balance'
            if remaining <= 0:
                return None, 'zero_balance'
            if remaining >= threshold:
                return None, 'at_or_above_threshold'
            if db.execute('SELECT 1 FROM compact_holds WHERE session=?', (session,)).fetchone():
                return None, 'awaiting_balance_increase'
            # 2. Check both lease scopes before issuing the single-use receipt.
            conflict = db.execute("""SELECT state,session FROM compact_events WHERE
                (session=? AND ((state='running' AND until>?)
                    OR (model=? AND provider=? AND account=? AND state='retry' AND until>?)))
                OR (provider=? AND account=? AND state='running' AND until>?)""",
                          (session, now, model, provider, account, now, provider, account, now)).fetchone()
            if conflict:
                if conflict[0] == 'retry':
                    return None, 'retry_cooldown'
                return None, 'session_busy' if conflict[1] == session else 'account_busy'
            event = secrets.token_hex(24)
            db.execute("INSERT OR REPLACE INTO compact_events VALUES (?,?,?,?,?,'running',?)",
                       (session, model, provider, account, event, now + LEASE_SECONDS))
            return event, None

    def finish(self, session, model, event, status):
        """Accept only an unexpired receipt for the still-active route."""
        now = time.time()
        with closing(self.routes.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            policy = self._lookup(db, session, model)
            if not policy or policy[2] is None:
                return None
            provider, account, _, switch, scope = policy
            state = ('switch' if switch and scope == 'session' else 'done') if status == 'success' else 'retry'
            until = now + (2 if status == 'busy' else RETRY_SECONDS)
            count = db.execute("""UPDATE compact_events SET state=?,until=? WHERE session=? AND model=?
                AND provider=? AND account=? AND event_id=? AND state='running' AND until>?""",
                               (state, until, session, model, provider, account, event, now)).rowcount
            if count and status == 'success':
                db.execute('INSERT OR IGNORE INTO compact_holds VALUES (?,?,?)', (session, provider, account))
            return state if count else None


async def claim_compaction(manager, store, session, model, *, idle=False, trace=None):
    from codebuddy_proxy.balance_cache import balance_cache
    from codebuddy_proxy.provider_policies import fetch_balance
    fields = {'idle': idle}

    def skip(reason):
        if trace is not None:
            trace.emit('dsh_compact_skipped', reason=reason, **fields)

    policy = await asyncio.to_thread(store.lookup, session, model)
    if not policy:
        return skip('no_route')
    provider, account, threshold, _, scope = policy
    fields.update(provider=provider, account_id=account, scope=scope)
    if threshold is None:
        return skip('account_disabled')
    fields['threshold'] = threshold
    requested_ns = time.time_ns()
    try:
        data = await asyncio.wait_for(fetch_balance(manager, {'provider': provider, 'account_id': account},
                                                    max_age=0 if idle else 10), timeout=2)
    except (asyncio.TimeoutError, TimeoutError):
        return skip('balance_timeout')
    except Exception as exc:
        fields['error_type'] = type(exc).__name__
        return skip('balance_error')
    remaining = complete_balance(data)
    if remaining is None:
        return skip('partial_balance' if isinstance(data, dict) and data.get('partial') else 'balance_unavailable')
    fields['remaining'] = remaining
    observed_ns = balance_cache.observed_ns(manager.store.root, provider, account, data)
    event, reason = await asyncio.to_thread(store.try_claim, session, model, policy, remaining, observed_ns or requested_ns)
    if not event:
        return skip(reason)
    if trace is not None:
        trace.emit('dsh_compact_requested', **fields)
    return dict(event_id=event, remaining=remaining, threshold=threshold)
