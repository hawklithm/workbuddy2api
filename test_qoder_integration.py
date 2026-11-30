import asyncio
import hashlib
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from threading import RLock
from types import SimpleNamespace

from buddy_agent_auth.providers.qoder import login
from codebuddy_proxy.qoder_accounts import QoderAccounts
from daily_checkin import qoder
from codebuddy_proxy.admin_api import create_admin_router


def test_login_pkce_and_secret_free_snapshot(tmp_path, monkeypatch):
    async def run():
        manager = QoderAccounts(tmp_path)
        job = await manager.start_login()
        query = parse_qs(urlparse(job['auth_url']).query)
        session = manager.jobs[job['id']]
        import base64
        expected = base64.urlsafe_b64encode(hashlib.sha256(session['verifier'].encode()).digest()).rstrip(b'=').decode()
        assert query['challenge'] == [expected]
        assert query['redirect_uri'] == ['qoder-work-cn://']

        async def fake_poll(session, client):
            return {'uid': '123', 'nickname': 'name', 'token': 'secret', 'refresh_token': 'drt-secret'}
        monkeypatch.setattr(login, 'poll', fake_poll)
        assert (await manager.job(job['id']))['status'] == 'succeeded'
        view = await manager.snapshot()
        assert view['accounts'][0]['uid'] == '123'
        assert 'secret' not in str(view)
        other = await manager.start_login(view['accounts'][0]['id'])
        async def wrong_user(session, client):
            return {'uid': '456', 'nickname': '', 'token': 'wrong', 'refresh_token': ''}
        monkeypatch.setattr(login, 'poll', wrong_user)
        assert (await manager.job(other['id']))['status'] == 'failed'
        assert manager._load()['accounts'][0]['token'] == 'secret'
    asyncio.run(run())


def test_campaign_queries_and_claim_results():
    async def run():
        seen = []
        account = {'uid': '123', 'token': 'secret'}
        campaign = {'campaignId': 'daily/1', 'campaignKey': 'daily', 'claimStatus': 'CLAIMABLE',
                    'actionType': 'CLAIM_BENEFIT', 'benefit': {'kind': 'CREDITS'}}
        def handler(request):
            seen.append(request)
            if request.method == 'GET':
                return httpx.Response(200, json={'showCampaign': True, 'campaigns': [campaign]})
            return httpx.Response(200, json={'status': 'BLOCKED', 'failureCode': 'SAME_PERSON_ALREADY_CLAIMED'})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert (await qoder.checkin(account, client))['status'] == 'unchecked'
            assert (await qoder.checkin(account, client, True))['status'] == 'unknown'
        assert len(seen) == 3
        assert not any(key.startswith('cosy-machine') for key in seen[0].headers)
        assert seen[-1].url.raw_path.endswith(b'daily%2F1/claim')
    asyncio.run(run())


def test_device_poll_and_refresh_protocol():
    async def run():
        requests = []
        def handler(request):
            requests.append(request)
            if request.url.path.endswith('/poll'):
                return httpx.Response(200, json={'data': {'token': 'dt-old', 'refresh_token': 'drt-old'}})
            if request.url.path.endswith('/userinfo'):
                assert request.headers['authorization'] == 'Bearer dt-old'
                return httpx.Response(200, json={'id': 123, 'name': 'User'})
            if request.url.path.endswith('/refresh'):
                return httpx.Response(200, json={'token': 'dt-new', 'refresh_token': 'drt-new'})
            raise AssertionError(request.url.path)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            account = await login.poll(login.start('machine'), client)
            assert account['uid'] == '123'
            assert (await qoder.refresh(account, client))['token'] == 'dt-new'
        assert requests[0].url.params['challenge_method'] == 'S256'
        assert b'drt-old' in requests[-1].content
    asyncio.run(run())


def test_failed_or_empty_campaign_is_not_checked():
    async def run():
        account = {'uid': '1', 'token': 'secret'}
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={'showCampaign': False, 'campaigns': []}))) as client:
            assert (await qoder.checkin(account, client, True))['status'] == 'unknown'
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(401))) as client:
            with pytest.raises(httpx.HTTPStatusError):
                await qoder.checkin(account, client)
    asyncio.run(run())


def test_admin_routes_require_write_marker_and_never_expose_verifier(tmp_path):
    manager = SimpleNamespace(_lock=RLock(), store=SimpleNamespace(root=tmp_path))
    app = FastAPI()
    app.include_router(create_admin_router(lambda: manager))
    with TestClient(app, client=('127.0.0.1', 12345), base_url='http://localhost') as client:
        assert client.post('/admin/api/qoder/logins', json={}).status_code == 403
        response = client.post('/admin/api/qoder/logins', json={}, headers={'X-Account-Manager': '1'})
        assert response.status_code == 202
        job = response.json()
        assert 'verifier' not in job
        assert client.post(f"/admin/api/qoder/logins/{job['id']}/poll").status_code == 403
        assert client.delete(f"/admin/api/qoder/logins/{job['id']}", headers={'X-Account-Manager': '1'}).json()['status'] == 'cancelled'
        snapshot = client.get('/admin/api/qoder/accounts').json()
        assert snapshot['accounts'] == []
        assert snapshot['settings'] == {'auto_checkin_enabled': False, 'keepalive_enabled': True}
        global_job = client.post('/admin/api/qoder-global/logins', json={}, headers={'X-Account-Manager': '1'}).json()
        assert urlparse(global_job['auth_url']).hostname == 'qoder.com'
        assert client.post(f"/admin/api/qoder/logins/{global_job['id']}/poll", headers={'X-Account-Manager': '1'}).status_code == 404
        assert client.delete(f"/admin/api/qoder-global/logins/{global_job['id']}", headers={'X-Account-Manager': '1'}).json()['status'] == 'cancelled'


def test_global_login_and_account_region_isolation(tmp_path, monkeypatch):
    async def run():
        cn, global_accounts = QoderAccounts(tmp_path), QoderAccounts(tmp_path, 'global')
        job = await global_accounts.start_login()
        url = urlparse(job['auth_url'])
        query = parse_qs(url.query)
        assert url.hostname == 'qoder.com'
        assert query['client_id'] == ['e883ade2-e6e3-4d6d-adf7-f92ceff5fdcb']
        assert 'redirect_uri' not in query and len(query['nonce'][0]) == 32
        async def fake_poll(session, client):
            assert session['region'] == 'global'
            return {'uid': '123', 'nickname': 'global', 'token': 'dt-global', 'refresh_token': 'drt-global'}
        monkeypatch.setattr(login, 'poll', fake_poll)
        assert (await global_accounts.job(job['id']))['status'] == 'succeeded'
        assert (await cn.snapshot())['accounts'] == []
        assert (await global_accounts.snapshot())['accounts'][0]['nickname'] == 'global'
        with pytest.raises(Exception) as error:
            await cn.job(job['id'])
        assert error.value.status_code == 404
    asyncio.run(run())


def test_global_checkin_uses_global_endpoint_and_native_headers(monkeypatch):
    async def run():
        monkeypatch.setattr(qoder, '_native_identity', lambda uid: {'machineToken': 'native-token', 'machineType': 'type', 'machineCode': 'code'})
        monkeypatch.setattr(qoder, '_desktop_info', lambda: {'version': '0.5.12', 'machineId': 'real-machine', 'machineOs': 'x86_64_win32', 'hostname': 'real-host'})
        seen = []
        def handler(request):
            seen.append(request)
            if request.url.path.endswith('/refresh'):
                return httpx.Response(200, json={'token': 'dt-new'})
            return httpx.Response(200, json={'showCampaign': True, 'campaigns': [{'campaignId': '1', 'campaignKey': 'daily', 'claimStatus': 'CLAIMABLE'}]})
        account = {'uid': '123', 'token': 'dt-old', 'refresh_token': 'drt-old'}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert (await qoder.checkin(account, client, region='global'))['status'] == 'unchecked'
            await qoder.refresh(account, client, region='global')
        assert all(request.url.host == 'openapi.qoder.sh' for request in seen)
        assert 'x-machine-id' not in seen[0].headers and 'x-session-id' not in seen[0].headers
        assert seen[0].headers['cosy-machineid'] == 'real-machine'
        assert seen[0].headers['cosy-machinehostname'] == 'real-host'
        assert seen[0].headers['cosy-machineos'] == 'x86_64_win32'
        assert seen[0].headers['cosy-version'] == '0.5.12'
        assert seen[0].headers['cosy-machinetoken'] == 'native-token'
        assert seen[1].headers['user-agent'] == 'Qoder/1.1.64'
    asyncio.run(run())


def test_global_missing_identity_reports_unknown(monkeypatch):
    async def run():
        monkeypatch.setattr(qoder, '_native_identity', lambda uid: None)
        monkeypatch.setattr(qoder, '_desktop_info', lambda: {'version': '0.5.12', 'machineId': 'desktop-machine', 'machineOs': 'x86_64_win32', 'hostname': 'host'})
        def handler(request):
            assert request.headers['cosy-machineid'] == 'desktop-machine'
            assert 'cosy-machinetoken' not in request.headers
            return httpx.Response(200, json={'showCampaign': True, 'campaigns': []})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await qoder.checkin({'uid': '1', 'token': 'secret'}, client, region='global')
        assert result['status'] == 'unknown'
        assert '机器身份' in result['message']
    asyncio.run(run())


def test_native_identity_reads_launcher_and_validates_component(tmp_path, monkeypatch):
    local = tmp_path / 'local'
    launcher = local / 'Qoder' / 'Qoder Launcher'
    launcher.mkdir(parents=True)
    install = tmp_path / 'installed'
    component = install / 'resources' / 'umid' / ('runtime-info.exe' if qoder.os.name == 'nt' else 'runtime-info')
    component.parent.mkdir(parents=True)
    component.touch()
    active = install / '.qoder-versions' / '0.5.12'
    active_component = active / 'resources' / 'umid' / component.name
    active_component.parent.mkdir(parents=True)
    active_component.touch()
    (active / 'Qoder.exe').touch()
    (launcher / 'state.ini').write_bytes(f'installDir={install}\nappExecutable=.qoder-versions\\0.5.12\\Qoder.exe\n'.encode('utf-16'))
    monkeypatch.setenv('LOCALAPPDATA', str(local))
    import io
    class Input(io.StringIO):
        def close(self):
            self.written = self.getvalue()
            super().close()
    captured = []
    def start(args, **kwargs):
        assert args == [str(active_component), '3', '--account-stdin']
        assert kwargs['cwd'] == active_component.parent
        process = SimpleNamespace(stdin=Input(), stdout=io.StringIO('log\n{"machineToken":"t","machineType":"x","machineCode":"c"}\n'), poll=lambda: 0, wait=lambda timeout: 0)
        captured.append(process)
        return process
    monkeypatch.setattr(qoder.subprocess, 'Popen', start)
    assert qoder._native_identity('123')['machineCode'] == 'c'
    assert '"account": "123"' in captured[0].stdin.written


def test_daily_claim_checks_all_eligible_and_rejects_ambiguous_conflicts(monkeypatch):
    async def run():
        daily = [
            {'campaignId': 'already', 'campaignKey': 'daily', 'claimStatus': 'CLAIMED', 'benefit': None},
            {'campaignId': 'new', 'campaignKey': 'daily', 'claimStatus': 'CLAIMABLE', 'actionType': 'CLAIM_BENEFIT', 'benefit': None},
        ]
        called = []
        def handler(request):
            called.append(request.method)
            if request.method == 'GET':
                return httpx.Response(200, json={'showCampaign': True, 'campaigns': daily})
            return httpx.Response(409, json={'errorCode': 'SAME_PERSON_ALREADY_CLAIMED'})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await qoder.checkin({'uid': 'u', 'token': 'secret'}, client, claim=True)
        assert result['status'] == 'unknown'
        assert called == ['GET', 'POST']
    asyncio.run(run())


def test_daily_text_ignores_promotion_in_link():
    item = {'campaignKey': 'daily', 'benefit': None, 'placements': [{'content': {'en': {'title': 'Daily credits', 'detailUrl': 'https://example.com/promo'}}}]}
    assert qoder._daily(item, 100)


def test_desktop_info_reads_active_version_and_desktop_identity(tmp_path, monkeypatch):
    import json
    install = tmp_path / 'active'
    (install / 'resources').mkdir(parents=True)
    (install / 'resources' / 'build-manifest.json').write_text(json.dumps({'productVersion': '0.5.12'}), encoding='utf-8')
    appdata = tmp_path / 'roaming'
    identity = appdata / 'com.qoder.app.stable' / 'auth.machine-id'
    identity.parent.mkdir(parents=True)
    identity.write_text('12345678-1234-4234-8234-123456789abc', encoding='utf-8')
    monkeypatch.setattr(qoder, '_installation', lambda: install)
    monkeypatch.setattr(qoder.sys, 'platform', 'win32')
    monkeypatch.setenv('APPDATA', str(appdata))
    monkeypatch.setattr(qoder.socket, 'gethostname', lambda: 'real-desktop')
    result = qoder._desktop_info()
    assert result['version'] == '0.5.12'
    assert result['machineId'] == '12345678-1234-4234-8234-123456789abc'
    assert result['hostname'] == 'real-desktop'


def test_global_daily_claim_and_already_status(monkeypatch):
    async def run():
        monkeypatch.setattr(qoder, '_native_identity', lambda uid: {'machineToken': 't', 'machineType': 'type', 'machineCode': 'code'})
        monkeypatch.setattr(qoder, '_desktop_info', lambda: {'version': '0.5.12', 'machineId': 'desktop-id', 'machineOs': 'x86_64_win32', 'hostname': 'host'})
        calls = []
        def handler(request):
            calls.append(request)
            if request.method == 'GET':
                return httpx.Response(200, json={'showCampaign': True, 'campaigns': [{'campaignId': '1', 'campaignKey': 'daily', 'claimStatus': 'CLAIMABLE', 'actionType': 'CLAIM_BENEFIT'}]})
            return httpx.Response(200, json={'status': 'CLAIMED'})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await qoder.checkin({'uid': 'u', 'token': 'secret'}, client, claim=True, region='global')
        assert result['status'] == 'checked'
        assert [r.method for r in calls] == ['GET', 'POST']
        assert all(r.headers['cosy-machineid'] == 'desktop-id' and r.headers['cosy-machinetoken'] == 't' for r in calls)
    asyncio.run(run())
