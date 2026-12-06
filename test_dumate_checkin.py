import asyncio
import json
import time

import pytest

from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
from codebuddy_proxy import dumate_accounts as module
from codebuddy_proxy.dumate_gateway import CATALOGS


def accounts(tmp_path):
    a = module.DumateAccounts(tmp_path)
    a.path.parent.mkdir(parents=True)
    a.path.write_text(json.dumps([{'id': 'one', 'profile_id': 'p', 'source_dir': str(tmp_path), 'identity': 'u'}]))
    return a


def test_credits_excludes_expired_and_preserves_unknown():
    now = time.time()
    value = module.summarize_credits({'totalCount': 3, 'packages': [
        {'status': 'active', 'totalPoints': '1,000', 'usedPoints': '25', 'expireDate': now + 100},
        {'status': 'active', 'totalPoints': '50', 'usedPoints': '5', 'expireDate': now - 1},
        {'status': 'new-state', 'totalPoints': '50', 'usedPoints': '0', 'expireDate': 0},
    ]}, now)
    assert value['remaining'] == 975 and value['partial'] and value['unknown_count'] == 1
    assert len(value['packages']) == 1
    empty = module.summarize_credits({'totalCount': 1, 'packages': [{'status': 'new-state'}]}, now)
    assert empty['remaining'] is None and empty['partial']
    with pytest.raises(ValueError):
        module.summarize_credits({'packages': 'invalid'}, now)


def test_auto_default_off_and_uncertain_post_never_replayed_after_restart(tmp_path, monkeypatch):
    calls = []
    async def cloud(account_id, suffix, method='GET'):
        calls.append((suffix, method))
        if method == 'POST':
            raise AccountManagerError('response lost', status_code=502)
        return {'signInDays': []}
    async def run():
        a = accounts(tmp_path)
        monkeypatch.setattr(a, '_cloud_request', cloud)
        await a.run_pending()
        assert calls == []
        await a.settings({'auto_checkin_enabled': True})
        await a.run_pending()
        assert sum(method == 'POST' for _, method in calls) == 1
        b = module.DumateAccounts(tmp_path)
        monkeypatch.setattr(b, '_cloud_request', cloud)
        await b.run_pending()
        result = await b.checkin('one')
        assert result['status'] == 'unknown'
        assert sum(method == 'POST' for _, method in calls) == 1
    asyncio.run(run())


def test_unknown_and_already_checked_never_post(tmp_path, monkeypatch):
    async def run():
        a = accounts(tmp_path)
        calls = []
        async def cloud(account_id, suffix, method='GET'):
            calls.append(method)
            return {'signInDays': [module._today()]}
        monkeypatch.setattr(a, '_cloud_request', cloud)
        assert (await a.checkin('one'))['status'] == 'checked'
        assert calls == ['GET']
        async def unknown(*args, **kwargs): return {'signInDays': ['invalid']}
        monkeypatch.setattr(a, '_cloud_request', unknown)
        assert (await a.checkin('one'))['status'] == 'unknown'
    asyncio.run(run())


def test_verified_checkin_and_default_cleanup(tmp_path, monkeypatch):
    async def run():
        a = accounts(tmp_path)
        count = 0
        async def cloud(account_id, suffix, method='GET'):
            nonlocal count
            if method == 'POST':
                count += 1
                return True
            return {'signInDays': [module._today()] if count else []}
        monkeypatch.setattr(a, '_cloud_request', cloud)
        await a.set_active('one')
        assert (await a.snapshot())['active_account_id'] == 'one'
        assert (await a.checkin('one'))['status'] == 'checked'
        key = (str(tmp_path), 'one')
        CATALOGS[key] = (0, {})
        await a.delete('one')
        assert key not in CATALOGS and (await a.snapshot())['active_account_id'] is None
    asyncio.run(run())


def test_accepted_without_verified_change_is_unknown_and_not_replayed(tmp_path, monkeypatch):
    async def run():
        a = accounts(tmp_path)
        calls = []
        async def cloud(account_id, suffix, method='GET'):
            calls.append(method)
            return True if method == 'POST' else {'signInDays': []}
        monkeypatch.setattr(a, '_cloud_request', cloud)
        assert (await a.checkin('one'))['status'] == 'unknown'
        assert (await a.checkin('one'))['status'] == 'unknown'
        assert calls.count('POST') == 1
    asyncio.run(run())


def test_two_managers_reserve_only_one_post(tmp_path, monkeypatch):
    async def run():
        a = accounts(tmp_path)
        b = module.DumateAccounts(tmp_path)
        calls = []
        async def cloud(account_id, suffix, method='GET'):
            calls.append(method)
            return True if method == 'POST' else {'signInDays': []}
        monkeypatch.setattr(a, '_cloud_request', cloud)
        monkeypatch.setattr(b, '_cloud_request', cloud)
        results = await asyncio.gather(a.checkin('one'), b.checkin('one'))
        assert calls.count('POST') == 1
        assert all(item['status'] == 'unknown' for item in results)
    asyncio.run(run())


def test_disable_auto_during_status_query_prevents_post(tmp_path, monkeypatch):
    async def run():
        a = accounts(tmp_path)
        started, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def cloud(account_id, suffix, method='GET'):
            calls.append(method)
            if method == 'GET':
                started.set()
                await release.wait()
                return {'signInDays': []}
            return True
        monkeypatch.setattr(a, '_cloud_request', cloud)
        await a.settings({'auto_checkin_enabled': True})
        task = asyncio.create_task(a.run_pending())
        await started.wait()
        await a.settings({'auto_checkin_enabled': False})
        release.set()
        await task
        assert calls == ['GET']
        assert not (a.runtime_path.parent / 'checkin-attempts.sqlite3').exists()
    asyncio.run(run())


def test_checkin_invalidates_stale_credits_even_if_result_unknown(tmp_path, monkeypatch):
    async def run():
        a = accounts(tmp_path)
        async def cloud(account_id, suffix, method='GET'):
            if method == 'POST':
                raise AccountManagerError('ambiguous timeout', status_code=502)
            return {'signInDays': []}
        monkeypatch.setattr(a, '_cloud_request', cloud)
        await a._record('one', 'credits', {'remaining': 5})
        await a.checkin_status('one')
        assert (await a.snapshot())['accounts'][0]['credits']['remaining'] == 5
        assert (await a.checkin('one'))['status'] == 'unknown'
        assert (await a.snapshot())['accounts'][0]['credits'] is None
    asyncio.run(run())
