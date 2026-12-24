import asyncio
import time

import httpx
import pytest

from codebuddy_proxy import loomy_protocol as protocol
from codebuddy_proxy.loomy_accounts import LoomyAccounts, AccountManagerError


@pytest.mark.parametrize('mode', ['rotate', 'missing', 'deleted', 'wrong_user'])
def test_website_relogin_roundtrip(tmp_path, mode):
    async def run():
        store = LoomyAccounts(tmp_path)
        old = dict(id='a', uid='user', phone='13800138000', session='old-model')
        other = dict(id='b', uid='other', phone='13900139000', session='other-model')
        store._save([old, other])
        before = store.path.read_bytes()
        events = []
        store.configure_logging(lambda event, **fields: events.append(fields))
        store.device_evidence.note(old)
        store.device_evidence.note(old)
        assert len(events) == 1 and events[0]['upstream_code'] == 'WEBSITE_SESSION_MISSING'
        assert not (await store.snapshot())['accounts'][0]['website_session_present']

        def respond(request):
            headers = {}
            if request.url.path.endswith('/auth/login'):
                data = {'userId': 'user'}
                if mode != 'missing':
                    headers['set-cookie'] = 'loomy_web_session=initial; Path=/; Secure; HttpOnly'
            else:
                assert request.url.path.endswith('/auth/model-session')
                data = dict(userId='other' if mode == 'wrong_user' else 'user',
                            baseUrl=protocol.API_URL, session='new-model', expiresAt=9999999999999)
                if mode == 'rotate':
                    headers['set-cookie'] = 'loomy_web_session=rotated-secret; Path=/; Secure; HttpOnly'
                if mode == 'deleted':
                    headers['set-cookie'] = 'loomy_web_session=; Max-Age=0; Path=/; Secure'
            return httpx.Response(200, json={'success': True, 'data': data}, headers=headers)

        async with (httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client,
                    httpx.AsyncClient() as stale, httpx.AsyncClient() as unrelated):
            store.jobs['earlier'] = dict(target='a', client=stale)
            store.jobs['different'] = dict(target='b', client=unrelated)
            store.device_evidence.cache.update({'a': object(), 'b': object()})
            store.reward_challenges.update({'a': object(), 'b': object()})
            store.jobs['job'] = dict(phone=old['phone'], target='a', expires=time.time()+30,
                                     client=client, msgid='test')
            if mode != 'rotate':
                with pytest.raises(AccountManagerError):
                    await store.login('job', '123456')
                assert store.path.read_bytes() == before
                assert 'earlier' in store.jobs and not stale.is_closed
                assert set(store.device_evidence.cache) == {'a', 'b'}
                return
            assert (await store.login('job', '123456'))['account_id'] == 'a'
            assert set(store.jobs) == {'different'}
            assert stale.is_closed and not unrelated.is_closed
            assert set(store.reward_challenges) == set(store.device_evidence.cache) == {'b'}
            with pytest.raises(AccountManagerError):
                await store.login('earlier', '123456')
        restarted = LoomyAccounts(tmp_path)
        saved = {a['id']: a for a in restarted._load()}
        assert saved['a']['website_cookie'] == 'rotated-secret'
        assert saved['b'] == other
        snapshot = await restarted.snapshot()
        assert next(a for a in snapshot['accounts'] if a['id'] == 'a')['website_session_present']
        for secret in ['rotated-secret', 'new-model']:
            assert secret not in str(snapshot) + str(events)
            assert secret.encode() not in store.path.read_bytes()
    asyncio.run(run())


def test_old_login_cleanup_cannot_cancel_new_consent(tmp_path):
    async def run():
        evidence = LoomyAccounts(tmp_path).device_evidence
        old = {'id': 'prior'}
        new = {'id': 'current'}
        evidence.jobs['a'] = new
        await evidence.cancel('a', expected=old)
        assert evidence.jobs['a'] is new
    asyncio.run(run())


def test_cookie_rotation_during_model_renewal(tmp_path, monkeypatch):
    async def run():
        store = LoomyAccounts(tmp_path)
        store._save([dict(id='a', uid='u', phone='13800138000', session='expired',
                          expires_at=0, website_cookie='first')])

        async def workspace(client, path, body):
            assert path == 'auth/model-session'
            client.cookies.set('loomy_web_session', 'second', domain='.xunfei.cn', path='/')
            return dict(userId='u', session='renewed', expiresAt=9999999999999, baseUrl=protocol.API_URL)

        monkeypatch.setattr(protocol, 'workspace', workspace)
        await store.get('a')
        assert LoomyAccounts(tmp_path)._load()[0]['website_cookie'] == 'second'
    asyncio.run(run())


@pytest.mark.parametrize("abandoned", [False, True])
def test_expired_login_closes_browser_and_http_client(tmp_path, abandoned):
    from unittest.mock import AsyncMock

    async def run():
        accounts = LoomyAccounts(tmp_path)
        browser, client = AsyncMock(), AsyncMock()
        accounts.jobs["expired"] = dict(expires=0, browser=browser, client=client, send_attempted=True)
        if abandoned:
            await accounts._expire_sms_jobs()
        else:
            with pytest.raises(AccountManagerError):
                await accounts.login("expired", "000000")
        assert not accounts.jobs
        browser.close.assert_awaited_once()
        client.aclose.assert_awaited_once()

    asyncio.run(run())
