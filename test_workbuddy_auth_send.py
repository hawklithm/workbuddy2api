import json
import time
import asyncio
import base64
import httpx
import pytest
from types import SimpleNamespace
import codebuddy_proxy.__main__ as proxy
from buddy_agent_auth.providers.codebuddy.client import _expiry_ms


def test_incompatible_auth_module_stops_startup(monkeypatch, capsys):
    monkeypatch.setattr(proxy.CodeBuddyClient, 'refresh_rejected', None)
    assert proxy._run_proxy(SimpleNamespace(mock_dir=None)) == 1
    assert 'refresh_rejected' in capsys.readouterr().err


def test_expiry_sources():
    part = base64.urlsafe_b64encode(b'{"exp":123456}').decode().rstrip('=')
    assert _expiry_ms({'accessToken': 'x.' + part + '.x'}) == 123456000
    assert _expiry_ms({'accessToken': 'opaque'}) == 0
    assert _expiry_ms({'expiresAt': 42}) == 42


def test_expired_jwt_without_expires_at(tmp_path, monkeypatch):
    c = proxy.CodeBuddyClient(session_file=tmp_path / 'session.json')
    part = base64.urlsafe_b64encode(b'{"exp":123456}').decode().rstrip('=')
    c._save_session({'auth': {'accessToken': 'x.' + part + '.x', 'refreshToken': 'fake'},
                     'machineId': 'unit-test', 'account': {'uid': 'unit-test'}})
    calls = []

    def rotate(*args, **kwargs):
        calls.append(1)
        return {'data': {'accessToken': 'renewed', 'expiresIn': 3600, 'refreshToken': 'rotated'}}

    monkeypatch.setattr(c, '_request', rotate)
    c.ensure_authenticated(allow_login=False)
    c.ensure_authenticated(allow_login=False)
    assert calls == [1]
    assert c.auth_headers()['Authorization'] == 'Bearer renewed'


@pytest.mark.parametrize('revoked', [True, False])
@pytest.mark.parametrize('stream', [True, False])
def test_rejection_once(tmp_path, monkeypatch, stream, revoked):
    from codebuddy_proxy.session_routing import SessionRouting
    account = 'acct_' + '1' * 64
    c = proxy.CodeBuddyClient(session_file=tmp_path / f'account-{account}.json')
    c._save_session({'auth': {'accessToken': 'old-secret', 'refreshToken': 'refresh-secret'},
                     'machineId': 'unit-test', 'account': {'uid': 'unit-test'}})
    calls, events, sends = [], [], []
    def rotate(*args, **kwargs):
        calls.append(1)
        if revoked:
            raise proxy.CodeBuddyError('invalid_grant refresh token revoked refresh-secret')
        return {'data': {'accessToken': 'new-secret', 'expiresIn': 3600,
                         'refreshToken': 'new-refresh'}}
    monkeypatch.setattr(c, '_request', rotate)
    state = proxy.ProxyState(c, None, None)
    state.managed_auth = True
    state.traffic_account_id = account
    monkeypatch.setattr(proxy, 'proxy_state', state)
    state.write_log = lambda event, **fields: events.append((event, fields))
    async def reject(self, request):
        sends.append(request.headers['authorization'])
        return httpx.Response(401, text='Unauthorized', request=request,
                              headers={'www-authenticate': 'Bearer invalid_token session revoked old-secret'})
    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', reject)
    body = {'model': 'hy4flash-free', 'stream': stream, 'messages': [{'role':'user','content':'test'}]}
    try:
        result = asyncio.run(proxy._forward_chat_once_impl(body, 'openai', {}, state))
        assert result.status_code == 401
    except proxy.HTTPException as exc:
        assert not stream and exc.status_code == 401
    assert 'secret' not in json.dumps(events)
    assert any(k == 'workbuddy_auth_rejected' and e['session_revoked'] for k, e in events)
    if revoked:
        routes = SessionRouting(tmp_path)
        assert routes.login_required() == {account}
        target = dict(provider='workbuddy', account_id=account)
        routes.record('hy4flash-free', target, 'auth', True)
        routes.record('other', target, 'quota_window', True)
        assert sends == ['Bearer old-secret']
        assert any(k == 'workbuddy_auth_401' and e['refresh_revoked'] for k, e in events)
        assert not c.refresh_rejected('Bearer old-secret')
        assert calls == [1]
        c._save_session({**c.session, 'auth': {'accessToken': 'fresh-login'}})
        assert not routes.require_login(c, account, 'Bearer old-secret')
        assert not routes.login_required()
        assert not routes.model_status('hy4flash-free')[0]
        assert routes.model_status('other')[0][0]['reason'] == 'quota_window'
        return
    assert not SessionRouting(tmp_path).login_required()
    assert sends == ['Bearer old-secret', 'Bearer new-secret']
    assert calls == [1]
    assert c.session['auth']['expiresAt'] > time.time() * 1000
    assert [e['matches_disk'] for k,e in events if k == 'workbuddy_auth_send'] == [True, True]
    assert c.refresh_rejected('Bearer old-secret')
    assert not c.refresh_rejected('Bearer new-secret')
    assert calls == [1]


def test_refresh_preserves_unrotated_token_and_relative_expiry(tmp_path, monkeypatch):
    client = proxy.CodeBuddyClient(session_file=tmp_path / "client.json")
    client._save_session({"machineId": "test", "auth": {"refreshToken": "original"}})
    monkeypatch.setattr(client, "_request", lambda *a, **kw: {"data": {"accessToken": "new", "expiresIn": "600"}})
    assert client.refresh()
    assert client.session["auth"]["refreshToken"] == "original"
    assert client.session["auth"]["expiresAt"] > time.time() * 1000


@pytest.mark.parametrize("auth", [{}, {"accessToken": "opaque", "expiresAt": "invalid"},
                                  {"accessToken": "x.eyJleHAiOjF9.x"}])
def test_health_cannot_report_expired_or_missing_tokens_as_valid(monkeypatch, auth):
    client = SimpleNamespace(session={"auth": auth}, endpoint="test", profile=SimpleNamespace(key="test"))
    monkeypatch.setattr(proxy, "proxy_state", proxy.ProxyState(client, None, None))
    assert asyncio.run(proxy.health())["token_valid"] is False
