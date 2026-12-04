import asyncio
from datetime import datetime, timedelta, timezone
import json
from urllib.parse import urlsplit

import pytest
import httpx
from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
from codebuddy_proxy import codearts_oauth as oauth
from codebuddy_proxy.codearts_accounts import CodeArtsAccounts


def test_login_callback_and_independent_refresh(tmp_path, monkeypatch):
    calls = []
    async def exchange(code, verifier, private, port, refresh_token=None):
        calls.append((code, refresh_token))
        return {'accessKey': 'AK-secret', 'secretKey': 'SK-secret', 'securitytoken': 'STS-secret',
                'expires_at': (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                'refresh_token': 'refresh-secret', 'verifier': verifier, 'private': private}
    async def identify(credentials):
        return 'domain', 'user', 'Name'
    monkeypatch.setattr(oauth, 'exchange', exchange)
    monkeypatch.setattr(oauth, 'identify', identify)
    async def run():
        manager = CodeArtsAccounts(tmp_path)
        job = await manager.start_login()
        flow = manager.login_jobs[job['job_id']]
        assert len(flow.verifier) == 128
        async def request(target, host=None):
            reader, writer = await asyncio.open_connection('127.0.0.1', flow.port)
            writer.write(f'GET {target} HTTP/1.1\r\nHost: {host or f"127.0.0.1:{flow.port}"}\r\n\r\n'.encode())
            await writer.drain()
            result = await reader.read()
            writer.close()
            await writer.wait_closed()
            return result
        assert b'400 Bad' in await request('/oauth/callback?code=bad', 'evil.example')
        assert b'400 Bad' in await request('/oauth/callback?secret=a&redirect=https%3A%2F%2Fevil.example')
        assert b'400 Bad' in await request('/oauth/callback?code=bad&state=a&state=b')
        assert b'200 OK' in await request('/oauth/callback?code=good&state=' + 'a' * 72)
        await flow.task
        result = await manager.login_job(job['job_id'])
        assert result['status'] == 'success'
        account_id = result['account_id']
        assert (await manager.credentials(account_id))['accessKey'] == 'AK-secret'
        assert 'secret' not in json.dumps(await manager.snapshot()).lower()
        record = oauth.SecretStore(tmp_path).read(account_id)
        record['expires_at'] = (datetime.now(timezone.utc) + timedelta(seconds=10)).isoformat()
        oauth.SecretStore(tmp_path).write(account_id, record)
        assert (await manager.snapshot())['accounts'][0]['auth']['status'] == 'valid'
        assert (await manager.credentials(account_id))['domain_id'] == 'domain'
        assert calls == [('good', None), (None, 'refresh-secret')]
        assert b'refresh-secret' not in oauth.SecretStore(tmp_path)._path(account_id).read_bytes()
        await manager.close()
    asyncio.run(run())


def test_ambiguous_refresh_requires_relogin(tmp_path, monkeypatch):
    async def fail(*args, **kwargs):
        raise AccountManagerError('network error', status_code=502)
    monkeypatch.setattr(oauth, 'exchange', fail)
    async def run():
        manager = CodeArtsAccounts(tmp_path)
        job = await manager.start_login()
        flow = manager.login_jobs[job['job_id']]
        record = {'accessKey':'ak', 'secretKey':'sk', 'securitytoken':'sts', 'domainId':'d',
                  'account':{'id':'u'}, 'expires_at':(datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat(),
                  'refresh_token':'rt', 'verifier':flow.verifier, 'private':flow.private}
        account_id = await flow.on_success(record, 'd', 'u', 'Name')
        with pytest.raises(AccountManagerError, match='network error'):
            await manager.credentials(account_id)
        assert (await manager.snapshot())['accounts'][0]['auth']['status'] == 'reauthorize'
        with pytest.raises(AccountManagerError, match='续期结果未确认'):
            await manager.credentials(account_id)
        await manager.close()
    asyncio.run(run())


@pytest.mark.parametrize('principal,expected_uid', [('user-id','user-id'), ('federated:user','resolved-user')])
def test_identity_supports_current_caller_identity_format(monkeypatch, principal, expected_uid):
    original = httpx.AsyncClient
    def handler(request):
        if request.url.path == '/v5/caller-identity':
            return httpx.Response(200, json={'account_id':'domain-id','principal_id':principal,'principal_urn':'iam::domain:user/display-name'})
        assert request.url.path == '/snap-manager/v1/current/user'
        return httpx.Response(200, json={'user_id':'resolved-user'})
    monkeypatch.setattr(oauth.httpx, 'AsyncClient', lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs))
    credentials = {'accessKey':'ak', 'secretKey':'sk', 'securitytoken':'sts'}
    assert asyncio.run(oauth.identify(credentials)) == ('domain-id', expected_uid, 'display-name')


def test_browser_relogin_preserves_existing_accounts_and_adds_other_user(tmp_path, monkeypatch):
    from codebuddy_proxy import codearts_accounts as accounts_module
    session = {'domainId':'domain', 'account':{'id':'original-user','label':'Old'}, 'accessKey':'ak', 'secretKey':'sk', 'securitytoken':'sts', 'expires_at':(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
    monkeypatch.setattr(accounts_module, '_read_desktop', lambda path: session)
    monkeypatch.setenv('CODEARTS_USER_DATA', str(tmp_path / 'desktop'))
    async def run():
        manager = CodeArtsAccounts(tmp_path / 'proxy')
        events = []
        manager.configure_logging(lambda event, **fields: events.append({'event':event, **fields}))
        profile = (await manager.list_desktop_profiles())['profiles'][0]
        original = (await manager.import_desktop(profile['profile_id']))['account_id']
        await manager.set_active(original)
        job = await manager.start_login(original)
        flow = manager.login_jobs[job['job_id']]
        credentials = {'accessKey':'new-ak','secretKey':'new-sk','securitytoken':'new-sts','expires_at':session['expires_at'],'refresh_token':'rt','verifier':'verifier','private':'key'}
        other = await flow.on_success(credentials.copy(), 'domain', 'other-user', 'Other')
        snapshot = await manager.snapshot()
        assert other != original and len(snapshot['accounts']) == 2
        assert snapshot['active_account_id'] == original
        assert next(a for a in snapshot['accounts'] if a['id'] == original)['auth']['source'] == 'desktop'
        assert (await manager.credentials(other))['accessKey'] == 'new-ak'
        different = next(event for event in events if event.get('stage') == 'authorized_different_account')
        assert different['existing_account'] is False
        assert 'original-user' not in json.dumps(events) and 'other-user' not in json.dumps(events)
        updated = {**credentials, 'accessKey':'updated-ak'}
        assert await flow.on_success(updated, 'domain', 'other-user', 'Other') == other
        assert len((await manager.snapshot())['accounts']) == 2
        assert (await manager.credentials(other))['accessKey'] == 'updated-ak'
        assert await flow.on_success(credentials.copy(), 'domain', 'original-user', 'New') == original
        snapshot = await manager.snapshot()
        assert snapshot['active_account_id'] == original and len(snapshot['accounts']) == 2
        assert next(a for a in snapshot['accounts'] if a['id'] == original)['auth']['source'] == 'oauth'
        assert (await manager.credentials(original))['accessKey'] == 'new-ak'
        await manager.close()
    asyncio.run(run())


def test_invalid_authorization_code_fails_without_saving_and_logs_no_secrets(tmp_path, monkeypatch):
    original = httpx.AsyncClient
    def handler(request):
        return httpx.Response(400, json={'error':'invalid_grant', 'error_description':'sensitive-example'})
    monkeypatch.setattr(oauth.httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    async def run():
        events = []
        manager = CodeArtsAccounts(tmp_path)
        manager.configure_logging(lambda event, **fields: events.append({'event':event, **fields}))
        job = await manager.start_login()
        flow = manager.login_jobs[job['job_id']]
        reader, writer = await asyncio.open_connection('127.0.0.1', flow.port)
        writer.write(f'GET /oauth/callback?code=secret-code&state=opaque-state HTTP/1.1\r\nHost: 127.0.0.1:{flow.port}\r\n\r\n'.encode())
        await writer.drain()
        await reader.read()
        writer.close()
        await writer.wait_closed()
        await flow.task
        result = await manager.login_job(job['job_id'])
        assert result['status'] == 'error' and 'invalid_grant' in result['message']
        assert not manager.path.exists()
        serialized = json.dumps(events)
        assert 'secret-code' not in serialized and 'opaque-state' not in serialized and 'sensitive-example' not in serialized
        assert any(event.get('upstream_status') == 400 and event.get('upstream_code') == 'invalid_grant' for event in events)
        await manager.close()
    asyncio.run(run())
