"""Exercise browser callback, account transactions and HTTP routing without live credentials."""
import asyncio
import json
import sqlite3
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from codebuddy_proxy import __main__ as proxy, trae_official as official
from codebuddy_proxy.trae_gateway import load_account
from codebuddy_proxy.trae_credentials import TraeAccountUnavailable


@pytest.fixture
def accounts(tmp_path, monkeypatch):
    # 1. Never use installed client files in tests.
    monkeypatch.setenv("APPDATA", str(tmp_path))
    for key in ("API_KEY", "API_BASE", "MODELS"):
        monkeypatch.delenv("TRAE_GLOBAL_" + key, raising=False)
    folder = official.storage()
    folder.mkdir(parents=True)
    (folder / "storage.json").write_text(json.dumps({
        "telemetry.machineId": "machine-secret", "iCubeAuthInfo://icube-dc:12345678": "unrelated"
    }))
    product = tmp_path / "product.json"
    product.write_text(json.dumps({"nameShort": "Trae", "appVersion": "3.6.13"}))
    monkeypatch.setenv("TRAE_GLOBAL_PRODUCT_JSON", str(product))
    store = official.GlobalAccounts(tmp_path)
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), _lock=threading.RLock(),
                              trae_global_accounts=store)
    monkeypatch.setattr(proxy, "proxy_state", SimpleNamespace(
        account_manager=manager, account_runtime=manager, enable_optimize_context=False,
        inbound_headers={}, logger=None, write_log=lambda *args, **kw: None))
    monkeypatch.setattr(proxy, "diagnostic", lambda *args, **kw: None)
    monkeypatch.setattr(proxy, "log_client_request", lambda *args, **kw: None)
    yield store
    asyncio.run(store.close())


def test_browser_login_and_relogin(accounts, monkeypatch, caplog):
    calls = []
    def send(self, req, **kwargs):
        calls.append(req.url.path)
        assert req.url.host == "grow-normal.trae.ai"
        if req.url.path.endswith("/ExchangeToken"):
            body = json.loads(req.content)
            assert body["AuthCode"] == "test-only" and body["CodeVerifier"]
            result = {"Token":"private-token", "TokenExpireDuration":259200000}
        else:
            assert req.headers["x-cloudide-token"] == "private-token"
            result = {"UserID":"uid", "ScreenName":"tester", "AIRegion":"SG"}
        return httpx.Response(200, json={"Result":result})
    monkeypatch.setattr(httpx.Client, "send", send)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=proxy.app), base_url="http://localhost") as api:
            base = "/admin/api/trae/logins"
            account = None
            for _ in range(2):
                result = await api.post(base+"?region=global", headers={"X-Account-Manager":"1"},
                                        json={"account_id":account} if account else {})
                assert result.status_code == 202, result.text
                job_id = result.json()["id"]
                for _ in range(200):
                    job = accounts.job(job_id)
                    if job["auth_url"] or job["status"] != "pending":
                        break
                    await asyncio.sleep(.05)
                assert job["auth_url"], job
                url = urlparse(job["auth_url"])
                assert url.hostname == "www.trae.ai"
                query = parse_qs(url.query)
                assert query["code_challenge_method"] == ["S256"]
                callback = query["auth_callback_url"][0]
                assert urlparse(callback).hostname == "127.0.0.1"
                async with httpx.AsyncClient(trust_env=False) as browser:
                    reply = await browser.get(callback, params={"authCodeInfo":json.dumps({"AuthCode":"test-only"})})
                    assert reply.status_code == 200
                await asyncio.wait_for(asyncio.wrap_future(accounts.jobs[job_id]["future"]), 10)
                job = (await api.get(base+"/"+job_id+"?region=global")).json()
                assert job["status"] == "succeeded", job
                assert account is None or job["account_id"] == account
                account = job["account_id"]
                assert accounts.snapshot()["active_account_id"] == account
                assert not (accounts.root.parent/"trae-cn").exists()
            result = await api.delete("/admin/api/trae/accounts/"+account+"?region=global",
                                      headers={"X-Account-Manager":"1"})
            assert result.status_code == 200 and not accounts.snapshot()["accounts"]
    asyncio.run(run())
    assert len(calls) == 4
    assert "private-token" not in caplog.text


def link(accounts, host=official.ACCOUNT):
    path = accounts.root / ("a"*32)
    path.mkdir()
    (path/"account.json").write_text(json.dumps({"uid":"uid"}))
    (path/"credentials.device.secret").touch()
    (path/"credentials.json").write_text(json.dumps({
        "auth":{"host":host, "userId":"uid", "jwt":"private-token", "jwt_exp":time.time()+200000,
                "expiredAt":"2099-01-01T00:00:00Z", "userRegion":{"region":"SG"}},
        "device":{"deviceId":"12345678","machineId":"machine-secret"}
    }))


def test_reject_wrong_region(accounts):
    link(accounts, "https://api.trae.cn")
    with pytest.raises(TraeAccountUnavailable, match="region"):
        load_account(accounts, None)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("denied", [False, True])
def test_official_models_and_chat(accounts, monkeypatch, caplog, stream, denied):
    link(accounts)
    with sqlite3.connect(official.storage()/"state.vscdb") as db:
        db.execute("create table ItemTable (key text,value text)")
        db.execute("insert into ItemTable values (?,?)", ("uid_AI.agent.model.model_list_map",
                   json.dumps({"chat_v3":[{"name":"test-model"}]})))
    calls = []
    def upstream(req):
        calls.append(req.url)
        assert str(req.url) == official.AGENT
        assert req.headers["x-ide-token"] == "private-token"
        assert req.headers["referer"] == official.AGENT
        assert req.headers["x-ide-version"] == "3.6.13"
        assert "stable_cn" not in req.content.decode()
        data = ('event: error\ndata: {"code":4011,\ndata: "message":"access_rejected [U002] private-token machine-secret"}\n\n'
                if denied else 'event: output\ndata: {"response":"test-ok"}\n\nevent: done\ndata: {}')
        return httpx.Response(200, headers={"content-type":"text/event-stream"}, text=data)
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx,"AsyncClient",lambda **kw:client(transport=httpx.MockTransport(upstream), **kw))

    async def run():
        async with client(transport=httpx.ASGITransport(app=proxy.app),base_url="http://localhost") as api:
            models = await api.get("/trae-global/v1/models")
            assert models.json()["data"][0]["id"] == "test-model"
            direct = await api.post("/trae-global/v1/chat/completions",json={
                "model":"test-model","messages":[{"role":"user","content":"hello"}],"stream":stream})
            unified = await api.post("/v1/responses",json={
                "model":"trae-global/test-model","input":"hello","stream":stream})
            for result in (direct, unified):
                assert result.status_code == (403 if denied else 200), result.text
                assert ("U002" if denied else "test-ok") in result.text
                for secret in ("private-token","machine-secret"):
                    assert secret not in result.text + caplog.text
    asyncio.run(run())
    assert len(calls) == 2
