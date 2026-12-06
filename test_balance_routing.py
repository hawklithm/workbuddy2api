import asyncio

from codebuddy_proxy.balance_cache import BalanceCache, confirmed_empty
from codebuddy_proxy.session_routing import SessionRouting


def test_active_binding_counts_and_selection(tmp_path, monkeypatch):
    import codebuddy_proxy.session_routing as routing
    now = [1000.0]
    monkeypatch.setattr(routing.time, 'time', lambda: now[0])
    store = SessionRouting(tmp_path)
    a = {'provider': 'loomy', 'account_id': 'a'}
    b = {'provider': 'loomy', 'account_id': 'b'}
    assert store.resolve('old', 'm', [a]) == a
    now[0] += 301
    assert store.binding_counts() == {}
    assert store.resolve('fresh', 'm', [a, b]) == a
    assert store.binding_counts()['m'] == [{**a, 'count': 1}]
    assert store.resolve('old', 'm', [a, b], live_loads={('loomy', 'a'): {'inflight': 4}}) == a


def test_balance_cache_coalesces_and_manual_refreshes():
    async def run():
        cache = BalanceCache()
        calls = []
        gate = asyncio.Event()
        async def fetch():
            calls.append(len(calls))
            await gate.wait()
            return {'remaining': calls[-1]}
        first = asyncio.create_task(cache.get('root', 'loomy', 'a', fetch))
        second = asyncio.create_task(cache.get('root', 'loomy', 'a', fetch, refresh=True))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert len(calls) == 1
        gate.set()
        assert await first == await second == {'remaining': 0}
        assert await cache.get('root', 'loomy', 'a', fetch) == {'remaining': 0}
        assert await cache.get('root', 'loomy', 'a', fetch, refresh=True) == {'remaining': 1}
        assert len(calls) == 2
    asyncio.run(run())


def test_only_complete_zero_balance_is_excluded():
    assert confirmed_empty({'remaining': 0})
    assert not confirmed_empty({'remaining': 0, 'partial': True})
    assert not confirmed_empty({'remaining': 0, 'status': 'partial'})
    assert not confirmed_empty({'remaining': None})
    assert not confirmed_empty({'remaining': 1})


def test_zero_balance_reassigns_existing_session_and_unknown_stays_eligible(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fastapi.responses import JSONResponse
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    import codebuddy_proxy.provider_policies as policies

    routing.ModelRouting(tmp_path).set_auto_assign('m', True)
    options = [{'provider': 'workbuddy', 'account_id': 'a'}, {'provider': 'workbuddy', 'account_id': 'b'}]
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path, get_client=lambda account: account), trae_accounts=None)
    balances = {'a': {'remaining': 1}, 'b': {'remaining': 0, 'partial': True}}
    async def candidates(*args, **kwargs):
        return {'m': options}, 0
    async def balance(manager, target):
        return balances[target['account_id']]
    seen = []
    async def send(*args, **kwargs):
        seen.append(proxy.get_request_state()._client)
        return JSONResponse({'choices': []})
    monkeypatch.setattr(routing, 'list_candidates', candidates)
    monkeypatch.setattr(policies, 'fetch_balance', balance)
    monkeypatch.setattr(proxy, 'forward_chat', send)

    async def run():
        token = proxy._request_state.set(SimpleNamespace(account_runtime=manager, inbound_headers={}, write_log=lambda *a, **k: None))
        try:
            async def request(session):
                return await proxy.route_model_chat({'model': 'm', 'messages': [], 'session_id': session}, 'openai')
            await request('one')
            balances['a'] = {'remaining': 0}
            await request('one')
            assert seen == ['a', 'b']
        finally:
            proxy._request_state.reset(token)
    asyncio.run(run())


def test_zero_balance_configuration_is_provider_and_upstream_specific(tmp_path):
    from codebuddy_proxy.model_mappings import ZeroBalanceModels, MappingError
    import pytest
    store = ZeroBalanceModels(tmp_path)
    assert store.read() == {}
    store.set('loomy', 'original', True)
    store.set('workbuddy-global', 'original', True)
    assert ZeroBalanceModels(tmp_path).read() == {'loomy': ['original'], 'workbuddy-global': ['original']}
    store.set('loomy', 'original', False)
    assert store.read() == {'workbuddy-global': ['original']}
    with pytest.raises(MappingError):
        store.set('loomy', 'x', 'true')


def test_zero_balance_exception_still_obeys_model_cooldown(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fastapi.responses import JSONResponse
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    import codebuddy_proxy.provider_policies as policies
    from codebuddy_proxy.model_mappings import ZeroBalanceModels

    routing.ModelRouting(tmp_path).set_auto_assign('shared', True)
    ZeroBalanceModels(tmp_path).set('workbuddy-domestic', 'original', True)
    options = [{'provider': 'workbuddy', 'account_id': 'a', 'backend': 'domestic', 'upstream_model': 'original'},
               {'provider': 'workbuddy', 'account_id': 'b', 'backend': 'global', 'upstream_model': 'original'}]
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path, get_client=lambda account: account), trae_accounts=None)
    async def candidates(*args, **kwargs): return {'shared': options}, 0
    calls, seen = [], []
    async def balance(manager, target):
        calls.append(target['account_id'])
        return {'remaining': 0, 'partial': True}
    async def send(*args, **kwargs):
        seen.append(proxy.get_request_state()._client)
        return JSONResponse({'choices': []})
    monkeypatch.setattr(routing, 'list_candidates', candidates)
    monkeypatch.setattr(policies, 'fetch_balance', balance)
    monkeypatch.setattr(proxy, 'forward_chat', send)

    async def run():
        token = proxy._request_state.set(SimpleNamespace(account_runtime=manager, inbound_headers={}, write_log=lambda *a, **k: None))
        try:
            async def request():
                return await proxy.route_model_chat({'model': 'shared', 'messages': [], 'session_id': 'one'}, 'openai')
            await request()
            assert seen == ['a']
            assert calls == ['b']
            SessionRouting(tmp_path).record('shared', options[0], 'quota_window', True, cooldown=60)
            await request()
            assert seen == ['a', 'b']
        finally:
            proxy._request_state.reset(token)
    asyncio.run(run())
