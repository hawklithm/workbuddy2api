"""No live accounts or network. Both regions use local HTTP transports."""
import asyncio
import json
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

import codebuddy_proxy.__main__ as proxy
from codebuddy_proxy import trae_gateway as cn, trae_global as intl
from codebuddy_proxy.model_failover import error_outcome
from codebuddy_proxy.provider_policies import Failure, match_rule

DENIED = {'code': 4011, 'message': 'access_rejected [U002]'}
BODY = {'model': 'm', 'messages': [{'role': 'user', 'content': 'hello'}]}
CLIENT = httpx.AsyncClient


@pytest.fixture
def transport(monkeypatch):
    monkeypatch.setenv('TRAE_GLOBAL_API_BASE', 'https://global.invalid/v1')
    monkeypatch.setenv('TRAE_GLOBAL_MODELS', 'm,m,other')
    monkeypatch.setenv('TRAE_GLOBAL_API_KEY', 'global-test-key')
    monkeypatch.setenv('TRAE_AGENT_V3_FALLBACK', '0')
    monkeypatch.setenv('TRAE_GLOBAL_API_KEY', 'global-test-key')
    monkeypatch.setattr(cn, 'load_account', lambda *args: ('uid', 'cn-test-key', 'device', 'machine'))
    calls = []

    def install(handler):
        def mock(req):
            calls.append(req)
            return handler(req)

        monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: CLIENT(transport=httpx.MockTransport(mock), **kw))
        return calls

    return install


@pytest.mark.parametrize('global_region', [False, True])
@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('format_', ['http', 'json', 'sse'])
@pytest.mark.parametrize('error,status', [(DENIED, 403), ({'code': 4027, 'message': 'bad schema'}, 400)])
def test_errors_are_terminal_across_transports(transport, global_region, stream, format_, error, status):
    def upstream(req):
        if format_ != 'sse':
            return httpx.Response(403 if format_ == 'http' else 200, json={'error': error})
        frame = 'data: ' + json.dumps({'error': error}) if global_region else 'event: error\ndata: ' + json.dumps(error)
        return httpx.Response(200, text=frame + '\n\n', headers={'content-type': 'text/event-stream'})

    calls = transport(upstream)
    body = dict(BODY, stream=stream)
    result = asyncio.run(intl.forward_global(body) if global_region else cn.forward_trae(body, object(), 'a'))
    assert len(calls) == 1
    assert result.status_code == status
    assert str(json.loads(result.body)['error']['code']) == str(error['code'])
    if not global_region:
        assert result.provider_failure.transport_status == (403 if format_ == 'http' else 200)


def test_deny_cannot_be_retried_by_custom_rules():
    for code in ('4011', '4027'):
        failure = Failure.build(403, {**DENIED, 'code':code})
        assert match_rule({'rules':[{'enabled':True, 'provider':'trae', 'match':{'business_code':code}}]},
                          'trae', failure) is None
    assert error_outcome({'code':4008,'message':'rate limit'}, 'trae') == 'temporary'
    assert error_outcome({'code':4008,'message':'额度已耗尽'}, 'trae') == 'quota'
    assert error_outcome({'code':1001}, 'trae') == 'auth'


@pytest.mark.parametrize('base', ['', 'http://global.invalid', 'https://user:pass@global.invalid', 'https://global.invalid/?key=x'])
def test_no_cross_region_fallback(transport, monkeypatch, base):
    monkeypatch.setenv('TRAE_GLOBAL_API_BASE', base)
    calls = transport(lambda req: pytest.fail('unexpected send'))
    assert not intl.model_ids()
    with pytest.raises(HTTPException) as exc:
        asyncio.run(intl.forward_global(BODY))
    assert exc.value.status_code == 503 and not calls


def test_global_models_and_credentials_isolated(transport):
    def upstream(req):
        assert req.url.host == 'global.invalid'
        assert req.headers['authorization'] == 'Bearer global-test-key'
        assert 'x-ide-token' not in req.headers and 'x-trae-account-id' not in req.headers
        assert 'cn-test-key' not in req.content.decode()
        return httpx.Response(403, json={'error':{**DENIED, 'message':DENIED['message']+' global-test-key'}})

    calls = transport(upstream)

    async def run():
        async with CLIENT(transport=httpx.ASGITransport(app=proxy.app), base_url='http://test') as api:
            models = await api.get('/trae-global/v1/models')
            assert [m['id'] for m in models.json()['data']] == ['m','other']
            result = await api.post('/trae-global/v1/chat/completions', json=dict(BODY, device_id='cn-test-key'),
                                    headers={'X-Trae-Account-Id':'cn'})
            assert result.status_code == 403 and 'global-test-key' not in result.text
            assert (await api.post('/trae-global/v1/chat/completions', json=dict(BODY, model='other2'))).status_code == 404
    asyncio.run(run())
    assert len(calls) == 1


@pytest.mark.parametrize('protocol', ['openai', 'responses', 'anthropic'])
@pytest.mark.parametrize('stream', [True, False])
def test_global_unified_protocols(transport, protocol, stream):
    def upstream(req):
        assert json.loads(req.content)['model'] == 'm'
        if stream:
            parts = [{'delta': {'role':'assistant','content':'test-ok'}, 'finish_reason':None},
                     {'delta':{},'finish_reason':'stop'}]
            frames = ['data: '+json.dumps({'id':'c','model':'m','choices':[dict(p,index=0)]}) for p in parts]
            return httpx.Response(200, text='\n\n'.join(frames+['data: [DONE]'])+'\n\n',
                                  headers={'Content-Type':'text/event-stream'})
        return httpx.Response(200, json={'id':'c','model':'m','choices':[{'index':0,'finish_reason':'stop',
                              'message':{'role':'assistant','content':'test-ok'}}]})
    calls = transport(upstream)

    async def run():
        pin = proxy._request_state.set(SimpleNamespace(inbound_headers={}))
        try:
            body = dict(BODY, model='trae-global/m', stream=stream)
            result = await proxy.route_model_chat(body, protocol, original=body)
            content = ''.join([p async for p in result.body_iterator]) if stream else result.body.decode()
            assert 'test-ok' in content and 'trae-global/m' in content
        finally:
            proxy._request_state.reset(pin)
    asyncio.run(run())
    assert len(calls) == 1


def test_cn_capabilities_cached_per_uid(tmp_path):
    cfg = {'config_name':'m','context_window_tokens':{'dev':32000,'max':96000},
           'reasoning_effort_config':{'options':['Low','High']}}
    data = {'uid':'u','fetched_at':time.time(),'response':{'function_configs':[
        {'function':'chat_v3','config_info_list':[cfg]}]}}
    path = tmp_path / 'models-cache.json'
    path.write_text(json.dumps(data))
    accounts = SimpleNamespace(lock=threading.RLock(), _records=lambda:[{'id':'a','uid':'u'}], _path=lambda _:tmp_path)
    caps = cn.cached_capabilities(accounts, 'a', 'u', 'm')
    request = cn.prepare_body(dict(BODY, max_tokens=1024, reasoning_effort='high'), 'u','d','m',caps)
    assert request['prompt_max_tokens'] == 30976 and request['reasoning_effort'] == 'High'
    assert cn.cached_capabilities(accounts, 'a', 'other', 'm') == {}
    with pytest.raises(ValueError):
        cn.prepare_body(dict(BODY, max_tokens=32000), 'u','d','m',caps)
    with pytest.raises(ValueError):
        cn.prepare_body(dict(BODY, reasoning_effort='wrong'), 'u','d','m',caps)
    data['fetched_at'] -= 86400
    path.write_text(json.dumps(data))
    assert cn.cached_capabilities(accounts, 'a', 'u', 'm') == {}


def test_unsupported_tool_schema_not_sent(transport):
    calls = transport(lambda req: pytest.fail('invalid schema sent'))
    body = dict(BODY, tools=[{'type':'function','function':{'name':'f','parameters':{'type':'array'}}}])
    for coro in (cn.forward_trae(body, object(), 'a'), intl.forward_global(body)):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(coro)
        assert exc.value.status_code == 400
    assert not calls



@pytest.mark.parametrize('region', ['cn', 'global'])
@pytest.mark.parametrize('stream', [True, False])
def test_codex_responses_http_denial(transport, monkeypatch, tmp_path, region, stream):
    from codebuddy_proxy.model_routing import ModelRouting
    from codebuddy_proxy.session_routing import SessionRouting
    events = []
    accounts = SimpleNamespace(lock=threading.RLock(), _records=lambda: [{'id':'one','uid':'uid'}])
    state = SimpleNamespace(account_runtime=SimpleNamespace(store=SimpleNamespace(root=tmp_path), trae_accounts=accounts),
                            enable_optimize_context=False, write_log=lambda event, **fields: events.append((event,fields)),
                            inbound_headers={}, logger=None)
    monkeypatch.setattr(proxy, 'proxy_state', state)
    monkeypatch.setattr(proxy, 'diagnostic', lambda *a, **kw: None)
    monkeypatch.setattr(proxy, 'log_client_request', lambda *a, **kw: None)
    if region == 'cn':
        ModelRouting(tmp_path).set('m', {'provider':'trae', 'account_id':'one'})
    model = 'm' if region == 'cn' else 'trae-global/m'
    calls = transport(lambda _:httpx.Response(403, json={'error':DENIED}))

    async def run():
        async with CLIENT(transport=httpx.ASGITransport(app=proxy.app), base_url='http://local') as api:
            res = await api.post('/v1/responses', json={'model':model,'input':'test','stream':stream})
            assert res.status_code == 403 and 'U002' in res.text
            assert res.json()['error']['type'] == 'permission_error'
    asyncio.run(run())
    assert len(calls) == 1
    assert not SessionRouting(tmp_path).model_status('m')[0]
    assert any(event == 'model_route_response' and fields.get('upstream_status') == 403 for event, fields in events)


def test_global_late_denial_and_disconnect(transport):
    chunks = ['data: {"choices":[{"index":0,"delta":{"content":"partial"}}]}','data: '+json.dumps({'error':DENIED})]
    calls = transport(lambda _:httpx.Response(200, text='\n\n'.join(chunks)+'\n\n', headers={'content-type':'text/event-stream'}))

    async def run():
        response = await intl.forward_global(dict(BODY, stream=True))
        content = ''.join([x async for x in response.body_iterator])
        assert 'partial' in content and 'U002' in content and '[DONE]' not in content
    asyncio.run(run())
    assert len(calls) == 1
    with pytest.raises(ValueError):
        cn.prepare_body(dict(BODY, model='trae-global/m'), 'u', 'd', 'm')


@pytest.mark.parametrize("stream", [False, True])
def test_compatible_multiline_error_after_role(transport, stream):
    # 1. The first frame is not proof that any content was delivered.
    def respond(_):
        return httpx.Response(200, headers={"content-type":"text/event-stream"}, text=(
            'data: {"choices":[{"index":0,"delta":{"role":"assistant"}}]}\n\n'
            'event: error\ndata: {"code":4011,\ndata: "message":"access_rejected [U002] global-test-key"}'))
    calls = transport(respond)
    result = asyncio.run(intl.forward_global(dict(BODY, stream=stream)))
    assert len(calls) == 1
    assert result.status_code == 403 and b"U002" in result.body
    assert b"global-test-key" not in result.body
    assert "global-test-key" not in repr(intl.config())


def test_invalid_config_never_switches_to_official(monkeypatch, transport):
    monkeypatch.delenv("TRAE_GLOBAL_API_KEY")
    calls = transport(lambda _: pytest.fail("unexpected send"))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(intl.forward_global(BODY, object(), "a"))
    assert exc.value.status_code == 503 and not calls
    assert not intl.model_ids(object())


def test_codex_repeats_suppressed_after_bound_cn_denial(transport, monkeypatch, tmp_path):
    from codebuddy_proxy import model_routing, provider_policies
    from codebuddy_proxy.session_routing import SessionRouting, session_key
    # 1. 模拟默认 Loomy，当前会话已经绑定 Trae CN。
    headers = {"x-session-id": "synthetic-codex-session"}
    events = []
    accounts = SimpleNamespace(lock=threading.RLock(), _records=lambda: [{"id":"one","uid":"uid"}])
    state = SimpleNamespace(account_runtime=SimpleNamespace(store=SimpleNamespace(root=tmp_path), trae_accounts=accounts),
                            enable_optimize_context=False, write_log=lambda kind, **fields: events.append(fields),
                            inbound_headers=headers, logger=None)
    monkeypatch.setattr(proxy, "proxy_state", state)
    monkeypatch.setattr(proxy, "diagnostic", lambda *a, **kw: None)
    monkeypatch.setattr(proxy, "log_client_request", lambda *a, **kw: None)
    name = "deepseek-v4.1-flash"
    targets = [{"provider":"loomy", "account_id":"default"}, {"provider":"trae", "account_id":"one"}]
    config = model_routing.ModelRouting(tmp_path)
    config.set(name, targets[0])
    config.set_auto_assign(name, True)
    config.set_auto_switch(name, True)
    sessions = SessionRouting(tmp_path)
    sessions.resolve(session_key({}, headers), name, targets[1:])

    async def candidates(*args, **kwargs):
        return {name:targets}, 0

    async def balance(*args, **kwargs):
        return {"remaining":200}

    monkeypatch.setattr(model_routing, "list_candidates", candidates)
    monkeypatch.setattr(provider_policies, "fetch_balance", balance)
    calls = transport(lambda req:httpx.Response(403, json=DENIED))

    async def run():
        async with CLIENT(transport=httpx.ASGITransport(app=proxy.app), base_url="http://local") as api:
            for _ in range(6):
                result = await api.post("/v1/responses", headers=headers,
                                        json={"model":name, "input":"test", "stream":True})
                assert result.status_code == 403 and "U002" in result.text, result.text
    asyncio.run(run())
    assert len(calls) == 1
    assert not sessions.binding_counts()
    assert sum(x.get("stage") == "session_denial" for x in events) == 5
