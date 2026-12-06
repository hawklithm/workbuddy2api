from codebuddy_proxy.provider_health import ProviderHealth


def test_routing_limit_settings_are_bounded(monkeypatch):
    from codebuddy_proxy.routing_limits import _integer
    monkeypatch.setenv('CODEBUDDY_TEST_LIMIT', '9999')
    assert _integer('CODEBUDDY_TEST_LIMIT', 3, 1, 100) == 100
    monkeypatch.setenv('CODEBUDDY_TEST_LIMIT', 'bad')
    assert _integer('CODEBUDDY_TEST_LIMIT', 3, 1, 100) == 3


def test_provider_circuit_requires_distinct_accounts_and_expires():
    now = [1000.0]
    state = ProviderHealth(clock=lambda: now[0])
    assert state.record('root', 'm', 'loomy', 'a') == 0
    assert state.record('root', 'm', 'loomy', 'a') == 0
    assert state.record('root', 'm', 'loomy', 'b') == 0
    assert state.remaining('root', 'm', 'loomy') == 0
    assert state.record('root', 'm', 'loomy', 'c') == 30
    assert state.remaining('root', 'm', 'loomy') == 30
    assert state.remaining('root', 'other', 'loomy') == 0
    assert state.remaining('root', 'm', 'workbuddy') == 0
    now[0] += 31
    assert state.remaining('root', 'm', 'loomy') == 0


def test_old_failures_do_not_open_provider_circuit():
    now = [1000.0]
    state = ProviderHealth(clock=lambda: now[0])
    state.record('root', 'm', 'loomy', 'a')
    state.record('root', 'm', 'loomy', 'b')
    now[0] += 121
    assert state.record('root', 'm', 'loomy', 'c') == 0


def test_provider_circuit_does_not_mix_error_statuses():
    state = ProviderHealth(clock=lambda: 1000)
    assert state.record('root', 'm', 'loomy', 'a', category='502') == 0
    assert state.record('root', 'm', 'loomy', 'b', category='503') == 0
    assert state.record('root', 'm', 'loomy', 'c', category='502') == 0
    assert state.remaining('root', 'm', 'loomy') == 0


def test_correlated_failures_route_future_sessions_to_healthy_provider(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    import pytest
    from fastapi import HTTPException
    from fastapi.responses import JSONResponse
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    import codebuddy_proxy.provider_health as health
    from codebuddy_proxy.session_routing import SessionRouting, session_key

    state = ProviderHealth(clock=lambda: 1000)
    monkeypatch.setattr(health, 'provider_health', state)
    loomy = [{'provider':'loomy', 'account_id':name} for name in ('a','b','c')]
    wb = {'provider':'workbuddy', 'account_id':'w'}
    options = [*loomy, wb]
    config = routing.ModelRouting(tmp_path)
    config.set_auto_assign('m', True)
    config.set_auto_switch('m', True)
    sessions = SessionRouting(tmp_path)
    for name, target in zip(('s1','s2','s3','s4'), [*loomy, loomy[0]]):
        sessions.resolve(session_key({'session_id':name}, {}), 'm', [target])
    async def candidates(*args, **kwargs):
        return {'m':options}, 0
    async def dispatch(body, protocol, original, request_state, manager, target):
        if target['provider'] == 'loomy':
            raise HTTPException(502, 'upstream timeout')
        return JSONResponse({'selected':target['provider']})
    monkeypatch.setattr(routing, 'list_candidates', candidates)
    monkeypatch.setattr(proxy, '_dispatch_routed_attempt', dispatch)
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), trae_accounts=None)

    async def run():
        token = proxy._request_state.set(SimpleNamespace(account_runtime=manager, inbound_headers={}, write_log=lambda *a, **k: None))
        try:
            for name in ('s1','s2','s3'):
                with pytest.raises(HTTPException) as exc:
                    await proxy.route_model_chat({'model':'m','session_id':name}, 'openai')
                assert exc.value.status_code == 502
            result = await proxy.route_model_chat({'model':'m','session_id':'s4'}, 'openai')
            assert result.status_code == 200 and b'workbuddy' in result.body
            assert sessions.resolve(session_key({'session_id':'s4'}, {}), 'm', options) == wb
            for account in ('w1','w2','w3'):
                state.record(tmp_path, 'm', 'workbuddy', account, category='502')
            with pytest.raises(HTTPException) as exc:
                await proxy.route_model_chat({'model':'m','session_id':'s4'}, 'openai')
            assert exc.value.status_code == 503
        finally:
            proxy._request_state.reset(token)
    asyncio.run(run())


def test_temporary_limit_keeps_session_without_explicit_switch_policy(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from fastapi.responses import JSONResponse
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    from codebuddy_proxy.session_routing import SessionRouting, session_key

    target = {'provider':'qoder-global', 'account_id':'q'}
    backup = {'provider':'workbuddy', 'account_id':'w'}
    options = [target, backup]
    config = routing.ModelRouting(tmp_path)
    config.set_auto_assign('m', True)
    config.set_auto_switch('m', True)
    sessions = SessionRouting(tmp_path)
    session = session_key({'session_id':'s'}, {})
    sessions.resolve(session, 'm', [target])
    calls = []
    async def candidates(*args, **kwargs):
        return {'m':options}, 0
    async def dispatch(body, protocol, original, request_state, manager, selected):
        calls.append(selected)
        return JSONResponse({'error':{'code':10605, 'type':'rate_limit_error', 'message':'busy'}}, status_code=429)
    monkeypatch.setattr(routing, 'list_candidates', candidates)
    monkeypatch.setattr(proxy, '_dispatch_routed_attempt', dispatch)
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), trae_accounts=None)
    async def run():
        token = proxy._request_state.set(SimpleNamespace(account_runtime=manager, inbound_headers={}, write_log=lambda *a, **k: None))
        try:
            response = await proxy.route_model_chat({'model':'m', 'session_id':'s'}, 'openai')
            assert response.status_code == 429 and calls == [target]
            assert sessions.resolve(session, 'm', options) == target
        finally:
            proxy._request_state.reset(token)
    asyncio.run(run())
