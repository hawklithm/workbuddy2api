import asyncio
from datetime import datetime, timedelta, timezone
import json
from urllib.parse import urlsplit, parse_qs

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
        events = []
        manager.configure_logging(lambda event, **fields: events.append({'event':event, **fields}))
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
        assert b'400 Bad' in await request('/oauth/callback?state=only')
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
        assert {event.get('reason') for event in events if event.get('stage') == 'callback_rejected'} >= {'host_mismatch', 'invalid_redirect', 'invalid_state', 'missing_code_or_redirect'}
        assert all(event.get('listen_port') == flow.port for event in events if event.get('stage') in ('started', 'callback_rejected', 'callback_received', 'finished'))
        assert b'refresh-secret' not in oauth.SecretStore(tmp_path)._path(account_id).read_bytes()
        await manager.close()
    asyncio.run(run())


def test_ambiguous_refresh_keeps_unexpired_credentials_then_requires_relogin(tmp_path, monkeypatch):
    calls = []
    async def fail(*args, **kwargs):
        calls.append(1)
        raise AccountManagerError('network error', status_code=502)
    monkeypatch.setattr(oauth, 'exchange', fail)
    async def run():
        manager = CodeArtsAccounts(tmp_path)
        job = await manager.start_login()
        flow = manager.login_jobs[job['job_id']]
        record = {'accessKey':'ak', 'secretKey':'sk', 'securitytoken':'sts', 'domainId':'d',
                  'account':{'id':'u'}, 'expires_at':(datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat(),
                  'refresh_token':'rt', 'verifier':flow.verifier, 'private':flow.private}
        account_id = await flow.on_success(record, 'd', 'u', 'Name')
        assert (await manager.credentials(account_id))['accessKey'] == 'ak'
        auth = (await manager.snapshot())['accounts'][0]['auth']
        assert auth['status'] == 'valid' and auth['reason'] == 'unconfirmed'
        assert (await manager.credentials(account_id))['accessKey'] == 'ak'
        await manager.run_renewals()
        assert calls == [1]
        stored = oauth.SecretStore(tmp_path).read(account_id)
        stored['expires_at'] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        oauth.SecretStore(tmp_path).write(account_id, stored)
        assert (await manager.snapshot())['accounts'][0]['auth']['status'] == 'reauthorize'
        with pytest.raises(AccountManagerError, match='续期结果未确认'):
            await manager.credentials(account_id)
        await manager.close()
    asyncio.run(run())


def test_background_renewal_and_safe_connection_retry(tmp_path, monkeypatch):
    async def run():
        manager = CodeArtsAccounts(tmp_path)
        events = []
        manager.configure_logging(lambda event, **fields: events.append({'event': event, **fields}))
        job = await manager.start_login()
        flow = manager.login_jobs[job['job_id']]
        record = {'accessKey':'ak', 'secretKey':'sk', 'securitytoken':'sts', 'domainId':'d',
                  'account':{'id':'u'}, 'expires_at':(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                  'refresh_token':'rt', 'verifier':flow.verifier, 'private':flow.private}
        account_id = await flow.on_success(record, 'd', 'u', 'Name')
        await manager.run_renewals()
        assert account_id in manager._renew_schedule
        manager._renew_schedule[account_id] = (record['expires_at'], 0)
        original = httpx.AsyncClient
        def disconnected(request):
            raise httpx.ConnectError('connection failed', request=request)
        monkeypatch.setattr(oauth.httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(disconnected), **kw))
        await manager.run_renewals()
        stored = oauth.SecretStore(tmp_path).read(account_id)
        assert not stored.get('refresh_pending')
        assert (await manager.credentials(account_id))['accessKey'] == 'ak'
        assert any(e.get('stage') == 'renewal_failed' and e.get('retryable') for e in events)
        manager._renew_retry[account_id] = 0
        calls = []
        async def refreshed(code, verifier, private, port, refresh_token=None):
            calls.append(refresh_token)
            return {**record, 'accessKey':'new', 'refresh_token':'new-rt', 'expires_at':(datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()}
        monkeypatch.setattr(oauth, 'exchange', refreshed)
        await manager.run_renewals()
        assert calls == ['rt']
        assert (await manager.credentials(account_id))['accessKey'] == 'new'
        assert any(e.get('stage') == 'renewal_succeeded' for e in events)
        await manager.close()
    asyncio.run(run())


def test_background_refresh_ignores_stale_schedule(tmp_path, monkeypatch):
    async def run():
        manager = CodeArtsAccounts(tmp_path)
        job = await manager.start_login()
        flow = manager.login_jobs[job['job_id']]
        record = {'accessKey':'ak', 'secretKey':'sk', 'securitytoken':'sts', 'domainId':'d',
                  'account':{'id':'u'}, 'expires_at':(datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
                  'refresh_token':'rt', 'verifier':flow.verifier, 'private':flow.private}
        account_id = await flow.on_success(record, 'd', 'u', 'Name')
        async def unexpected(*args, **kwargs):
            raise AssertionError('another process already refreshed')
        monkeypatch.setattr(oauth, 'exchange', unexpected)
        account = manager._load()['accounts'][0]
        result = await manager._oauth_credentials(account, force=True, expected_expiry='old')
        assert result['accessKey'] == 'ak'
        assert not oauth.SecretStore(tmp_path).read(account_id).get('refresh_pending')
        await manager.close()
    asyncio.run(run())


def test_service_start_renews_without_auto_checkin(tmp_path, monkeypatch):
    async def run():
        manager = CodeArtsAccounts(tmp_path)
        job = await manager.start_login()
        flow = manager.login_jobs[job['job_id']]
        record = {'accessKey':'ak', 'secretKey':'sk', 'securitytoken':'sts', 'domainId':'d',
                  'account':{'id':'u'}, 'expires_at':(datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat(),
                  'refresh_token':'rt', 'verifier':flow.verifier, 'private':flow.private}
        account_id = await flow.on_success(record, 'd', 'u', 'Name')
        renewed = asyncio.Event()
        async def refreshed(*args, **kwargs):
            renewed.set()
            return {**record, 'accessKey':'new', 'expires_at':(datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()}
        monkeypatch.setattr(oauth, 'exchange', refreshed)
        assert not (await manager.settings())['auto_checkin_enabled']
        await manager.start()
        await asyncio.wait_for(renewed.wait(), timeout=2)
        assert (await manager.credentials(account_id))['accessKey'] == 'new'
        await manager.close()
        assert manager.renewal_task is None
    asyncio.run(run())


@pytest.mark.parametrize('rejected', [False, True])
def test_refresh_uncertainty_and_explicit_rejection(tmp_path, monkeypatch, rejected):
    original = httpx.AsyncClient
    def handler(request):
        if rejected:
            return httpx.Response(400, json={'error':'invalid_grant'})
        raise httpx.ReadTimeout('response lost', request=request)
    monkeypatch.setattr(oauth.httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    async def run():
        manager = CodeArtsAccounts(tmp_path)
        events = []
        manager.configure_logging(lambda event, **fields: events.append({'event': event, **fields}))
        job = await manager.start_login()
        flow = manager.login_jobs[job['job_id']]
        record = {'accessKey':'ak', 'secretKey':'sk', 'securitytoken':'sts', 'domainId':'d',
                  'account':{'id':'u'}, 'expires_at':(datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat(),
                  'refresh_token':'rt', 'verifier':flow.verifier, 'private':flow.private}
        account_id = await flow.on_success(record, 'd', 'u', 'Name')
        if rejected:
            with pytest.raises(AccountManagerError):
                await manager.credentials(account_id)
        else:
            assert (await manager.credentials(account_id))['accessKey'] == 'ak'
        auth = (await manager.snapshot())['accounts'][0]['auth']
        assert auth['status'] == ('reauthorize' if rejected else 'valid')
        assert auth['reason'] == ('rejected' if rejected else 'unconfirmed')
        if rejected:
            with pytest.raises(AccountManagerError, match='拒绝'):
                await manager.credentials(account_id)
        else:
            assert (await manager.credentials(account_id))['accessKey'] == 'ak'
            assert (await manager.credentials(account_id))['accessKey'] == 'ak'
            assert sum(e.get('stage') == 'renewal_unconfirmed_usable' for e in events) == 1
            failed = next(e for e in events if e.get('stage') == 'renewal_failed')
            assert failed['cause_type'] == 'ReadTimeout' and failed['failure_phase'] == 'transport'
            assert 'response lost' not in json.dumps(events)
        await manager.close()
    asyncio.run(run())


@pytest.mark.parametrize('response,expected_cause', [
    (httpx.Response(200, json={'credentials': {}}), 'KeyError'),
    (httpx.Response(200, json=[]), 'ValueError'),
    (httpx.Response(200, content=b'not json, secret-response'), 'JSONDecodeError'),
])
def test_malformed_refresh_response_records_safe_diagnostics(monkeypatch, response, expected_cause):
    original = httpx.AsyncClient
    monkeypatch.setattr(oauth.httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(lambda request: response), **kw))
    _, _, private = oauth.new_material()
    async def run():
        with pytest.raises(AccountManagerError) as caught:
            await oauth.exchange(None, 'verifier-secret', private, 0, refresh_token='refresh-secret')
        error = caught.value
        assert error.failure_phase == 'response_parse'
        assert error.cause_type == expected_cause
        assert error.upstream_status == 200
        assert not getattr(error, 'safe_to_retry', False)
        assert 'secret' not in str(error)
    asyncio.run(run())


def test_pending_credentials_survive_manager_restart_without_refresh(tmp_path, monkeypatch):
    async def run():
        manager = CodeArtsAccounts(tmp_path)
        job = await manager.start_login()
        flow = manager.login_jobs[job['job_id']]
        record = {'accessKey':'ak', 'secretKey':'sk', 'securitytoken':'sts', 'domainId':'d',
                  'account':{'id':'u'}, 'expires_at':(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                  'refresh_token':'rt', 'verifier':flow.verifier, 'private':flow.private}
        account_id = await flow.on_success(record, 'd', 'u', 'Name')
        record['refresh_pending'] = True
        oauth.SecretStore(tmp_path).write(account_id, record)
        await manager.close()
        async def unexpected(*args, **kwargs):
            raise AssertionError('must not replay an uncertain refresh')
        monkeypatch.setattr(oauth, 'exchange', unexpected)
        manager = CodeArtsAccounts(tmp_path)
        await manager.run_renewals()
        assert (await manager.credentials(account_id))['accessKey'] == 'ak'
        assert (await manager.snapshot())['accounts'][0]['auth']['reason'] == 'unconfirmed'
        await manager.close()
    asyncio.run(run())


def test_cancelled_refresh_propagates_but_preserves_valid_credential(tmp_path, monkeypatch):
    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError()
    monkeypatch.setattr(oauth, 'exchange', cancelled)
    async def run():
        manager = CodeArtsAccounts(tmp_path)
        job = await manager.start_login()
        flow = manager.login_jobs[job['job_id']]
        record = {'accessKey':'ak', 'secretKey':'sk', 'securitytoken':'sts', 'domainId':'d',
                  'account':{'id':'u'}, 'expires_at':(datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat(),
                  'refresh_token':'rt', 'verifier':flow.verifier, 'private':flow.private}
        account_id = await flow.on_success(record, 'd', 'u', 'Name')
        with pytest.raises(asyncio.CancelledError):
            await manager.credentials(account_id)
        assert oauth.SecretStore(tmp_path).read(account_id)['refresh_pending'] is True
        assert (await manager.credentials(account_id))['accessKey'] == 'ak'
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
        started = next(event for event in events if event.get('stage') == 'started')
        assert started['listen_port'] == started['authorization_port'] == int(parse_qs(urlsplit(job['authorization_url']).query)['port'][0])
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
        assert all(event.get('job_id') == flow.id for event in events if event['event'] == 'codearts_login')
        assert any(event.get('upstream_status') == 400 and event.get('upstream_code') == 'invalid_grant' for event in events)
        await manager.close()
    asyncio.run(run())
