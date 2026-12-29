"""Exercise the real ASGI stack with synthetic accounts and an HTTPX mock upstream."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

import codebuddy_proxy.__main__ as proxy
from codebuddy_proxy import model_routing, provider_policies
from codebuddy_proxy.backend_profile import GLOBAL_PROFILE, resolve_backend
from codebuddy_proxy.model_mappings import ModelMappings
from codebuddy_proxy.workbuddy_catalog import WorkBuddyCatalog
from codebuddy_proxy.workbuddy_effort import FLASH
from test_issue35 import LEVELS, account, entry

CHAT = "/v1/chat/completions"
PATHS = [CHAT, "/v1/responses", "/v1/messages"]


def payload(path, level, stream, model=FLASH):
    data = dict(model=model, stream=stream)
    if path == "/v1/responses":
        data.update(input="hi", reasoning={"effort": level})
    else:
        data.update(messages=[dict(role="user", content="hi")], reasoning_effort=level)
        if path == "/v1/messages":
            data["max_tokens"] = 12
    return data


def make_client(uid, **kwargs):
    c = account(uid, **kwargs)
    c.backend = resolve_backend(profile=GLOBAL_PROFILE)
    c.profile.models_resource = "test"
    c.ensure_authenticated = lambda **kw: None
    c.auth_headers = lambda: {"Authorization": "Bearer fake-" + uid, "X-User-Id": uid}
    return c


def install(monkeypatch, tmp_path, client, *, static=False, retry=False, status=200, missing=False, document=None):
    calls = []
    state = proxy.ProxyState(client, None, None, enable_optimize_context=True,
                             model_catalog=WorkBuddyCatalog(tmp_path / "cache", static=static))
    monkeypatch.setattr(proxy, "proxy_state", state)
    original = httpx.AsyncClient

    def handle(req):
        uid = req.headers["authorization"].split("-")[-1]
        if req.method == "GET":
            assert req.url.path == "/v3/config"
            calls.append(("catalog", uid))
            if document is not None:
                return httpx.Response(status, json=document)
            item = entry(LEVELS if uid == "a" else ["high"])
            if missing:
                item["id"] = "another"
            return httpx.Response(status, json=dict(
                agents=[dict(name="cli", models=[item["id"]])], models=[item]))
        assert req.url.path == "/v2/chat/completions"
        b = json.loads(req.content)
        calls.append(("chat", uid, b["model"], b.get("reasoning_effort")))
        if retry and uid == "a":
            return httpx.Response(429, json={"code": 6004, "msg": "quota"}, headers={"retry-after": "1"})
        chunk = dict(id="chat-1", model=FLASH, choices=[
            dict(index=0, delta={"content": "accepted"}, finish_reason="stop")])
        return httpx.Response(200, content=("data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n").encode(),
                              headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
    return state, calls


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("level", LEVELS)
def test_protocol_wire_and_catalog(tmp_path, monkeypatch, path, stream, level):
    _, calls = install(monkeypatch, tmp_path, make_client("a"))
    with TestClient(proxy.app) as api:
        result = api.post(path, json=payload(path, level, stream))
        assert result.status_code == 200 and "accepted" in result.text
        response = api.get("/v1/models?client_version=1.0.0").json()
        assert response["catalog"]["source"] == "cached"
        assert [x["effort"] for x in response["models"][0]["supported_reasoning_levels"]] == LEVELS
    assert calls == [("catalog", "a"), ("chat", "a", FLASH, level)]


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_no_outbound_chat_on_error(tmp_path, monkeypatch, status):
    _, calls = install(monkeypatch, tmp_path, make_client("a"),
                       status=status if status in (401,403) else 200, missing=status==404)
    b = payload(CHAT, "max", True)
    if status == 400:
        b["reasoningEffort"] = "low"
    with TestClient(proxy.app) as api:
        result = api.post(CHAT, json=b)
        assert result.status_code == (403 if status == 401 else status)
        assert "fake-" not in result.text
    assert calls == ([] if status == 400 else [("catalog","a")])


@pytest.mark.parametrize("region,endpoint,static,expected", [
    ("global", "https://www.workbuddy.ai", True, "high"),
    ("global", "https://www.codebuddy.ai", False, "high"),
    ("domestic", "https://copilot.tencent.com", False, "max"),
    ("global", "https://custom.invalid", False, "max"),
])
def test_no_extra_fetch(tmp_path, monkeypatch, region, endpoint, static, expected):
    c = make_client("a", backend=region, endpoint=endpoint)
    _, calls = install(monkeypatch, tmp_path, c, static=static)
    with TestClient(proxy.app) as api:
        assert api.post(CHAT, json=payload(CHAT, "max", False)).status_code == 200
    assert calls == [("chat", "a", FLASH, expected)]


@pytest.mark.parametrize("stream", [False, True])
def test_public_alias_reselects_effort_on_quota_switch(tmp_path, monkeypatch, stream):
    clients = {uid: make_client(uid) for uid in "ab"}
    state, calls = install(monkeypatch, tmp_path, clients["a"], retry=True)
    alias = "flash-alias"
    routes = model_routing.ModelRouting(tmp_path)
    routes.set(alias, dict(provider="workbuddy", account_id="a"))
    routes.set_auto_switch(alias, True)
    ModelMappings(tmp_path).set("workbuddy-global", FLASH, alias)
    state.account_runtime = SimpleNamespace(store=SimpleNamespace(
        root=tmp_path, get_client=clients.__getitem__,
        list_accounts=lambda: [dict(id=k, backend="global") for k in clients]),
        trae_accounts=None, loomy_accounts=None)
    monkeypatch.setattr(provider_policies, "fetch_balance", AsyncMock(return_value=None))
    with TestClient(proxy.app) as api:
        res = api.post(CHAT, json=payload(CHAT, "max", stream, alias))
        assert res.status_code == 200, (res.text, calls)
        assert "accepted" in res.text
    assert [c for c in calls if c[0] == "chat"] == [
        ("chat", "a", FLASH, "max"), ("chat", "b", FLASH, "high")]


@pytest.mark.parametrize("error", [400, 403, 404, 502])
def test_local_rejections_do_not_rotate_or_penalize(tmp_path, monkeypatch, error):
    clients = {uid: make_client(uid) for uid in "ab"}
    state, calls = install(monkeypatch, tmp_path, clients["a"], missing=error == 404,
                           status=403 if error == 403 else 200,
                           document={"code": 503} if error == 502 else None)
    routes = model_routing.ModelRouting(tmp_path)
    target = dict(provider="workbuddy", account_id="a")
    routes.set(FLASH, target)
    routes.set_auto_switch(FLASH, True)
    state.account_runtime = SimpleNamespace(store=SimpleNamespace(
        root=tmp_path, get_client=clients.__getitem__,
        list_accounts=lambda: [dict(id=k, backend="global") for k in clients]),
        trae_accounts=None, loomy_accounts=None)
    monkeypatch.setattr(provider_policies, "fetch_balance", AsyncMock(return_value=None))
    # Simulate the route planner holding the previous model list.
    options = [dict(provider="workbuddy", account_id=k, upstream_model=FLASH) for k in clients]
    monkeypatch.setattr(model_routing, "list_candidates", AsyncMock(return_value=({FLASH: options}, 0)))
    recorded = Mock()
    monkeypatch.setattr(model_routing.failover_state, "record", recorded)
    body = payload(CHAT, "max", False)
    if error == 400:
        body["reasoningEffort"] = "low"
    with TestClient(proxy.app) as api:
        for _ in range(6):
            assert api.post(CHAT, json=body).status_code == error
    assert calls == ([] if error == 400 else [("catalog", "a")])
    recorded.assert_not_called()
    assert routes.read()[FLASH] == target


@pytest.mark.parametrize("case,expected", [
    ("disabled-only", 404), ("empty", 404), ("missing-cli", 502),
    ("malformed", 502), ("business", 502), ("future", 200),
    ("disabled-thinking", 400),
])
def test_directory_semantics(tmp_path, monkeypatch, case, expected):
    item = entry(LEVELS + ["ultra"] if case == "future" else LEVELS)
    body = payload(CHAT, "low", False)
    doc = {"models": [item], "agents": [{"name": "cli", "models": [FLASH]}]}
    if case == "disabled-only":
        item["disabled"] = True
    if case == "empty":
        doc["agents"][0]["models"] = []
    if case == "missing-cli":
        doc["agents"] = []
    if case == "business":
        doc = {"code": 503, "msg": "not a documented denial"}
    if case == "malformed":
        doc = {"data": "bad"}
    if case == "disabled-thinking":
        item["reasoning"]["canDisableThinking"] = False
        body["thinking"] = {"type": "disabled"}
    _, calls = install(monkeypatch, tmp_path, make_client("a"), document=doc)
    with TestClient(proxy.app) as api:
        assert api.post(CHAT, json=body).status_code == expected
    assert calls == ([("catalog","a"), ("chat","a",FLASH,"low")] if expected == 200
                     else [("catalog","a")])
