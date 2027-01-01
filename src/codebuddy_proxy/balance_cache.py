"""Short-lived account balances shared by routing and manual queries."""
import asyncio
import logging
import time
from time import time_ns
from pathlib import Path

from codebuddy_proxy.account_store import _ACCOUNT_ID_RE
from codebuddy_proxy.dsh_compact import CompactStore, complete_balance


def _revision(root, provider, account):
    """重新登录后旧凭据的查询结果不能覆盖新会话。"""
    # 1. 沿用路由库的文件版本，不读取令牌内容。
    if provider == "workbuddy" and isinstance(account, str) and _ACCOUNT_ID_RE.fullmatch(account) and root:
        try:
            return (Path(root) / f"account-{account}.json").stat().st_mtime_ns
        except OSError:
            return None
    return None


class BalanceCache:
    def __init__(self):
        self.entries = {}

    def peek(self, root, provider, account):
        entry = self.entries.get((asyncio.get_running_loop(), str(root), provider, account))
        if not entry or entry.get('revision') != _revision(root, provider, account) or not entry['task'].done() or entry['task'].cancelled():
            return None, None
        try:
            value = entry['task'].result()
        except Exception:
            return None, None
        return value, 'fresh' if time.monotonic() < entry['expires'] else 'expired'

    def invalidate(self, root, provider, account):
        self.entries.pop((asyncio.get_running_loop(), str(root), provider, account), None)

    def observed_ns(self, root, provider, account, data):
        """A cache hit must keep its original position in the balance history."""
        entry = self.entries.get((asyncio.get_running_loop(), str(root), provider, account))
        if entry and self.peek(root, provider, account)[0] is data:
            return entry['observed_ns']
        return None

    async def get(self, root, provider, account, fetch, *, refresh=False, max_age=60):
        key = (asyncio.get_running_loop(), str(root), provider, account)
        entry = self.entries.get(key)
        revision = _revision(root, provider, account)
        if entry and entry.get("revision") != revision:
            entry = None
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
            if self.entries.get(key) is entry and revision == _revision(root, provider, account):
                entry['completed'] = time.monotonic()
                entry['expires'] = entry['completed'] + 60
                remaining = complete_balance(value)
                if remaining is not None:
                    try:
                        await asyncio.to_thread(CompactStore(root).observe, provider, account,
                                                remaining, entry['observed_ns'])
                    except Exception as exc:
                        logging.getLogger(__name__).warning(
                            'Failed to record compaction balance provider=%s error_type=%s',
                            provider, type(exc).__name__)
            return value

        entry = {'expires': 0, 'completed': 0, 'observed_ns': time_ns(), 'revision': revision}
        entry['task'] = asyncio.create_task(query())
        entry['task'].add_done_callback(lambda task: task.exception() if not task.cancelled() else None)
        self.entries[key] = entry
        if len(self.entries) > 1000:
            self.entries = {k: v for k, v in self.entries.items()
                            if not v['task'].done() or v['expires'] > now}
        return await asyncio.shield(entry['task'])


def confirmed_empty(data):
    """A partial or invalid balance must never exclude a routing candidate."""
    return complete_balance(data) == 0


balance_cache = BalanceCache()
