"""Per-account Harness compaction policy and short, binding-scoped leases."""
import asyncio
import math
import secrets
import time
from contextlib import closing
from pathlib import Path

LEASE_SECONDS = 300
RETRY_SECONDS = 60


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS compact_settings (
        provider TEXT, account TEXT, threshold REAL NOT NULL, switch_after INTEGER NOT NULL,
        PRIMARY KEY(provider, account))""")
    db.execute("""CREATE TABLE IF NOT EXISTS compact_events (
        session TEXT, model TEXT, provider TEXT, account TEXT, event_id TEXT UNIQUE,
        state TEXT NOT NULL, until REAL NOT NULL, PRIMARY KEY(session, model, provider, account))""")
    db.execute("""CREATE INDEX IF NOT EXISTS compact_leases ON compact_events(provider, account, state, until)""")
    # Replacement, mapping reset, manual clear and expiry must invalidate outstanding receipts.
    db.execute("""CREATE TRIGGER IF NOT EXISTS compact_unbind AFTER DELETE ON bindings
        BEGIN DELETE FROM compact_events WHERE session=OLD.session AND model=OLD.model; END""")
    # Keep successful low-balance episodes across a round trip A -> B -> A.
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
    if (not isinstance(data, dict) or data.get('partial') or
            data.get('status') in ('error', 'partial', 'unknown', 'unavailable')):
        return None
    n = data.get('remaining')
    return n if type(n) in (float, int) and n >= 0 and math.isfinite(n) else None


class CompactStore:
    def __init__(self, root):
        from codebuddy_proxy.session_routing import SessionRouting
        self.routes = SessionRouting(root)
        self.key_path = Path(root) / 'dsh-compact.key'

    def authorized(self, key):
        if not key or not key.isascii() or len(key) != 64:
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

    def configure(self, provider, account, threshold, switch_after):
        with closing(self.routes.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if threshold is None:
                db.execute('DELETE FROM compact_settings WHERE provider=? AND account=?', (provider, account))
            else:
                if not self.key_path.exists():
                    with self.key_path.open('x', encoding='ascii') as fp:
                        self.key_path.chmod(0o600)
                        fp.write(secrets.token_hex(32))
                db.execute('INSERT OR REPLACE INTO compact_settings VALUES (?,?,?,?)',
                           (provider, account, threshold, int(switch_after)))
            db.execute('DELETE FROM compact_events WHERE provider=? AND account=?', (provider, account))

    @staticmethod
    def _policy(db, session, model):
        return db.execute("""SELECT b.provider,b.account,s.threshold,s.switch_after FROM bindings b
            JOIN compact_settings s USING(provider,account) WHERE b.session=? AND b.model=?""",
                          (session, model)).fetchone()

    def policy(self, session, model):
        with closing(self.routes.connect()) as db:
            return self._policy(db, session, model)

    def claim(self, session, model, policy, remaining):
        provider, account, threshold, _ = policy
        now = time.time()
        with closing(self.routes.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if self._policy(db, session, model) != policy:
                return None
            if remaining >= threshold:
                db.execute("""DELETE FROM compact_events WHERE provider=? AND account=?
                              AND (state!='running' OR until<=?)""", (provider, account, now))
                return None
            if not remaining:
                return None
            if db.execute("""SELECT 1 FROM compact_events WHERE
                (session=? AND model=? AND provider=? AND account=? AND (state IN ('done','switch') OR until>?))
                OR (provider=? AND account=? AND state='running' AND until>?)""",
                          (session, model, provider, account, now, provider, account, now)).fetchone():
                return None
            event = secrets.token_hex(24)
            db.execute("INSERT OR REPLACE INTO compact_events VALUES (?,?,?,?,?,'running',?)",
                       (session, model, provider, account, event, now + LEASE_SECONDS))
            return event

    def finish(self, session, model, event, status):
        now = time.time()
        with closing(self.routes.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            policy = self._policy(db, session, model)
            if not policy:
                return None
            provider, account, _, switch = policy
            state = ('switch' if switch else 'done') if status == 'success' else 'retry'
            until = now + (2 if status == 'busy' else RETRY_SECONDS)
            count = db.execute("""UPDATE compact_events SET state=?,until=? WHERE session=? AND model=?
                AND provider=? AND account=? AND event_id=? AND state='running' AND until>?""",
                               (state, until, session, model, provider, account, event, now)).rowcount
            return state if count else None


async def claim_compaction(manager, store, session, model, *, idle=False):
    from codebuddy_proxy.model_routing import ModelRouting
    from codebuddy_proxy.provider_policies import fetch_balance
    policy = await asyncio.to_thread(store.policy, session, model)
    if not policy or not ModelRouting(manager.store.root).read_auto_assign().get(model):
        return None
    provider, account, threshold, _ = policy
    try:
        data = await asyncio.wait_for(fetch_balance(manager, {'provider': provider, 'account_id': account},
                                                    max_age=0 if idle else 10), timeout=2)
    except Exception:
        return None
    remaining = complete_balance(data)
    if remaining is None:
        return None
    event = await asyncio.to_thread(store.claim, session, model, policy, remaining)
    if event:
        return dict(event_id=event, remaining=remaining, threshold=threshold)
    return None
