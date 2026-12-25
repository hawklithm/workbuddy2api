import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

from codebuddy_proxy.admin_api import create_admin_router
from codebuddy_proxy.model_routing import ModelRouting
from codebuddy_proxy.routing_diagnostics import RouteTrace, current_trace, error_fields
from codebuddy_proxy.session_routing import session_key


def test_loomy_rejection_fallback_and_sticky_selection_are_correlated(tmp_path, monkeypatch):
    from codebuddy_proxy.provider_policies import ProviderPolicies
    ProviderPolicies(tmp_path).save([],0)
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.loomy_gateway as gateway
    import codebuddy_proxy.model_routing as routing
    monkeypatch.setattr(routing.time, 'time', lambda: 1000)
    events = []
    logger = lambda event, **fields: events.append({'event': event, **fields})
    config = ModelRouting(tmp_path)
    config.set('public-model', {'provider': 'loomy', 'account_id': 'lm'})
    config.set_auto_switch('public-model', True)
    async def account(account_id):
        return {'id': 'lm', 'session': 'private-session', 'uid': 'u'}
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path, get_client=lambda account: account),
                              loomy_accounts=SimpleNamespace(get=account))
    options = [{'provider':'workbuddy', 'account_id':'wb'},
               {'provider':'loomy', 'account_id':'lm', 'upstream_model':'vendor-model'}]
    async def candidates(*args, **kwargs): return {'public-model': options}, 0
    async def wb(*args, **kwargs): return JSONResponse({'choices': [{'message': {'content':'ok'}}]})
    monkeypatch.setattr(routing, 'list_candidates', candidates)
    monkeypatch.setattr(proxy, 'forward_chat', wb)
    original_client = httpx.AsyncClient
    def handler(request):
        return httpx.Response(429, json={'error': {'code':'insufficient_quota', 'type':'insufficient_quota', 'message':'Credits exhausted; token=private-session'}},
                              headers={'Retry-After':'2', 'x-request-id':'upstream-123'})
    monkeypatch.setattr(gateway.httpx, 'AsyncClient', lambda **kw: original_client(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(gateway.protocol, 'model_headers', lambda session: {'token':session})
    original = {'model':'public-model', 'metadata': {'conversation_id':'raw-private-session-id'}}
    async def run():
        token = proxy._request_state.set(SimpleNamespace(account_runtime=manager, inbound_headers={}, write_log=logger))
        try:
            for _ in range(2):
                response = await proxy.route_model_chat({'model':'public-model','messages':[{'role':'user','content':'PRIVATE_PROMPT'}]}, 'openai', original)
                assert response.status_code == 200
                assert current_trace.get() is None
        finally:
            proxy._request_state.reset(token)
    asyncio.run(run())
    ids = {e['routing_request_id'] for e in events}
    assert len(ids) == 2
    assert all(e['session_hash'] == session_key(original, {}) for e in events)
    upstream = next(e for e in events if e['event'] == 'loomy_upstream_error')
    assert upstream['upstream_code'] == 'insufficient_quota' and upstream['upstream_status'] == 429
    assert upstream['upstream_model'] == 'vendor-model' and upstream['public_model'] == 'public-model'
    assert upstream['retry_after'] == '2' and upstream['upstream_request_id'] == 'upstream-123'
    decision = next(e for e in events if e['event'] == 'model_route_retry_decision')
    assert decision['cooldown_seconds'] == 2 and decision['cooldown_source'] == 'retry_after'
    fallback = next(e for e in events if e['event'] == 'model_route_fallback')
    assert fallback['account_id'] == 'lm' and fallback['next_account_id'] == 'wb'
    assert fallback['same_request_retry'] and fallback['routing_request_id'] == upstream['routing_request_id']
    attempts = [e for e in events if e['event'] == 'model_route_attempt']
    assert [(e['provider'],e['attempt']) for e in attempts] == [('loomy',1),('workbuddy',2),('workbuddy',1)]
    selected = [e for e in events if e['event'] == 'model_route_selected'][-1]
    assert selected['selection_reason'] == 'retained_failover_target'
    assert selected['failback_policy'] == 'retain_current' and selected['cooldowns'][0]['failures'] == 1
    text = json.dumps(events)
    assert all(private not in text for private in ['private-session','raw-private-session-id','PRIVATE_PROMPT'])


@pytest.mark.parametrize('cancel', [False, True])
def test_stream_events_keep_context_after_route_returns_without_replay(tmp_path, cancel):
    from codebuddy_proxy.model_failover import observe_response
    events, outcomes = [], []
    trace = RouteTrace(lambda event, **fields: events.append({'event':event,**fields}),
                       provider='loomy', account_id='lm', session_hash='hashed', attempt=1)
    async def original():
        yield 'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
        yield 'data: {"error":{"code":"overloaded","message":"server busy"}}\n\n'
    async def run():
        response = observe_response(StreamingResponse(original()), tmp_path, 'm', {}, {'provider':'loomy'}, [],
                                    recorder=outcomes.append, trace=trace)
        assert current_trace.get() is None
        first = await anext(response.body_iterator)
        assert 'hello' in first
        if cancel:
            await response.body_iterator.aclose()
        else:
            assert 'server busy' in ''.join([chunk async for chunk in response.body_iterator])
    asyncio.run(run())
    assert len(events) == 1 and events[0]['routing_request_id'] == trace.fields['routing_request_id']
    assert events[0]['stage'] == ('stream_cancelled' if cancel else 'sse_error')
    assert outcomes == ([] if cancel else ['error'])


@pytest.mark.parametrize('kind', ['large', 'slow', 'broken_json'])
def test_error_diagnostics_are_bounded_and_do_not_replace_http_rejection(monkeypatch, kind):
    import codebuddy_proxy.loomy_gateway as gateway
    events = []
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            if kind == 'slow':
                await asyncio.sleep(60)
            yield b'x' * (20000 if kind == 'large' else 10)
    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda req: httpx.Response(429, stream=Body()))
    monkeypatch.setattr(gateway.httpx, 'AsyncClient', lambda **kw: original_client(transport=transport, **kw))
    monkeypatch.setattr(gateway.protocol, 'model_headers', lambda session: {})
    monkeypatch.setattr(gateway, 'ERROR_LOG_TIMEOUT', .01)
    async def run():
        token = current_trace.set(RouteTrace(lambda event, **fields: events.append(fields)))
        try:
            with pytest.raises(HTTPException) as raised:
                await gateway._send_loomy({'model':'m','messages':[]}, {'id':'lm','session':'private'})
            assert raised.value.status_code == 429
            assert raised.value.detail == {'code':'429', 'type':'upstream_error', 'message':'Loomy 上游请求失败'}
        finally:
            current_trace.reset(token)
    asyncio.run(run())
    assert len(events) == 1 and not events[0]['error_body_parseable']
    assert events[0]['error_body_truncated'] == (kind == 'large')
    assert (events[0]['body_read_error'] is not None) == (kind == 'slow')
    assert len(json.dumps(events)) < 2000


def test_routing_config_audit_records_before_after_and_resets(tmp_path):
    events = []
    config = ModelRouting(tmp_path)
    config.set('m', {'provider':'loomy', 'account_id':'lm'})
    app = FastAPI()
    app.include_router(create_admin_router(lambda: SimpleNamespace(store=SimpleNamespace(root=tmp_path)),
                                          event_logger=lambda event, **fields: events.append({'event':event,**fields})))
    with TestClient(app, base_url='http://localhost', client=('127.0.0.1',12345)) as client:
        headers = {'X-Account-Manager':'1'}
        assert client.put('/admin/api/model-routing', json={'model':'m','target':None}).status_code == 403
        assert events == []
        assert client.put('/admin/api/model-routing', headers=headers, json={'model':'m','target':None}).status_code == 200
        assert client.put('/admin/api/model-routing/auto-switch', headers=headers, json={'model':'m','enabled':True}).status_code == 200
        assert client.put('/admin/api/model-routing/auto-switch', headers=headers, json={'model':'m','enabled':False}).status_code == 200
        assert client.put('/admin/api/model-routing/auto-assign', headers=headers, json={'model':'m','enabled':True}).status_code == 200
    assert [e['action'] for e in events] == ['route','auto_switch','auto_switch','auto_assign']
    assert events[0]['before'] == {'provider':'loomy','account_id':'lm'} and events[0]['after'] is None
    assert (events[2]['before'], events[2]['after']) == (True, False)
    assert events[2]['failover_reset'] is True and events[3]['failover_reset'] is False


def test_json_logger_adds_correlation_and_logging_failure_is_harmless():
    import codebuddy_proxy.__main__ as proxy
    records = []
    state = object.__new__(proxy.ProxyState)
    state.json_logger = SimpleNamespace(info=records.append)
    state.runtime_info = {'app_version':'test'}
    trace = RouteTrace()
    token = current_trace.set(trace)
    try:
        state.write_log('client_request_summary', model='m')
    finally:
        current_trace.reset(token)
    assert json.loads(records[0])['routing_request_id'] == trace.fields['routing_request_id']
    def broken(*args, **kwargs): raise RuntimeError('logger unavailable')
    RouteTrace(broken).emit('anything')
    fields = error_fields({'error':{'code':7,'message':'Bearer secret-token; access_token="private"\nreason'}}, secrets=('secret-token',))
    assert fields['upstream_code'] == '7' and 'secret-token' not in str(fields) and 'private' not in str(fields)


def test_exhausted_candidates_preserve_anthropic_error_envelope_and_headers():
    from codebuddy_proxy.model_failover import no_candidate_response
    from starlette.background import BackgroundTask
    background=BackgroundTask(lambda:None)
    response=JSONResponse({'type':'error','error':{'data':{'code':14018,'msg':'额度已用尽'}}},status_code=429,
                          headers={'Retry-After':'30'},background=background)
    result=no_candidate_response(response,2,5,'允许使用的账号均在冷却中')
    data=json.loads(result.body)
    assert result.status_code==429 and data['type']=='error' and data['error']['code']=='14018'
    assert '已尝试 2 个账号' in data['error']['message']
    assert result.headers['retry-after']=='30' and result.background is background
    assert int(result.headers['content-length'])==len(result.body)


def test_http_middleware_links_client_summary_to_completed_stream(tmp_path, monkeypatch):
    from types import MethodType
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.loomy_gateway as gateway
    records = []
    ModelRouting(tmp_path).set('m', {'provider':'loomy','account_id':'lm'})
    state = SimpleNamespace(account_runtime=SimpleNamespace(store=SimpleNamespace(root=tmp_path), loomy_accounts=object()),
                            verbose_llm=False, logger=None, json_logger=SimpleNamespace(info=lambda line: records.append(json.loads(line))),
                            runtime_info={'app_version':'test'})
    state.write_log = MethodType(proxy.ProxyState.write_log, state)
    monkeypatch.setattr(proxy, 'proxy_state', state)
    async def forward(*args):
        async def stream():
            yield 'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
            yield 'data: [DONE]\n\n'
        return StreamingResponse(stream(), media_type='text/event-stream')
    monkeypatch.setattr(gateway, 'forward_loomy', forward)
    with TestClient(proxy.app) as client:
        for _ in range(2):
            response = client.post('/v1/chat/completions', headers={'X-DeepSeek-Harness-Session-Id':'raw-session'},
                                   json={'model':'m','messages':[{'role':'user','content':'PRIVATE_PROMPT'}],'stream':True})
            assert response.status_code == 200 and 'hello' in response.text
    requests = [r for r in records if r['event']=='client_request_summary']
    outcomes = [r for r in records if r['event']=='model_route_response']
    assert len(requests)==len(outcomes)==2
    assert len({r['routing_request_id'] for r in requests}) == 2
    assert [r['routing_request_id'] for r in requests] == [r['routing_request_id'] for r in outcomes]
    assert all(r['session_hash']==session_key({}, {'x-deepseek-harness-session-id':'raw-session'}) for r in outcomes)
    assert 'raw-session' not in json.dumps(records) and 'PRIVATE_PROMPT' not in json.dumps(records)


def test_five_failures_and_expired_cooldown_remain_visible_without_policy_change(tmp_path, monkeypatch):
    from codebuddy_proxy.model_routing import FailoverState
    import codebuddy_proxy.model_routing as routing
    now = [1000]
    monkeypatch.setattr(routing.time, 'time', lambda: now[0])
    state = FailoverState()
    first = {'provider':'loomy','account_id':'lm'}
    backup = {'provider':'workbuddy','account_id':'wb'}
    state.choose(tmp_path,'m',first,[backup,first])
    for count in range(1,6):
        detail = state.record(tmp_path,'m',first,first,[backup,first],'error')
        assert detail['failures']==count
    assert detail['selection_changed'] and detail['effective_cooldown_seconds']==60
    assert detail['blocked_until']==1060
    stale = state.record(tmp_path,'m',first,first,[backup,first],'success')
    assert not stale['state_update_applied'] and stale['state_update_reason']=='selection_changed'
    now[0] = 1061
    assert state.choose(tmp_path,'m',first,[backup,first])==backup
    assert state.describe(tmp_path,'m')['cooldown_count']==0
    assert state.describe(tmp_path,'m')['failback_policy']=='retain_current'


def test_bad_request_is_logged_without_incrementing_failure_count(tmp_path):
    from codebuddy_proxy.model_failover import observe_response
    events, updates = [], []
    trace = RouteTrace(lambda event, **fields: events.append(fields))
    response = JSONResponse({'error': {'code':'bad_input', 'message':'invalid request'}}, status_code=400)
    assert observe_response(response,tmp_path,'m',{}, {'provider':'loomy'},[], recorder=updates.append,trace=trace) is response
    assert updates==[]
    assert events[0]['http_status']==400 and events[0]['upstream_code']=='bad_input'
    assert events[0]['state_update_skipped']=='non_switchable_status'


def test_http_200_with_sse_rejection_keeps_original_http_evidence(tmp_path, monkeypatch):
    import codebuddy_proxy.loomy_gateway as gateway
    from codebuddy_proxy.model_failover import preflight_stream
    records = []
    original_client = httpx.AsyncClient
    body = b'data: {"error":{"code":"quota_code","message":"insufficient_quota"}}\n\n'
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=body, headers={'x-request-id':'upstream-200'}))
    monkeypatch.setattr(gateway.httpx, 'AsyncClient', lambda **kw: original_client(transport=transport, **kw))
    monkeypatch.setattr(gateway.protocol, 'model_headers', lambda session: {})
    async def run():
        token = current_trace.set(RouteTrace(lambda event, **fields: records.append({'event':event, **fields})))
        try:
            stream = await gateway._send_loomy({'model':'m','messages':[],'stream':True}, {'id':'lm','session':'private'})
            response = await preflight_stream(stream, 'loomy')
            assert response.status_code==429
        finally:
            current_trace.reset(token)
    asyncio.run(run())
    assert records[0]['event']=='loomy_upstream_response'
    assert records[0]['upstream_status']==200 and records[0]['upstream_request_id']=='upstream-200'


@pytest.mark.parametrize('status,message', [(503,'该模型服务暂时不可用，请切换其他模型试试'), (429,'模型服务当前繁忙，请稍候')])
def test_loomy_preserves_upstream_code_and_reason(monkeypatch, status, message):
    import codebuddy_proxy.loomy_gateway as gateway
    events = []
    original = httpx.AsyncClient
    def handler(request):
        return httpx.Response(status, json={'error':{'code':str(status),'type':'upstream_error','message':message + ' token=private-session'}}, headers={'x-request-id':'req-123'})
    monkeypatch.setattr(gateway.httpx, 'AsyncClient', lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs))
    monkeypatch.setattr(gateway.protocol, 'model_headers', lambda session: {})
    async def run():
        token = current_trace.set(RouteTrace(lambda event, **fields: events.append({'event':event, **fields})))
        try:
            with pytest.raises(HTTPException) as error:
                await gateway._send_loomy({'model':'m','messages':[]}, {'id':'lm','session':'private-session'})
            assert error.value.status_code == status
            assert error.value.detail['code'] == str(status)
            assert message in error.value.detail['message']
            assert 'private-session' not in json.dumps(error.value.detail)
            assert error.value.detail['request_id'] == 'req-123'
        finally:
            current_trace.reset(token)
    asyncio.run(run())
    assert events[0]['gateway_status'] == status


def test_loomy_read_timeout_has_precise_stage_and_status(monkeypatch):
    import codebuddy_proxy.loomy_gateway as gateway
    events=[]
    original=httpx.AsyncClient
    def handler(request): raise httpx.ReadTimeout('private-session')
    monkeypatch.setattr(gateway.httpx,'AsyncClient',lambda **kwargs: original(transport=httpx.MockTransport(handler),**kwargs))
    monkeypatch.setattr(gateway.protocol,'model_headers',lambda session:{})
    async def run():
        token=current_trace.set(RouteTrace(lambda event, **fields: events.append({'event':event,**fields})))
        try:
            with pytest.raises(HTTPException) as exc:
                await gateway._send_loomy({'model':'m','messages':[]}, {'id':'lm','session':'private-session'})
            assert exc.value.status_code == 504 and exc.value.detail == 'Loomy 上游响应超时'
        finally:
            current_trace.reset(token)
    asyncio.run(run())
    assert events[0]['stage'] == 'upstream_response_wait' and events[0]['error_type'] == 'ReadTimeout'
    assert 'private-session' not in json.dumps(events)


@pytest.mark.parametrize('finish_marker,done_marker',[(True,True),(True,False),(False,False)])
def test_stream_cancellation_reports_terminal_observation(tmp_path, finish_marker, done_marker):
    from codebuddy_proxy.model_failover import observe_response
    events=[]
    trace=RouteTrace(lambda event,**fields:events.append({'event':event,**fields}))
    async def original():
        if finish_marker:
            yield b'data: {"choices":[{"finish_reason":"stop"}]}\n\ndata: [DO'
            yield b'NE]\n\n'
        else:
            yield b'data: {"choices":[{"delta":{"content":"private text"}}]}\n\n'
    async def run():
        response=observe_response(StreamingResponse(original()),tmp_path,'m',{}, {'provider':'loomy'},[],recorder=lambda _:None,trace=trace)
        await anext(response.body_iterator)
        if done_marker: await anext(response.body_iterator)
        await response.body_iterator.aclose()
    asyncio.run(run())
    event=events[-1]
    assert len(events) == 1
    if finish_marker:
        assert event['stage'] == 'completed' and event['outcome'] == 'success'
    else:
        assert event['stage']=='stream_cancelled' and event['cancellation_source']=='unknown'
    assert event['stream_done_seen'] is done_marker and event['stream_finish_seen'] is finish_marker
    assert event['bytes_emitted'] > 0 and event['chunks_emitted'] == (2 if done_marker else 1)
    assert 'private text' not in json.dumps(events)


def test_routed_loomy_503_preserves_reason_and_upstream_status(tmp_path, monkeypatch):
    from codebuddy_proxy.provider_policies import ProviderPolicies
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.loomy_gateway as gateway
    import codebuddy_proxy.model_routing as routing
    ProviderPolicies(tmp_path).save([], 0)
    ModelRouting(tmp_path).set('public-model', {'provider':'loomy','account_id':'lm'})
    async def account(account_id): return {'id':'lm','session':'private-session','uid':'u'}
    manager=SimpleNamespace(store=SimpleNamespace(root=tmp_path, get_client=lambda account:account),loomy_accounts=SimpleNamespace(get=account))
    async def candidates(*args, **kwargs):
        return {'public-model':[{'provider':'loomy','account_id':'lm','upstream_model':'vendor-model'}]}, 0
    monkeypatch.setattr(routing,'list_candidates',candidates)
    original=httpx.AsyncClient
    def handler(request):
        return httpx.Response(503,json={'error':{'code':'model_unavailable','message':'该模型服务暂时不可用，请切换其他模型试试'}})
    monkeypatch.setattr(gateway.httpx,'AsyncClient',lambda **kwargs:original(transport=httpx.MockTransport(handler),**kwargs))
    monkeypatch.setattr(gateway.protocol,'model_headers',lambda session:{})
    async def run():
        token=proxy._request_state.set(SimpleNamespace(account_runtime=manager,inbound_headers={},write_log=lambda *args,**kwargs:None))
        try:
            with pytest.raises(HTTPException) as exc:
                await proxy.route_model_chat({'model':'public-model','messages':[{'role':'user','content':'hi'}]},'openai',{})
            assert exc.value.status_code==503
            assert exc.value.detail['code']=='model_unavailable'
            assert exc.value.detail['message']=='该模型服务暂时不可用，请切换其他模型试试'
        finally:
            proxy._request_state.reset(token)
    asyncio.run(run())


def test_loomy_400_emits_safe_shape_without_changing_error(monkeypatch):
    import codebuddy_proxy.loomy_gateway as gateway
    events=[]; original=httpx.AsyncClient
    def handler(request): return httpx.Response(400,json={'error':{'code':'400','type':'invalid_request_error','message':'upstream rejection'}})
    monkeypatch.setattr(gateway.httpx,'AsyncClient',lambda **kwargs: original(transport=httpx.MockTransport(handler),**kwargs))
    async def run():
        token=current_trace.set(RouteTrace(lambda event,**fields: events.append({'event':event,**fields})))
        try:
            with pytest.raises(HTTPException) as error:
                await gateway._send_loomy({'model':'m','messages':[{'role':'user','content':'SECRET_PROMPT'}]}, {'id':'a','session':'SECRET_SESSION'})
            assert error.value.status_code==400
        finally: current_trace.reset(token)
    asyncio.run(run())
    assert any(item['event']=='loomy_request_shape' for item in events)
    assert any(item['event']=='loomy_upstream_error' and item['upstream_code']=='400' for item in events)
    assert 'SECRET_PROMPT' not in str(events) and 'SECRET_SESSION' not in str(events)


def test_log_sinks_redact_credentials_and_verbose_payloads(monkeypatch):
    import codebuddy_proxy.__main__ as proxy

    records = []
    logger = SimpleNamespace(info=records.append)
    state = proxy.ProxyState(None, None, None, verbose_llm=True, logger=logger, json_logger=logger)
    monkeypatch.setattr(proxy, "proxy_state", state)
    headers = {"Authorization": "Bearer PRIVATE_ACCESS", "X-IDE-Token": "PRIVATE_IDE",
               "Cookie": "a=PRIVATE_COOKIE", "X-Machine-Id": "PRIVATE_MACHINE"}
    proxy.diagnostic("upstream_ide_headers", **headers)
    state.write_log("test", headers=headers, request_id="req1", invalid_token=True,
                    error='Basic PRIVATE_BASIC password="PRIVATE PASSWORD" api_key=PRIVATE_KEY')
    state.write_body_log("raw", b"PRIVATE_SSE")
    body = {"model": "m", "messages": [{"role": "user", "content": "PRIVATE_PROMPT"}]}
    proxy.log_client_request("POST", "/v1/chat/completions", body)
    proxy.log_upstream_request("openai", body)
    proxy.log_upstream_response("openai", "PRIVATE_RESPONSE")
    assert headers["Authorization"] == "Bearer PRIVATE_ACCESS"
    assert "PRIVATE" not in str(records)
    assert len(records) >= 7
    assert json.loads(records[1])["request_id"] == "req1"
    assert json.loads(records[1])["invalid_token"] is True
    assert "content_length" in str(records)


def test_safe_debug_headers_deny_unknown_values():
    from codebuddy_proxy.routing_diagnostics import safe_headers
    result = safe_headers({"AUTHORIZATION": "short", "X-IDE-Token": "short", "X-Custom": "short",
                           "Set-Cookie": "short", "X-IDE-Version": "1.2.3"})
    assert "short" not in str(result)
    assert result["X-IDE-Version"] == "1.2.3"


def test_debug_scripts_never_print_secrets(monkeypatch, capsys):
    import debug_headers
    import intercept_headers

    headers = {"X-Product-Code": "codebuddy", "Authorization": "short-secret",
               "X-Machine-Id": "machine-secret", "X-Other": "other-secret"}
    client = SimpleNamespace(session={"auth": {"accessToken": "session-secret"}}, auth_headers=lambda: headers)
    monkeypatch.setattr(debug_headers, "CodeBuddyClient", lambda: client)
    debug_headers.main()

    async def run():
        transport = httpx.MockTransport(lambda request: httpx.Response(200, text="ok"))
        async with httpx.AsyncClient(transport=transport) as http:
            async with http.stream("POST", "https://example.test/?key=query-secret", headers=headers) as response:
                assert await response.aread() == b"ok"

    original = httpx.AsyncClient.send
    monkeypatch.setattr(intercept_headers, "main", lambda: asyncio.run(run()))
    intercept_headers.run()
    assert httpx.AsyncClient.send is original
    output = capsys.readouterr().out
    assert "CodeBuddy POST" in output and "secret" not in output
