"""离线验证 WorkBuddy 三条业务链路的同账号认证与重新登录边界。"""
import asyncio
import json
import time

import httpx
import pytest

from codebuddy_proxy import __main__ as proxy
from codebuddy_proxy.account_credits import CreditsError, workbuddy_credits
from codebuddy_proxy.account_manager import AccountManager
from codebuddy_proxy.account_store import AccountStore
from codebuddy_proxy.backend_profile import DOMESTIC_PROFILE
from codebuddy_proxy.session_routing import SessionRouting
from codebuddy_proxy.workbuddy_auth import ensure, recover
from buddy_agent_auth.providers.codebuddy.client import CodeBuddyError, LoginRequired
from test_account_integration import make_client


def save(client, token, refresh, expiry=None):
    client._save_session({**client.session, 'auth': {
        'accessToken': token, 'refreshToken': refresh, 'expiresAt': expiry or int(time.time()+86400)*1000}})


@pytest.fixture
def managed(tmp_path, monkeypatch):
    source = make_client(tmp_path, DOMESTIC_PROFILE, 'user')
    save(source, 'private-old', 'private-rt')
    store = AccountStore(tmp_path/'accounts')
    account = store.import_client(source)
    manager = AccountManager(store)
    client = store.get_client(account)
    state = proxy.ProxyState(client, None, None, account_manager=manager)
    monkeypatch.setattr(proxy, 'proxy_state', state)
    monkeypatch.setattr(client, '_request', lambda *a, **k: pytest.fail('unexpected refresh'))
    yield manager, account, client, state
    manager.close()


def response(request):
    path = request.url.path
    if path.endswith('checkin-activity-status'):
        return httpx.Response(200, json={'code':0, 'data':{'today_checked_in':True}})
    if '/billing/' in path:
        return httpx.Response(200, json={'code':0, 'data':{'Packages':[], 'Accounts':[]}})
    return httpx.Response(200, headers={'content-type':'text/event-stream'}, text=(
        'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
        'data: [DONE]\n\n'))


def test_fresh_login_reused_for_first_ten_minutes(managed, monkeypatch):
    """模拟重新登录后短时间内反复查积分、签到状态和聊天。"""
    from types import SimpleNamespace
    from buddy_agent_auth.providers.codebuddy import client as auth_module

    manager, account, client, state = managed
    # 1. 使用独立客户端写入新登录，保留代理中已有的旧客户端。
    save(AccountStore(manager.store.root).get_client(account), 'fresh', 'fresh-refresh')
    start = time.time()
    clock = SimpleNamespace(time=lambda: start, monotonic=time.monotonic)
    monkeypatch.setattr(auth_module, 'time', clock)

    async def handle(self, request):
        assert request.headers['authorization'] == 'Bearer fresh'
        return response(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', handle)

    async def run():
        # 2. 验证历史失败时间点，夹具会在任何主动刷新时直接报错。
        for offset in (0, 45, 360, 600):
            clock.time = lambda elapsed=offset: start + elapsed
            body = {'model':'test','stream':False,'messages':[{'role':'user','content':'ok'}]}
            credit, check, chat = await asyncio.gather(
                workbuddy_credits(client), manager.checkins.check_status(account),
                proxy._forward_chat_once_impl(body, 'openai', {}, state.for_request()))
            assert credit['remaining'] == 0 and check['checked'] and chat.status_code == 200
    asyncio.run(run())


def test_three_simultaneous_401_use_one_rotation(managed, monkeypatch):
    manager, account, client, state = managed
    rotations, old, new = [], [], []
    def rotate(*args, **kwargs):
        rotations.append(kwargs['headers']['X-Refresh-Token'])
        return {'data': {'accessToken':'private-new','refreshToken':'private-new-rt','expiresIn':86400}}
    monkeypatch.setattr(client, '_request', rotate)

    async def run():
        gate = asyncio.Event()
        async def handle(self, request):
            if request.headers['authorization'] == 'Bearer private-old':
                old.append(request.url.path)
                if len(old) == 3:
                    gate.set()
                await asyncio.wait_for(gate.wait(), 4)
                return httpx.Response(401, json={'code':401})
            assert request.headers['authorization'] == 'Bearer private-new'
            new.append(request.url.path)
            return response(request)
        monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', handle)
        body = {'model':'test','stream':False,'messages':[{'role':'user','content':'ok'}]}
        credit, check, chat = await asyncio.gather(
            workbuddy_credits(client), manager.checkins.check_status(account),
            proxy._forward_chat_once_impl(body, 'openai', {}, state.for_request()))
        assert credit['remaining'] == 0 and check['checked'] and chat.status_code == 200
    asyncio.run(run())
    assert rotations == ['private-rt'] and len(old) == 3 and len(new) == 5
    # 1. 进程重建后，短期自动保活不能重复刷新。
    other = AccountStore(manager.store.root).get_client(account)
    monkeypatch.setattr(other, '_request', lambda *a, **kw: pytest.fail('reused refresh'))
    assert other.refresh()
    assert not other.refresh_rejected('Bearer private-new')
    assert other.refresh_rejected('Bearer private-old')


@pytest.mark.parametrize('first', ['credits','checkin'])
def test_revocation_persisted_and_login_recovers(managed, monkeypatch, first, caplog):
    manager, account, client, state = managed
    sends, rotations = [], []
    def revoke(*args, **kwargs):
        rotations.append(1)
        raise CodeBuddyError('HTTP 401 {"code":12153,"error":"invalid_grant","msg":"refresh token revoked private-rt"}')
    monkeypatch.setattr(client, '_request', revoke)
    async def upstream(self, req):
        sends.append(req.url.path)
        if req.headers['authorization'] == 'Bearer private-old':
            return httpx.Response(401, text='unauthorized')
        return response(req)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', upstream)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=proxy.app),base_url='http://127.0.0.1') as http:
            base = '/admin/api/accounts/'+account
            if first == 'checkin':
                await http.get(base+'/checkin-status')
            assert (await http.get(base+'/credits')).json()['error'] == 'login_required'
            check = (await http.get(base+'/checkin-status')).json()
            assert check['login_required'] and '重新登录' in check['error']
            assert (await http.get('/admin/api/accounts')).json()['accounts'][0]['login_required']
            assert SessionRouting(manager.store.root).login_required() == {account}
            assert len(sends) == len(rotations) == 1
            other = AccountStore(manager.store.root).get_client(account)
            with pytest.raises(LoginRequired):
                ensure(other)
            assert not other.refresh_rejected('Bearer private-old')
            assert 'private-' not in client._rotation_file.read_text(encoding='utf8') + caplog.text
            # 1. 凭据文件更换后，旧拒绝与退避同时失效。
            save(client, 'private-login', 'private-new-login-rt')
            assert not manager.login_required()
            assert (await http.get(base+'/credits')).status_code == 200
            assert (await http.get(base+'/checkin-status')).json()['checked']
            assert len(rotations) == 1
    asyncio.run(run())


def test_late_rejection_does_not_revoke_new_login(managed, monkeypatch):
    manager, account, client, _ = managed
    def late(*a, **kw):
        save(client, 'login-new', 'login-new-rt')
        raise CodeBuddyError('invalid_grant')
    monkeypatch.setattr(client, '_request', late)
    assert not recover(client, 'Bearer private-old', 'credits')
    assert not manager.login_required()
    ensure(client)
    assert client.auth_headers()['Authorization'] == 'Bearer login-new'


def test_new_login_during_machine_sync_never_rotated(managed, monkeypatch):
    manager, account, client, _ = managed
    monkeypatch.setattr(client, '_get_machine_id', lambda: save(client,'login-new','login-new-rt'))
    assert client.refresh_rejected('Bearer private-old')
    assert client.auth_headers()['Authorization'] == 'Bearer login-new'


def test_legacy_status_only_on_missing_endpoint(managed, monkeypatch):
    manager, account, client, _ = managed
    paths = []
    async def handle(self, req):
        paths.append(req.url.path.split('/')[-1])
        if len(paths) == 1:
            return httpx.Response(404)
        return httpx.Response(200,json={'code':200,'data':{'todayCheckedIn':True}})
    monkeypatch.setattr(httpx.AsyncHTTPTransport,'handle_async_request', handle)
    assert asyncio.run(manager.checkins.check_status(account))['checked']
    assert paths == ['checkin-activity-status','checkin-status']


def test_expired_token_business_code_revocation(managed, monkeypatch):
    manager, account, client, _ = managed
    save(client,'private-old','private-rt',1)
    monkeypatch.setattr(client, '_request', lambda *a, **kw:{'code':12153})
    with pytest.raises(CreditsError, match='login_required'):
        asyncio.run(workbuddy_credits(client))
    assert manager.login_required() == {account}


def test_rejected_refresh_backoff_survives_restart_but_not_login(managed, monkeypatch):
    manager, account, client, _ = managed
    from urllib.error import HTTPError
    calls = []
    def refused(*args, **kw):
        calls.append(1)
        raise CodeBuddyError("authentication temporarily denied") from HTTPError(
            'https://example.invalid',403,'denied',{},None)
    monkeypatch.setattr(client, '_request', refused)
    assert not recover(client, 'Bearer private-old', 'checkin')
    state = json.loads(client._rotation_file.read_text(encoding='utf8'))
    assert 21580 < state['retry_at'] - time.time() <= 21600
    assert not manager.login_required()
    fresh = AccountStore(manager.store.root).get_client(account)
    monkeypatch.setattr(fresh, '_request', refused)
    assert not fresh.refresh_rejected('Bearer private-old')
    assert calls == [1]
    save(client, 'new-login', 'new-login-rt')
    monkeypatch.setattr(fresh, '_request', lambda *a, **k:{'data':{'accessToken':'rotated', 'expiresIn':3600}})
    assert fresh.refresh_rejected('Bearer new-login')
    assert fresh.auth_headers()['Authorization'] == 'Bearer rotated'


def test_pending_rotation_after_timeout_is_not_replayed(managed, monkeypatch):
    manager, account, client, _ = managed
    def timeout(*args, **kw):
        raise TimeoutError("request already sent")
    monkeypatch.setattr(client, '_request', timeout)
    assert not recover(client, 'Bearer private-old', 'credits')
    fresh = AccountStore(manager.store.root).get_client(account)
    monkeypatch.setattr(fresh, '_request', lambda *a, **kw: pytest.fail('unsafe replay'))
    assert not fresh.refresh_rejected('Bearer private-old')
    assert account in manager.login_required()


def test_credit_retry_discards_previous_generation(managed, monkeypatch):
    _, _, client, _ = managed
    requests = []
    async def handle(self, req):
        requests.append(req.url.path)
        if len(requests) == 2:
            return httpx.Response(200, json={'code':401})
        return response(req)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', handle)
    monkeypatch.setattr(client, '_request', lambda *a, **kw:{'data':{'accessToken':'new-access','expiresIn':3600}})
    assert not asyncio.run(workbuddy_credits(client))['partial']
    assert len(requests) == 5 and requests[:2] == requests[2:4]


def test_cached_failure_discarded_after_new_login(managed):
    from codebuddy_proxy.balance_cache import BalanceCache
    manager, account, client, _ = managed
    cache = BalanceCache()
    async def run():
        seen = []
        async def fetch():
            seen.append(1)
            if len(seen) == 1:
                raise CreditsError('login_required')
            return {'remaining': 3, 'partial': False}
        with pytest.raises(CreditsError):
            await cache.get(manager.store.root, 'workbuddy', account, fetch)
        save(client, 'login-new', 'login-new-rt')
        assert (await cache.get(manager.store.root, 'workbuddy', account, fetch))['remaining'] == 3
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["timeout", "unavailable"])
def test_billing_read_retries_once_without_secrets(managed, monkeypatch, caplog, failure):
    """只读请求允许一次瞬时故障，不能把异常原文写入日志。"""
    manager, account, client, _ = managed
    calls = {}

    async def handle(self, request):
        # 1. 每条路径首次请求失败，第二次恢复。
        path = request.url.path
        calls[path] = calls.get(path, 0) + 1
        if calls[path] == 1:
            if failure == "timeout":
                raise httpx.ReadTimeout("private-old")
            return httpx.Response(503, text="private-old")
        return response(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    assert not asyncio.run(workbuddy_credits(client))["partial"]
    assert asyncio.run(manager.checkins.check_status(account))["checked"]
    assert len(calls) == 4 and set(calls.values()) == {2}
    assert "attempt=1" in caplog.text and "private-old" not in caplog.text


def test_billing_rate_limit_stops_queries_and_never_claims_twice(managed, monkeypatch):
    """限流时不能继续查分包、刷新认证或将错误响应解析为签到成功。"""
    from daily_checkin.workbuddy import CHECKIN_PATH, STATUS_PATH
    manager, _, client, _ = managed
    calls = []

    async def handle(self, req):
        calls.append(req.url.path)
        return httpx.Response(503 if req.url.path == CHECKIN_PATH else 429,
                              json={"code": 0, "data": {"today_checked_in": True}})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    with pytest.raises(CreditsError, match="rate_limited"):
        asyncio.run(workbuddy_credits(client))
    for path, status in ((STATUS_PATH, 429), (CHECKIN_PATH, 503)):
        result = asyncio.run(manager.checkins._forward_request(client, "POST", path))
        assert result.status_code == status
    assert len(calls) == 3


@pytest.mark.parametrize("payload", [{}, {"accessToken": "x", "refreshToken": []}])
def test_malformed_rotation_cannot_reuse_grant(managed, monkeypatch, payload):
    """刷新结果不确定时保留在途标记，禁止再次提交。"""
    manager, account, client, _ = managed
    monkeypatch.setattr(client, "_request", lambda *a, **kw: {"data": payload})
    assert not recover(client, "Bearer private-old", "credits")
    assert account in manager.login_required()
    monkeypatch.setattr(client, "_request", lambda *a, **kw: pytest.fail("replay"))
    assert not client.refresh_rejected("Bearer private-old")


def test_refresh_http_error_redacts_upstream_body(managed, monkeypatch):
    """验证真实 HTTP 错误解析路径保留业务分类并移除敏感响应。"""
    import io
    import urllib.request
    from urllib.error import HTTPError
    _, _, client, _ = managed

    def rejected(request, **kwargs):
        raise HTTPError(request.full_url, 401, "unauthorized", {},
                        io.BytesIO(b'{"code":12153,"detail":"private-rt"}'))

    monkeypatch.setattr(urllib.request, "urlopen", rejected)
    with pytest.raises(CodeBuddyError, match="invalid_grant") as caught:
        type(client)._request(client, "POST", client._auth_path("/auth/token/refresh"), body={})
    assert "private-rt" not in str(caught.value)
