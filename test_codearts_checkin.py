import asyncio
import json
from pathlib import Path

from codebuddy_proxy import codearts_accounts as module
from codebuddy_proxy import codearts_gateway as gateway


def accounts(tmp_path):
    result = module.CodeArtsAccounts(tmp_path)
    result.path.parent.mkdir(parents=True, exist_ok=True)
    result.path.write_text(json.dumps({'accounts': [{'id':'a', 'identity':'id', 'source_dir':'desktop'}], 'active_account_id':None}))
    return result


def row(status, campaign=34, claimable=False):
    return {'status':status, 'campaign_id':campaign, 'claimable':claimable, 'checked_at':module.time.time()}


def test_manual_only_claims_strict_eligible_and_verifies(tmp_path, monkeypatch):
    count = []
    async def run():
        a = accounts(tmp_path)
        async def credentials(account_id): return {'unused':'credentials'}
        monkeypatch.setattr(a, 'credentials', credentials)
        async def status(accounts, account_id): return row('checked' if count else 'unchecked', claimable=not count)
        monkeypatch.setattr(gateway, 'checkin_status_for_account', status)
        class Closed:
            async def aread(self): return b'{}'
            async def aclose(self): pass
        async def send(credentials, method, path, body, **kwargs):
            count.append(body)
            assert method == 'POST' and path == '/v1/ops/claim'
            assert body['campaignId'] == 34 and body['channel'] == 'IDE' and len(body['idempotentKey']) == 32
            return Closed(), Closed()
        monkeypatch.setattr(gateway, '_open', send)
        assert (await a.checkin('a'))['status'] == 'checked'
        assert len(count) == 1
    asyncio.run(run())


def test_uncertain_post_is_not_replayed_after_restart(tmp_path, monkeypatch):
    count = []
    async def status(accounts, account_id): return row('unchecked', claimable=True)
    async def failed(*args, **kwargs):
        count.append(1)
        raise OSError('response lost')
    async def credentials(account_id): return {}
    monkeypatch.setattr(gateway, 'checkin_status_for_account', status)
    monkeypatch.setattr(gateway, '_open', failed)
    async def run():
        a = accounts(tmp_path)
        monkeypatch.setattr(a, 'credentials', credentials)
        assert (await a.checkin('a'))['status'] == 'unknown'
        b = module.CodeArtsAccounts(tmp_path)
        monkeypatch.setattr(b, 'credentials', credentials)
        assert (await b.checkin('a'))['status'] == 'unknown'
        assert len(count) == 1
    asyncio.run(run())


def test_unknown_nonclaimable_or_invalid_campaign_never_posts(tmp_path, monkeypatch):
    sent = []
    async def send(*args, **kwargs): sent.append(1)
    monkeypatch.setattr(gateway, '_open', send)
    async def run():
        a = accounts(tmp_path)
        for value in (row('unknown'), row('checked'), row('unchecked', claimable=False),
                      row('unchecked', campaign=None, claimable=True), row('unchecked', campaign=True, claimable=True),
                      {**row('unchecked', claimable=True), 'checked_at': module.time.time() - 86400}):
            async def status(*args, value=value): return value
            monkeypatch.setattr(gateway, 'checkin_status_for_account', status)
            await a.checkin('a')
        assert sent == []
    asyncio.run(run())


def test_auto_off_and_disable_while_status_waits_never_post(tmp_path, monkeypatch):
    calls, started, release = [], asyncio.Event(), asyncio.Event()
    async def status(*args):
        calls.append('status')
        started.set()
        await release.wait()
        return row('unchecked', claimable=True)
    async def send(*args, **kwargs): calls.append('post')
    monkeypatch.setattr(gateway, 'checkin_status_for_account', status)
    monkeypatch.setattr(gateway, '_open', send)
    async def run():
        a = accounts(tmp_path)
        await a.run_pending()
        assert calls == []
        await a.settings({'auto_checkin_enabled': True})
        pending = asyncio.create_task(a.run_pending())
        await started.wait()
        await a.settings({'auto_checkin_enabled': False})
        release.set()
        await pending
        assert calls == ['status']
        assert not (a.runtime_path.parent / 'checkin-attempts.sqlite3').exists()
    asyncio.run(run())


def test_cross_process_reservation_is_atomic(tmp_path):
    a = accounts(tmp_path)
    b = module.CodeArtsAccounts(tmp_path)
    async def run():
        results = await asyncio.gather(asyncio.to_thread(a._reserve_checkin, 'a', 34, '2026-12-02'),
                                       asyncio.to_thread(b._reserve_checkin, 'a', 34, '2026-12-02'))
        assert sum(x is not None for x in results) == 1
        assert await asyncio.to_thread(a._reserve_checkin, 'a', 35, '2026-12-02') is not None
    asyncio.run(run())
