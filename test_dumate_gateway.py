import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException

from codebuddy_proxy import dumate_gateway as gateway


class Accounts:
    root = Path('/test/dumate')
    def __init__(self):
        self.calls = []
    async def get(self, account_id):
        return {'id': account_id or 'id-1', 'nickname': 'test', 'profile_id': 'p1'}
    async def token(self, account_id, force=False):
        self.calls.append((account_id, force))
        return 'fresh-secret' if force else 'old-secret'
    async def device_id(self, account_id):
        return 'device-test'


@pytest.fixture(autouse=True)
def clear_cache():
    gateway.CATALOGS.clear()


def install_transport(monkeypatch, handler):
    client = httpx.AsyncClient
    monkeypatch.setattr(gateway.httpx, 'AsyncClient',
                        lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs))
    monkeypatch.setattr(gateway, 'upstream_timeout', lambda provider: httpx.Timeout(300, connect=15))


def test_catalog_refreshes_rejected_token_once_and_caches(monkeypatch):
    requests = []
    def handle(request):
        requests.append(request)
        assert str(request.url) == gateway.GATEWAY_URL + '/models'
        if len(requests) == 1:
            return httpx.Response(401, json={'error_code': 336100, 'error_message': 'expired'})
        assert request.headers['authorization'] == 'Bearer fresh-secret'
        return httpx.Response(200, json={'data': [{'id': 'deepseek-test', 'modalities': {'input':['text']}}]})
    install_transport(monkeypatch, handle)
    async def run():
        accounts = Accounts()
        result = await gateway.models_for_account(accounts, 'id-1')
        assert result['data'][0]['id'] == 'deepseek-test'
        assert result['data'][0]['modalities'] == {'input':['text']}
        assert await gateway.models_for_account(accounts, 'id-1') == result
        assert accounts.calls == [('id-1', False), ('id-1', True)]
    asyncio.run(run())
    assert len(requests) == 2


def test_http_error_preserves_code_reason_and_redacts_token(monkeypatch):
    from codebuddy_proxy.routing_diagnostics import RouteTrace, current_trace
    events = []
    install_transport(monkeypatch, lambda request: httpx.Response(429,
        json={'error_code': 1234, 'error_message': 'user limited old-secret device-test'},
        headers={'Retry-After': '15', 'x-request-id': 'request-1'}))
    async def run():
        context = current_trace.set(RouteTrace(lambda event, **fields: events.append((event, fields))))
        try:
            response = await gateway.forward_dumate({'model':'m', 'messages':[]}, Accounts(), 'id-1')
        finally:
            current_trace.reset(context)
        assert response.status_code == 429
        error = json.loads(response.body)['error']
        assert error['code'] == '1234' and error['message'] == 'user limited [redacted] [redacted]'
        assert error['request_id'] == 'request-1' and response.headers['retry-after'] == '15'
        assert response.provider_failure.code == '1234'
    asyncio.run(run())
    error_event = next(fields for event, fields in events if event == 'dumate_upstream_error')
    assert error_event['upstream_status'] == 429 and error_event['upstream_code'] == '1234'
    assert error_event['upstream_reason'] == 'user limited [redacted] [redacted]'
    assert error_event['retry_after'] == '15' and error_event['upstream_request_id'] == 'request-1'
    assert all(secret not in json.dumps(events) for secret in ('old-secret', 'device-test'))


def test_successful_nonstream_forwards_request_and_usage(monkeypatch):
    def handle(request):
        body = json.loads(request.content)
        assert request.headers['x-dumate-device-id'] == 'device-test'
        assert body['model'] == 'deepseek-test' and body['messages'][0]['content'] == 'hello'
        return httpx.Response(200, json={'choices':[{'message':{'role':'assistant','content':'world'}}],
                                         'usage':{'prompt_tokens':3,'completion_tokens':4}})
    install_transport(monkeypatch, handle)
    async def run():
        response = await gateway.forward_dumate({'model':'deepseek-test','messages':[{'role':'user','content':'hello'}]}, Accounts(), 'id-1')
        payload = json.loads(response.body)
        assert response.status_code == 200 and payload['usage']['completion_tokens'] == 4
    asyncio.run(run())


@pytest.mark.parametrize('stream', [False, True])
def test_dumate_developer_role_is_normalized_at_upstream_boundary(monkeypatch, stream):
    messages = [
        {'role': 'system', 'content': 'existing instruction'},
        {'role': 'developer', 'name': 'client', 'content': [{'type': 'text', 'text': 'guide'}]},
        {'role': 'user', 'content': 'check the fixture'},
        {'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': 'call_1', 'type': 'function', 'function': {'name': 'lookup', 'arguments': '{}'}},
        ]},
        {'role': 'tool', 'tool_call_id': 'call_1', 'content': 'fixture'},
        {'role': 'developer', 'content': 'follow-up instruction'},
    ]
    body = {'model': 'deepseek-test', 'messages': messages, 'stream': stream}
    original = json.dumps(body)
    expected = [{**msg, 'role': 'system'} if msg['role'] == 'developer' else msg for msg in messages]
    seen = []

    def handle(request):
        sent = json.loads(request.content)
        seen.append(sent)
        if any(msg['role'] == 'developer' for msg in sent['messages']):
            return httpx.Response(400, json={'type': 'invalid_request_error',
                                            'message': 'unknown role developer'})
        if stream:
            return httpx.Response(200, content=b'data: [DONE]\n\n',
                                  headers={'Content-Type': 'text/event-stream'})
        return httpx.Response(200, json={'choices': []})

    install_transport(monkeypatch, handle)

    async def run():
        response = await gateway.forward_dumate(body, Accounts(), 'id-1')
        assert response.status_code == 200
        if stream:
            assert b''.join([part async for part in response.body_iterator]) == b'data: [DONE]\n\n'

    asyncio.run(run())
    assert len(seen) == 1
    assert seen[0]['messages'] == expected
    assert json.dumps(body) == original


def test_stream_refresh_before_first_byte_and_never_replays_after_output(monkeypatch):
    calls = []
    class Interrupt(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
            raise httpx.ReadTimeout('transport broke')
    def handle(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(401, json={'error':'expired'})
        assert json.loads(request.content)['stream_options'] == {'include_usage': True}
        assert request.headers['authorization'] == 'Bearer fresh-secret'
        return httpx.Response(200, stream=Interrupt())
    install_transport(monkeypatch, handle)
    async def run():
        accounts = Accounts()
        response = await gateway.forward_dumate({'model':'m','messages':[], 'stream':True}, accounts, 'id-1')
        result = b''.join([part async for part in response.body_iterator])
        assert b'hello' in result and b'upstream_stream_error' in result
        assert accounts.calls == [('id-1', False), ('id-1', True)]
    asyncio.run(run())
    assert len(calls) == 2


def test_stream_passes_through_sse_and_final_usage(monkeypatch):
    payload = (b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
               b'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":4}}\n\n'
               b'data: [DONE]\n\n')
    install_transport(monkeypatch, lambda request: httpx.Response(200, content=payload,
                       headers={'content-type':'text/event-stream'}))
    async def run():
        response = await gateway.forward_dumate({'model':'m','messages':[], 'stream':True}, Accounts(), 'id-1')
        assert b''.join([part async for part in response.body_iterator]) == payload
    asyncio.run(run())


def test_catalog_rejects_invalid_payload(monkeypatch):
    install_transport(monkeypatch, lambda request: httpx.Response(200, json={'models':None}))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(gateway.models_for_account(Accounts(), 'id-1'))
    assert exc.value.status_code == 502
