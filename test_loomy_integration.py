import asyncio
import json
from threading import RLock
from types import SimpleNamespace

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from codebuddy_proxy import loomy_protocol as p
from codebuddy_proxy.loomy_accounts import LoomyAccounts
from codebuddy_proxy.admin_api import create_admin_router


def test_signature_matches_desktop():
    body, headers = p.signed_request('/login/phone/checkCode', {'base': {}, 'param': {'phone': '13800138000'}},
        {'ACCESS_KEY_ID': 'test-id', 'ACCESS_KEY_SECRET': 'test-secret'}, date='Thu, 26 Nov 2026 00:00:00 GMT',
        nonce='00000000-0000-4000-8000-000000000000')
    assert body == b'{"base":{},"param":{"phone":"13800138000"}}'
    assert headers['Authorization'] == 'account test-id:A4weWZwOjp31OqimmNtpyxsDoBY='


def test_sms_protocol_and_auth_headers(monkeypatch):
    for key, value in {'ACCESS_KEY_ID': 'id', 'ACCESS_KEY_SECRET': 'secret', 'APP_ID': 'app'}.items():
        monkeypatch.setenv('LOOMY_XFYUN_' + key, value)
    seen = []
    def handle(request):
        seen.append(request)
        data = {'msgid': 'm1'} if request.url.path.endswith('sendMsgCode') else {'session': 'private', 'userid': 'u1'}
        return httpx.Response(200, json={'code': '000000', 'data': data})
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            msgid = await p.send_sms(client, '13800138000')
            account = await p.login_sms(client, '13800138000', '123456', msgid)
        assert account['uid'] == 'u1'
        assert json.loads(seen[1].content)['param']['expire'] == 1209600
        assert seen[0].headers['authorization'].startswith('account id:')
        assert p.model_headers('private')['token'] == 'private'
    asyncio.run(run())


def test_login_isolated_and_unknown_checkin(tmp_path, monkeypatch):
    async def send(client, phone): return 'msg'
    async def login(client, phone, code, msgid): return {'uid': 'uid1', 'session': 'private', 'phone': phone}
    async def init(client, token): return {}
    async def records(client, token): return {'code': '000000', 'data': {}}
    monkeypatch.setattr(p, 'send_sms', send)
    monkeypatch.setattr(p, 'login_sms', login)
    monkeypatch.setattr(p, 'first_login', init)
    monkeypatch.setattr(p, 'records', records)
    async def run():
        accounts = LoomyAccounts(tmp_path)
        job = await accounts.send_sms('13800138000')
        result = await accounts.login(job['job_id'], '123456')
        snapshot = await accounts.snapshot()
        assert 'private' not in str(snapshot) and '13800138000' not in str(snapshot)
        assert (await accounts.checkin_status(result['account_id']))['status'] == 'unknown'
        await accounts.delete(result['account_id'])
        assert (await accounts.snapshot())['accounts'] == []
    asyncio.run(run())


def test_admin_write_guards(tmp_path):
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), _lock=RLock())
    app = FastAPI()
    app.include_router(create_admin_router(lambda: manager))
    with TestClient(app, client=('127.0.0.1', 12345), base_url='http://localhost') as client:
        assert client.get('/admin/api/loomy/accounts').json() == {'accounts': []}
        assert client.post('/admin/api/loomy/sms', json={'phone': '13800138000'}).status_code == 403
        assert client.post('/admin/api/loomy/login', headers={'X-Account-Manager': '1'}, json={'code':'1'}).status_code == 400



def test_gateway_models_and_chat_do_not_expose_session(tmp_path, monkeypatch):
    from codebuddy_proxy import loomy_gateway as gateway
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), _lock=RLock())
    store = LoomyAccounts(tmp_path)
    _atomic_json(store.path, [{'id': 'a1', 'uid': 'u1', 'phone': '13800138000', 'session': 'private'}])
    manager.loomy_accounts = store
    calls = []
    def handle(req):
        calls.append(req)
        assert req.headers['token'] == 'private'
        if req.url.path.endswith('/models'):
            return httpx.Response(200, json={'object': 'list', 'data': [{'id': 'spark-x'}]})
        assert req.headers['authorization'] == 'Bearer private'
        assert req.headers['traceparent'].startswith('00-')
        if json.loads(req.content).get('stream'):
            return httpx.Response(200, content=b'data: {"choices":[]}\n\ndata: [DONE]\n\n', headers={'content-type': 'text/event-stream'})
        return httpx.Response(200, json={'choices': [{'message': {'content': 'ok'}}]})
    original = httpx.AsyncClient
    monkeypatch.setattr(gateway.httpx, 'AsyncClient', lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs))
    app = FastAPI()
    app.state.trae_get_account_manager = lambda: manager
    async def parse(request): return await request.json()
    app.state.trae_parse_request_body = parse
    app.include_router(gateway.router)
    with TestClient(app) as client:
        response = client.get('/loomy/v1/models')
        assert response.json()['data'][0]['id'] == 'spark-x'
        response = client.post('/loomy/v1/chat/completions', json={'model': 'spark-x', 'messages': []})
        assert response.json()['choices'][0]['message']['content'] == 'ok'
        response = client.post('/loomy/v1/chat/completions', json={'model': 'spark-x', 'messages': [], 'stream': True})
        assert 'data: [DONE]' in response.text and 'private' not in response.text
    assert len(calls) == 3


def test_read_encrypted_client_config(tmp_path, monkeypatch):
    import base64
    import hashlib
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt, iv = bytes(range(16)), bytes(range(12))
    key = hashlib.scrypt(b'loomy::env::3f9c1d2a7b6e4f08::local-obfuscation::v1', salt=salt, n=16384, r=8, p=1, dklen=32)
    encrypted = AESGCM(key).encrypt(iv, b'VITE_XFYUN_ACCESS_KEY_ID=id\nVITE_XFYUN_ACCESS_KEY_SECRET=secret\nVITE_XFYUN_APP_ID=app\n', None)
    path = tmp_path / '.env.prod'
    path.write_text('LOOMYENC1:' + base64.b64encode(salt + iv + encrypted[-16:] + encrypted[:-16]).decode(), encoding='utf-8')
    monkeypatch.setenv('LOOMY_ENV_PATH', str(path))
    for key in ('ACCESS_KEY_ID', 'ACCESS_KEY_SECRET', 'APP_ID'):
        monkeypatch.delenv('LOOMY_XFYUN_' + key, raising=False)
    assert p.account_config() == {'ACCESS_KEY_ID': 'id', 'ACCESS_KEY_SECRET': 'secret', 'APP_ID': 'app'}
    monkeypatch.setenv('LOOMY_XFYUN_APP_ID', 'override')
    assert p.account_config()['APP_ID'] == 'override'


def test_bundled_config_and_partial_override(tmp_path, monkeypatch):
    monkeypatch.delenv('LOOMY_ENV_PATH', raising=False)
    for key in ('ACCESS_KEY_ID', 'ACCESS_KEY_SECRET', 'APP_ID'):
        monkeypatch.delenv('LOOMY_XFYUN_' + key, raising=False)
    bundled = p.account_config()
    assert all(bundled.values())
    path = tmp_path / '.env'
    path.write_text('LOOMY_XFYUN_APP_ID=custom\n', encoding='utf-8')
    monkeypatch.setenv('LOOMY_ENV_PATH', str(path))
    config = p.account_config()
    assert config['APP_ID'] == 'custom'
    assert config['ACCESS_KEY_ID'] == bundled['ACCESS_KEY_ID']
    assert config['ACCESS_KEY_SECRET'] == bundled['ACCESS_KEY_SECRET']


def test_relogin_does_not_replace_a_different_account(tmp_path, monkeypatch):
    import pytest
    from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
    async def send(client, phone): return 'msg'
    async def login(client, phone, code, msgid): return {'uid': 'other', 'session': 'other-secret', 'phone': phone}
    monkeypatch.setattr(p, 'send_sms', send)
    monkeypatch.setattr(p, 'login_sms', login)
    async def run():
        from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
        accounts = LoomyAccounts(tmp_path)
        _atomic_json(accounts.path, [{'id':'id1','uid':'original','session':'original-secret','phone':'13800138000'}])
        job = await accounts.send_sms('13800138000', 'id1')
        with pytest.raises(AccountManagerError):
            await accounts.login(job['job_id'], '123456')
        assert accounts._load()[0]['session'] == 'original-secret'
    asyncio.run(run())


def test_loomy_credits_and_checkin_receipt(tmp_path, monkeypatch):
    import pytest
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
    from codebuddy_proxy.loomy_accounts import LoomyAccounts
    store = LoomyAccounts(tmp_path)
    _atomic_json(store.path, [{'id':'a','uid':'u','phone':'13800138000','session':'private'}])
    calls = []
    async def records(client, token):
        assert token == 'private'
        return {'code':'000000', 'data':{'balance':14000, 'dailyBalance':4804, 'availableBalance':18804, 'list':[{'secret':'do not expose'}]}}
    async def login_init(client, token):
        calls.append(token)
        return {'code':'000000','data':{'alreadyProcessed':True, 'dailyCycleDate':'2026-11-26', 'dailyQuota':5000}}
    monkeypatch.setattr(p, 'records', records); monkeypatch.setattr(p, 'first_login', login_init)
    async def run():
        credits = await store.credits('a')
        assert credits['remaining'] == 18804
        assert [entry['remaining'] for entry in credits['packages']] == [14000,4804]
        assert 'private' not in str(credits) and 'do not expose' not in str(credits)
        receipt = await store.checkin('a')
        assert calls == ['private'] and receipt['status'] == 'unknown' and receipt['cycle_date'] == '2026-11-26'
        assert (await store.checkin_status('a')) == receipt
        async def bad_init(client, token): return {'code':'000000','data':{'alreadyProcessed':True}}
        monkeypatch.setattr(p, 'first_login', bad_init)
        assert (await store.checkin('a'))['status'] == 'unknown'
        async def bad_records(client, token): return {'code':'000000','data':{'balance':False,'dailyBalance':0}}
        monkeypatch.setattr(p, 'records', bad_records)
        with pytest.raises(AccountManagerError): await store.credits('a')
    asyncio.run(run())


def test_loomy_checkin_post_requires_write_header(tmp_path):
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    store = LoomyAccounts(tmp_path)
    _atomic_json(store.path, [{'id':'a','uid':'u','phone':'13800138000','session':'private'}])
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), _lock=RLock(), loomy_accounts=store)
    app = FastAPI(); app.include_router(create_admin_router(lambda: manager))
    with TestClient(app, client=('127.0.0.1',12345), base_url='http://localhost') as client:
        assert client.post('/admin/api/loomy/accounts/a/checkin').status_code == 403


def test_loomy_models_account_selection_and_invalid_payload(tmp_path, monkeypatch):
    from codebuddy_proxy import loomy_gateway as gateway
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    store = LoomyAccounts(tmp_path)
    _atomic_json(store.path, [
        {'id':'a','uid':'u1','phone':'13800138000','session':'token-a'},
        {'id':'b','uid':'u2','phone':'13900139000','session':'token-b'},
    ])
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), _lock=RLock(), loomy_accounts=store)
    seen = []
    def handle(req):
        seen.append(req.headers['token'])
        if req.headers['token'] == 'token-b': return httpx.Response(200, json={'code':'100002','desc':'expired'})
        return httpx.Response(200, json={'object':'list','data':[{'id':'model-a','name':'Model A'}]})
    original = httpx.AsyncClient
    monkeypatch.setattr(gateway.httpx, 'AsyncClient', lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs))
    app=FastAPI(); app.state.trae_get_account_manager=lambda: manager; app.include_router(gateway.router)
    with TestClient(app) as client:
        assert client.get('/loomy/v1/models').status_code == 409
        response = client.get('/loomy/v1/models', headers={'X-Loomy-Account-Id':'a'})
        assert response.json()['data'][0]['id'] == 'model-a'
        response = client.get('/loomy/v1/models', headers={'X-Loomy-Account-Id':'b'})
        assert response.status_code == 502 and 'token-b' not in response.text
    assert seen == ['token-a', 'token-b']
