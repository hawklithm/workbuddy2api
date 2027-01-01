import asyncio
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest
from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError

from codebuddy_proxy import codearts_accounts as accounts_module
from codebuddy_proxy import codearts_gateway as gateway
from codebuddy_proxy import codearts_oauth as oauth
from codebuddy_proxy.codearts_accounts import CodeArtsAccounts


def future(hours=1):
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


class CredentialAccounts:
    def __init__(self, root, credentials):
        self.root = root
        self._credentials = credentials

    async def get(self, account_id):
        return {'id': account_id, 'station': self._credentials[account_id]['station']}

    async def credentials(self, account_id):
        return dict(self._credentials[account_id])


def credentials(station, ak='ak'):
    return {'accessKey': ak, 'secretKey': 'sk', 'securitytoken': 'sts', 'domainId': 'domain',
            'expires_at': future(), 'station': station}


@pytest.mark.parametrize('value', ['', 'MAINLAND', ' international ', 'ap-southeast-1', 'global', 1, True])
def test_invalid_explicit_station_fails_before_any_network_or_job(tmp_path, monkeypatch, value):
    async def no_network(*args, **kwargs):
        raise AssertionError('network must not be touched for an invalid station')
    monkeypatch.setattr(oauth, 'exchange', no_network)
    monkeypatch.setattr(oauth.httpx, 'AsyncClient', no_network)
    async def run():
        manager = CodeArtsAccounts(tmp_path)
        with pytest.raises(AccountManagerError) as caught:
            await manager.start_login(station=value)
        assert caught.value.status_code == 400
        assert manager.login_jobs == {}
        assert not manager.path.exists()
    asyncio.run(run())


def test_international_authorization_url_wraps_nested_portal_and_keeps_domestic_url(tmp_path):
    async def run():
        manager = CodeArtsAccounts(tmp_path)
        job = await manager.start_login(station='international')
        flow = manager.login_jobs[job['job_id']]
        outer = urlsplit(job['authorization_url'])
        assert outer.scheme == 'https' and outer.netloc == 'auth.huaweicloud.com'
        assert outer.path == '/authui/login'
        outer_q = parse_qs(outer.query)
        assert outer_q == {'site': ['intl'], 'locale': ['en-us'], 'service': [unquote(outer_q['service'][0])]}
        nested = urlsplit(outer_q['service'][0])
        assert f'{nested.scheme}://{nested.netloc}{nested.path}' == 'https://codearts.ap-southeast-1.huaweicloud.com/portal/authorize'
        nested_q = parse_qs(nested.query)
        assert nested_q['locale'] == ['en-us']
        assert nested_q['port'] == [str(flow.port)]
        assert nested_q['code_challenge'] == [flow.challenge]
        assert nested_q['code_challenge_method'] == ['SHA-256']
        await manager.login_job(job['job_id'], cancel=True)
        assert job['authorization_url'].startswith('https://auth.huaweicloud.com/authui/login?site=intl&locale=en-us&service=')

        domestic = await manager.start_login()
        domestic_url = domestic['authorization_url']
        assert domestic_url.startswith('https://codearts.huaweicloud.com/portal/authorize?')
        assert parse_qs(urlsplit(domestic_url).query)['locale'] == ['zh-cn']
        await manager.login_job(domestic['job_id'], cancel=True)
        await manager.close()
    asyncio.run(run())


def test_dpop_htu_matches_actual_token_request_url(monkeypatch):
    original = httpx.AsyncClient
    seen = {}

    def handler(request):
        seen['url'] = str(request.url)
        seen['dpop'] = request.headers['DPoP']
        return httpx.Response(200, json={'credentials': {
            'access_key_id': 'new-ak', 'secret_access_key': 'new-sk', 'security_token': 'new-sts',
            'expiration': future()}, 'refresh_token': 'x'})

    monkeypatch.setattr(oauth.httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    _, _, private = oauth.new_material()

    async def run():
        result = await oauth.exchange('code', 'verifier', private, 12345)
        assert result['accessKey'] == 'new-ak'
    asyncio.run(run())
    assert seen['url'] == 'https://sts.cn-north-4.myhuaweicloud.com/v1/oauth2/tokens'
    payload = seen['dpop'].split('.')[1]
    payload = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
    assert payload['htu'] == seen['url'] and payload['htm'] == 'POST'


def test_international_identify_uses_only_its_signed_current_user_endpoint(monkeypatch):
    original = httpx.AsyncClient
    urls = []

    def handler(request):
        urls.append((request.url.host, request.url.path, request.headers.get('authorization')))
        return httpx.Response(200, json={'data': {'domain_id': 'd', 'user_id': 'u', 'user_name': 'Name'}})

    monkeypatch.setattr(oauth.httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    creds = {'accessKey': 'ak', 'secretKey': 'sk', 'securitytoken': 'sts'}
    assert asyncio.run(oauth.identify(creds, 'international')) == ('d', 'u', 'Name')
    assert len(urls) == 1
    host, path, auth = urls[0]
    assert host == 'snap-access.ap-southeast-1.myhuaweicloud.com'
    assert path == '/snap-manager/v1/current/user'
    assert auth.startswith('SDK-HMAC-SHA256 ')


def test_international_login_persists_and_refresh_keeps_station(tmp_path, monkeypatch):
    async def run():
        manager = CodeArtsAccounts(tmp_path)
        job = await manager.start_login(station='international')
        flow = manager.login_jobs[job['job_id']]
        record = {'accessKey': 'ak', 'secretKey': 'sk', 'securitytoken': 'sts', 'expires_at': future(),
                  'refresh_token': 'rt', 'verifier': flow.verifier, 'private': flow.private}
        account_id = await flow.on_success(record.copy(), 'domain', 'user', 'Name')
        assert account_id == hashlib.sha256(('international\0domain\0user').encode()).hexdigest()
        assert account_id != hashlib.sha256(('domain\0user').encode()).hexdigest()
        await manager.close()

        restarted = CodeArtsAccounts(tmp_path)
        snapshot = await restarted.snapshot()
        assert snapshot['accounts'][0]['station'] == 'international'
        creds = await restarted.credentials(account_id)
        assert creds['station'] == 'international'
        stored = oauth.SecretStore(tmp_path).read(account_id)
        assert stored['station'] == 'international'

        stored['expires_at'] = future(hours=0.0001)
        oauth.SecretStore(tmp_path).write(account_id, stored)

        async def refreshed(code, verifier, private, port, refresh_token=None):
            assert code is None and refresh_token == 'rt'
            return {**stored, 'accessKey': 'renewed-ak', 'refresh_token': 'rt2',
                    'expires_at': future(hours=2)}
        monkeypatch.setattr(oauth, 'exchange', refreshed)
        renewed = await restarted.credentials(account_id)
        assert renewed['accessKey'] == 'renewed-ak' and renewed['station'] == 'international'
        after = oauth.SecretStore(tmp_path).read(account_id)
        assert after['station'] == 'international' and after['accessKey'] == 'renewed-ak'
        assert (await restarted.get(account_id))['station'] == 'international'
        await restarted.close()
    asyncio.run(run())


def test_same_domain_user_does_not_collide_between_stations(tmp_path):
    async def run():
        manager = CodeArtsAccounts(tmp_path)
        legacy_id = hashlib.sha256(('domain\0user').encode()).hexdigest()
        mainland_job = await manager.start_login()
        mainland_flow = manager.login_jobs[mainland_job['job_id']]
        record = {'accessKey': 'ak', 'secretKey': 'sk', 'securitytoken': 'sts', 'expires_at': future(),
                  'refresh_token': 'rt', 'verifier': mainland_flow.verifier, 'private': mainland_flow.private}
        mainland_id = await mainland_flow.on_success(record.copy(), 'domain', 'user', 'Main')
        assert mainland_id == legacy_id
        intl_job = await manager.start_login(station='international')
        intl_flow = manager.login_jobs[intl_job['job_id']]
        intl_record = {**record, 'verifier': intl_flow.verifier, 'private': intl_flow.private}
        intl_id = await intl_flow.on_success(intl_record, 'domain', 'user', 'Intl')
        assert intl_id != mainland_id
        snapshot = await manager.snapshot()
        by_id = {a['id']: a for a in snapshot['accounts']}
        assert set(by_id) == {mainland_id, intl_id}
        assert by_id[mainland_id]['station'] == 'mainland'
        assert by_id[intl_id]['station'] == 'international'
        assert (await manager.credentials(mainland_id))['station'] == 'mainland'
        assert (await manager.credentials(intl_id))['station'] == 'international'
        await manager.close()
    asyncio.run(run())


def test_reauth_omitted_station_uses_existing_account_station(tmp_path):
    async def run():
        manager = CodeArtsAccounts(tmp_path)
        job = await manager.start_login(station='international')
        flow = manager.login_jobs[job['job_id']]
        record = {'accessKey': 'ak', 'secretKey': 'sk', 'securitytoken': 'sts', 'expires_at': future(),
                  'refresh_token': 'rt', 'verifier': flow.verifier, 'private': flow.private}
        account_id = await flow.on_success(record, 'domain', 'user', 'Name')
        again = await manager.start_login(account_id)
        assert again['authorization_url'].startswith('https://auth.huaweicloud.com/authui/login?site=intl&locale=en-us&service=')
        await manager.login_job(again['job_id'], cancel=True)
        await manager.close()
    asyncio.run(run())


def test_stored_station_mismatch_fails_closed_without_network(tmp_path):
    async def run():
        manager = CodeArtsAccounts(tmp_path)
        job = await manager.start_login(station='international')
        flow = manager.login_jobs[job['job_id']]
        record = {'accessKey': 'ak', 'secretKey': 'sk', 'securitytoken': 'sts', 'expires_at': future(),
                  'refresh_token': 'rt', 'verifier': flow.verifier, 'private': flow.private}
        account_id = await flow.on_success(record, 'domain', 'user', 'Name')
        stored = oauth.SecretStore(tmp_path).read(account_id)
        stored['station'] = 'mainland'
        oauth.SecretStore(tmp_path).write(account_id, stored)

        async def no_network(*args, **kwargs):
            raise AssertionError('mismatched credential must not be refreshed or used')
        import codebuddy_proxy.codearts_oauth as oauth_module
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(oauth_module, 'exchange', no_network)
        try:
            with pytest.raises(AccountManagerError, match='站点'):
                await manager.credentials(account_id)
        finally:
            monkeypatch.undo()
        assert (await manager.snapshot())['accounts'][0]['auth']['status'] == 'unavailable'

        stored = oauth.SecretStore(tmp_path).read(account_id)
        stored.pop('station')
        oauth.SecretStore(tmp_path).write(account_id, stored)
        with pytest.raises(AccountManagerError, match='站点'):
            await manager.credentials(account_id)

        state = json.loads(manager.path.read_text())
        state['accounts'][0]['station'] = 'mars'
        manager.path.write_text(json.dumps(state))
        with pytest.raises(AccountManagerError):
            await manager.snapshot()
        await manager.close()
    asyncio.run(run())


def test_desktop_session_station_inference_and_fail_closed(tmp_path, monkeypatch):
    session = {'domainId': 'domain', 'account': {'id': 'user', 'label': 'Name'},
               'accessKey': 'ak', 'secretKey': 'sk', 'securitytoken': 'sts', 'expires_at': future()}
    monkeypatch.setattr(accounts_module, '_read_desktop', lambda path: dict(session))
    monkeypatch.setenv('CODEARTS_USER_DATA', str(tmp_path / 'desktop'))

    async def run():
        manager = CodeArtsAccounts(tmp_path / 'proxy')
        profile = (await manager.list_desktop_profiles())['profiles'][0]
        assert profile['station'] == 'mainland'
        assert profile['profile_id'] == hashlib.sha256(('domain\0user').encode()).hexdigest()

        session['stationType'] = 'HC'
        profile = (await manager.list_desktop_profiles())['profiles'][0]
        assert profile['station'] == 'mainland'

        session.clear()
        session.update({'domainId': 'domain', 'account': {'id': 'user', 'label': 'Name'},
                        'accessKey': 'ak', 'secretKey': 'sk', 'securitytoken': 'sts', 'expires_at': future(),
                        'stationType': 'international'})
        profile = (await manager.list_desktop_profiles())['profiles'][0]
        assert profile['station'] == 'international'
        assert profile['profile_id'] == hashlib.sha256(('international\0domain\0user').encode()).hexdigest()
        account_id = (await manager.import_desktop(profile['profile_id']))['account_id']
        assert (await manager.snapshot())['accounts'][0]['station'] == 'international'
        assert (await manager.credentials(account_id))['station'] == 'international'

        for bad in ({'stationType': 'AP'}, {'stationType': 1}, {'station': 'mars'}, {'station': 'MAINLAND'}):
            session.pop('stationType', None)
            session.pop('station', None)
            session.update(bad)
            with pytest.raises(AccountManagerError, match='站点'):
                await manager.list_desktop_profiles()
        session.pop('station', None)
        session['stationType'] = 'HC'
        session['station'] = 'international'
        with pytest.raises(AccountManagerError, match='站点'):
            await manager.list_desktop_profiles()
    asyncio.run(run())


@pytest.mark.parametrize('stream', [False, True])
def test_mixed_accounts_route_models_inference_and_credits_by_station(tmp_path, monkeypatch, stream):
    original = httpx.AsyncClient
    calls = []

    def handler(request):
        calls.append((request.url.host, request.url.path))
        if request.url.path == '/v1/model/builtin':
            return httpx.Response(200, json={'builtinModels': [
                {'model_id': 'GLM-5.1', 'enable': True}, {'model_id': 'GLM-5.2', 'enable': True},
                {'model_id': 'disabled-model', 'enable': False}]})
        if request.url.path == '/snap-manager/v1/statistics/plugin':
            return httpx.Response(200, json={
                'package': {'is_token_package': True, 'package_name_en': 'Free'},
                'metrics': [{'name': 'usageTokenChatMessages', 'show': True,
                             'usage_token_num': 131, 'package_token_amount': 5000000}],
                'start_date': '2026-12-01', 'end_date': '2027-01-01'})
        if request.url.path == '/api/v2/chat/completions':
            if stream:
                return httpx.Response(200, content=b'data: [DONE]\n\n', headers={'Content-Type': 'text/event-stream'})
            return httpx.Response(200, json={'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'ok'}}]})
        raise AssertionError(request.url)

    monkeypatch.setattr(gateway.httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    accounts = CredentialAccounts(tmp_path, {
        'main': credentials('mainland', 'ak-main'),
        'intl': credentials('international', 'ak-intl'),
    })

    async def run():
        mainland_models = await gateway.models_for_account(accounts, 'main', refresh=True)
        intl_models = await gateway.models_for_account(accounts, 'intl', refresh=True)
        assert [m['id'] for m in mainland_models['data']] == ['GLM-5.1', 'GLM-5.2']
        assert [m['id'] for m in intl_models['data']] == ['GLM-5.1', 'GLM-5.2']
        for account_id in ('main', 'intl'):
            response = await gateway.forward_codearts({'model': 'GLM-5.1', 'messages': [], 'stream': stream},
                                                      accounts, account_id)
            assert response.status_code == 200
            if stream:
                assert b''.join([chunk async for chunk in response.body_iterator])
            credits = await gateway.credits_for_account(accounts, account_id)
            assert credits['status'] == 'ok' and credits['unit'] == 'tokens'
            assert credits['remaining'] == 5000000 - 131
    asyncio.run(run())
    hosts = [(host, path) for host, path in calls]
    assert hosts.count(('snap-access.cn-north-4.myhuaweicloud.com', '/v1/model/builtin')) == 1
    assert hosts.count(('snap-access.ap-southeast-1.myhuaweicloud.com', '/v1/model/builtin')) == 1
    assert hosts.count(('snap-access.cn-north-4.myhuaweicloud.com', '/api/v2/chat/completions')) == 1
    assert hosts.count(('snap-access.ap-southeast-1.myhuaweicloud.com', '/api/v2/chat/completions')) == 1
    assert hosts.count(('snap-access.cn-north-4.myhuaweicloud.com', '/snap-manager/v1/statistics/plugin')) == 1
    assert hosts.count(('snap-access.ap-southeast-1.myhuaweicloud.com', '/snap-manager/v1/statistics/plugin')) == 1


@pytest.mark.parametrize('row', [
    None,
    {'name': 'usageTokenChatMessages', 'show': False, 'usage_token_num': 1, 'package_token_amount': 10},
    {'name': 'usageTokenChatMessages', 'show': True, 'package_token_amount': 10},
    {'name': 'usageTokenChatMessages', 'show': True, 'usage_token_num': 1},
    {'name': 'usageTokenChatMessages', 'show': True, 'usage_token_num': 'abc', 'package_token_amount': 10},
    {'name': 'usageTokenChatMessages', 'show': True, 'usage_token_num': -1, 'package_token_amount': 10},
    {'name': 'usageTokenChatMessages', 'show': True, 'usage_token_num': True, 'package_token_amount': 10},
    {'name': 'usageTokenChatMessages', 'show': True, 'usage_token_num': None, 'package_token_amount': 'NaN'},
    {'name': 'usageTokenChatMessages', 'show': True, 'usage_token_num': 11, 'package_token_amount': 10},
    {'name': 'usageTokenChatMessages', 'show': True, 'usage_token_num': 10**400, 'package_token_amount': 10**401},
])
def test_token_plan_invalid_or_missing_counts_are_never_zero(tmp_path, monkeypatch, row):
    original = httpx.AsyncClient

    def handler(request):
        payload = {'package': {'is_token_package': True, 'package_name_en': 'Free'},
                   'metrics': [] if row is None else [row],
                   'start_date': '2026-12-01', 'end_date': '2027-01-01'}
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(gateway.httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    accounts = CredentialAccounts(tmp_path, {'intl': credentials('international')})
    result = asyncio.run(gateway.credits_for_account(accounts, 'intl'))
    assert result['status'] == 'unknown' and result['partial'] is True
    assert result['remaining'] is None and result['total'] is None and result['used'] is None
    assert result['packages'] == [] and result['unit'] == 'tokens' and result['plan'] == 'Free'
    assert result['start_date'] == '2026-12-01' and result['end_date'] == '2027-01-01'


def test_unsupported_checkin_never_requests_campaign_or_claims(tmp_path, monkeypatch):
    sent = []

    async def no_network(*args, **kwargs):
        sent.append((args, kwargs))
        raise AssertionError('international check-in must not touch the network')

    monkeypatch.setattr(gateway, '_open', no_network)
    original = httpx.AsyncClient
    monkeypatch.setattr(gateway.httpx, 'AsyncClient', lambda **kw: original(
        transport=httpx.MockTransport(lambda request: no_network(request)), **kw))

    accounts = CredentialAccounts(tmp_path, {'intl': credentials('international')})
    result = asyncio.run(gateway.checkin_status_for_account(accounts, 'intl'))
    assert result['status'] == 'unsupported' and result['claimable'] is False
    assert result['campaign_id'] is None
    assert sent == []

    manager = CodeArtsAccounts(tmp_path / 'proxy')
    manager.path.parent.mkdir(parents=True, exist_ok=True)
    manager.path.write_text(json.dumps({'accounts': [
        {'id': 'intl', 'identity': 'x' * 64, 'source': 'oauth', 'nickname': 'Intl', 'station': 'international'}],
        'active_account_id': None}))

    async def run():
        status = await manager.checkin_status('intl')
        assert status['status'] == 'unsupported' and status['claimable'] is False
        manual = await manager.checkin('intl')
        assert manual['status'] == 'unsupported' and manual['claimable'] is False
        await manager.settings({'auto_checkin_enabled': True})
        await manager.run_pending()
        snapshot = await manager.snapshot()
        assert snapshot['accounts'][0]['checkin']['status'] == 'unsupported'
        assert not (manager.runtime_path.parent / 'checkin-attempts.sqlite3').exists()
        await manager.close()
    asyncio.run(run())
    assert sent == []


@pytest.mark.parametrize('stream', [False, True])
def test_international_stop_normalization_and_domestic_unchanged(tmp_path, monkeypatch, stream):
    original = httpx.AsyncClient
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        if stream:
            return httpx.Response(200, content=b'data: [DONE]\n\n', headers={'Content-Type': 'text/event-stream'})
        return httpx.Response(200, json={'choices': []})

    monkeypatch.setattr(gateway.httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    accounts = CredentialAccounts(tmp_path, {
        'main': credentials('mainland'), 'intl': credentials('international')})

    async def run(body):
        response = await gateway.forward_codearts({'model': 'm', 'messages': [], 'stream': stream, **body},
                                                  accounts, 'intl')
        assert response.status_code == 200
        if stream:
            assert b''.join([chunk async for chunk in response.body_iterator])

    asyncio.run(run({'stop': 'zzz'}))
    assert sent[-1]['stop'] == ['zzz']
    asyncio.run(run({'stop': ['a', '', 3, None, 'b']}))
    assert sent[-1]['stop'] == ['a', 'b']
    for bad in ('', None, 7, ['', 1]):
        asyncio.run(run({'stop': bad}))
        assert 'stop' not in sent[-1]

    async def domestic():
        response = await gateway.forward_codearts({'model': 'm', 'messages': [], 'stream': stream, 'stop': 'zzz'},
                                                  accounts, 'main')
        assert response.status_code == 200
        if stream:
            assert b''.join([chunk async for chunk in response.body_iterator])
    asyncio.run(domestic())
    assert sent[-1]['stop'] == 'zzz'
