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


def _stub_login_window(monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setattr('codebuddy_proxy.loomy_accounts.sandbox_browser.available', lambda: True)
    monkeypatch.setattr(LoomyAccounts, '_open_verification', AsyncMock(return_value=True))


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


def test_v2_login_verification_and_credential_isolation(tmp_path, monkeypatch):
    _stub_login_window(monkeypatch)
    import time
    async def workspace(client, path, body=None, *, token=None):
        if path == 'auth/team-identity': return {'currentTeamId':'','isInternal':False,'teams':[]}
        if path == 'auth/sms-challenges': return {'challengeId':'c1','claimToken':'secret','expiresAt':(time.time()+180)*1000,'verificationUrl':'https://loomy.xunfei.cn/api/workspace/auth/sms-verification#challengeId=c1&pageToken=page'}
        if path.endswith('/status'): return {'status':'verified'}
        if path == 'auth/sms-code': return {'messageId':'m1'}
        if path == 'auth/login':
            client.cookies.set('loomy_web_session','cookie-secret')
            return {'userId':'uid1'}
        if path == 'auth/model-session': return {'userId':'uid1','session':'private','expiresAt':(time.time()+3600)*1000,'baseUrl':p.API_URL}
        if path == 'auth/points-summary': return {'permanent':1,'daily':2,'dailyCheckIn':{'status':'available','businessDate':'2026-12-07'}}
        raise AssertionError(path)
    monkeypatch.setattr(p,'workspace',workspace)
    async def run():
        accounts=LoomyAccounts(tmp_path)
        job=await accounts.send_sms('13800138000')
        assert (await accounts.verify_sms(job['job_id']))['status']=='sent'
        result=await accounts.login(job['job_id'],'123456')
        assert result['initialized'] is False
        snapshot=await accounts.snapshot()
        assert 'private' not in str(snapshot) and 'cookie-secret' not in str(snapshot)
        assert (await accounts.checkin_status(result['account_id']))['status']=='available'
        await accounts.delete(result['account_id'])
        assert (await accounts.snapshot())['accounts']==[]
    asyncio.run(run())


def test_admin_write_guards(tmp_path, monkeypatch):
    monkeypatch.setattr('codebuddy_proxy.loomy_sandbox_browser.available', lambda: False)
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), _lock=RLock())
    app = FastAPI()
    app.include_router(create_admin_router(lambda: manager))
    with TestClient(app, client=('127.0.0.1', 12345), base_url='http://localhost') as client:
        snapshot = client.get('/admin/api/loomy/accounts').json()
        assert snapshot.pop('sandbox_available') is False
        assert snapshot == {'accounts': [], 'settings': {'auto_checkin_enabled': False}}
        blocked = client.post('/admin/api/loomy/accounts/a/device-evidence', headers={'X-Account-Manager': '1'})
        assert blocked.status_code == 503
        assert 'open_url' not in blocked.text and 'https://' not in blocked.text
        monkeypatch.setattr('codebuddy_proxy.loomy_sandbox_browser.available', lambda: True)
        missing = client.post('/admin/api/loomy/accounts/a/device-evidence', headers={'X-Account-Manager': '1'})
        assert missing.status_code == 404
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
        assert req.headers['x-loomy-client'] == 'loomy-desktop/2.0.0'
        assert req.headers['x-loomy-device-id'].startswith('desktop-')
        assert len(req.headers['chatid']) == 32 and len(req.headers['turnid']) == 32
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
    import time, pytest
    from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    async def workspace(client,path,body=None,*,token=None):
        if path == 'auth/team-identity': return {'currentTeamId':'','isInternal':False,'teams':[]}
        if path=='auth/login': client.cookies.set('loomy_web_session','cookie'); return {'userId':'other'}
        if path=='auth/model-session': return {'userId':'other','session':'other-secret','expiresAt':(time.time()+3600)*1000,'baseUrl':p.API_URL}
        raise AssertionError(path)
    monkeypatch.setattr(p,'workspace',workspace)
    async def run():
        accounts=LoomyAccounts(tmp_path)
        _atomic_json(accounts.path,[{'id':'id1','uid':'original','session':'original-secret','phone':'13800138000'}])
        client=httpx.AsyncClient()
        accounts.jobs['j']={'phone':'13800138000','target':'id1','expires':time.time()+30,'client':client,'msgid':'m'}
        with pytest.raises(AccountManagerError): await accounts.login('j','123456')
        assert accounts._load()[0]['session']=='original-secret'
        await client.aclose()
    asyncio.run(run())


def test_loomy_v2_credits_and_checkin_receipt(tmp_path, monkeypatch):
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    store=LoomyAccounts(tmp_path)
    _atomic_json(store.path,[{'id':'a','uid':'u','phone':'13800138000','session':'private'}])
    calls=[]
    async def workspace(client,path,body=None,*,token=None):
        if path == 'auth/team-identity': return {'currentTeamId':'','isInternal':False,'teams':[]}
        assert token=='private'
        calls.append(path)
        if path=='auth/points-summary': return {'permanent':14000,'daily':4804,'dailyCheckIn':{'status':'available','businessDate':'2026-11-26'}}
        if path=='points/daily-check-in': return {'dailyCheckIn':{'status':'claimed','businessDate':body['businessDate']}}
        raise AssertionError(path)
    monkeypatch.setattr(p,'workspace',workspace)
    async def run():
        assert (await store.credits('a'))['remaining']==18804
        assert (await store.checkin_status('a'))['status']=='available'
        assert (await store.checkin('a'))['status']=='claimed'
        assert calls.count('points/daily-check-in')==1
    asyncio.run(run())


def test_loomy_checkin_post_requires_write_header(tmp_path):
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    store = LoomyAccounts(tmp_path)
    _atomic_json(store.path, [{'id':'a','uid':'u','phone':'13800138000','session':'private'}])
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), _lock=RLock(), loomy_accounts=store)
    app = FastAPI(); app.include_router(create_admin_router(lambda: manager))
    with TestClient(app, client=('127.0.0.1',12345), base_url='http://localhost') as client:
        assert client.post('/admin/api/loomy/accounts/a/checkin').status_code == 403
        assert client.post('/admin/api/loomy/accounts/a/reward-verification', json={}).status_code == 403
        assert client.delete('/admin/api/loomy/accounts/a/reward-verification').status_code == 403


def test_reward_protocol_preserves_challenge_and_scopes_header():
    import pytest
    seen = []
    def handle(request):
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(409, json={'success':False, 'code':'FREE_REWARD_VERIFICATION_REQUIRED',
                'verificationId':'verify-123', 'captchaId':'captcha', 'expiresAt':9999999999999})
        return httpx.Response(200, json={'success':True, 'data':{}})
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            with pytest.raises(p.LoomyError) as error:
                await p.workspace(client, 'points/daily-check-in', {})
            assert error.value.challenge['verificationId'] == 'verify-123'
            await p.workspace(client, 'points/reward-verification/verify', {}, reward_verification='verify-123')
            await p.workspace(client, 'points/daily-check-in', {}, reward_verification='verify-123')
        assert 'X-Loomy-Reward-Verification' not in seen[1].headers
        assert seen[2].headers['X-Loomy-Reward-Verification'] == 'verify-123'
    asyncio.run(run())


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


def test_v2_refresh_is_single_flight_and_device_is_per_account(tmp_path, monkeypatch):
    import time
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    store = LoomyAccounts(tmp_path)
    _atomic_json(store.path, [
        {'id':'a','uid':'u1','phone':'13800138000','session':'old','website_cookie':'cookie1','expires_at':0},
        {'id':'b','uid':'u2','phone':'13900139000','session':'old2'},
    ])
    calls=[]
    async def workspace(client, path, body=None, *, token=None):
        if path == 'auth/team-identity': return {'currentTeamId':'','isInternal':False,'teams':[]}
        calls.append(path)
        await asyncio.sleep(.01)
        return {'userId':'u1','session':'refreshed','baseUrl':p.API_URL,'expiresAt':(time.time()+3600)*1000}
    monkeypatch.setattr(p, 'workspace', workspace)
    async def run():
        first, second = await asyncio.gather(store.get('a'),store.get('a'))
        other = await store.get('b')
        assert first['session']==second['session']=='refreshed'
        assert len(calls)==1
        assert first['device_id']==second['device_id'] and first['device_id']!=other['device_id']
        await store.invalidate_credential('a','old')
        assert store._load()[0]['expires_at']>0
        await store.invalidate_credential('a','refreshed')
        assert store._load()[0]['expires_at']==0
    asyncio.run(run())


def test_v2_captcha_pending_and_reward_verification(tmp_path, monkeypatch):
    _stub_login_window(monkeypatch)
    import time, pytest
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
    store=LoomyAccounts(tmp_path)
    _atomic_json(store.path,[{'id':'a','uid':'u','phone':'13800138000','session':'old'}])
    async def workspace(client,path,body=None,*,token=None):
        if path == 'auth/team-identity': return {'currentTeamId':'','isInternal':False,'teams':[]}
        if path=='auth/sms-challenges': return {'challengeId':'c','claimToken':'secret','expiresAt':(time.time()+60)*1000,'verificationUrl':'https://loomy.xunfei.cn/api/workspace/auth/sms-verification#challengeId=c&pageToken=p'}
        if path.endswith('/status'): return {'status':'pending'}
        if path=='auth/points-summary': return {'dailyCheckIn':{'status':'available','businessDate':'2026-12-07'}}
        if path=='points/daily-check-in': raise p.LoomyError('签到需要在 Loomy 客户端完成人机验证',409)
        raise AssertionError(path)
    monkeypatch.setattr(p,'workspace',workspace)
    async def run():
        job=await store.send_sms('13800138000')
        assert (await store.verify_sms(job['job_id']))['status']=='pending'
        with pytest.raises(AccountManagerError) as exc: await store.checkin('a')
        assert exc.value.status_code==409
        await store.jobs[job['job_id']]['client'].aclose()
    asyncio.run(run())


def test_v2_401_invalidates_only_used_credential_without_replay(tmp_path, monkeypatch):
    import pytest,time
    from fastapi import HTTPException
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    from codebuddy_proxy import loomy_gateway
    store=LoomyAccounts(tmp_path)
    _atomic_json(store.path,[{'id':'a','uid':'u','phone':'13800138000','session':'old','website_cookie':'cookie','expires_at':(time.time()+3600)*1000}])
    calls=[]
    async def reject(body,account,session_id=None):
        calls.append(account['session'])
        raise HTTPException(401,'rejected')
    monkeypatch.setattr(loomy_gateway,'_send_loomy',reject)
    async def run():
        with pytest.raises(HTTPException): await loomy_gateway.forward_loomy({'model':'m','messages':[]},store,'a')
        assert calls==['old'] and store._load()[0]['expires_at']==0
    asyncio.run(run())


def test_auto_checkin_persists_settings_and_skips_unknown_results(tmp_path, monkeypatch):
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    from codebuddy_proxy.loomy_accounts import LoomyAccounts
    store=LoomyAccounts(tmp_path)
    _atomic_json(store.path,[{'id':'a','uid':'u','phone':'13800138000','session':'token'}])
    calls=[]
    async def workspace(client,path,body=None,*,token=None):
        if path == 'auth/team-identity': return {'currentTeamId':'','isInternal':False,'teams':[]}
        calls.append(path)
        if path=='auth/points-summary': return {'dailyCheckIn':{'status':'available','businessDate':'2026-12-08'}}
        if path=='points/daily-check-in': raise httpx.ReadTimeout('timeout')
        raise AssertionError(path)
    monkeypatch.setattr(p,'workspace',workspace)
    async def run():
        assert not (await store.settings())['auto_checkin_enabled']
        await store.run_pending()
        assert calls==[]
        await store.settings({'auto_checkin_enabled':True})
        await store.run_pending()
        assert calls.count('points/daily-check-in')==1
        assert (await store.snapshot())['accounts'][0]['checkin']['status']=='unknown'
        other=LoomyAccounts(tmp_path)
        assert (await other.settings())['auto_checkin_enabled']
        await other.run_pending()
        assert calls.count('points/daily-check-in')==1
        await other.settings({'auto_checkin_enabled':False})
        other.next_check.clear()
        await other.run_pending()
        assert calls.count('points/daily-check-in')==1
    asyncio.run(run())


def test_auto_checkin_claimed_inactive_and_lifecycle(tmp_path, monkeypatch):
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    store=LoomyAccounts(tmp_path)
    _atomic_json(store.path,[{'id':'a','uid':'u','phone':'13800138000','session':'token'}])
    calls=[]
    async def workspace(client,path,body=None,*,token=None):
        if path == 'auth/team-identity': return {'currentTeamId':'','isInternal':False,'teams':[]}
        calls.append(path)
        return {'dailyCheckIn':{'status':'claimed','businessDate':'2026-12-08'}}
    monkeypatch.setattr(p,'workspace',workspace)
    async def run():
        await store.settings({'auto_checkin_enabled':True})
        await store.run_pending()
        assert (await store.snapshot())['accounts'][0]['checkin']['status']=='claimed'
        assert 'points/daily-check-in' not in calls
        await store.start()
        assert store.task is not None
        await store.close()
        assert store.task is None
    asyncio.run(run())


def test_loomy_auto_settings_requires_write_guard(tmp_path):
    manager=SimpleNamespace(store=SimpleNamespace(root=tmp_path),_lock=RLock())
    app=FastAPI(); app.include_router(create_admin_router(lambda:manager))
    with TestClient(app,client=('127.0.0.1',12345),base_url='http://localhost') as client:
        assert client.patch('/admin/api/loomy/settings',json={'auto_checkin_enabled':True}).status_code==403
        assert client.patch('/admin/api/loomy/settings',headers={'X-Account-Manager':'1'},json={'auto_checkin_enabled':'yes'}).status_code==400
        assert client.patch('/admin/api/loomy/settings',headers={'X-Account-Manager':'1'},json={'auto_checkin_enabled':True}).json()=={'auto_checkin_enabled':True}


def test_sms_poll_sends_once_and_logs_without_secrets(tmp_path, monkeypatch):
    _stub_login_window(monkeypatch)
    import time
    store=LoomyAccounts(tmp_path); events=[]; calls=[]
    store.configure_logging(lambda event,**fields: events.append((event,fields)))
    async def workspace(client,path,body=None,*,token=None):
        if path == 'auth/team-identity': return {'currentTeamId':'','isInternal':False,'teams':[]}
        calls.append(path)
        if path=='auth/sms-challenges': return {'challengeId':'cid','claimToken':'secret-claim','expiresAt':(time.time()+90)*1000,'verificationUrl':'https://loomy.xunfei.cn/api/workspace/auth/sms-verification#challengeId=cid&pageToken=secret-page'}
        if path.endswith('/status'): return {'status':'pending' if calls.count(path)==1 else 'verified'}
        if path=='auth/sms-code': await asyncio.sleep(.01); return {'messageId':'secret-message'}
        raise AssertionError(path)
    monkeypatch.setattr(p,'workspace',workspace)
    async def run():
        job=await store.send_sms('13800138000')
        assert (await store.verify_sms(job['job_id']))['status']=='pending'
        first,second=await asyncio.gather(store.verify_sms(job['job_id']),store.verify_sms(job['job_id']))
        assert first['status']==second['status']=='sent'
        assert calls.count('auth/sms-code')==1
        await store.cancel_sms(job['job_id'])
        assert job['job_id'] not in store.jobs
        text=str(events)
        for secret in ('13800138000','secret-claim','secret-page','secret-message',job['job_id']): assert secret not in text
        assert any(fields.get('stage')=='sms_send' and fields.get('outcome')=='sent' for _,fields in events)
    asyncio.run(run())


def test_sms_cancel_expiry_and_ambiguous_send_never_retries(tmp_path, monkeypatch):
    _stub_login_window(monkeypatch)
    import time, pytest
    from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
    store=LoomyAccounts(tmp_path); events=[]; calls=[]
    store.configure_logging(lambda event,**fields: events.append(fields))
    async def workspace(client,path,body=None,*,token=None):
        if path == 'auth/team-identity': return {'currentTeamId':'','isInternal':False,'teams':[]}
        calls.append(path)
        if path=='auth/sms-challenges': return {'challengeId':'cid','claimToken':'claim','expiresAt':(time.time()+90)*1000,'verificationUrl':'https://loomy.xunfei.cn/api/workspace/auth/sms-verification#challengeId=cid&pageToken=page'}
        if path.endswith('/cancel'): return {}
        if path.endswith('/status'): return {'status':'verified'}
        if path=='auth/sms-code': raise httpx.ReadTimeout('secret phone should never be logged')
        raise AssertionError(path)
    monkeypatch.setattr(p,'workspace',workspace)
    async def run():
        job=await store.send_sms('13800138000')
        with pytest.raises(AccountManagerError): await store.verify_sms(job['job_id'])
        with pytest.raises(AccountManagerError) as error: await store.verify_sms(job['job_id'])
        assert error.value.status_code==409 and calls.count('auth/sms-code')==1
        await store.cancel_sms(job['job_id'])
        job=await store.send_sms('13800138000')
        store.jobs[job['job_id']]['expires']=0
        with pytest.raises(AccountManagerError): await store.verify_sms(job['job_id'])
        await store.cancel_sms(job['job_id'])
        assert calls.count('auth/sms-challenges/cid/cancel')==1
        assert any(e.get('stage')=='challenge_status' and e.get('outcome')=='expired' for e in events)
        assert any(e.get('stage')=='sms_send' and e.get('error_type')=='ReadTimeout' for e in events)
        assert 'secret phone' not in str(events)
    asyncio.run(run())


def test_sms_cancel_requires_write_guard(tmp_path):
    manager=SimpleNamespace(store=SimpleNamespace(root=tmp_path),_lock=RLock())
    app=FastAPI(); app.include_router(create_admin_router(lambda:manager))
    with TestClient(app,client=('127.0.0.1',12345),base_url='http://localhost') as client:
        assert client.delete('/admin/api/loomy/sms/job').status_code==403
        assert client.delete('/admin/api/loomy/sms/job',headers={'X-Account-Manager':'1'}).json()=={'ok':True}


def test_checkin_rejected_can_retry_but_uncertain_waits_for_manual_reconciliation(tmp_path, monkeypatch):
    import sqlite3,time
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
    store=LoomyAccounts(tmp_path); _atomic_json(store.path,[{'id':'a','uid':'u','phone':'13800138000','session':'token'}])
    calls=[]; behavior=['rejected','timeout','success']
    async def workspace(client,path,body=None,*,token=None,**kwargs):
        if path == 'auth/team-identity': return {'currentTeamId':'','isInternal':False,'teams':[]}
        calls.append(path)
        if path=='auth/points-summary': return {'dailyCheckIn':{'status':'available','businessDate':'2026-12-08'}}
        if path=='points/daily-check-in':
            action=behavior.pop(0)
            if action=='rejected': raise p.LoomyError('HTTP 403 FREE_REWARD_REJECTED',403,'FREE_REWARD_REJECTED')
            if action=='timeout': raise httpx.ReadTimeout('uncertain')
            return {'dailyCheckIn':{'status':'claimed','businessDate':'2026-12-08'}}
        raise AssertionError(path)
    monkeypatch.setattr(p,'workspace',workspace)
    async def run():
        import pytest
        with pytest.raises(AccountManagerError) as exc: await store.checkin('a')
        assert exc.value.status_code==403
        await store.settings({'auto_checkin_enabled':True})
        assert (await store.checkin('a', auto=True))['status']=='unknown'
        assert calls.count('points/daily-check-in')==1
        assert (await store.checkin('a'))['status']=='unknown'
        assert (await store.checkin('a'))['status']=='unknown'
        assert calls.count('points/daily-check-in')==2
        with sqlite3.connect(store.runtime_path.parent/'checkin-attempts.sqlite3') as db: db.execute('UPDATE attempts SET created_at=?',(time.time()-121,))
        assert (await store.checkin('a'))['status']=='claimed'
        assert calls.count('points/daily-check-in')==3
        await store.close()
    asyncio.run(run())


def test_legacy_checkin_records_migrate_conservatively(tmp_path):
    import sqlite3,time
    store=LoomyAccounts(tmp_path); dbpath=store.runtime_path.parent/'checkin-attempts.sqlite3'; dbpath.parent.mkdir(parents=True)
    with sqlite3.connect(dbpath) as db:
        db.execute('CREATE TABLE attempts (account_id TEXT NOT NULL, day TEXT NOT NULL, PRIMARY KEY(account_id,day))')
        db.execute('INSERT INTO attempts VALUES (?,?)',('a','2026-12-08'))
    assert store._reserve_checkin('a','2026-12-08',auto=False) is None
    with sqlite3.connect(dbpath) as db: db.execute('UPDATE attempts SET created_at=?',(time.time()-121,))
    assert store._reserve_checkin('a','2026-12-08',auto=True) is None
    assert store._reserve_checkin('a','2026-12-08',auto=False)


def test_concurrent_managers_do_not_duplicate_signin(tmp_path, monkeypatch):
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    first=LoomyAccounts(tmp_path); other=LoomyAccounts(tmp_path)
    _atomic_json(first.path,[{'id':'a','uid':'u','phone':'13800138000','session':'token'}])
    calls=[]; started=asyncio.Event(); release=asyncio.Event()
    async def workspace(client,path,body=None,*,token=None,**kwargs):
        if path == 'auth/team-identity': return {'currentTeamId':'','isInternal':False,'teams':[]}
        if path=='auth/points-summary': return {'dailyCheckIn':{'status':'available','businessDate':'2026-12-08'}}
        if path=='points/daily-check-in':
            calls.append(path); started.set(); await release.wait()
            return {'dailyCheckIn':{'status':'claimed','businessDate':'2026-12-08'}}
        raise AssertionError(path)
    monkeypatch.setattr(p,'workspace',workspace)
    async def run():
        task=asyncio.create_task(first.checkin('a')); await started.wait()
        blocked=await other.checkin('a'); assert blocked['status']=='unknown' and len(calls)==1
        release.set(); assert (await task)['status']=='claimed'
        await first.close(); await other.close()
    asyncio.run(run())


def test_loomy_400_shape_diagnostics_omit_message_and_tool_contents():
    from codebuddy_proxy.loomy_gateway import _request_shape
    body={'model':'m','tools':[{'name':'private-tool'}], 'messages':[
        {'role':'user','content':'PRIVATE_PROMPT'},
        {'role':'assistant','content':None,'tool_calls':[{'id':'PRIVATE_ID','function':{'name':'private-tool','arguments':'{"key":"PRIVATE_ARG"}'}}]},
        {'role':'tool','tool_call_id':'PRIVATE_ID','content':'PRIVATE_TOOL_RESULT'},
        {'role':'assistant','tool_calls':[{'id':'PRIVATE_ID','function':{'arguments':'{broken'}}]},
        {'role':'tool','tool_call_id':'OTHER_PRIVATE_ID','content':'private'},
    ]}
    result=_request_shape(body)
    assert result['message_count']==5 and result['tool_count']==1
    assert result['duplicate_tool_call_ids']==1 and result['unmatched_tool_results']==1
    assert result['invalid_tool_arguments_json']==1
    assert not any(word in str(result) for word in ('PRIVATE_PROMPT','PRIVATE_ID','PRIVATE_ARG','PRIVATE_TOOL_RESULT','private-tool'))
    assert _request_shape({'messages':[{'role':[]}]})['recent_messages'][0]['role']=='other'


def test_credentials_migrate_atomically_and_do_not_expose_plaintext(tmp_path):
    import json
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    store=LoomyAccounts(tmp_path)
    _atomic_json(store.path,[{'id':'a','uid':'u','phone':'13800138000','session':'session-secret','website_cookie':'cookie-secret','expires_at':9999999999999}])
    async def run():
        await store.migrate_credentials()
        text=store.path.read_text(encoding='utf8')
        assert '13800138000' not in text and 'session-secret' not in text and 'cookie-secret' not in text
        assert (await store.get('a'))['session']=='session-secret'
        before=store.path.read_bytes(); await store.migrate_credentials(); assert store.path.read_bytes()==before
    asyncio.run(run())


def test_corrupted_credential_does_not_overwrite_existing_file(tmp_path):
    import json,pytest
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
    store=LoomyAccounts(tmp_path)
    _atomic_json(store.path,[{'id':'a','uid':'u','protected':{'format':'dpapi','ciphertext':'invalid!'}}])
    before=store.path.read_bytes()
    with pytest.raises(AccountManagerError): store._load()
    assert store.path.read_bytes()==before


def test_server_device_id_takes_precedence_over_existing_local_binding(tmp_path):
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    from codebuddy_proxy.device_identity import DeviceIdentityStore
    store=LoomyAccounts(tmp_path)
    DeviceIdentityStore(tmp_path).bind('loomy','a','desktop-old')
    _atomic_json(store.path,[{'id':'a','uid':'u','phone':'13800138000','session':'s','device_id':'server-device'}])
    assert asyncio.run(store.get('a'))['device_id']=='server-device'


def test_loomy_run_id_is_stable_only_when_provided(monkeypatch):
    from codebuddy_proxy import loomy_gateway as gateway
    requests=[]; original=httpx.AsyncClient
    def handler(request):
        requests.append(request)
        return httpx.Response(200,json={'choices':[{'message':{'content':'ok'}}]})
    monkeypatch.setattr(gateway.httpx,'AsyncClient',lambda **kwargs: original(transport=httpx.MockTransport(handler),**kwargs))
    async def run():
        body={'model':'m','messages':[]}; account={'id':'a','session':'s'}
        await gateway._send_loomy(body,account,'conversation','run-1')
        await gateway._send_loomy(body,account,'conversation','run-1')
        await gateway._send_loomy(body,account,'conversation','run-2')
        await gateway._send_loomy(body,account,'conversation')
        assert requests[0].headers['turnid']==requests[1].headers['turnid']
        assert requests[0].headers['turnid']!=requests[2].headers['turnid']
        assert requests[0].headers['turnid']!=requests[3].headers['turnid']
        assert requests[0].headers['msgid']!=requests[1].headers['msgid']
        assert gateway.loom_run_id({'metadata':{'run_id':'run-1'}},{})=='run-1'
        assert gateway.loom_run_id({}, {'x-run-id':'run-2'})=='run-2'
    asyncio.run(run())


def test_checkin_rejects_team_and_never_retries_if_team_changes_after_success(tmp_path,monkeypatch):
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
    store=LoomyAccounts(tmp_path); _atomic_json(store.path,[{'id':'a','uid':'u','phone':'13800138000','session':'s'}])
    calls=[]; teams=['team']
    async def workspace(client,path,body=None,*,token=None,**kwargs):
        calls.append(path)
        if path=='auth/team-identity': return {'currentTeamId':teams.pop(0),'isInternal':False,'teams':[]}
        if path=='auth/points-summary': return {'dailyCheckIn':{'status':'available','businessDate':'2026-12-08'}}
        if path=='points/daily-check-in': return {'dailyCheckIn':{'status':'claimed','businessDate':'2026-12-08'}}
        raise AssertionError(path)
    monkeypatch.setattr(p,'workspace',workspace)
    async def run():
        import pytest
        with pytest.raises(AccountManagerError): await store.checkin('a')
        assert 'points/daily-check-in' not in calls
        teams.extend(['','team'])
        assert (await store.checkin('a'))['status']=='unknown'
        import sqlite3
        with sqlite3.connect(store.runtime_path.parent/'checkin-attempts.sqlite3') as db: assert db.execute('SELECT state FROM attempts').fetchone()[0]=='unknown'
    asyncio.run(run())


def test_reward_verification_holds_reservation_and_claims_once(tmp_path, monkeypatch):
    import sqlite3, time
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    store = LoomyAccounts(tmp_path)
    _atomic_json(store.path, [{'id':'a','uid':'u','phone':'13800138000','session':'s'}])
    calls = []
    async def workspace(client, path, body=None, *, token=None, **kwargs):
        calls.append((path, body, kwargs))
        if path == 'auth/team-identity': return {'currentTeamId':'','isInternal':False,'teams':[]}
        if path == 'auth/points-summary': return {'dailyCheckIn':{'status':'available','businessDate':'2026-12-08'}}
        if path == 'points/reward-verification/verify': return {}
        if path == 'points/daily-check-in':
            if not kwargs.get('reward_verification'):
                raise p.LoomyError('verification required', 409, 'FREE_REWARD_VERIFICATION_REQUIRED', {
                    'verificationId':'verification-123', 'captchaId':'captcha-123', 'expiresAt':int((time.time()+500)*1000)})
            assert kwargs['reward_verification'] == 'verification-123'
            return {'dailyCheckIn':{'status':'claimed','businessDate':'2026-12-08'}}
        raise AssertionError(path)
    async def no_evidence(account): return None
    monkeypatch.setattr(p, 'workspace', workspace)
    monkeypatch.setattr(store.device_evidence, 'for_grant', no_evidence)
    async def run():
        assert (await store.checkin('a'))['status'] == 'verification_required'
        assert (await store.checkin_status('a'))['status'] == 'verification_required'
        pending = await store.reward_challenge('a')
        assert pending['status'] == 'pending' and pending['captcha_id'] == 'captcha-123'
        assert 'verification-123' not in str(pending)
        with sqlite3.connect(store.runtime_path.parent/'checkin-attempts.sqlite3') as db:
            assert db.execute('SELECT state FROM attempts').fetchone()[0] == 'challenge'
        assert (await store.checkin('a'))['status'] == 'verification_required'
        assert sum(path == 'points/daily-check-in' for path, _, _ in calls) == 1
        material = {'lot_number':'lot','captcha_output':'output','pass_token':'token','gen_time':'123'}
        assert (await store.verify_reward('a', material))['status'] == 'claimed'
        assert sum(path == 'points/daily-check-in' for path, _, _ in calls) == 2
        assert (await store.reward_challenge('a'))['status'] == 'empty'
        with sqlite3.connect(store.runtime_path.parent/'checkin-attempts.sqlite3') as db:
            assert db.execute('SELECT state FROM attempts').fetchone()[0] == 'claimed'
    asyncio.run(run())


def test_expired_reward_reservation_can_only_be_recovered_manually(tmp_path):
    import sqlite3, time
    store = LoomyAccounts(tmp_path)
    nonce = store._reserve_checkin('a', '2026-12-08', auto=False)
    store._finish_checkin_attempt('a', '2026-12-08', nonce, 'challenge', time.time()+500)
    assert store._reserve_checkin('a', '2026-12-08', auto=False) is None
    with sqlite3.connect(store.runtime_path.parent/'checkin-attempts.sqlite3') as db:
        db.execute('UPDATE attempts SET created_at=?', (time.time()-1,))
    assert store._reserve_checkin('a', '2026-12-08', auto=True) is None
    assert store._reserve_checkin('a', '2026-12-08', auto=False)


def test_reward_snapshot_hides_missing_expired_and_cancelled_challenges(tmp_path):
    import hashlib
    import time
    from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json
    store = LoomyAccounts(tmp_path)
    _atomic_json(store.path, [{'id':'a','uid':'u','phone':'13800138000','session':'example'}])
    events = []
    store.logger = lambda name, **fields: events.append((name, fields))

    async def status():
        return (await store.snapshot())['accounts'][0]['checkin']['status']

    async def run():
        await store._record_checkin('a', {'status':'verification_required'})
        assert await status() == 'unknown'
        challenge = {'identity':hashlib.sha256(b'example').digest(), 'expires':time.time()+90,
                     'cycle':'day', 'nonce':None, 'captcha_id':'private-value'}
        store.reward_challenges['a'] = challenge
        assert await status() == 'verification_required'
        assert (await store.reward_challenge('a'))['status'] == 'pending'
        challenge['expires'] = time.time()-1
        assert await status() == 'unknown'
        assert (await store.reward_challenge('a'))['status'] == 'expired'
        store.reward_challenges['a'] = dict(challenge, expires=time.time()+90)
        await store.cancel_reward('a')
        assert await status() == 'unknown'
        assert (await store.reward_challenge('a'))['status'] == 'empty'
        assert [data['stage'] for name, data in events if name == 'loomy_reward_verification'] == [
            'opened', 'expired', 'cancelled', 'empty']
        assert 'private-value' not in str(events) and 'example' not in str(events)
    asyncio.run(run())
