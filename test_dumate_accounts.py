import asyncio
import base64
import json
from pathlib import Path
import time

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError

from codebuddy_proxy import dumate_accounts as module


def desktop(tmp_path, monkeypatch):
    directory = tmp_path / 'desktop'
    directory.mkdir()
    key = bytes(range(32))
    (directory / '.cookie-key').write_bytes(key)
    cookies = [{'name': 'bce-sessionid', 'value': 'private-session', 'domain': '.bce.baidu.com'},
               {'name': 'bce-user-info', 'value': 'private|info', 'domain': '.bce.baidu.com'}]
    iv = b'123456789012'
    encrypted = AESGCM(key).encrypt(iv, json.dumps(cookies).encode(), None)
    cipher = base64.b64encode(iv + encrypted[-16:] + encrypted[:-16]).decode()
    profile = {'profileId': 'profile-1', 'displayName': 'test', 'bceUserId': 'identity-1', 'encryptedCookies': cipher}
    (directory / 'auth.json').write_text(json.dumps({'activeProfileId': 'profile-1', 'accountProfiles': [profile]}))
    monkeypatch.setenv('DUMATE_USER_DATA', str(directory))
    return directory


def test_import_verify_snapshot_cache_refresh_and_delete(tmp_path, monkeypatch):
    directory = desktop(tmp_path, monkeypatch)
    device = directory / 'profile' / 'data' / 'sts' / 'device_id.json'
    device.parent.mkdir(parents=True)
    device.write_text(json.dumps({'device_id':'device-desktop'}))
    requests = []
    original = httpx.AsyncClient
    def handle(request):
        requests.append(request)
        assert request.url.path == '/api/dumate/app/token/get'
        assert 'private-session' in request.headers['cookie']
        assert request.headers['csrftoken'] == 'private|info'
        return httpx.Response(200, json={'result': {'token': 'private-token', 'expired_at': '2099-01-01T00:00:00Z'}})
    monkeypatch.setattr(module.httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
    async def run():
        accounts = module.DumateAccounts(tmp_path / 'accounts')
        profiles = (await accounts.list_desktop_profiles())['profiles']
        assert len(profiles) == 1 and not profiles[0]['linked'] and profiles[0]['usable']
        ident = (await accounts.import_desktop('profile-1'))['account_id']
        assert await accounts.device_id(ident) == 'device-desktop'
        assert (await accounts.snapshot())['accounts'][0]['id'] == ident
        assert await accounts.token(ident) == 'private-token'
        assert len(requests) == 1
        assert await accounts.token(ident, force=True) == 'private-token'
        assert len(requests) == 2
        saved = accounts.path.read_text()
        assert all(secret not in saved for secret in ('private-session', 'private|info', 'private-token'))
        data = json.loads((directory / 'auth.json').read_text())
        data['accountProfiles'][0]['bceUserId'] = 'another-user'
        (directory / 'auth.json').write_text(json.dumps(data))
        with pytest.raises(AccountManagerError):
            await accounts.token(ident)
        with pytest.raises(AccountManagerError):
            await accounts.import_desktop('profile-1', account_id=ident)
        await accounts.delete(ident)
        assert (await accounts.snapshot())['accounts'] == []
    asyncio.run(run())


def test_failed_import_does_not_persist_and_expired_cookie_is_rejected(tmp_path, monkeypatch):
    desktop(tmp_path, monkeypatch)
    monkeypatch.setattr(module, '_fetch_token', lambda *args: fail_async())
    async def run():
        accounts = module.DumateAccounts(tmp_path / 'accounts')
        with pytest.raises(AccountManagerError):
            await accounts.import_desktop('profile-1')
        assert not accounts.path.exists()
    asyncio.run(run())
    with pytest.raises(AccountManagerError):
        module._cloud_headers([{'name': 'bce-sessionid', 'value': 'x', 'expirationDate': time.time() - 1},
                               {'name': 'bce-user-info', 'value': 'y'}], tmp_path)


def test_duplicate_identity_expired_cache_and_relink(tmp_path, monkeypatch):
    directory = desktop(tmp_path, monkeypatch)
    calls = []
    async def fake_token(path, data, profile):
        calls.append(profile['profileId'])
        return 'token', time.time() + 60
    monkeypatch.setattr(module, '_fetch_token', fake_token)
    data = json.loads((directory / 'auth.json').read_text())
    data['accountProfiles'].append({**data['accountProfiles'][0], 'profileId': 'profile-2'})
    (directory / 'auth.json').write_text(json.dumps(data))
    async def run():
        accounts = module.DumateAccounts(tmp_path / 'accounts')
        ident = (await accounts.import_desktop('profile-1'))['account_id']
        with pytest.raises(AccountManagerError):
            await accounts.import_desktop('profile-2')
        assert await accounts.token(ident) == 'token'
        assert calls == ['profile-1', 'profile-1']
        assert (await accounts.import_desktop('profile-2', account_id=ident))['account_id'] == ident
        assert (await accounts.get(ident))['profile_id'] == 'profile-2'
        (directory / 'auth.json').unlink()
        with pytest.raises(AccountManagerError):
            await accounts.token(ident, force=True)
    asyncio.run(run())


def test_legacy_profile_without_identity_is_rejected_safely(tmp_path, monkeypatch):
    directory = desktop(tmp_path, monkeypatch)
    data = json.loads((directory / 'auth.json').read_text())
    (directory / 'auth.json').write_text(json.dumps({'cookies': data['accountProfiles'][0]['encryptedCookies']}))
    async def run():
        accounts = module.DumateAccounts(tmp_path / 'accounts')
        profiles = (await accounts.list_desktop_profiles())['profiles']
        assert profiles[0]['profile_id'] == 'default' and profiles[0]['usable']
        with pytest.raises(AccountManagerError, match='缺少账号身份'):
            await accounts.import_desktop('default')
        assert not accounts.path.exists()
    asyncio.run(run())


async def fail_async():
    raise AccountManagerError('failed', status_code=409)


def test_browser_accounts_are_verified_encrypted_and_support_cloud_operations(tmp_path, monkeypatch):
    original = httpx.AsyncClient
    calls = []
    checked = [False]
    def handle(request):
        calls.append((request.url.path, request.headers.get('x-dumate-device-id')))
        if request.url.host == 'dumate-svc.baidu.com':
            assert request.headers['authorization'] == 'Bearer token-secret'
            return httpx.Response(200, json={'choices':[]})
        assert 'browser-session' in request.headers['cookie']
        assert request.headers['csrftoken'] == 'browser-info'
        if request.url.path == '/api/dumate/user/info':
            return httpx.Response(200, json={'success':True,'code':0,'result':{'bceUserId':'user-1','displayName':'User'}})
        if request.url.path == '/api/dumate/app/token/get':
            return httpx.Response(200, json={'result':{'token':'token-secret','expired_at':'2099-01-01T00:00:00Z'}})
        if request.url.path == '/api/dumate/points/loginBonusInfo':
            days = [module._today()] if checked[0] else []
            return httpx.Response(200, json={'success':True,'code':0,'result':{'signInDays':days}})
        if request.url.path == '/api/dumate/points/loginBonus':
            checked[0] = True
            return httpx.Response(200, json={'success':True,'code':0,'result':True})
        return httpx.Response(200, json={'success':True,'code':0,'result':{'value':1}})
    monkeypatch.setattr(module.httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
    cookies = [{'name':'bce-sessionid','value':'browser-session','domain':'.bce.baidu.com','expires':-1},
               {'name':'bce-user-info','value':'browser-info','domain':'console.bce.baidu.com','expires':-1},
               {'name':'unused','value':'other-secret','domain':'.bce.baidu.com'}]
    async def run():
        manager = module.DumateAccounts(tmp_path)
        ident = (await manager.import_browser_cookies(cookies))['account_id']
        device = await manager.device_id(ident)
        assert device.startswith('1|') and len(device.split('.',1)[1]) == 64
        assert await module.DumateAccounts(tmp_path).device_id(ident) == device
        row = (await manager.snapshot())['accounts'][0]
        assert row['nickname'] == 'User'
        assert await manager.token(ident) == 'token-secret'
        assert await manager._cloud_request(ident, '/test') == {'value':1}
        assert await manager.token(ident, force=True) == 'token-secret'
        assert (await manager.checkin(ident))['status'] == 'checked'
        from codebuddy_proxy.dumate_gateway import forward_dumate
        assert (await forward_dumate({'model':'m','messages':[]}, manager, ident)).status_code == 200
        await manager.import_browser_cookies(cookies, ident, await manager.browser_login_device(ident))
        assert await manager.device_id(ident) == device
        assert all(header == device for _, header in calls)
        for path in (tmp_path / 'dumate').rglob('*'):
            if path.is_file():
                raw = path.read_bytes()
                assert b'browser-session' not in raw and b'browser-info' not in raw and b'token-secret' not in raw
        with pytest.raises(AccountManagerError, match='已关联'):
            await manager.import_browser_cookies(cookies)
        await manager.delete(ident)
        assert (await manager.snapshot())['accounts'] == []
        assert not list((tmp_path / 'dumate' / 'browser').glob('*.json'))
    asyncio.run(run())
    assert '/api/dumate/user/info' in [path for path, _ in calls] and '/api/dumate/app/token/get' in [path for path, _ in calls]


def test_browser_relogin_rejects_different_identity_and_invalid_domains(tmp_path, monkeypatch):
    desktop(tmp_path, monkeypatch)
    async def token(*args): return 'token', time.time() + 3000
    async def identity(*args): return 'other', 'Other'
    monkeypatch.setattr(module, '_fetch_token', token)
    monkeypatch.setattr(module, '_fetch_token_cookies', token)
    monkeypatch.setattr(module, '_browser_identity', identity)
    cookies = [{'name':'bce-sessionid','value':'s','domain':'.bce.baidu.com'},
               {'name':'bce-user-info','value':'u','domain':'.bce.baidu.com'}]
    async def run():
        manager = module.DumateAccounts(tmp_path / 'accounts')
        ident = (await manager.import_desktop('profile-1'))['account_id']
        with pytest.raises(AccountManagerError, match='同一 DuMate 账号'):
            await manager.import_browser_cookies(cookies, ident)
        assert (await manager.get(ident))['profile_id'] == 'profile-1'
        with pytest.raises(AccountManagerError, match='凭据不完整'):
            await manager.import_browser_cookies([dict(cookies[0],domain='evil.example'),cookies[1]])
    asyncio.run(run())


def test_browser_cookie_selects_most_specific_cloud_domain():
    cookies = [{'name':'bce-sessionid','value':'broad','domain':'.baidu.com'},
               {'name':'bce-sessionid','value':'specific','domain':'.bce.baidu.com'},
               {'name':'bce-user-info','value':'info','domain':'.bce.baidu.com'}]
    chosen = module._safe_browser_cookies(cookies)
    assert {c['name']: c['value'] for c in chosen} == {'bce-sessionid':'specific', 'bce-user-info':'info'}


def test_two_browser_accounts_keep_independent_cookie_credentials(tmp_path, monkeypatch):
    async def identity(cookies, path, device):
        uid = next(c['value'] for c in cookies if c['name'] == 'bce-user-info')
        return uid, uid
    async def token(cookies, path, device):
        uid = next(c['value'] for c in cookies if c['name'] == 'bce-user-info')
        return 'token-' + uid, time.time() + 3600
    monkeypatch.setattr(module, '_browser_identity', identity)
    monkeypatch.setattr(module, '_fetch_token_cookies', token)
    def cookies(uid):
        return [{'name':'bce-sessionid','value':'session-' + uid,'domain':'.bce.baidu.com'},
                {'name':'bce-user-info','value':uid,'domain':'.bce.baidu.com'}]
    async def run():
        manager = module.DumateAccounts(tmp_path)
        first = (await manager.import_browser_cookies(cookies('one')))['account_id']
        second = (await manager.import_browser_cookies(cookies('two')))['account_id']
        assert first != second
        first_device, second_device = await manager.device_id(first), await manager.device_id(second)
        assert first_device != second_device
        await manager.import_browser_cookies(cookies('one'), first)
        assert await manager.device_id(first) == first_device
        assert await manager.token(first, force=True) == 'token-one'
        assert await manager.token(second, force=True) == 'token-two'
        await manager.delete(first)
        assert await manager.token(second, force=True) == 'token-two'
        await manager.close()
    asyncio.run(run())


def test_existing_browser_account_gets_stable_device_without_relogin(tmp_path):
    manager = module.DumateAccounts(tmp_path)
    manager.path.parent.mkdir(parents=True)
    manager.path.write_text(json.dumps([{'id':'legacy', 'source':'browser', 'identity':'old-user',
                                         'secret_id':'old-secret', 'profile_id':'browser'}]))
    before = manager.path.read_bytes()
    async def run():
        device = await manager.device_id('legacy')
        assert await module.DumateAccounts(tmp_path).device_id('legacy') == device
        assert await manager.browser_login_device('legacy') == device
        assert manager.path.read_bytes() == before
    asyncio.run(run())
