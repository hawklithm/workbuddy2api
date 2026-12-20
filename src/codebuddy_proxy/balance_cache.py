"""Short-lived account balances shared by routing and manual queries."""
import asyncio
import math
import time


class BalanceCache:
    def __init__(self):
        self.entries = {}

    def peek(self, root, provider, account):
        entry = self.entries.get((asyncio.get_running_loop(), str(root), provider, account))
        if not entry or not entry['task'].done() or entry['task'].cancelled():
            return None, None
        try:
            value = entry['task'].result()
        except Exception:
            return None, None
        return value, 'fresh' if time.monotonic() < entry['expires'] else 'expired'

    def invalidate(self, root, provider, account):
        self.entries.pop((asyncio.get_running_loop(), str(root), provider, account), None)

    async def get(self, root, provider, account, fetch, *, refresh=False, max_age=60):
        key = (asyncio.get_running_loop(), str(root), provider, account)
        entry = self.entries.get(key)
        now = time.monotonic()
        if entry and (not entry['task'].done() or (not refresh and now < entry['expires']
                                                   and now - entry['completed'] < max_age)):
            return await asyncio.shield(entry['task'])

        async def query():
            try:
                value = await fetch()
            except BaseException:
                if self.entries.get(key) is entry:
                    entry['completed'] = time.monotonic()
                    entry['expires'] = entry['completed'] + 5
                raise
            if self.entries.get(key) is entry:
                entry['completed'] = time.monotonic()
                entry['expires'] = entry['completed'] + 60
            return value

        entry = {'expires': 0, 'completed': 0}
        entry['task'] = asyncio.create_task(query())
        entry['task'].add_done_callback(lambda task: task.exception() if not task.cancelled() else None)
        self.entries[key] = entry
        if len(self.entries) > 1000:
            self.entries = {k: v for k, v in self.entries.items()
                            if not v['task'].done() or v['expires'] > now}
        return await asyncio.shield(entry['task'])


def confirmed_empty(data):
    if not isinstance(data, dict) or data.get('partial') is True or data.get('status') in ('partial', 'error', 'unknown', 'unavailable'):
        return False
    remaining = data.get('remaining')
    return type(remaining) in (int, float) and math.isfinite(remaining) and remaining == 0


balance_cache = BalanceCache()
