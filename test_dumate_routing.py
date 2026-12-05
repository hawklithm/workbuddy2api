import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi.responses import JSONResponse

from codebuddy_proxy.model_mappings import ModelMappings
from codebuddy_proxy.model_routing import ModelRouting, automatic_target, list_candidates


def test_dumate_default_uses_only_selected_or_single_account(tmp_path):
    from codebuddy_proxy.model_routing import add_loomy_default
    class Accounts:
        async def snapshot(self):
            return {'accounts': [{'id': 'one'}, {'id': 'two'}], 'active_account_id': 'two'}
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), dumate_accounts=Accounts())
    assert asyncio.run(add_loomy_default(manager, {}))['dumate'] == 'two'
    async def no_default(): return {'accounts': [{'id': 'one'}, {'id': 'two'}], 'active_account_id': None}
    manager.dumate_accounts.snapshot = no_default
    assert 'dumate' not in asyncio.run(add_loomy_default(manager, {}))


def test_dumate_session_binding_and_quota_cooldown(tmp_path):
    from codebuddy_proxy.session_routing import SessionRouting
    routing = SessionRouting(tmp_path)
    dumate = {'provider': 'dumate', 'account_id': 'd'}
    other = {'provider': 'loomy', 'account_id': 'l'}
    assert routing.resolve('session', 'm', [dumate, other]) == dumate
    assert routing.resolve('session', 'm', [dumate, other]) == dumate
    routing.record('m', dumate, 'quota', True, session='session')
    assert routing.resolve('session', 'm', [dumate, other]) == other


def test_dumate_catalog_mapping_and_dispatch(tmp_path, monkeypatch):
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.dumate_gateway as gateway

    class Accounts:
        async def snapshot(self):
            return {'accounts': [{'id': 'd1', 'nickname': 'desktop'}]}

    async def models(accounts, account_id, refresh=False):
        assert account_id == 'd1'
        return {'data': [{'id': 'vendor-model'}]}

    async def send(body, accounts, account_id):
        assert body['model'] == 'vendor-model' and account_id == 'd1'
        return JSONResponse({'choices': []})

    monkeypatch.setattr(gateway, 'models_for_account', models)
    monkeypatch.setattr(gateway, 'forward_dumate', send)
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path, list_accounts=lambda: []), dumate_accounts=Accounts())
    ModelMappings(tmp_path).set('dumate', 'vendor-model', 'shared')
    routing = ModelRouting(tmp_path)
    target = {'provider': 'dumate', 'account_id': 'd1'}
    routing.set('shared', target)
    routing.set_switch_order('shared', [target])
    assert routing.read()['shared'] == target
    app = SimpleNamespace(state=SimpleNamespace())
    catalogs, failed = asyncio.run(list_candidates(app, manager))
    assert failed == 0
    assert automatic_target('shared', catalogs) == target
    assert catalogs['shared'][0]['upstream_model'] == 'vendor-model'
    response = asyncio.run(proxy._dispatch_routed_attempt({'model':'vendor-model'}, 'openai', {},
                                                          SimpleNamespace(), manager, target))
    assert response.status_code == 200


@pytest.mark.parametrize('auto_assign', [False, True])
@pytest.mark.parametrize('stream_error', [False, True])
def test_user_rate_limit_cools_and_switches_before_output(tmp_path, monkeypatch, auto_assign, stream_error):
    from fastapi.responses import StreamingResponse
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    import codebuddy_proxy.provider_policies as policies
    from codebuddy_proxy.session_routing import SessionRouting, session_key
    target = {'provider':'dumate', 'account_id':'d'}
    alternate = {'provider':'workbuddy', 'account_id':'w'}
    config = ModelRouting(tmp_path)
    config.set('m', target); config.set_auto_switch('m', True); config.set_auto_assign('m', auto_assign)
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), trae_accounts=None)
    async def candidates(*args, **kwargs): return {'m':[target, alternate]}, 0
    async def balance(*args): return {'remaining':1}
    calls, events = [], []
    error = {'code':'user_rate_limit_exceeded', 'type':'rate_limit_exceeded', 'message':'用户级限流'}
    async def dispatch(body, protocol, original, state, manager, selected):
        calls.append(selected)
        if selected == target:
            if stream_error:
                async def stream():
                    yield 'data: ' + json.dumps({'error':error}) + '\n\n'
                return StreamingResponse(stream(), media_type='text/event-stream', headers={'Retry-After':'25'})
            return JSONResponse({'error':error}, status_code=429, headers={'Retry-After':'25'})
        return JSONResponse({'choices':[]})
    monkeypatch.setattr(routing, 'list_candidates', candidates)
    monkeypatch.setattr(policies, 'fetch_balance', balance)
    monkeypatch.setattr(proxy, '_dispatch_routed_attempt', dispatch)
    if auto_assign:
        SessionRouting(tmp_path).resolve(session_key({'session_id':'s'}, {}), 'm', [target])
    async def run():
        token = proxy._request_state.set(SimpleNamespace(account_runtime=manager, inbound_headers={}, write_log=lambda event,**fields:events.append((event,fields))))
        try:
            return await proxy.route_model_chat({'model':'m','messages':[],'session_id':'s'}, 'openai')
        finally:
            proxy._request_state.reset(token)
    assert asyncio.run(run()).status_code == 200
    assert calls == [target, alternate]
    decision = next(fields for event,fields in events if event == 'model_route_retry_decision')
    assert decision['outcome'] == 'temporary' and decision['cooldown_seconds'] == 25
    if auto_assign:
        rows, _ = SessionRouting(tmp_path).model_status('m')
        assert next(r for r in rows if r['provider']=='dumate')['reason'] == 'temporary'
    else:
        assert next(r for r in routing.failover_state.model_status(tmp_path,'m') if r['provider']=='dumate')['reason'] == 'temporary'


def test_only_specific_dumate_rate_limit_triggers_stream_classification():
    from codebuddy_proxy.model_failover import error_outcome
    assert error_outcome({'code':'user_rate_limit_exceeded'}, 'dumate') == 'temporary'
    assert error_outcome({'code':'other_rate_limit'}, 'dumate') == 'error'
    assert error_outcome({'code':'user_rate_limit_exceeded'}, 'loomy') == 'error'


def test_temporary_limit_cooldown_accepts_http_date(monkeypatch):
    from datetime import datetime, timezone
    from email.utils import format_datetime
    import codebuddy_proxy.provider_policies as policies
    from codebuddy_proxy.model_failover import cooldown_details
    monkeypatch.setattr(policies.time, 'time', lambda: 1_700_000_000)
    future = format_datetime(datetime.fromtimestamp(1_700_000_030, timezone.utc), usegmt=True)
    response = JSONResponse({}, status_code=429, headers={'Retry-After':future})
    assert cooldown_details(response, {}, 'temporary')['cooldown_seconds'] == 30


def test_user_limit_after_streamed_content_is_not_replayed():
    from fastapi.responses import StreamingResponse
    from codebuddy_proxy.model_failover import preflight_stream
    async def original():
        yield 'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
        yield 'data: {"error":{"code":"user_rate_limit_exceeded"}}\n\n'
    async def run():
        response = await preflight_stream(StreamingResponse(original()), 'dumate')
        assert isinstance(response, StreamingResponse)
        output = ''.join([chunk async for chunk in response.body_iterator])
        assert 'hello' in output and 'user_rate_limit_exceeded' in output
    asyncio.run(run())
