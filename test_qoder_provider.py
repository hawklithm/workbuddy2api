"""Offline Qoder account, scheduling, signing and gateway contracts."""
import asyncio
import base64
import hashlib
import json
from datetime import datetime
from types import SimpleNamespace
from threading import RLock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from cryptography.hazmat.primitives import serialization, padding
from cryptography.hazmat.primitives.asymmetric import rsa, padding as rsa_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from codebuddy_proxy import qoder_control as control, qoder_protocol as protocol
from codebuddy_proxy.qoder_accounts import QoderAccounts
from codebuddy_proxy.admin_api import create_admin_router
from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json


def accounts(root, region='global'):
    manager = QoderAccounts(root, region)
    _atomic_json(manager.path, {'machine_id': 'machine', 'accounts': [
        {'id': 'a', 'uid': 'uid', 'nickname': 'Qoder test', 'token': 'dt-private', 'refresh_token': 'drt-private'}]})
    return manager


@pytest.fixture(autouse=True)
def offline_identity(monkeypatch):
    async def headers(*a):
        return {'Authorization': 'Bearer dt-private'}
    monkeypatch.setattr(control, 'headers', headers)
    protocol.SESSIONS.clear()
    protocol.BUSINESS.clear()


@pytest.mark.parametrize('payload,status,remaining', [
    ({'userQuota': {'total': 10, 'used': 3, 'remaining': 7}, 'addOnQuota': {'total': 20, 'used': 5, 'remaining': 15}}, 'ok', 22),
    ({'userQuota': {'total': 0, 'used': 0, 'remaining': 0}}, 'partial', 0),
    ({'userQuota': {'total': None, 'used': 0, 'remaining': 0}}, None, None),
    ({'message': 'unknown'}, None, None),
])
def test_quota_never_fabricates_zero(payload, status, remaining):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload))) as client:
            if status:
                result = await control.quota({'uid': 'u'}, client, 'global')
                assert result['status'] == status and result['remaining'] == remaining
            else:
                with pytest.raises(ValueError):
                    await control.quota({'uid': 'u'}, client, 'global')
    asyncio.run(run())


@pytest.mark.parametrize('reply,status,code', [
    ({'status': 'CLAIMED', 'benefit': {'amount': 100}}, 'checked', None),
    ({'status': 'BLOCKED', 'failureCode': 'SAME_PERSON_ALREADY_CLAIMED'}, 'blocked', 'SAME_PERSON_ALREADY_CLAIMED'),
    ({'status': 'FAILED', 'failureCode': 'TASK_NOT_COMPLETED'}, 'pending', 'TASK_NOT_COMPLETED'),
    ({'replayed': True}, 'checked', None),
])
def test_claim_states_and_amount(reply, status, code):
    async def run():
        methods = []
        def handle(request):
            methods.append(request.method)
            if request.method == 'GET':
                return httpx.Response(200, json={'campaigns': [{'campaignKey': 'daily', 'campaignId': 'x/1',
                    'claimStatus': 'CLAIMABLE', 'benefit': {'kind': 'CREDITS'}}]})
            assert request.url.raw_path.endswith(b'x%2F1/claim')
            return httpx.Response(200, json=reply)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            result = await control.checkin({'uid': 'u'}, client, 'global', claim=True)
        assert methods == ['GET', 'POST'] and result['status'] == status
        assert result.get('code') == code
        if reply.get('benefit'):
            assert result['earned'] == 100
    asyncio.run(run())


def test_no_daily_benefit_does_not_claim():
    async def run():
        def handle(request):
            assert request.method == 'GET'
            return httpx.Response(200, json={'campaigns': [{'campaignKey': 'old-promo', 'claimStatus': 'CLAIMED', 'actionType': 'VIEW_DETAILS'}]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            result = await control.checkin({'uid': 'u'}, client, 'global', True)
        assert result['status'] == 'unavailable' and result['earned'] == 0
    asyncio.run(run())


def test_401_refresh_once_persisted_and_logs_redacted(tmp_path, monkeypatch):
    manager = accounts(tmp_path)
    seen = []
    def handle(request):
        seen.append(request.url.path)
        if request.url.path.endswith('/refresh'):
            return httpx.Response(200, json={'token': 'dt-new', 'refresh_token': 'drt-new', 'expires_in': 3600000})
        count = seen.count(request.url.path)
        return httpx.Response(401, json={'message': 'expired dt-private'}) if count == 1 else httpx.Response(200, json={'campaigns': []})
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **k: original(transport=httpx.MockTransport(handle), **k))
    async def run():
        result = await manager.checkin('a')
        assert result['status'] == 'unavailable'
        current = await manager.get('a')
        assert current['token'] == 'dt-new' and current['expires_at'] > current['last_refresh_at']
        view = await QoderAccounts(tmp_path, 'global').snapshot()
        assert view['accounts'][0]['checkin']['status'] == 'unavailable'
        assert 'dt-private' not in json.dumps(view) and 'dt-new' not in json.dumps(view)
    asyncio.run(run())
    assert len(seen) == 3


def test_errors_preserve_code_without_secrets(tmp_path, monkeypatch):
    manager = accounts(tmp_path)
    original = httpx.AsyncClient
    transport = httpx.MockTransport(lambda r: httpx.Response(403, json={'code': 'RISK_BLOCKED', 'message': 'denied dt-private drt-private'}))
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **k: original(transport=transport, **k))
    async def run():
        result = await manager.checkin('a')
        assert result['status'] == 'error' and result['http_status'] == 403 and result['code'] == 'RISK_BLOCKED'
        assert 'dt-private' not in json.dumps(await manager.snapshot())
        assert 'drt-private' not in json.dumps(await manager.snapshot())
    asyncio.run(run())


def test_scheduling_optin_restart_retry_and_reset(tmp_path, monkeypatch):
    manager = accounts(tmp_path)
    calls = []
    replies = ['error', 'checked']
    async def claim(account_id, claim=False):
        assert claim
        calls.append(account_id)
        return {'status': replies.pop(0) if replies else 'checked'}
    monkeypatch.setattr(manager, 'checkin', claim)
    def at(hour, minute=0):
        return datetime(2026, 11, 29, hour, minute, tzinfo=control.ZONE).timestamp()
    async def run():
        await manager.settings({'keepalive_enabled': False})
        await manager.run_pending(at(10, 5))
        assert not calls
        await manager.settings({'auto_checkin_enabled': True})
        await manager.run_pending(at(10, 4))
        assert not calls
        await manager.run_pending(at(10, 5))
        await manager.run_pending(at(10, 6))
        assert len(calls) == 1
        await manager.run_pending(at(10, 10))
        assert len(calls) == 2
        reloaded = QoderAccounts(tmp_path, 'global')
        monkeypatch.setattr(reloaded, 'checkin', claim)
        await reloaded.run_pending(at(12))
        assert len(calls) == 2
        await reloaded.run_pending(at(21))
        assert len(calls) == 3
        await reloaded.settings({'auto_checkin_enabled': False})
        await reloaded.run_pending(at(23))
        assert len(calls) == 3
    asyncio.run(run())


def test_cosysession_encryption_signature_and_cache(monkeypatch):
    private = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    monkeypatch.setattr(protocol, 'PUBLIC_KEY', private.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    account = {'uid': 'u', 'token': 'private', 'refresh_token': 'refresh', 'nickname': 'test'}
    session = protocol.session(account, 'cn')
    assert session is protocol.session(account, 'cn')
    assert session is not protocol.session(account, 'global')
    assert session is not protocol.session({**account, 'token': 'new'}, 'cn')
    key = private.decrypt(base64.b64decode(session.key), rsa_padding.PKCS1v15())
    decryptor = Cipher(algorithms.AES(key), modes.CBC(key)).decryptor()
    plain = decryptor.update(base64.b64decode(session.info)) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    identity = json.loads(unpadder.update(plain) + unpadder.finalize())
    assert identity['security_oauth_token'] == 'private' and identity['uid'] == 'u'
    headers = session.headers('BODY', protocol.CHAT_PATH, 'm')
    _, payload, signature = headers['authorization'].split('.')
    assert signature == hashlib.md5('\n'.join([payload, session.key, headers['cosy-date'], 'BODY', protocol.CHAT_PATH[5:]]).encode()).hexdigest()


def test_business_stability_and_context_isolation():
    a = {'uid': 'u'}
    body = {'session_id': 's', 'messages': [{'role': 'system', 'content': 'client instructions'}, {'role': 'user', 'content': 'hello'}]}
    first = protocol.chat_body(body, {'key': 'm'}, a, 'cn')
    second = protocol.chat_body({**body, 'messages': body['messages'] + [{'role': 'user', 'content': 'next'}]}, {'key': 'm'}, a, 'cn')
    assert first['business'] == second['business'] and first['request_id'] != second['request_id']
    assert first['business'] != protocol.chat_body(body, {'key': 'm'}, a, 'global')['business']
    assert first['messages'] == body['messages']
    assert protocol.chat_body(body, {'key': 'm', 'max_input_tokens': None}, a, 'cn')['model_config']['max_input_tokens'] == 128000
    assert protocol.encode(b'{}') != base64.b64encode(b'{}').decode()


@pytest.mark.parametrize('protocol_name', ['openai', 'responses', 'anthropic'])
def test_routed_qoder_three_protocols_and_usage(tmp_path, monkeypatch, protocol_name):
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.qoder_gateway as gateway
    import codebuddy_proxy.model_routing as routing
    from codebuddy_proxy.model_routing import ModelRouting
    manager = SimpleNamespace(_lock=RLock(), store=SimpleNamespace(root=tmp_path, list_accounts=lambda: []),
                              qoder_global_accounts=accounts(tmp_path))
    ModelRouting(tmp_path).set('public', {'provider': 'qoder-global', 'account_id': 'a'})
    async def models(*a, **k):
        return {'data': [{'id': 'public', 'key': 'public'}]}
    monkeypatch.setattr(gateway, 'models_for_account', models)
    original = httpx.AsyncClient
    def handle(request):
        assert request.url.path == protocol.CHAT_PATH
        data = [
            {'choices': [{'delta': {'content': 'hello'}, 'finish_reason': None}]},
            {'choices': [{'delta': {}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 3, 'completion_tokens': 1, 'total_tokens': 4}},
        ]
        text = ''.join('data: ' + json.dumps({'body': json.dumps(chunk), 'statusCodeValue': 200}) + '\n\n' for chunk in data)
        return httpx.Response(200, content=text + 'data: {"body":"[DONE]"}\n\n')
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **k: original(transport=httpx.MockTransport(handle), **k))
    state = SimpleNamespace(account_runtime=manager, inbound_headers={'x-session-id': 'header-session'}, write_log=lambda *a, **k: None)
    async def run():
        token = proxy._request_state.set(state)
        try:
            response = await proxy.route_model_chat({'model': 'public', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': True}, protocol_name,
                                                   original={'model': 'public'})
            text = ''.join([part async for part in response.body_iterator])
            assert 'hello' in text
            assert ('response.completed' in text if protocol_name == 'responses' else 'message_stop' in text if protocol_name == 'anthropic' else '[DONE]' in text)
        finally:
            proxy._request_state.reset(token)
    asyncio.run(run())


def test_qoder_admin_settings_credits_and_default_require_write_marker(tmp_path, monkeypatch):
    qoder = accounts(tmp_path)
    manager = SimpleNamespace(_lock=RLock(), store=SimpleNamespace(root=tmp_path), qoder_global_accounts=qoder)
    app = FastAPI();app.include_router(create_admin_router(lambda: manager))
    async def quota(*a):
        return {'status': 'ok', 'remaining': 100, 'checked_at': 1}
    monkeypatch.setattr(control, 'quota', quota)
    with TestClient(app, client=('127.0.0.1', 1), base_url='http://localhost') as client:
        base = '/admin/api/qoder-global'
        assert client.patch(base + '/settings', json={'auto_checkin_enabled': True}).status_code == 403
        assert client.patch(base + '/settings', json={'auto_checkin_enabled': True}, headers={'X-Account-Manager': '1'}).json()['auto_checkin_enabled']
        assert client.get(base + '/accounts/a/credits').json()['remaining'] == 100
        assert client.post(base + '/accounts/a/active', headers={'X-Account-Manager': '1'}).status_code == 200
        view = client.get(base + '/accounts').json()
        assert view['active_account_id'] == 'a' and view['accounts'][0]['credits']['remaining'] == 100
        assert 'dt-private' not in json.dumps(view)


def test_queued_stream_and_business_errors_are_not_quota():
    from codebuddy_proxy.model_failover import error_outcome
    from codebuddy_proxy.qoder_gateway import rejection
    account = {'token': 'private', 'uid': 'u'}
    chunk = protocol.unwrap('data: ' + json.dumps({'statusCodeValue': 403, 'body': json.dumps({'code': '10605', 'message': 'queued'})}))
    response = rejection(403, chunk, account)
    error = json.loads(response.body)['error']
    assert response.status_code == 429 and error['code'] == '10605'
    assert error_outcome(error, 'qoder-global') == 'temporary'
    chunk = protocol.unwrap('data: ' + json.dumps({'success': False, 'msgCode': 500, 'message': 'failed'}))
    response = rejection(chunk['error']['transport_status'], chunk, account)
    assert response.status_code == 502 and json.loads(response.body)['error']['code'] == '500'


def test_qoder_models_are_real_candidates_with_scoped_mapping(tmp_path, monkeypatch):
    import codebuddy_proxy.qoder_gateway as gateway
    from codebuddy_proxy.model_routing import list_candidates, add_loomy_default
    from codebuddy_proxy.model_mappings import ModelMappings
    global_accounts = accounts(tmp_path)
    cn_accounts = accounts(tmp_path, 'cn')
    manager = SimpleNamespace(_lock=RLock(), store=SimpleNamespace(root=tmp_path, list_accounts=lambda: []),
                              qoder_global_accounts=global_accounts, qoder_accounts=cn_accounts)
    ModelMappings(tmp_path).set('qoder-global', 'raw', 'renamed')
    async def models(*a, **k):
        return {'data': [{'id': 'raw', 'display_name': 'Real catalog model'}]}
    monkeypatch.setattr(gateway, 'models_for_account', models)
    async def run():
        default = await add_loomy_default(manager, {})
        assert default == {'qoder-cn': 'a', 'qoder-global': 'a'}
        result, failed = await list_candidates(None, manager, defaults=default)
        assert failed == 0
        assert result['raw'][0]['provider'] == 'qoder-cn'
        assert result['renamed'][0]['provider'] == 'qoder-global'
        assert result['renamed'][0]['upstream_model'] == 'raw'
    asyncio.run(run())


def test_refresh_cannot_overwrite_a_new_login(tmp_path):
    from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
    manager = accounts(tmp_path)
    async def run():
        old = await manager.get('a')
        await manager._save_account({**old, 'token': 'dt-new-login'})
        with pytest.raises(AccountManagerError):
            await manager._save_account({**old, 'token': 'dt-late-refresh'}, old['token'])
        assert (await manager.get('a'))['token'] == 'dt-new-login'
        await manager.settings({'keepalive_enabled': False})
        await manager.start()
        await asyncio.sleep(0)
        await manager.close()
        assert manager.task is None
    asyncio.run(run())


def test_forced_catalog_refresh_retries_once_after_401(tmp_path, monkeypatch):
    import codebuddy_proxy.qoder_gateway as gateway
    manager = accounts(tmp_path)
    original = httpx.AsyncClient
    paths = []
    def handle(request):
        paths.append(request.url.path)
        if request.method == 'POST':
            return httpx.Response(200, json={'token': 'dt-new', 'refresh_token': 'drt-new'})
        if paths.count(protocol.MODELS_PATH) == 1:
            return httpx.Response(401, json={'message': 'expired'})
        return httpx.Response(200, json={'chat': [{'key': 'm'}]})
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **k: original(transport=httpx.MockTransport(handle), **k))
    async def run():
        result = await gateway.models_for_account(manager, 'a', refresh=True)
        assert result['data'][0]['id'] == 'm'
        assert (await manager.get('a'))['token'] == 'dt-new'
    asyncio.run(run())
    assert len(paths) == 3


def test_confirmed_claim_refreshes_credits_without_overwriting_claim_result(tmp_path, monkeypatch):
    manager = accounts(tmp_path)
    async def claim(*a, **k):
        return {'status': 'checked', 'message': 'confirmed', 'checked_at': 10}
    async def balance(*a, **k):
        raise ValueError('quota temporarily unavailable')
    monkeypatch.setattr(control, 'checkin', claim)
    monkeypatch.setattr(control, 'quota', balance)
    async def run():
        assert (await manager.checkin('a', claim=True))['status'] == 'checked'
        view = await manager.snapshot()
        assert view['accounts'][0]['checkin']['status'] == 'checked'
        assert view['accounts'][0]['credits']['status'] == 'error'
    asyncio.run(run())


def test_large_rejection_body_is_bounded_and_preserves_http_status():
    from codebuddy_proxy.qoder_gateway import error_text, rejection
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'x' * 20000
            pytest.fail('Do not continue consuming an oversized rejection')
    async def run():
        response = httpx.Response(429, stream=Body())
        text = await error_text(response)
        assert len(text) == 8192
        result = rejection(response.status_code, text, {'token': 'secret'})
        assert result.status_code == 429
        await response.aclose()
    asyncio.run(run())
