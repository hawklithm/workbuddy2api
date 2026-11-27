import asyncio
import json
import threading
from types import SimpleNamespace

import httpx
import pytest

from codebuddy_proxy import trae_gateway as gateway
from codebuddy_proxy.model_routing import ModelRouting


@pytest.mark.parametrize('payload,code,reason', [
    ({'code': 4029, 'message': '账号迁移中'}, 4029, '账号迁移中'),
    ({'code': '4029', 'msg': '账号迁移中'}, '4029', '账号迁移中'),
    ({'error_code': 4029, 'error_msg': '账号迁移中'}, 4029, '账号迁移中'),
    ({'error': {'code': '4029', 'message': '账号迁移中'}}, '4029', '账号迁移中'),
    ({'code': 4008}, 4008, 'premium usage limit'),
    ({'code': 4029, 'message': '  ', 'msg': '账号迁移中'}, 4029, '账号迁移中'),
    ({'code': 4029, 'message': {'token': 'private'}}, 4029, 'did not provide an error reason'),
    ({'message': '服务暂不可用'}, None, '服务暂不可用'),
    ({'code': False}, None, 'did not provide an error reason'),
])
def test_error_details_and_fallbacks(payload, code, reason):
    error = gateway.Converter('m').event('error', payload)[0]['error']
    assert error['code'] == code
    assert reason in error['message']
    if code is not None:
        assert f'({code})' in error['message']
    assert 'private' not in str(error)


@pytest.mark.parametrize('protocol', ['openai', 'responses', 'anthropic'])
@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('status,code', [(200, 4029), (200, '4008'), (403, '4029')])
def test_routed_errors_keep_details_across_protocols(tmp_path, monkeypatch, protocol, stream, status, code):
    import codebuddy_proxy.__main__ as proxy
    from fastapi.responses import JSONResponse

    ModelRouting(tmp_path).set('m', {'provider': 'trae', 'account_id': 't'})
    accounts = SimpleNamespace(lock=threading.RLock(), _records=lambda: [{'id': 't'}])
    state = SimpleNamespace(account_runtime=SimpleNamespace(
        store=SimpleNamespace(root=tmp_path), trae_accounts=accounts))
    reason = '账号迁移中，AI 服务暂时不可用，请稍后重试' if str(code) == '4029' else '今日额度已用完，将于明日恢复'
    payload = {'code': code, 'message': reason, 'token': 'private-token'}
    responses = []
    clients = []
    real_client = httpx.AsyncClient

    def send(request):
        content = ('event: error\ndata: ' + json.dumps(payload, ensure_ascii=False) + '\n\n').encode()
        response = (httpx.Response(status, content=content) if status == 200
                    else httpx.Response(status, json={'error': payload}))
        responses.append(response)
        return response

    def client(**kwargs):
        value = real_client(transport=httpx.MockTransport(send), **kwargs)
        clients.append(value)
        return value

    monkeypatch.setattr(gateway, 'load_account', lambda *args: ('user', 'jwt', 'device', 'machine'))
    monkeypatch.setattr(gateway.httpx, 'AsyncClient', client)

    async def run():
        token = proxy._request_state.set(state)
        try:
            response = await proxy.route_model_chat(
                {'model': 'm', 'messages': [], 'stream': stream}, protocol, original={'model': 'm'})
            if isinstance(response, JSONResponse):
                expected_status = status if status != 200 else (429 if str(code) == '4008' else 502)
                assert response.status_code == expected_status
                error = json.loads(response.body)['error']
                assert error['code'] == code
            else:
                text = ''.join([part async for part in response.body_iterator])
                frames = [json.loads(line[5:]) for line in text.splitlines()
                          if line.startswith('data:') and line[5:].strip() != '[DONE]']
                if protocol == 'responses':
                    error = next(frame['response']['error'] for frame in frames
                                 if frame.get('type') == 'response.failed')
                    assert error['code'] == str(code)
                    assert 'event: response.completed' not in text
                else:
                    error = next(frame['error'] for frame in frames if 'error' in frame)
                    assert error['code'] == code
                    assert 'event: message_stop' not in text
            assert reason in error['message']
            assert f'({code})' in error['message']
            assert 'private-token' not in str(error)
            assert all(item.is_closed for item in responses + clients)
        finally:
            proxy._request_state.reset(token)

    asyncio.run(run())


@pytest.mark.parametrize('status,payload', [
    (429, {'error_code': 4008, 'error_msg': '每日使用额度已耗尽'}),
    (503, {'code': 4029, 'message': '账号迁移中'}),
    (503, ['unexpected shape']),
    (503, '<html>private-token</html>'),
])
def test_http_error_details_and_unstructured_fallback(monkeypatch, status, payload):
    from fastapi.responses import JSONResponse

    real_client = httpx.AsyncClient
    def send(request):
        return (httpx.Response(status, text=payload) if isinstance(payload, str)
                else httpx.Response(status, json=payload))
    monkeypatch.setattr(gateway, 'load_account', lambda *args: ('user', 'jwt', 'device', 'machine'))
    monkeypatch.setattr(gateway.httpx, 'AsyncClient', lambda **kwargs: real_client(
        transport=httpx.MockTransport(send), **kwargs))

    async def run():
        response = await gateway.forward_trae({'model': 'm', 'messages': []}, object())
        assert isinstance(response, JSONResponse)
        assert response.status_code == (429 if status == 429 else 502)
        error = json.loads(response.body)['error']
        if isinstance(payload, dict):
            assert error['code'] == payload.get('code', payload.get('error_code'))
            assert payload.get('message', payload.get('error_msg')) in error['message']
        else:
            assert error['code'] == status
            assert f'({status})' in error['message']
            assert 'private-token' not in error['message']

    asyncio.run(run())
