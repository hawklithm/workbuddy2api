"""Provider-scoped, persistent account device identifiers."""
import hashlib
from pathlib import Path
import secrets
import sqlite3


def random_digest():
    return hashlib.sha256(secrets.token_bytes(32)).hexdigest()


class DeviceIdentityStore:
    def __init__(self, root):
        self.path = Path(root) / 'device-identities.sqlite3'

    def bind(self, provider, account, candidate):
        if not all(isinstance(x, str) and x and len(x) <= 256 for x in (provider, account, candidate)):
            raise ValueError('invalid device identity')
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(self.path, timeout=10) as db:
                db.execute('CREATE TABLE IF NOT EXISTS identities (provider TEXT NOT NULL, account TEXT NOT NULL, device TEXT NOT NULL, PRIMARY KEY(provider, account), UNIQUE(provider, device))')
                db.execute('INSERT OR IGNORE INTO identities(provider, account, device) VALUES(?,?,?)', (provider, account, candidate))
                row = db.execute('SELECT device FROM identities WHERE provider=? AND account=?', (provider, account)).fetchone()
                if row is None:
                    raise ValueError('device identity already belongs to another account')
                return row[0]
        except (OSError, sqlite3.Error) as exc:
            raise ValueError('device identity store unavailable') from exc

    def remove(self, provider, account):
        if not self.path.exists():
            return
        try:
            with sqlite3.connect(self.path, timeout=10) as db:
                db.execute('DELETE FROM identities WHERE provider=? AND account=?', (provider, account))
        except sqlite3.Error as exc:
            raise ValueError('device identity store unavailable') from exc
