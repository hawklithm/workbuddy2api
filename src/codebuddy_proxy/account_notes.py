"""Local operator notes, isolated by provider and account identity."""
import sqlite3
from pathlib import Path


class AccountNotes:
    def __init__(self, root):
        self.path = Path(root) / 'account-notes.sqlite3'

    def list(self):
        if not self.path.exists():
            return []
        with sqlite3.connect(self.path, timeout=10) as db:
            return [{'provider': p, 'account_id': a, 'note': n} for p, a, n in
                    db.execute('SELECT provider, account_id, note FROM account_notes ORDER BY provider, account_id')]

    def set(self, provider, account_id, note):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path, timeout=10) as db:
            db.execute('CREATE TABLE IF NOT EXISTS account_notes (provider TEXT NOT NULL, account_id TEXT NOT NULL, note TEXT NOT NULL, PRIMARY KEY(provider, account_id))')
            if note:
                db.execute('INSERT INTO account_notes(provider,account_id,note) VALUES(?,?,?) ON CONFLICT(provider,account_id) DO UPDATE SET note=excluded.note', (provider, account_id, note))
            else:
                db.execute('DELETE FROM account_notes WHERE provider=? AND account_id=?', (provider, account_id))
