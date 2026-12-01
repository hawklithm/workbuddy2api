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
