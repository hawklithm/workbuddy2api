import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from codebuddy_proxy import codearts_gateway as gateway


class Accounts:
    def __init__(self, root): self.root = root
    async def get(self, account_id): return {'id': account_id}
    async def credentials(self, account_id):
        return {'accessKey':'HSTAAAAAAAAAAAAAAAAAAA', 'secretKey':'sk-secret-0123456789abcdef',
                'securitytoken':'sts-token-abc123', 'domainId':'domain'}


def test_signature_matches_known_huawei_vector():
    credentials = {'accessKey':'HSTAAAAAAAAAAAAAAAAAAA', 'secretKey':'sk-secret-0123456789abcdef', 'securitytoken':'sts-token-abc123'}
    headers = {'Content-Type':'application/json', 'X-Sdk-Date':'20260101T000000Z', 'maas_type':'benefit',
               'model-id':'glm-5.3-flash', 'X-Ot-Function':'  agent-general  '}
    result = gateway.sign_request(credentials, 'POST', gateway.HOST + '/api/v2/chat/completions',
                                  b'{"model":"glm-5.3-flash","stream":false}', headers)
    assert result['authorization'].endswith('Signature=d74d70f38c5d7e69b73c728740a2c7397a4191737d93f207d1a6f5fce49e99c4')
    assert result['x-security-token'] == 'sts-token-abc123'


def test_model_and_credit_results_are_account_scoped(tmp_path, monkeypatch):
    original = httpx.AsyncClient
    calls = []
    def handler(request):
        calls.append(request)
        assert request.headers['authorization'].startswith('SDK-HMAC-SHA256 ')
        if request.url.path.endswith('builtin'):
            return httpx.Response(200, json={'builtinModels':[{'model_id':'m', 'enable':True}, {'model_id':'disabled', 'enable':False}]})
        return httpx.Response(200, json={'metrics':[{'name':'usageTotalPackageCredit', 'package_credit_amount':10, 'package_credit_used':2, 'package_credit_remain':8}]})
    monkeypatch.setattr(gateway.httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    async def run():
        accounts = Accounts(tmp_path)
        assert [x['id'] for x in (await gateway.models_for_account(accounts, 'a'))['data']] == ['m']
        assert (await gateway.models_for_account(accounts, 'a'))['data'][0]['id'] == 'm'
        credits = await gateway.credits_for_account(accounts, 'a')
        assert credits['remaining'] == 8 and not credits['partial']
        assert len(calls) == 2
    asyncio.run(run())


@pytest.mark.parametrize('stream', [False, True])
def test_http_200_business_errors_preserve_code_and_never_leak_keys(tmp_path, monkeypatch, stream):
    original = httpx.AsyncClient
    def handler(request):
        return httpx.Response(200, json={'error_code':'InferHub.001001005.400','error_msg':'invalid sk-secret-0123456789abcdef'})
    monkeypatch.setattr(gateway.httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    response = asyncio.run(gateway.forward_codearts({'model':'m','messages':[], 'stream':stream}, Accounts(tmp_path), 'a'))
    data = json.loads(response.body)
    assert response.status_code == 400 and data['error']['code'] == 'InferHub.001001005.400'
    assert 'sk-secret-0123456789abcdef' not in str(data)


@pytest.mark.parametrize('wire_status,code,expected', [(200,'TM.00001041',429), (400,'APIG.0301',401), (200,'InferHub.002002009.404',404)])
def test_business_error_codes_drive_routing_classification(tmp_path, monkeypatch, wire_status, code, expected):
    original = httpx.AsyncClient
    monkeypatch.setattr(gateway.httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(
        lambda request: httpx.Response(wire_status, json={'error_code':code,'error_msg':'failure'})), **kw))
    response = asyncio.run(gateway.forward_codearts({'model':'m','messages':[]}, Accounts(tmp_path), 'a'))
    assert response.status_code == expected
    assert response.provider_failure.transport_status == wire_status
    assert json.loads(response.body)['error']['code'] == code


def test_stream_only_fallback_aggregates_tools_and_usage(tmp_path, monkeypatch):
    original = httpx.AsyncClient
    calls = []
    def handler(request):
        body = json.loads(request.content); calls.append(body)
        if not body.get('stream'):
            return httpx.Response(400, content=b'')
        chunks = [
            {'id':'id','model':'m','choices':[{'index':0,'delta':{'reasoning_content':'想','tool_calls':[{'index':0,'id':'call','function':{'name':'weather','arguments':'{"x":'}}]},'finish_reason':None}]},
            {'choices':[{'index':0,'delta':{'tool_calls':[{'index':0,'function':{'arguments':'1}'}}]},'finish_reason':'tool_calls'}]},
            {'choices':[], 'usage':{'prompt_tokens':3,'completion_tokens':2}},
        ]
        wire = ''.join('data: '+json.dumps(c,ensure_ascii=False)+'\n\n' for c in chunks)+'data: [DONE]\n\n'
        return httpx.Response(200, content=wire.encode(), headers={'Content-Type':'text/event-stream'})
    monkeypatch.setattr(gateway.httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    response = asyncio.run(gateway.forward_codearts({'model':'m','messages':[], 'stream':False}, Accounts(tmp_path), 'a'))
    data = json.loads(response.body)
    assert response.status_code == 200 and len(calls) == 2
    message = data['choices'][0]['message']
    assert message['reasoning_content'] == '想'
    assert message['tool_calls'][0]['function']['arguments'] == '{"x":1}'
    assert data['usage']['completion_tokens'] == 2


def test_status_only_auto_claimable_login_is_unchecked(tmp_path, monkeypatch):
    original = httpx.AsyncClient
    payload={'code':0,'data':{'items':[{'type':'USER_LOGIN','campaignId':34,'status':'ELIGIBLE',
                                     'claimable':True,'extra':{'triggerMode':'MANUAL_CLAIM'}}]}}
    monkeypatch.setattr(gateway.httpx,'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(lambda req:httpx.Response(200,json=payload)), **kw))
    result = asyncio.run(gateway.checkin_status_for_account(Accounts(tmp_path),'a'))
    assert result['status'] == 'unchecked' and result['claimable'] and result['campaign_id'] == 34


def test_fragmented_sse_business_error_keeps_code_and_redacts(tmp_path, monkeypatch):
    original = httpx.AsyncClient
    value = json.dumps({'error_code':'TM.00001041', 'error_msg':'limited sk-secret-0123456789abcdef'}).encode()
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for part in (b'da', b'ta: ', value[:8], value[8:], b'\r\n\r\n'):
                yield part
    monkeypatch.setattr(gateway.httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, headers={'Content-Type':'text/event-stream'}, stream=Body())), **kw))
    async def run():
        response = await gateway.forward_codearts({'model':'m','messages':[], 'stream':True}, Accounts(tmp_path), 'a')
        return b''.join([chunk async for chunk in response.body_iterator])
    wire = asyncio.run(run())
    assert b'TM.00001041' in wire and b'"error"' in wire
    assert b'sk-secret-0123456789abcdef' not in wire


@pytest.mark.parametrize('stream', [False, True])
def test_codearts_maps_developer_role_for_upstream_without_mutating_client_request(tmp_path, monkeypatch, stream):
    original_client = httpx.AsyncClient
    sent = []
    def handler(request):
        sent.append(json.loads(request.content))
        if stream:
            return httpx.Response(200, content=b'data: [DONE]\n\n', headers={'Content-Type':'text/event-stream'})
        return httpx.Response(200, json={'choices': []})
    monkeypatch.setattr(gateway.httpx, 'AsyncClient', lambda **kw: original_client(transport=httpx.MockTransport(handler), **kw))
    messages = [{'role':'developer', 'content':'instructions', 'name':'client'},
                {'role':'user', 'content':[{'type':'text', 'text':'hi'}]},
                {'role':'assistant', 'content':None, 'tool_calls':[{'id':'c', 'type':'function', 'function':{'name':'f', 'arguments':'{}'}}]},
                {'role':'tool', 'tool_call_id':'c', 'content':'result'}]
    body = {'model':'m', 'messages':messages, 'stream':stream}
    before = json.dumps(body)
    async def run():
        response = await gateway.forward_codearts(body, Accounts(tmp_path), 'a')
        assert response.status_code == 200
        if stream:
            _ = [chunk async for chunk in response.body_iterator]
    asyncio.run(run())
    assert sent[0]['messages'] == [{**messages[0], 'role':'system'}, *messages[1:]]
    assert json.dumps(body) == before
