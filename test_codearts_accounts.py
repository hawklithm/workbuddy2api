import asyncio
import base64
from datetime import datetime, timedelta, timezone
import json
import sqlite3

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError

from codebuddy_proxy import codearts_accounts as module


def test_desktop_secret_decrypts_without_exposing_or_modifying_it(tmp_path, monkeypatch):
    key, nonce = bytes(range(32)), b'123456789012'
    desktop = tmp_path / 'desktop'
    db = desktop / 'User' / 'globalStorage' / 'state.vscdb'
    db.parent.mkdir(parents=True)
    (desktop / 'Local State').write_text(json.dumps({'os_crypt': {'encrypted_key': base64.b64encode(b'DPAPIwrapped').decode()}}))
    session = {'domainId':'domain', 'account':{'id':'user','label':'Name'}, 'accessKey':'AK-private',
               'secretKey':'SK-private', 'securitytoken':'STS-private', 'refresh_token':'refresh-private',
               'expires_at':(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
    cipher = b'v10' + nonce + AESGCM(key).encrypt(nonce, json.dumps(session).encode(), None)
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE ItemTable(key TEXT PRIMARY KEY, value TEXT)')
        conn.execute('INSERT INTO ItemTable VALUES(?,?)', (module.SECRET_KEY, json.dumps({'type':'Buffer','data':list(cipher)})))
    monkeypatch.setattr(module, '_unprotect', lambda blob: key)
    monkeypatch.setenv('CODEARTS_USER_DATA', str(desktop))
    async def run():
        accounts = module.CodeArtsAccounts(tmp_path / 'proxy')
        profile = (await accounts.list_desktop_profiles())['profiles'][0]
        assert profile['usable'] and not profile['linked']
        ident = (await accounts.import_desktop(profile['profile_id']))['account_id']
        credentials = await accounts.credentials(ident)
        assert credentials['accessKey'] == 'AK-private' and 'refresh_token' not in credentials
        await accounts.set_active(ident)
        snapshot = await accounts.snapshot()
        assert snapshot['active_account_id'] == ident
        for text in (json.dumps(profile), json.dumps(snapshot), accounts.path.read_text()):
            assert all(secret not in text for secret in ('AK-private','SK-private','STS-private','refresh-private'))
        with pytest.raises(AccountManagerError):
            await accounts.import_desktop(profile['profile_id'])
        await accounts.delete(ident)
        assert (await accounts.snapshot())['active_account_id'] is None
    asyncio.run(run())


def test_changed_user_expired_or_missing_identity_never_uses_cached_account(tmp_path, monkeypatch):
    from codebuddy_proxy.codearts_gateway import CATALOGS
    session = {'domainId':'same-domain', 'account':{'id':'user-1','label':'Name'}, 'accessKey':'ak',
               'secretKey':'sk', 'securitytoken':'sts',
               'expires_at':(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
    monkeypatch.setattr(module, '_read_desktop', lambda path: session.copy())
    monkeypatch.setenv('CODEARTS_USER_DATA', str(tmp_path / 'desktop'))
    async def run():
        a = module.CodeArtsAccounts(tmp_path / 'proxy')
        p = (await a.list_desktop_profiles())['profiles'][0]
        ident = (await a.import_desktop(p['profile_id']))['account_id']
        cache_key = (str(a.root), ident)
        CATALOGS[cache_key] = (0, {})
        await a.import_desktop(p['profile_id'], account_id=ident)
        assert cache_key not in CATALOGS
        session['account'] = {'id':'user-2','label':'Other'}
        with pytest.raises(AccountManagerError, match='账号已变化'):
            await a.credentials(ident)
        session['account'] = {'id':'user-1','label':'Name'}
        session['expires_at'] = '2000-01-01T00:00:00Z'
        with pytest.raises(AccountManagerError, match='已过期'):
            await a.credentials(ident)
        session['account'] = {'label':'Name'}
        with pytest.raises(AccountManagerError, match='缺少稳定账号身份'):
            await a.credentials(ident)
        CATALOGS[cache_key] = (0, {})
        await a.delete(ident)
        assert cache_key not in CATALOGS
    asyncio.run(run())
