import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from codebuddy_proxy.model_routing import ModelRouting, RoutingError, list_candidates, automatic_target


def test_persistent_rules_and_corruption(tmp_path):
    store = ModelRouting(tmp_path)
    assert store.read() == {}
    store.set('shared', {'provider': 'trae', 'account_id': 'a'})
    assert ModelRouting(tmp_path).read()['shared']['provider'] == 'trae'
    store.set('shared', None)
    assert store.read() == {}
    (tmp_path / 'model-routing.json').write_text('{', encoding='utf-8')
    with pytest.raises(RoutingError):
        store.read()


def test_auto_switch_is_per_model_persistent_and_default_off(tmp_path):
    store = ModelRouting(tmp_path)
    assert store.read_auto_switch() == {}
    assert store.read_auto_assign() == {}
    store.set_auto_assign('shared', True)
    store.set_auto_switch('shared', True)
    store.set('shared', {'provider': 'trae', 'account_id': 'a'})
    assert ModelRouting(tmp_path).read_auto_switch() == {'shared': True}
    assert ModelRouting(tmp_path).read_auto_assign() == {'shared': True}
    store.set('shared', None)
    assert store.read_auto_switch() == {'shared': True}
    store.set_auto_switch('shared', False)
    assert store.read_auto_switch() == {}


def test_session_bindings_survive_restart_and_quota_switch(tmp_path):
    from codebuddy_proxy.session_routing import SessionRouting, SessionRoutingError
    first = {'provider':'workbuddy', 'account_id':'w'}
    second = {'provider':'trae', 'account_id':'t'}
    store = SessionRouting(tmp_path)
    assert store.resolve('s1', 'm', [first, second]) == first
    assert store.resolve('s2', 'm', [first, second]) == second
    assert SessionRouting(tmp_path).resolve('s1', 'm', [first, second]) == first
    store.record('m', first, 'quota', False)
    assert store.resolve('s1', 'm', [first, second]) == second
    assert store.resolve('s2', 'm', [first, second]) == second
    store.record('m', second, 'quota', False)
    with pytest.raises(SessionRoutingError, match='没有可用'):
        store.resolve('s1', 'm', [first, second])


def test_session_routing_logs_quota_and_rebinding_after_commit(tmp_path, monkeypatch):
    from codebuddy_proxy.session_routing import SessionRouting, SessionRoutingError, session_key
    import codebuddy_proxy.session_routing as session_routing
    monkeypatch.setattr(session_routing.time, 'time', lambda: 10000.0)
    events = []
    store = SessionRouting(tmp_path, lambda event, **fields: events.append((event, fields)))
    a = {'provider': 'workbuddy', 'account_id': 'a'}
    b = {'provider': 'trae', 'account_id': 'b'}
    session = session_key({'session_id': 'private-session'}, {})
    assert store.resolve(session, 'm', [a, b]) == a
    assert store.resolve(session, 'm', [a, b]) == a
    store.record('m', a, 'quota', False, session=session)
    assert store.resolve(session, 'm', [a, b]) == b
    assert [event for event, _ in events] == ['session_binding_changed', 'session_account_outcome', 'session_binding_changed']
    assert events[1][1]['session_hash'] == session
    assert events[1][1]['blocked_until'] == 13600
    assert events[2][1]['reason'] == 'blocked'
    assert events[2][1]['previous_block_reason'] == 'quota'
    assert events[2][1]['previous_account_id'] == 'a'
    assert events[2][1]['account_id'] == 'b'
    assert 'private-session' not in repr(events)
    store.record('m', b, 'quota', False, session=session)
    with pytest.raises(SessionRoutingError):
        store.resolve(session, 'm', [a, b])
    assert events[-1][0] == 'session_assignment_failed'
    assert events[-1][1]['blocked_count'] == 2


def test_session_routing_logging_failure_does_not_change_routing(tmp_path):
    from codebuddy_proxy.session_routing import SessionRouting
    def fail(*args, **kwargs):
        raise RuntimeError('logger unavailable')
    store = SessionRouting(tmp_path, fail)
    a = {'provider': 'workbuddy', 'account_id': 'a'}
    b = {'provider': 'trae', 'account_id': 'b'}
    assert store.resolve('hash', 'm', [a, b]) == a
    store.record('m', a, 'quota', False, session='hash')
    assert store.resolve('hash', 'm', [a, b]) == b


def test_session_allocation_concurrent_requests_are_sticky(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from codebuddy_proxy.session_routing import SessionRouting
    options = [{'provider':'workbuddy','account_id':'a'}, {'provider':'trae','account_id':'b'}]
    def resolve(_): return SessionRouting(tmp_path).resolve('same', 'm', options)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(resolve, range(16)))
    assert all(value == results[0] for value in results)


def test_stale_success_does_not_clear_cooldown_or_restore_binding(tmp_path, monkeypatch):
    from codebuddy_proxy.session_routing import SessionRouting
    import codebuddy_proxy.session_routing as session_routing
    clock = [10000.0]
    monkeypatch.setattr(session_routing.time, 'time', lambda: clock[0])
    store = SessionRouting(tmp_path)
    a, b = {'provider':'workbuddy','account_id':'a'}, {'provider':'trae','account_id':'b'}
    assert store.resolve('s', 'm', [a,b]) == a
    store.record('m', a, 'quota', False)
    store.record('m', a, 'success', False)
    assert store.resolve('s', 'm', [a,b]) == b
    clock[0] += 3601
    assert store.resolve('s', 'm', [a,b]) == b


def test_error_switch_requires_five_consecutive_failures_and_opt_in(tmp_path):
    from codebuddy_proxy.session_routing import SessionRouting
    store = SessionRouting(tmp_path)
    a, b = {'provider':'workbuddy','account_id':'a'}, {'provider':'trae','account_id':'b'}
    assert store.resolve('s', 'm', [a,b]) == a
    for _ in range(6): store.record('m', a, 'error', False)
    assert store.resolve('s', 'm', [a,b]) == a
    for _ in range(4): store.record('m', a, 'error', True)
    store.record('m', a, 'success', True)
    for _ in range(4): store.record('m', a, 'error', True)
    assert store.resolve('s', 'm', [a,b]) == a
    store.record('m', a, 'error', True)
    assert store.resolve('s', 'm', [a,b]) == b


def test_catalog_failure_does_not_route_unconfirmed_bound_account(tmp_path):
    from codebuddy_proxy.session_routing import SessionRouting, SessionRoutingError
    store = SessionRouting(tmp_path)
    a, b = {'provider':'workbuddy','account_id':'a'}, {'provider':'trae','account_id':'b'}
    assert store.resolve('s', 'm', [a,b]) == a
    with pytest.raises(SessionRoutingError, match='无法确认'):
        store.resolve('s', 'm', [b], failed_accounts={('workbuddy', 'a')})
    assert store.resolve('s', 'm', [b], failed_accounts={('trae', 'other')}) == b


def test_bound_catalog_failure_keeps_binding_until_an_alternative_is_available(tmp_path):
    from codebuddy_proxy.session_routing import SessionRouting, SessionRoutingError
    store = SessionRouting(tmp_path)
    a = {'provider': 'loomy', 'account_id': 'a'}
    b = {'provider': 'dumate', 'account_id': 'b'}
    store.resolve('s', 'm', [a])
    failed = {('loomy', 'a')}
    for options, attempted in [([], set()), ([b], {('dumate', 'b')})]:
        with pytest.raises(SessionRoutingError, match='无法确认'):
            store.resolve('s', 'm', options, failed_accounts=failed, auto_switch=True, attempted=attempted)
    assert store.binding_counts() == {'m': [{**a, 'count': 1}]}
    assert store.resolve('s', 'm', [b], failed_accounts=failed, auto_switch=True) == b
    assert store.resolve('s', 'm', [a, b], auto_switch=True) == b


@pytest.mark.parametrize('catalog, auto_switch, should_switch', [
    ('renamed', True, True),
    ('renamed', False, True),  # Confirmed removal invalidates the binding even without error failover.
    ('offline', True, True),
    ('offline', False, False),
])
def test_bound_catalog_with_unrelated_failure(tmp_path, monkeypatch, catalog, auto_switch, should_switch):
    import httpx
    from fastapi.responses import JSONResponse
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.dumate_gateway as dumate
    import codebuddy_proxy.loomy_gateway as loomy
    import codebuddy_proxy.provider_policies as policies
    from codebuddy_proxy.model_mappings import ModelMappings
    from codebuddy_proxy.session_routing import SessionRouting, session_key

    routing = ModelRouting(tmp_path)
    routing.set_auto_assign('shared', True)
    routing.set_auto_switch('shared', auto_switch)
    mappings = ModelMappings(tmp_path)
    mappings.set('loomy', 'flash-1017', 'shared')
    mappings.set('dumate', 'dm-native', 'shared')
    sessions = SessionRouting(tmp_path)
    body = {'session_id': 's', 'model': 'shared', 'messages': []}
    bound = {'provider': 'loomy', 'account_id': 'a'}
    sessions.resolve(session_key(body, {}), 'shared', [bound])

    async def lm_snapshot():
        return {'accounts': [{'id': 'a'}]}
    async def dm_snapshot():
        return {'accounts': [{'id': x} for x in ('a', 'empty', 'excluded', 'cold', 'ready')]}
    manager = SimpleNamespace(client=None, store=SimpleNamespace(root=tmp_path, list_accounts=lambda: []),
                              loomy_accounts=SimpleNamespace(snapshot=lm_snapshot),
                              dumate_accounts=SimpleNamespace(snapshot=dm_snapshot))
    async def lm_models(*args):
        if catalog == 'offline':
            raise TimeoutError()
        return {'data': [{'id': 'flash-1214'}]}
    async def dm_models(accounts, account_id, refresh):
        if account_id == 'a':  # Same ID as the bound account, different provider.
            raise TimeoutError()
        return {'data': [{'id': 'dm-native'}]}
    async def balance(manager, target):
        return {'remaining': 0 if target['account_id'] == 'empty' else 500}
    calls, events = [], []
    async def send(body, accounts, account_id):
        calls.append((account_id, body['model']))
        return JSONResponse({'model': body['model'], 'choices': []})
    monkeypatch.setattr(loomy, 'routing_models_for_account', lm_models)
    monkeypatch.setattr(dumate, 'models_for_account', dm_models)
    monkeypatch.setattr(dumate, 'forward_dumate', send)
    monkeypatch.setattr(policies, 'fetch_balance', balance)
    sessions.set_assignment_excluded('shared', 'dumate', 'excluded', True)
    sessions.record('shared', {'provider': 'dumate', 'account_id': 'cold'}, 'quota', True)

    state = proxy.ProxyState(None, None, None, account_manager=manager)
    state.write_log = lambda event, **fields: events.append((event, fields))
    monkeypatch.setattr(proxy, 'proxy_state', state)

    async def run():
        transport = httpx.ASGITransport(app=proxy.app)
        async with httpx.AsyncClient(transport=transport, base_url='http://localhost') as client:
            for _ in range(2):
                result = await client.post('/v1/chat/completions', json=body)
                if should_switch:
                    assert result.status_code == 200 and result.json()['model'] == 'shared'
                else:
                    assert result.status_code == 409 and '无法确认' in result.json()['detail']
    asyncio.run(run())
    assert calls == ([('ready', 'dm-native')] * 2 if should_switch else [])
    failures = [data['failed_accounts'] for event, data in events if event == 'model_catalog_incomplete']
    expected_failures = [{'provider': 'dumate', 'account_id': 'a'}]
    if catalog == 'offline':
        expected_failures.append(bound)
    assert failures == [expected_failures] * 2
    changes = [data['reason'] for event, data in events if event == 'session_binding_changed']
    reason = 'bound_catalog_unavailable' if catalog == 'offline' else 'not_eligible'
    assert changes == ([reason] if should_switch else [])
    expected = {'provider': 'dumate', 'account_id': 'ready'} if should_switch else bound
    assert SessionRouting(tmp_path).binding_counts()['shared'] == [{**expected, 'count': 1}]


def test_failure_failover_respects_excluded_and_supported_accounts(tmp_path, monkeypatch):
    from fastapi.responses import JSONResponse
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    import codebuddy_proxy.trae_gateway as gateway
    from codebuddy_proxy.session_routing import SessionRouting
    a = {'provider':'workbuddy', 'account_id':'a'}
    excluded = {'provider':'workbuddy', 'account_id':'b'}
    permitted = {'provider':'trae', 'account_id':'t'}
    options = [a, excluded, permitted]  # Unsupported accounts never enter the model catalog.
    ModelRouting(tmp_path).set_auto_assign('m', True)
    ModelRouting(tmp_path).set_auto_switch('m', True)
    SessionRouting(tmp_path).set_assignment_excluded('m', 'workbuddy', 'b', True)
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path, get_client=lambda value: value),
                              trae_accounts=SimpleNamespace(lock=threading.RLock(), _records=lambda: [{'id':'t'}]))
    async def candidates(*args, **kwargs): return {'m': options}, 0
    async def wb(*args, **kwargs):
        assert proxy.get_request_state()._client == 'a'
        return JSONResponse({'error': {'message':'unavailable'}}, status_code=502)
    async def trae(body, accounts, account_id): return JSONResponse({'selected':account_id})
    monkeypatch.setattr(routing, 'list_candidates', candidates)
    monkeypatch.setattr(proxy, 'forward_chat', wb)
    monkeypatch.setattr(gateway, 'forward_trae', trae)
    async def run():
        token = proxy._request_state.set(SimpleNamespace(account_runtime=manager, inbound_headers={}))
        try:
            for _ in range(5):
                assert (await proxy.route_model_chat({'model':'m','session_id':'s'}, 'openai')).status_code == 502
            result = await proxy.route_model_chat({'model':'m','session_id':'s'}, 'openai')
            assert json.loads(result.body)['selected'] == 't'
        finally:
            proxy._request_state.reset(token)
    asyncio.run(run())


def test_assignment_exclusions_apply_to_existing_and_new_sessions(tmp_path):
    from codebuddy_proxy.session_routing import SessionRouting, SessionRoutingError
    store = SessionRouting(tmp_path)
    a, b = {'provider':'workbuddy','account_id':'a'}, {'provider':'trae','account_id':'b'}
    assert store.resolve('existing', 'm', [a, b]) == a
    store.set_assignment_excluded('m', 'workbuddy', 'a', True)
    assert SessionRouting(tmp_path).assignment_exclusions() == {'m':[a]}
    assert store.resolve('existing', 'm', [a, b]) == b
    assert store.resolve('new', 'm', [a, b]) == b
    assert store.resolve('other-model', 'other', [a, b]) == a
    store.set_assignment_excluded('m', 'trae', 'b', True)
    with pytest.raises(SessionRoutingError, match='没有可用'):
        store.resolve('existing', 'm', [a, b], failed_accounts={('trae', 'other')})
    store.set_assignment_excluded('m', 'workbuddy', 'a', False)
    assert store.resolve('existing', 'm', [a, b]) == a


def test_expired_trae_session_switches_and_login_clears_auth_block(tmp_path, monkeypatch):
    from fastapi.responses import JSONResponse
    from codebuddy_proxy.session_routing import SessionRouting, session_key
    from codebuddy_proxy.trae_credentials import TraeAccountUnavailable
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    import codebuddy_proxy.trae_gateway as gateway
    trae = {'provider':'trae','account_id':'t'}
    work = {'provider':'workbuddy','account_id':'w'}
    config = ModelRouting(tmp_path)
    config.set_auto_assign('m', True)
    config.set_auto_switch('m', True)
    session = session_key({'session_id':'s'}, {})
    store = SessionRouting(tmp_path)
    assert store.resolve(session, 'm', [trae]) == trae
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path, get_client=lambda value: value),
                              trae_accounts=SimpleNamespace(lock=threading.RLock(), _records=lambda: [{'id':'t'}]))
    async def candidates(*args, **kwargs): return {'m':[trae, work]}, 0
    async def wb(*args, **kwargs): return JSONResponse({'selected':'workbuddy'})
    def expired(*args): raise TraeAccountUnavailable('expired')
    monkeypatch.setattr(routing, 'list_candidates', candidates)
    monkeypatch.setattr(proxy, 'forward_chat', wb)
    monkeypatch.setattr(gateway, 'load_account', expired)
    async def run():
        token = proxy._request_state.set(SimpleNamespace(account_runtime=manager, inbound_headers={}, write_log=lambda *a, **k: None))
        try:
            response = await proxy.route_model_chat({'model':'m','session_id':'s','messages':[]}, 'openai')
            assert json.loads(response.body)['selected'] == 'workbuddy'
        finally:
            proxy._request_state.reset(token)
    asyncio.run(run())
    blocked = next(row for row in store.model_status('m')[0] if row['provider'] == 'trae')
    assert blocked['reason'] == 'auth' and blocked['blocked_until'] > time.time() + 29 * 86400
    assert store.clear_auth('trae', 't') == 1
    assert store.resolve(session, 'm', [trae, work]) == work


def test_excluded_bound_account_is_not_reused_during_catalog_failure(tmp_path):
    from codebuddy_proxy.session_routing import SessionRouting
    store = SessionRouting(tmp_path)
    a, b = {'provider':'workbuddy','account_id':'a'}, {'provider':'trae','account_id':'b'}
    assert store.resolve('s', 'm', [a, b]) == a
    store.set_assignment_excluded('m', 'workbuddy', 'a', True)
    assert store.resolve('s', 'm', [b], failed_accounts={('workbuddy', 'a')}) == b


def test_concurrent_reassignment_converges_on_one_binding(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from codebuddy_proxy.session_routing import SessionRouting
    store = SessionRouting(tmp_path)
    options = [{'provider':'workbuddy','account_id':'a'}, {'provider':'trae','account_id':'b'}, {'provider':'trae','account_id':'c'}]
    old = store.resolve('same', 'm', options)
    store.record('m', old, 'quota', False)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: SessionRouting(tmp_path).resolve('same', 'm', options), range(16)))
    assert all(value == results[0] for value in results)
    assert results[0] != old


def test_session_auto_assign_requires_explicit_id():
    from codebuddy_proxy.session_routing import session_key, SessionRoutingError
    assert session_key({'session_id':'a'}, {}) == session_key({}, {'x-session-id':'a'})
    assert session_key({'session_id':'a'}, {}) == session_key({}, {'x-deepseek-harness-session-id':'a'})
    with pytest.raises(SessionRoutingError):
        session_key({'messages':[{'role':'user','content':'hello'}]}, {})


def test_session_auto_assign_routes_independent_sessions_and_switches(tmp_path, monkeypatch):
    from fastapi.responses import JSONResponse
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    import codebuddy_proxy.trae_gateway as gateway
    first = {'provider':'workbuddy','account_id':'w'}
    second = {'provider':'trae','account_id':'t'}
    ModelRouting(tmp_path).set_auto_assign('m', True)
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path, get_client=lambda value: value),
        trae_accounts=SimpleNamespace(lock=threading.RLock(), _records=lambda: [{'id':'t'}]))
    async def candidates(*args, **kwargs): return {'m':[first, second]}, 0
    limit = [False]
    async def wb(*args, **kwargs):
        if limit[0]: return JSONResponse({'error':{'type':'insufficient_quota'}}, status_code=429)
        return JSONResponse({'selected':'workbuddy'})
    async def trae(*args): return JSONResponse({'selected':'trae'})
    events = []
    monkeypatch.setattr(routing, 'list_candidates', candidates)
    monkeypatch.setattr(proxy, 'forward_chat', wb)
    monkeypatch.setattr(gateway, 'forward_trae', trae)
    async def run():
        token = proxy._request_state.set(SimpleNamespace(account_runtime=manager, inbound_headers={},
            write_log=lambda event, **fields: events.append((event, fields))))
        try:
            async def request(session): return await proxy.route_model_chat({'model':'m','session_id':session}, 'openai')
            assert json.loads((await request('a')).body)['selected'] == 'workbuddy'
            assert json.loads((await request('b')).body)['selected'] == 'trae'
            assert json.loads((await request('a')).body)['selected'] == 'workbuddy'
            limit[0] = True
            assert (await request('a')).status_code == 429
            assert json.loads((await request('a')).body)['selected'] == 'trae'
            assert json.loads((await request('b')).body)['selected'] == 'trae'
        finally:
            proxy._request_state.reset(token)
    asyncio.run(run())
    from codebuddy_proxy.session_routing import session_key
    session = session_key({'session_id': 'a'}, {})
    account_events = [fields for event, fields in events if event == 'session_account_outcome']
    changes = [fields for event, fields in events if event == 'session_binding_changed' and fields['session_hash'] == session]
    assert account_events[0]['outcome'] == 'quota'
    assert account_events[0]['session_hash'] == session
    assert [change['reason'] for change in changes] == ['initial', 'blocked']
    assert changes[-1]['previous_block_reason'] == 'quota'


def test_session_auto_assign_observes_stream_errors(tmp_path):
    from fastapi.responses import StreamingResponse
    from codebuddy_proxy.model_failover import observe_response
    from codebuddy_proxy.session_routing import SessionRouting
    store = SessionRouting(tmp_path)
    a, b = {'provider':'trae','account_id':'a'}, {'provider':'workbuddy','account_id':'b'}
    assert store.resolve('s', 'm', [a]) == a
    async def run():
        async def stream():
            yield 'data: {"error":{"code":4008}}\n\n'
        response = observe_response(StreamingResponse(stream()), tmp_path, 'm', a, a, [a,b],
                                    recorder=lambda outcome: store.record('m', a, outcome, False))
        assert '4008' in ''.join([chunk async for chunk in response.body_iterator])
        assert store.resolve('s', 'm', [a,b]) == b
    asyncio.run(run())


def test_failover_counts_consecutive_errors_and_filters_candidates(tmp_path):
    from codebuddy_proxy.model_routing import FailoverState
    state = FailoverState()
    first = {'provider': 'workbuddy', 'account_id': 'a'}
    second = {'provider': 'trae', 'account_id': 'b'}
    options = [first, second]
    assert state.choose(tmp_path, 'shared', first, options) == first
    for _ in range(4):
        state.record(tmp_path, 'shared', first, first, options, 'error')
    state.record(tmp_path, 'shared', first, first, options, 'success')
    for _ in range(4):
        state.record(tmp_path, 'shared', first, first, options, 'error')
    assert state.choose(tmp_path, 'shared', first, options) == first
    state.record(tmp_path, 'shared', first, first, options, 'error')
    assert state.choose(tmp_path, 'shared', first, options) == second
    assert state.choose(tmp_path, 'other-model', first, [first]) == first


def test_failover_observes_stream_quota_without_replay(tmp_path):
    from fastapi.responses import StreamingResponse
    from codebuddy_proxy.model_failover import observe_response
    from codebuddy_proxy.model_routing import failover_state
    first = {'provider': 'trae', 'account_id': 'a'}
    second = {'provider': 'workbuddy', 'account_id': 'b'}
    options = [first, second]
    failover_state.choose(tmp_path, 'm', first, options)
    async def run():
        async def chunks():
            yield 'data: {"choices":[]}\n\n'
            yield 'data: {"error":{"code":4008}}\n\n'
            yield 'data: [DONE]\n\n'
        response = observe_response(StreamingResponse(chunks()), tmp_path, 'm', first, first, options)
        result = ''.join([chunk async for chunk in response.body_iterator])
        assert '4008' in result
        assert failover_state.choose(tmp_path, 'm', first, options) == second
    asyncio.run(run())


def test_enabled_model_switches_only_after_five_errors(tmp_path, monkeypatch):
    from fastapi.responses import JSONResponse
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    import codebuddy_proxy.trae_gateway as gateway
    first = {'provider':'workbuddy', 'account_id':'w'}
    second = {'provider':'trae', 'account_id':'t'}
    ModelRouting(tmp_path).set('m', first)
    ModelRouting(tmp_path).set_auto_switch('m', True)
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path, get_client=lambda account_id: account_id),
                              trae_accounts=SimpleNamespace(lock=threading.RLock(), _records=lambda: [{'id':'t'}]))
    async def candidates(app, manager, **kwargs): return {'m':[first, second]}, 0
    async def wb(*args, **kwargs): return JSONResponse({'error': {'message':'server failure'}}, status_code=502)
    async def trae(*args): return JSONResponse({'selected':'trae'})
    monkeypatch.setattr(routing, 'list_candidates', candidates)
    monkeypatch.setattr(proxy, 'forward_chat', wb)
    monkeypatch.setattr(gateway, 'forward_trae', trae)
    async def run():
        token = proxy._request_state.set(SimpleNamespace(account_runtime=manager))
        try:
            for _ in range(5):
                assert (await proxy.route_model_chat({'model':'m'}, 'openai')).status_code == 502
            result = await proxy.route_model_chat({'model':'m'}, 'openai')
            assert json.loads(result.body)['selected'] == 'trae'
        finally:
            proxy._request_state.reset(token)
    asyncio.run(run())


def test_trae_stream_quota_switches_before_first_response(tmp_path, monkeypatch):
    from fastapi.responses import JSONResponse, StreamingResponse
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    import codebuddy_proxy.trae_gateway as gateway
    first = {'provider':'trae', 'account_id':'t'}
    second = {'provider':'workbuddy', 'account_id':'w'}
    ModelRouting(tmp_path).set('m', first)
    ModelRouting(tmp_path).set_auto_switch('m', True)
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path, get_client=lambda account_id: account_id),
                              trae_accounts=SimpleNamespace(lock=threading.RLock(), _records=lambda: [{'id':'t'}]))
    async def candidates(app, manager, **kwargs): return {'m':[first, second]}, 0
    async def trae(*args):
        async def generate():
            yield 'data: {"error":{"code":4008,"message":"limit"}}\n\n'
            yield 'data: [DONE]\n\n'
        return StreamingResponse(generate())
    async def wb(*args, **kwargs): return JSONResponse({'selected':'workbuddy'})
    monkeypatch.setattr(routing, 'list_candidates', candidates)
    monkeypatch.setattr(proxy, 'forward_chat', wb)
    monkeypatch.setattr(gateway, 'forward_trae', trae)
    async def run():
        token = proxy._request_state.set(SimpleNamespace(account_runtime=manager))
        try:
            first_result = await proxy.route_model_chat({'model':'m', 'messages':[], 'stream':True}, 'responses', original={'model':'m'})
            assert json.loads(first_result.body)['selected'] == 'workbuddy'
            next_result = await proxy.route_model_chat({'model':'m'}, 'openai')
            assert json.loads(next_result.body)['selected'] == 'workbuddy'
        finally:
            proxy._request_state.reset(token)
    asyncio.run(run())


def test_candidates_match_exact_model_and_exclude_static(tmp_path, monkeypatch):
    import codebuddy_proxy.trae_models as trae_models
    class Store:
        root = tmp_path
        def list_accounts(self):
            return [{'id':'w','nickname':'WB','backend':'domestic'}, {'id':'offline','backend':'global'}]
        def get_client(self, account_id): return account_id
    manager = SimpleNamespace(store=Store(), trae_accounts=SimpleNamespace(snapshot=lambda: {'accounts':[{'id':'t','nickname':'Trae'}]}))
    async def wb(client, refresh):
        return {'models':[{'id':'shared'},{'id':'wb-only'}], 'catalog':{'source':'builtin' if client == 'offline' else 'live'}}
    async def trae(app, accounts, account_id, refresh):
        return {'data':[{'id':'shared'},{'id':'trae-only'}], 'source':'upstream'}
    monkeypatch.setattr(trae_models, 'models_for_account', trae)
    models, failed = asyncio.run(list_candidates(SimpleNamespace(state=SimpleNamespace(admin_workbuddy_models=wb)), manager))
    assert [option['provider'] for option in models['shared']] == ['workbuddy', 'trae']
    assert [option['provider'] for option in models['trae-only']] == ['trae']
    assert all(option['account_id'] != 'offline' for options in models.values() for option in options)
    assert failed == 1
    defaults, failed = asyncio.run(list_candidates(SimpleNamespace(state=SimpleNamespace(admin_workbuddy_models=wb)), manager,
                                                   defaults={'workbuddy':'w','trae':'t'}))
    assert automatic_target('shared', defaults) == {'provider':'workbuddy','account_id':'w'}
    assert automatic_target('trae-only', defaults) == {'provider':'trae','account_id':'t'}
    assert automatic_target('not-offered', defaults) is None
    assert failed == 0


def test_unconfigured_model_uses_provider_default_offering_it(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from fastapi.responses import JSONResponse
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    import codebuddy_proxy.trae_gateway as gateway
    accounts = SimpleNamespace(lock=threading.RLock(), _records=lambda: [{'id':'t'}])
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path, get_client=lambda value: 'wb-client'), trae_accounts=accounts)
    state = SimpleNamespace(account_runtime=manager, client='original')
    monkeypatch.setattr(routing, 'provider_defaults', lambda manager, client: {'workbuddy':'w', 'trae':'t'})
    async def candidates(app, manager, **kwargs):
        assert kwargs['defaults'] == {'workbuddy':'w', 'trae':'t'}
        return {'shared':[{'provider':'trae','account_id':'t'}, {'provider':'workbuddy','account_id':'w'}],
                'trae-only':[{'provider':'trae','account_id':'t'}]}, 0
    monkeypatch.setattr(routing, 'list_candidates', candidates)
    async def wb(*args, **kwargs): return JSONResponse({'provider':'workbuddy'})
    async def trae(body, accounts, account_id): return JSONResponse({'provider':'trae', 'account_id':account_id})
    monkeypatch.setattr(proxy, 'forward_chat', wb)
    monkeypatch.setattr(gateway, 'forward_trae', trae)
    async def run():
        token = proxy._request_state.set(state)
        try:
            shared = await proxy.route_model_chat({'model':'shared'}, 'openai')
            assert json.loads(shared.body)['provider'] == 'workbuddy'
            only = await proxy.route_model_chat({'model':'trae-only'}, 'openai')
            assert json.loads(only.body) == {'provider':'trae','account_id':'t'}
            async def rejected(*args, **kwargs): return JSONResponse({'error':'limited'}, status_code=429)
            monkeypatch.setattr(proxy, 'forward_chat', rejected)
            limited = await proxy.route_model_chat({'model':'shared'}, 'openai')
            assert limited.status_code == 429
            with pytest.raises(HTTPException) as error:
                await proxy.route_model_chat({'model':'missing'}, 'openai')
            assert error.value.status_code == 404
        finally:
            proxy._request_state.reset(token)
    asyncio.run(run())


def test_unified_models_include_defaults_from_both_providers(tmp_path, monkeypatch):
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.trae_models as trae_models
    class Store:
        root = tmp_path
        active_account_id = 'w'
        def list_accounts(self): return [{'id':'w', 'backend':'domestic', 'uid':'wb'}]
        def get_client(self, account_id): return SimpleNamespace(profile=SimpleNamespace(key='domestic'))
    class Trae:
        lock = threading.RLock()
        def _active_id_locked(self): return 't'
        def snapshot(self): return {'accounts':[{'id':'t', 'uid':'trae'}]}
    manager = SimpleNamespace(store=Store(), trae_accounts=Trae(), account_id_for_client=lambda client: 'w')
    state = SimpleNamespace(account_runtime=manager, client=SimpleNamespace(profile=SimpleNamespace(key='domestic', models_resource='fallback')))
    async def wb(client, refresh=False): return {'models':[{'id':'shared','owned_by':'workbuddy'}], 'catalog':{'source':'live'}}
    async def tr(app, accounts, account_id, refresh=False): return {'data':[{'id':'shared'},{'id':'trae-only'}], 'source':'upstream'}
    monkeypatch.setattr(proxy.app.state, 'admin_workbuddy_models', wb)
    monkeypatch.setattr(trae_models, 'models_for_account', tr)
    monkeypatch.setattr(proxy, 'diagnostic', lambda *args, **kwargs: None)
    async def run():
        token = proxy._request_state.set(state)
        try:
            result = await proxy.list_models()
            by_id = {m['id']:m for m in result['models']}
            assert set(by_id) == {'shared','trae-only'}
            assert by_id['shared']['owned_by'] == 'workbuddy'
            assert by_id['trae-only']['owned_by'] == 'trae'
        finally:
            proxy._request_state.reset(token)
    asyncio.run(run())


def test_admin_only_accepts_offered_account_model_pair(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from codebuddy_proxy.admin_api import create_admin_router
    import codebuddy_proxy.model_routing as routing
    async def candidates(app, manager, refresh=False):
        return {'shared':[{'provider':'trae','account_id':'t'}]}, 0
    monkeypatch.setattr(routing, 'list_candidates', candidates)
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path, list_accounts=lambda: []),
                              trae_accounts=SimpleNamespace(snapshot=lambda: {'accounts':[{'id':'t'}]}))
    app = FastAPI(); app.include_router(create_admin_router(lambda: manager))
    headers = {'X-Account-Manager':'1', 'Origin':'http://localhost'}
    with TestClient(app, base_url='http://localhost', client=('127.0.0.1', 1234)) as client:
        assert client.put('/admin/api/model-routing', json={'model':'shared','target':None}).status_code == 403
        assert client.put('/admin/api/model-routing', headers=headers, json={'model':'shared','target':{'provider':'trae','account_id':'wrong'}}).status_code == 409
        assert client.put('/admin/api/model-routing', headers=headers, json={'model':'shared','target':{'provider':'trae','account_id':'t'}}).status_code == 200
        assert client.get('/admin/api/model-routing').json()['routes']['shared']['account_id'] == 't'
        assert client.put('/admin/api/model-routing/auto-switch', json={'model':'shared','enabled':True}).status_code == 403
        assert client.put('/admin/api/model-routing/auto-switch', headers=headers, json={'model':'shared','enabled':True}).json()['auto_switch'] == {'shared':True}
        assert client.get('/admin/api/model-routing').json()['auto_switch'] == {'shared':True}
        assert client.put('/admin/api/model-routing/auto-switch', headers=headers, json={'model':'shared','enabled':'yes'}).status_code == 400
        assert client.put('/admin/api/model-routing/auto-assign', json={'model':'shared','enabled':True}).status_code == 403
        assert client.put('/admin/api/model-routing/auto-assign', headers=headers, json={'model':'shared','enabled':True}).json()['auto_assign'] == {'shared':True}
        assert client.get('/admin/api/model-routing').json()['auto_assign'] == {'shared':True}
        free = {'scope':'trae', 'upstream':'native', 'enabled':True}
        assert client.put('/admin/api/zero-balance-models', json=free).status_code == 403
        assert client.put('/admin/api/zero-balance-models', headers=headers, json=free).json()['zero_balance_models'] == {'trae':['native']}
        assert client.get('/admin/api/model-routing').json()['zero_balance_models'] == {'trae':['native']}
        assert client.put('/admin/api/zero-balance-models', headers=headers, json={**free, 'enabled':'yes'}).status_code == 400
        assert client.put('/admin/api/zero-balance-models', headers=headers, json={**free, 'enabled':False}).json()['zero_balance_models'] == {}
        payload = {'model':'shared', 'provider':'trae', 'account_id':'t', 'enabled':False}
        assert client.put('/admin/api/model-routing/assignment-account', json=payload).status_code == 403
        assert client.put('/admin/api/model-routing/assignment-account', headers=headers, json={**payload, 'account_id':'wrong'}).status_code == 409
        assert client.put('/admin/api/model-routing/assignment-account', headers=headers, json=payload).json()['assignment_exclusions'] == {'shared':[{'provider':'trae','account_id':'t'}]}
        assert client.get('/admin/api/model-routing').json()['assignment_exclusions'] == {'shared':[{'provider':'trae','account_id':'t'}]}
        assert client.put('/admin/api/model-routing/assignment-account', headers=headers, json={**payload, 'enabled':True}).json()['assignment_exclusions'] == {}


@pytest.mark.parametrize('protocol,finish_event', [('responses', 'response.completed'), ('anthropic', 'message_stop')])
def test_trae_routed_stream_preserves_protocol_events(tmp_path, monkeypatch, protocol, finish_event):
    from fastapi.responses import StreamingResponse
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.trae_gateway as gateway
    routes = ModelRouting(tmp_path)
    routes.set('shared', {'provider':'trae', 'account_id':'t'})
    accounts = SimpleNamespace(lock=threading.RLock(), _records=lambda: [{'id':'t'}])
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), trae_accounts=accounts)
    state = SimpleNamespace(account_runtime=manager)
    async def fake(*args):
        async def generate():
            yield 'data: {"choices":[{"index":0,"delta":{"role":"assistant","content":"hello"},"finish_reason":null}]}\n\n'
            yield 'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
            yield 'data: [DONE]\n\n'
        return StreamingResponse(generate(), media_type='text/event-stream')
    monkeypatch.setattr(gateway, 'forward_trae', fake)
    async def run():
        token = proxy._request_state.set(state)
        try:
            response = await proxy.route_model_chat({'model':'shared','messages':[],'stream':True}, protocol, original={'model':'shared'})
            data = ''.join([part async for part in response.body_iterator])
            assert 'hello' in data
            assert f'event: {finish_event}' in data
        finally:
            proxy._request_state.reset(token)
    asyncio.run(run())


def test_trae_stream_error_is_not_completed(tmp_path, monkeypatch):
    from fastapi.responses import StreamingResponse
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.trae_gateway as gateway
    ModelRouting(tmp_path).set('m', {'provider':'trae','account_id':'t'})
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), trae_accounts=SimpleNamespace(lock=threading.RLock(), _records=lambda: [{'id':'t'}]))
    async def fake(*args):
        async def generate():
            yield 'data: {"error":{"message":"failed"}}\n\n'
            yield 'data: [DONE]\n\n'
        return StreamingResponse(generate())
    monkeypatch.setattr(gateway, 'forward_trae', fake)
    async def run():
        token = proxy._request_state.set(SimpleNamespace(account_runtime=manager))
        try:
            response = await proxy.route_model_chat({'model':'m','messages':[],'stream':True}, 'responses', original={'model':'m'})
            data = ''.join([part async for part in response.body_iterator])
            assert 'event: response.failed' in data
            assert 'event: response.completed' not in data
        finally:
            proxy._request_state.reset(token)
    asyncio.run(run())


def test_routed_trae_request_reaches_gateway_with_selected_account(tmp_path, monkeypatch):
    import httpx
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.trae_gateway as gateway
    ModelRouting(tmp_path).set('shared', {'provider':'trae','account_id':'t'})
    accounts = SimpleNamespace(lock=threading.RLock(), _records=lambda: [{'id':'t'}])
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), trae_accounts=accounts)
    picked, upstream = [], []
    def load(accounts_arg, account_id):
        assert accounts_arg is accounts
        picked.append(account_id)
        return 'user', 'token', 'device', 'machine'
    monkeypatch.setattr(gateway, 'load_account', load)
    real_client = httpx.AsyncClient
    def handler(request):
        upstream.append(request)
        return httpx.Response(200, content=b'event: output\ndata: {"response":"hello"}\n\nevent: done\ndata: {}\n\n')
    monkeypatch.setattr(gateway.httpx, 'AsyncClient', lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    async def run():
        token = proxy._request_state.set(SimpleNamespace(account_runtime=manager))
        try:
            result = await proxy.route_model_chat({'model':'shared','messages':[{'role':'user','content':'hello'}]}, 'openai')
            assert json.loads(result.body)['choices'][0]['message']['content'] == 'hello'
        finally:
            proxy._request_state.reset(token)
    asyncio.run(run())
    assert picked == ['t']
    assert upstream[0].url.path.endswith('/llm_utils_chat')
    assert json.loads(upstream[0].content)['model_name'] == 'shared__dev'


@pytest.mark.parametrize('protocol', ['responses', 'anthropic'])
def test_trae_routed_nonstream_converts_protocol(tmp_path, monkeypatch, protocol):
    from fastapi.responses import JSONResponse
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.trae_gateway as gateway
    ModelRouting(tmp_path).set('m', {'provider':'trae','account_id':'t'})
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), trae_accounts=SimpleNamespace(lock=threading.RLock(), _records=lambda: [{'id':'t'}]))
    async def fake(*args):
        return JSONResponse({'id':'x','model':'m','choices':[{'message':{'role':'assistant','content':'hello'},'finish_reason':'stop'}]})
    monkeypatch.setattr(gateway, 'forward_trae', fake)
    async def run():
        token = proxy._request_state.set(SimpleNamespace(account_runtime=manager))
        try:
            response = await proxy.route_model_chat({'model':'m','messages':[]}, protocol, original={'model':'m'})
            data = json.loads(response.body)
            assert ('hello' in json.dumps(data))
            assert data['object'] == 'response' if protocol == 'responses' else data['type'] == 'message'
        finally:
            proxy._request_state.reset(token)
    asyncio.run(run())


def test_auto_assign_limits_same_request_attempts_for_explicit_rejections(tmp_path, monkeypatch):
    from fastapi.responses import JSONResponse
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    options = [{'provider':'workbuddy','account_id':f'w{i}'} for i in range(7)]
    config = ModelRouting(tmp_path)
    config.set_auto_assign('m', True)
    config.set_auto_switch('m', True)
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path, get_client=lambda account_id: account_id), trae_accounts=None)
    calls = []
    async def candidates(*args, **kwargs): return {'m':options}, 0
    async def wb(*args, **kwargs):
        account = proxy.get_request_state()._client
        calls.append(account)
        if account == 'w6': return JSONResponse({'selected':account})
        if account == 'w5': return JSONResponse({'error':{'code':11140, 'message':'request illegal'}}, status_code=403)
        return JSONResponse({'error':{'code':6004, 'message':'rate limit'}}, status_code=429)
    monkeypatch.setattr(routing, 'list_candidates', candidates)
    monkeypatch.setattr(proxy, 'forward_chat', wb)
    async def run():
        token = proxy._request_state.set(SimpleNamespace(account_runtime=manager, inbound_headers={}, write_log=lambda *a, **k: None))
        try:
            result = await proxy.route_model_chat({'model':'m', 'session_id':'session'}, 'openai')
            payload = json.loads(result.body)
            assert payload['routing']['reason'] == 'attempt_budget'
            assert payload['error']['code'] == '6004'
            assert calls == [f'w{i}' for i in range(3)]
            calls.clear()
            result = await proxy.route_model_chat({'model':'m', 'session_id':'another'}, 'openai')
            assert json.loads(result.body)['routing']['reason'] == 'attempt_budget'
            assert calls == ['w3', 'w4', 'w5']
        finally:
            proxy._request_state.reset(token)
    asyncio.run(run())


def test_explicit_rejections_cooldown_expiry(tmp_path, monkeypatch):
    import codebuddy_proxy.session_routing as routing
    from codebuddy_proxy.model_failover import error_outcome
    now = [10000.0]
    monkeypatch.setattr(routing.time, 'time', lambda: now[0])
    store = routing.SessionRouting(tmp_path)
    a = {'provider':'workbuddy', 'account_id':'a'}
    b = {'provider':'workbuddy', 'account_id':'b'}
    assert error_outcome({'code':6004, 'message':'rate limit'}, 'workbuddy') == 'quota_window'
    assert error_outcome({'code':11140, 'message':'request illegal'}, 'workbuddy') == 'restricted'
    assert store.resolve('session', 'm', [a,b]) == a
    store.record('m', a, 'quota', True)
    assert store.resolve('session', 'm', [a,b]) == b
    store.record('m', b, 'auth', True)
    with pytest.raises(routing.SessionRoutingError): store.resolve('session', 'm', [a,b])
    now[0] += 301
    assert store.resolve('session', 'm', [a,b]) == b
    now[0] += 3300
    assert store.resolve('other', 'm', [a,b]) == a


def test_session_switch_uses_load_before_priority_and_stays_bound(tmp_path):
    from codebuddy_proxy.session_routing import SessionRouting
    store = SessionRouting(tmp_path)
    a, b, c = ({'provider':'workbuddy', 'account_id':name} for name in ('a','b','c'))
    assert store.resolve('s1','m',[a,b,c]) == a
    assert store.resolve('s2','m',[a,b,c]) == b
    assert store.resolve('s3','m',[a,b,c]) == c
    assert store.resolve('s4','m',[a,b,c]) == a
    store.record('m', a, 'quota_window', True, cooldown=60)
    assert store.resolve('s1','m',[a,b,c],switch_order=[b,c,a]) == b
    assert store.resolve('s4','m',[a,b,c],switch_order=[b,c,a]) == c
    assert store.resolve('s1','m',[a,b,c],switch_order=[c,b,a]) == b


def test_parallel_new_sessions_are_balanced(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from collections import Counter
    from codebuddy_proxy.session_routing import SessionRouting
    options = [{'provider':'workbuddy', 'account_id':str(i)} for i in range(3)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        selected = list(pool.map(lambda i: SessionRouting(tmp_path).resolve('s'+str(i), 'm', options), range(12)))
    assert sorted(Counter(row['account_id'] for row in selected).values()) == [4,4,4]


def test_failure_window_and_restricted_cooldown(tmp_path, monkeypatch):
    import codebuddy_proxy.session_routing as routing
    from codebuddy_proxy.model_failover import cooldown_details
    from fastapi.responses import JSONResponse
    clock=[1000.0];monkeypatch.setattr(routing.time,'time',lambda:clock[0])
    store=routing.SessionRouting(tmp_path);target={'provider':'workbuddy','account_id':'a'}
    for _ in range(4):store.record('m',target,'error',True)
    clock[0]+=301
    store.record('m',target,'error',True)
    rows,_=store.model_status('m');assert rows[0]['failures']==1 and rows[0]['blocked_until']==0
    delay=cooldown_details(JSONResponse({},status_code=403),{'code':'11140'},'restricted')
    assert delay['cooldown_seconds']==86400
    store.record('other',target,'restricted',True,cooldown=delay['cooldown_seconds'])
    rows,_=store.model_status('other');assert rows[0]['reason']=='restricted' and rows[0]['blocked_until']==clock[0]+86400


def test_existing_availability_database_is_migrated_without_losing_cooldown(tmp_path):
    import sqlite3
    from codebuddy_proxy.session_routing import SessionRouting
    path = tmp_path / 'session-routing.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE availability (model TEXT NOT NULL, provider TEXT NOT NULL, account TEXT NOT NULL, failures INTEGER NOT NULL DEFAULT 0, blocked_until REAL NOT NULL DEFAULT 0, reason TEXT, PRIMARY KEY(model,provider,account))')
        db.execute("INSERT INTO availability VALUES ('m','workbuddy','a',0,9999999999,'quota')")
    store = SessionRouting(tmp_path)
    with store.connect() as db:
        assert db.execute("SELECT blocked_until,reason,failure_window_start FROM availability WHERE model='m'").fetchone() == (9999999999, 'quota', 0)


def test_session_switch_budget_expires(tmp_path, monkeypatch):
    import codebuddy_proxy.session_routing as routing
    clock=[1000.0];monkeypatch.setattr(routing.time,'time',lambda:clock[0])
    store=routing.SessionRouting(tmp_path)
    opts=[{'provider':'workbuddy','account_id':str(i)} for i in range(5)]
    target=store.resolve('s','m',opts)
    for _ in range(3):
        store.record('m',target,'quota',True,cooldown=3600)
        target=store.resolve('s','m',opts)
    store.record('m',target,'quota',True,cooldown=3600)
    with pytest.raises(routing.SessionRoutingError,match='切换过于频繁'):
        store.resolve('s','m',opts)
    clock[0]+=61
    assert store.resolve('s','m',opts)==opts[4]


def test_preflight_stream_never_retries_after_content():
    from fastapi.responses import StreamingResponse, JSONResponse
    from codebuddy_proxy.model_failover import preflight_stream
    async def run():
        async def early():
            yield 'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
            yield 'data: {"error":{"code":4008}}\n\n'
        response = await preflight_stream(StreamingResponse(early()), 'trae')
        assert isinstance(response, JSONResponse) and response.status_code == 429
        async def late():
            yield 'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
            yield 'data: {"error":{"code":4008}}\n\n'
        response = await preflight_stream(StreamingResponse(late()), 'trae')
        assert isinstance(response, StreamingResponse)
        output = ''.join([chunk async for chunk in response.body_iterator])
        assert 'hello' in output and '4008' in output
    asyncio.run(run())


def test_quota_cooldown_uses_retry_after_or_provider_reset(monkeypatch):
    from datetime import datetime, timezone
    from fastapi.responses import JSONResponse
    import codebuddy_proxy.model_failover as failover
    now = datetime(2026, 11, 26, 15, 5, 0, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(failover.time, 'time', lambda: now)
    response = JSONResponse({}, status_code=429, headers={'Retry-After':'120'})
    assert failover.cooldown_seconds(response, {'code':6004}, 'quota') == 120
    response = JSONResponse({}, status_code=429)
    error = {'code':6004, 'message':'将在 2026-11-27 09:08:05 UTC+8 重置'}
    assert failover.cooldown_seconds(response, error, 'quota') == 10*3600+3*60+5
    assert failover.cooldown_seconds(response, {}, 'quota') == 3600
    assert failover.cooldown_seconds(response, {}, 'auth') == 300


def test_all_candidates_cool_then_retry_after_expiry(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from fastapi.responses import JSONResponse
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    import codebuddy_proxy.session_routing as sessions
    import codebuddy_proxy.trae_gateway as gateway
    now = [1795700000.0]
    monkeypatch.setattr(sessions.time, 'time', lambda: now[0])
    wb = {'provider':'workbuddy','account_id':'wb'}
    trae = {'provider':'trae','account_id':'tr'}
    config = ModelRouting(tmp_path)
    config.set_auto_assign('m', True); config.set_auto_switch('m', True)
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path, get_client=lambda value: value),
        trae_accounts=SimpleNamespace(lock=threading.RLock(), _records=lambda: [{'id':'tr'}]))
    calls = []
    async def candidates(*args, **kwargs): return {'m':[wb,trae]}, 0
    async def reject_wb(*args, **kwargs):
        calls.append('wb'); return JSONResponse({'error':{'code':6004}}, status_code=429, headers={'Retry-After':'120'})
    async def reject_trae(*args):
        calls.append('tr'); return JSONResponse({'error':{'code':4008}}, status_code=429)
    monkeypatch.setattr(routing, 'list_candidates', candidates)
    monkeypatch.setattr(proxy, 'forward_chat', reject_wb)
    monkeypatch.setattr(gateway, 'forward_trae', reject_trae)
    async def run():
        token = proxy._request_state.set(SimpleNamespace(account_runtime=manager, inbound_headers={}, write_log=lambda *a, **k:None))
        try:
            response = await proxy.route_model_chat({'model':'m','session_id':'s'}, 'openai')
            assert response.status_code == 429 and calls == ['wb','tr']
            calls.clear()
            with pytest.raises(HTTPException) as exc:
                await proxy.route_model_chat({'model':'m','session_id':'s'}, 'openai')
            assert exc.value.status_code == 409 and calls == []
            now[0] += 121
            response = await proxy.route_model_chat({'model':'m','session_id':'s'}, 'openai')
            assert response.status_code == 429 and calls == ['wb']
        finally: proxy._request_state.reset(token)
    asyncio.run(run())


def test_exhausted_candidates_report_switch_attempts_and_real_last_error(tmp_path,monkeypatch):
    import json
    from fastapi.responses import JSONResponse
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    from codebuddy_proxy.session_routing import SessionRouting,session_key
    lm={'provider':'loomy','account_id':'lm'}
    trae=[{'provider':'trae','account_id':f'tr{i}'} for i in range(4)]
    wb=[{'provider':'workbuddy','account_id':f'wb{i}'} for i in range(4)]
    options=[lm,*trae,*wb];config=ModelRouting(tmp_path)
    config.set('m',lm);config.set_auto_assign('m',True);config.set_auto_switch('m',True);config.set_switch_order('m',options)
    sessions=SessionRouting(tmp_path);session=session_key({'session_id':'s'},{})
    sessions.resolve(session,'m',[lm])
    for target in [lm,trae[1],wb[1],wb[2]]:sessions.record('m',target,'quota',True)
    sessions.set_assignment_excluded('m','workbuddy','wb3',True)
    manager=SimpleNamespace(store=SimpleNamespace(root=tmp_path));calls=[];events=[]
    async def candidates(*args,**kwargs):return {'m':options},0
    async def dispatch(body,protocol,original,state,manager,target):
        calls.append(target)
        if target['provider']=='trae':error={'code':4008,'type':'rate_limit_error','message':'Your requests have exceeded the quota.'}
        else:error={'type':'upstream_error','code':429,'message':json.dumps({'error':{'data':{'code':14018,'msg':'额度已用尽','requestId':'real-request'}}})}
        return JSONResponse({'error':error},status_code=429)
    monkeypatch.setattr(routing,'list_candidates',candidates);monkeypatch.setattr(proxy,'_dispatch_routed_attempt',dispatch)
    async def run():
        token=proxy._request_state.set(SimpleNamespace(account_runtime=manager,inbound_headers={},write_log=lambda event,**fields:events.append({'event':event,**fields})))
        try:response=await proxy.route_model_chat({'model':'m','session_id':'s'},'openai')
        finally:proxy._request_state.reset(token)
        assert response.status_code==429
        result=json.loads(response.body)
        assert result['error']['code']=='4008'
        assert '已尝试 3 个账号' in result['error']['message'] and '尝试上限' in result['error']['message']
        assert result['routing']['attempted_count']==3 and result['routing']['candidate_count']==9
        assert result['routing']['reason']=='attempt_budget' and result['routing']['upstream_error']['message']=='Your requests have exceeded the quota.'
    asyncio.run(run())
    assert calls==[trae[0],trae[2],trae[3]]
    unavailable=next(e for e in events if e['event']=='model_route_unavailable')
    assert unavailable['attempted_count']==3 and unavailable['candidate_count']==9


def test_route_does_not_replay_stream_after_content(tmp_path, monkeypatch):
    from fastapi.responses import StreamingResponse, JSONResponse
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    import codebuddy_proxy.trae_gateway as gateway
    first = {'provider':'trae','account_id':'t'}; second = {'provider':'workbuddy','account_id':'w'}
    config = ModelRouting(tmp_path); config.set('m', first); config.set_auto_switch('m', True)
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path, get_client=lambda value: value),
        trae_accounts=SimpleNamespace(lock=threading.RLock(), _records=lambda: [{'id':'t'}]))
    calls = []
    async def candidates(*args, **kwargs): return {'m':[first,second]}, 0
    async def upstream(*args):
        calls.append('trae')
        async def stream():
            yield 'data: {"choices":[{"delta":{"content":"already delivered"}}]}\n\n'
            yield 'data: {"error":{"code":4008}}\n\n'
        return StreamingResponse(stream())
    async def wb(*args, **kwargs): calls.append('workbuddy'); return JSONResponse({'selected':'workbuddy'})
    monkeypatch.setattr(routing, 'list_candidates', candidates)
    monkeypatch.setattr(proxy, 'forward_chat', wb)
    monkeypatch.setattr(gateway, 'forward_trae', upstream)
    async def run():
        token=proxy._request_state.set(SimpleNamespace(account_runtime=manager))
        try:
            result=await proxy.route_model_chat({'model':'m','stream':True}, 'openai')
            content=''.join([part async for part in result.body_iterator])
            assert 'already delivered' in content and '4008' in content and calls == ['trae']
            next_result=await proxy.route_model_chat({'model':'m'}, 'openai')
            assert json.loads(next_result.body)['selected'] == 'workbuddy'
        finally: proxy._request_state.reset(token)
    asyncio.run(run())


def test_provider_mappings_group_real_models_and_isolate_other(tmp_path, monkeypatch):
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    from codebuddy_proxy.model_mappings import ModelMappings
    import codebuddy_proxy.model_routing as routing
    import codebuddy_proxy.trae_models as trae_models
    import codebuddy_proxy.loomy_gateway as loomy_gateway
    from codebuddy_proxy.loomy_accounts import LoomyAccounts
    mappings = ModelMappings(tmp_path)
    mappings.set('trae','Trae-Real','real-name')
    mappings.set('loomy','same-name-but-other','loomy-other')
    mappings.set('loomy','Loomy-Actual','real-name')
    loomy = LoomyAccounts(tmp_path)
    _atomic_json(loomy.path,[{'id':'l','uid':'l','phone':'13800138000','session':'private'}])
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path, list_accounts=lambda:[{'id':'w','backend':'domestic'}],get_client=lambda value:value),
        trae_accounts=SimpleNamespace(snapshot=lambda:{'accounts':[{'id':'t'}]}), loomy_accounts=loomy)
    async def wb(*args): return {'models':[{'id':'real-name'}, {'id':'untouched'}], 'catalog':{'source':'live'}}
    async def tr(*args): return {'data':[{'id':'Trae-Real'}], 'source':'live'}
    async def lm(*args): return {'data':[{'id':'same-name-but-other'}, {'id':'Loomy-Actual'}]}
    monkeypatch.setattr(trae_models,'models_for_account',tr)
    monkeypatch.setattr(loomy_gateway,'models_for_account',lm)
    models, failed = asyncio.run(routing.list_candidates(SimpleNamespace(state=SimpleNamespace(admin_workbuddy_models=wb)),manager))
    assert failed == 0
    assert [(x['provider'],x.get('upstream_model','real-name')) for x in models['real-name']] == [('workbuddy','real-name'),('trae','Trae-Real'),('loomy','Loomy-Actual')]
    assert models['loomy-other'][0]['upstream_model'] == 'same-name-but-other'
    assert 'untouched' in models and 'same-name-but-other' not in models


def test_mapping_switch_uses_each_native_id_and_returns_public_name(tmp_path, monkeypatch):
    from fastapi.responses import JSONResponse
    from codebuddy_proxy.model_mappings import ModelMappings
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    import codebuddy_proxy.loomy_gateway as loomy_gateway
    config = ModelRouting(tmp_path); config.set_auto_assign('real',True); config.set_auto_switch('real',True)
    ModelMappings(tmp_path).set('loomy','loomy-native','real')
    manager=SimpleNamespace(store=SimpleNamespace(root=tmp_path,get_client=lambda x:x),trae_accounts=None,loomy_accounts=object())
    options=[{'provider':'workbuddy','account_id':'a','upstream_model':'wb-native'}, {'provider':'loomy','account_id':'b','upstream_model':'loomy-native'}]
    async def candidates(*args, **kwargs): return {'real':options},0
    calls=[]
    async def wb(body,*args,**kwargs):
        calls.append(('workbuddy',body['model']))
        return JSONResponse({'error':{'code':6004}}, status_code=429)
    async def lm(body,accounts,account_id,session_id=None):
        calls.append(('loomy',body['model']))
        return JSONResponse({'model':'loomy-native','choices':[{'message':{'content':'ok'}}]})
    monkeypatch.setattr(routing,'list_candidates',candidates)
    monkeypatch.setattr(proxy,'forward_chat',wb)
    monkeypatch.setattr(loomy_gateway,'forward_loomy',lm)
    async def run():
        token=proxy._request_state.set(SimpleNamespace(account_runtime=manager,inbound_headers={},write_log=lambda *a,**k:None))
        try:
            result=await proxy.route_model_chat({'model':'real','session_id':'s','messages':[]},'openai')
            assert json.loads(result.body)['model']=='real'
            assert calls == [('workbuddy','wb-native'),('loomy','loomy-native')]
        finally: proxy._request_state.reset(token)
    asyncio.run(run())


def test_mapping_preserves_other_bindings(tmp_path):
    from codebuddy_proxy.model_mappings import ModelMappings
    from codebuddy_proxy.session_routing import SessionRouting
    m=ModelMappings(tmp_path); m.set('loomy','a','real')
    m.set('loomy','b','real')
    assert m.read()=={'loomy':{'a':'real','b':'real'}}
    s=SessionRouting(tmp_path)
    a={'provider':'loomy','account_id':'a'}; b={'provider':'workbuddy','account_id':'b'}
    assert s.resolve('s1','real',[a])==a
    assert s.resolve('s2','real',[b])==b
    s.record('real',a,'quota',True); s.record('real',b,'quota',True)
    s.clear_mapping_state({'real'},'loomy',['a'])
    import sqlite3
    with sqlite3.connect(s.path) as db:
        assert db.execute('select provider from bindings').fetchall()==[('workbuddy',)]
        assert db.execute('select provider from availability').fetchall()==[('workbuddy',)]


def test_mapping_api_persists_without_overwriting_routing(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from codebuddy_proxy.admin_api import create_admin_router
    import codebuddy_proxy.model_routing as routing
    store=SimpleNamespace(root=tmp_path,list_accounts=lambda:[{'id':'w','backend':'domestic'}])
    manager=SimpleNamespace(store=store,_lock=threading.RLock(),trae_accounts=None)
    config=ModelRouting(tmp_path); config.set_auto_switch('existing',True)
    async def candidates(*args,**kwargs): return {},0
    monkeypatch.setattr(routing,'list_candidates',candidates)
    app=FastAPI(); app.include_router(create_admin_router(lambda:manager))
    with TestClient(app,client=('127.0.0.1',12345),base_url='http://localhost') as client:
        payload={'scope':'workbuddy-domestic','upstream':'native','name':'real'}
        assert client.put('/admin/api/model-mappings',json=payload).status_code == 403
        r=client.put('/admin/api/model-mappings',json=payload,headers={'X-Account-Manager':'1'})
        assert r.status_code==200 and r.json()['mappings']=={'workbuddy-domestic':{'native':'real'}}
        assert config.read_auto_switch()=={'existing':True}
        invalid={'scope':'bad','upstream':'native','name':'real'}
        assert client.put('/admin/api/model-mappings',json=invalid,headers={'X-Account-Manager':'1'}).status_code==400
        payload['name']=None
        assert client.put('/admin/api/model-mappings',json=payload,headers={'X-Account-Manager':'1'}).json()['mappings']=={}


def test_mapping_rejects_collision_with_unmapped_native_model(tmp_path):
    from codebuddy_proxy.model_mappings import ModelMappings, MappingError
    from codebuddy_proxy.model_routing import list_candidates
    mappings=ModelMappings(tmp_path); mappings.set('workbuddy-domestic','native','real')
    manager=SimpleNamespace(store=SimpleNamespace(root=tmp_path,list_accounts=lambda:[{'id':'w','backend':'domestic'}],get_client=lambda x:x),trae_accounts=None)
    async def catalog(*args): return {'models':[{'id':'native'},{'id':'real'}], 'catalog':{'source':'live'}}
    with pytest.raises(MappingError):
        asyncio.run(list_candidates(SimpleNamespace(state=SimpleNamespace(admin_workbuddy_models=catalog)),manager))


def test_mapping_collision_keeps_admin_configuration_recoverable(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from codebuddy_proxy.admin_api import create_admin_router
    from codebuddy_proxy.model_mappings import ModelMappings, MappingError
    import codebuddy_proxy.model_routing as routing
    ModelMappings(tmp_path).set('workbuddy-domestic', 'native', 'real')
    store = SimpleNamespace(root=tmp_path, list_accounts=lambda: [{'id': 'w', 'backend': 'domestic'}])
    manager = SimpleNamespace(store=store, _lock=threading.RLock(), trae_accounts=None)
    async def candidates(*args, **kwargs):
        if kwargs.get('mappings') is None:
            raise MappingError('模型映射冲突')
        return {}, 0
    monkeypatch.setattr(routing, 'list_candidates', candidates)
    app = FastAPI(); app.include_router(create_admin_router(lambda: manager))
    with TestClient(app, client=('127.0.0.1', 12345), base_url='http://localhost') as client:
        response = client.get('/admin/api/model-routing')
        assert response.status_code == 200
        assert response.json()['catalog_error'] == '模型映射冲突'
        assert response.json()['mappings']['workbuddy-domestic'] == {'native': 'real'}
        response = client.put('/admin/api/model-mappings', json={'scope':'workbuddy-domestic', 'upstream':'native', 'name':None}, headers={'X-Account-Manager':'1'})
        assert response.status_code == 200 and response.json()['mappings'] == {}


def test_mapped_stream_preserves_utf8_and_public_model():
    from fastapi.responses import StreamingResponse
    from codebuddy_proxy.model_failover import expose_model
    async def run():
        raw='data: {"model":"native","choices":[{"delta":{"content":"你好"}}]}\n\n'.encode()
        at=raw.index('你'.encode())+1
        async def source(): yield raw[:at]; yield raw[at:]
        response=expose_model(StreamingResponse(source()),'native','public')
        chunks=[part async for part in response.body_iterator]
        data=''.join(chunks)
        assert json.loads(data.split('data: ',1)[1])['model']=='public'
        assert '你好' in data
    asyncio.run(run())


def test_loomy_routing_catalog_cache_tracks_session_and_refresh(tmp_path, monkeypatch):
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    from codebuddy_proxy.loomy_accounts import LoomyAccounts
    import codebuddy_proxy.loomy_gateway as gateway
    accounts = LoomyAccounts(tmp_path)
    record = {'id': 'l', 'uid': 'l', 'phone': '13800138000', 'session': 'first'}
    _atomic_json(accounts.path, [record])
    calls = []
    async def fetch(accounts, account_id):
        calls.append(account_id)
        return {'data': [{'id': 'model'}]}
    monkeypatch.setattr(gateway, 'models_for_account', fetch)
    async def run():
        await gateway.routing_models_for_account(accounts, 'l')
        await gateway.routing_models_for_account(accounts, 'l')
        assert len(calls) == 1
        await gateway.routing_models_for_account(accounts, 'l', refresh=True)
        assert len(calls) == 2
        _atomic_json(accounts.path, [{**record, 'session': 'second'}])
        await gateway.routing_models_for_account(accounts, 'l')
        assert len(calls) == 3
        await accounts.delete('l')
        assert not accounts.model_cache
    asyncio.run(run())


def test_session_load_balancing_uses_live_pressure_only_for_new_or_blocked_bindings(tmp_path):
    from codebuddy_proxy.session_routing import SessionRouting
    a={'provider':'loomy','account_id':'a'}; b={'provider':'loomy','account_id':'b'}
    store=SessionRouting(tmp_path)
    busy={('loomy','a'):{'inflight':3,'recent_429':1}, ('loomy','b'):{'inflight':0,'recent_429':0}}
    assert store.resolve('first','m',[a,b],switch_order=[a,b],live_loads=busy)==b
    inverted={('loomy','a'):{'inflight':0,'recent_429':0}, ('loomy','b'):{'inflight':5,'recent_429':2}}
    assert store.resolve('first','m',[a,b],switch_order=[a,b],live_loads=inverted)==b
    assert store.resolve('second','m',[a,b],switch_order=[a,b],live_loads=inverted)==a
    store.record('m',b,'quota',True,cooldown=120)
    assert store.resolve('first','m',[a,b],switch_order=[a,b],live_loads=inverted)==a


def test_recent_429_penalty_has_bound_and_does_not_override_exclusions(tmp_path):
    from codebuddy_proxy.session_routing import SessionRouting
    a={'provider':'loomy','account_id':'a'};b={'provider':'loomy','account_id':'b'}
    store=SessionRouting(tmp_path)
    loads={('loomy','a'):{'inflight':0,'recent_429':5},('loomy','b'):{'inflight':0,'recent_429':0}}
    assert store.resolve('first','m',[a,b],switch_order=[a,b],live_loads=loads)==b
    store.set_assignment_excluded('m','loomy','b',True)
    assert store.resolve('second','m',[a,b],switch_order=[a,b],live_loads=loads)==a


def test_unified_routing_uses_current_activity_for_new_sessions_but_keeps_existing_binding(tmp_path, monkeypatch):
    from fastapi.responses import JSONResponse
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    from codebuddy_proxy import traffic
    meter=traffic.TrafficMeter()
    monkeypatch.setattr(traffic,'meter',meter)
    config=ModelRouting(tmp_path);config.set_auto_assign('m',True)
    options=[{'provider':'workbuddy','account_id':'a'},{'provider':'workbuddy','account_id':'b'}]
    manager=SimpleNamespace(store=SimpleNamespace(root=tmp_path,get_client=lambda account:account),trae_accounts=None)
    async def candidates(*args,**kwargs):return {'m':options},0
    seen=[]
    async def send(body,protocol,original=None):
        seen.append(proxy.get_request_state()._client)
        return JSONResponse({'choices':[]})
    monkeypatch.setattr(routing,'list_candidates',candidates)
    monkeypatch.setattr(proxy,'forward_chat',send)
    async def run():
        active=meter.start('workbuddy','a','other')
        token=proxy._request_state.set(SimpleNamespace(account_runtime=manager,inbound_headers={},write_log=lambda *a,**k:None))
        try:
            await proxy.route_model_chat({'model':'m','messages':[],'session_id':'one'},'openai')
            active.finish()
            active=meter.start('workbuddy','b','other')
            await proxy.route_model_chat({'model':'m','messages':[],'session_id':'one'},'openai')
            await proxy.route_model_chat({'model':'m','messages':[],'session_id':'two'},'openai')
            assert seen==['b','b','a']
        finally:
            active.finish()
            proxy._request_state.reset(token)
    asyncio.run(run())
