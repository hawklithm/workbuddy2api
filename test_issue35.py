"""Issue 35. No login, no network, synthetic accounts only."""
import asyncio
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
import httpx

from codebuddy_proxy.anthropic_adapter import anthropic_to_chat
from codebuddy_proxy.responses_adapter import responses_request_to_chat
from codebuddy_proxy.responses_projection import project_responses_chat_body
from codebuddy_proxy.upstream_request import ChatRequestPreparer
from codebuddy_proxy.workbuddy_catalog import WorkBuddyCatalog, parse_catalog
from codebuddy_proxy.workbuddy_compat import GLOBAL_EFFORTS, normalize_deepseek
from codebuddy_proxy.workbuddy_effort import FLASH, resolve_flash_effort

HOST = "https://www.workbuddy.ai"
LEVELS = ["low", "high", "max"]


def account(uid="a", backend="global", endpoint=HOST, enterprise="test"):
    return SimpleNamespace(
        profile=SimpleNamespace(key=backend, chat_path="/v2/chat/completions"),
        endpoint=endpoint, build_url=lambda path: endpoint + path,
        session={"auth": {"accessToken": "fake-" + uid},
                 "account": {"uid": uid, "enterpriseId": enterprise}},
        auth_headers=lambda: {"Authorization": "Bearer fake", "X-User-Id": uid},
    )


def entry(levels=LEVELS):
    return dict(id=FLASH, maxInputTokens=4000, maxOutputTokens=1000,
                supportsReasoning=True, onlyReasoning=True,
                reasoning=dict(defaultEffort="high", supportedEfforts=levels,
                               canDisableThinking=True))


def catalog(models=None, source="live", stale=False):
    response = ([entry()] if models is None else models, dict(source=source, stale=stale))
    return SimpleNamespace(static=False, get=AsyncMock(return_value=response))


def request(**fields):
    return {"model": FLASH, "messages": [{"role": "user", "content": "hi"}], **fields}


async def prepare(body, store=None, client=None, defaults=None, protocol="openai"):
    client = client or account()
    chosen = await resolve_flash_effort(client, store or catalog(), body, defaults)
    return ChatRequestPreparer(
        client=client, enable_desensitize=False, desensitize_body=lambda x, **kw: x,
        normalize_tool_choice=lambda x: x, diagnostic=lambda *a, **kw: None,
        model_efforts=defaults, flash_effort=chosen,
    ).prepare(body, protocol)


class FlashTests(IsolatedAsyncioTestCase):
    async def test_protocols_and_stream(self):
        for mode in ("openai", "responses", "anthropic"):
            for level in LEVELS:
                for stream in (True, False):
                    with self.subTest(mode=mode, level=level, stream=stream):
                        b = request(reasoning_effort=level, stream=stream)
                        if mode == "responses":
                            b = responses_request_to_chat(dict(
                                model=FLASH, input="hi", reasoning={"effort": level}, stream=stream))
                            b, _ = project_responses_chat_body(b)
                        elif mode == "anthropic":
                            b = anthropic_to_chat(b)
                        orig = deepcopy(b)
                        p = await prepare(b, protocol=mode)
                        self.assertEqual(p.body["reasoning_effort"], level)
                        self.assertEqual(p.body["thinking"], {"type": "enabled"})
                        self.assertEqual(p.stream, stream)
                        self.assertEqual(b, orig)

    async def test_legacy_floor_and_defaults(self):
        for level in ("off", "minimal", "medium", "xhigh"):
            self.assertEqual((await prepare(request(reasoning_effort=level))).body["reasoning_effort"], "high")
        self.assertEqual((await prepare(request())).body["reasoning_effort"], "high")
        self.assertEqual((await prepare(request(), defaults={FLASH:"max"})).body["reasoning_effort"], "max")
        b = responses_request_to_chat(dict(model=FLASH, input="hi", reasoningEffort=" low ",
                                           reasoning={"effort":"high"}))
        out = (await prepare(b, defaults={FLASH:"max"})).body
        self.assertEqual(out["reasoningEffort"], "low")
        self.assertNotIn("reasoning_effort", out)

    async def test_disabled_and_history(self):
        cat = catalog()
        b = request(thinking={"type":"disabled"}, reasoningEffort="low", reasoning_effort="max",
                    messages=[dict(role="assistant", reasoning="past"), dict(role="assistant", content="a")])
        out = (await prepare(b, cat)).body
        cat.get.assert_awaited_once()
        self.assertTrue({"reasoning_effort","reasoningEffort"}.isdisjoint(out))
        self.assertEqual(out["thinking"]["type"], "disabled")
        self.assertEqual([m["reasoning_content"] for m in out["messages"] if m["role"]=="assistant"], ["past",""])

    async def test_conflicts_and_invalid_values(self):
        for bad in (None, 1, [], "turbo", "", "MAX", "low"):
            with self.assertRaises(HTTPException) as ex:
                await prepare(request(reasoning_effort="max", reasoningEffort=bad))
            self.assertEqual(ex.exception.status_code, 400)
        out = (await prepare(request(reasoning_effort="max", reasoningEffort="max"))).body
        self.assertNotIn("reasoningEffort", out)

    async def test_narrowing_and_failures(self):
        b = request(reasoning_effort="max")
        single = {**entry(), "reasoning":{"effort":"high"}}
        for cat in (catalog([entry(["high"])]), catalog([single]), catalog(source="builtin"),
                    catalog(source="cached", stale=True), WorkBuddyCatalog(Path("."), static=True)):
            self.assertEqual((await prepare(b, cat)).body["reasoning_effort"], "high")
        for item in (entry([]), entry(["low"]), entry(["max",None]), entry("max"),
                     entry(["turbo"]), {**entry(), "supportsReasoning":False},
                     {**entry(), "reasoning":{"effort":"max"}}):
            with self.assertRaises(HTTPException) as ex:
                await prepare(b, catalog([item]))
            self.assertEqual(ex.exception.status_code, 400)
        self.assertEqual((await prepare(b, catalog([entry(["max"])]))).body["reasoning_effort"], "max")
        with self.assertRaises(HTTPException) as ex:
            await prepare(b, catalog([]))
        self.assertEqual(ex.exception.status_code, 404)

    async def test_other_routes(self):
        cat = catalog()
        for host, region, model, level, expected in (
            ("https://copilot.tencent.com","domestic",FLASH,"medium","low"),
            ("https://copilot.tencent.com","domestic","deepseek-v4-pro","max","xhigh"),
            ("https://www.codebuddy.ai","global",FLASH,"low","high"),
            ("https://custom.invalid","global",FLASH,"medium","medium"),
            (HOST,"global",FLASH+"-sg","medium","medium"),
            (HOST,"global","gpt-6-astra","medium","medium"),
            (HOST,"global","glm-5.3","medium","medium"),
            (HOST,"global","kimi-k3","max","max"),
        ):
            out = await prepare(request(model=model, reasoning_effort=level), cat,
                                account(backend=region, endpoint=host))
            self.assertEqual(out.body["reasoning_effort"], expected)
        cat.get.assert_not_awaited()
        b = {"model":"glm-5.3"}
        normalize_deepseek(b, "global", {"glm-5.3":"medium"})
        self.assertEqual(b["reasoning_effort"], "low")
        self.assertNotIn("thinking", b)

    async def test_cli_filter(self):
        for disabled in (False, True):
            models = parse_catalog(dict(agents=[dict(name="cli", models=["other", FLASH] if disabled else ["other"])],
                                        models=[dict(entry(), disabled=disabled), dict(entry(), id="other")]))
            with self.assertRaises(HTTPException) as ex:
                await prepare(request(reasoning_effort="max"), catalog(models))
            self.assertEqual(ex.exception.status_code, 404)

    async def test_cached_concurrency_and_retry(self):
        async def fetch(region, endpoint, token):
            await asyncio.sleep(0)
            return [entry(LEVELS if token=="fake-a" else ["high"])]
        b = request(reasoning_effort="max")
        with TemporaryDirectory() as d, patch("codebuddy_proxy.workbuddy_catalog.fetch_catalog",
                                              side_effect=fetch) as get:
            cat = WorkBuddyCatalog(Path(d))
            with patch.object(cat, "_write"):
                a, b_client = account(), account("b")
                result = await asyncio.gather(*(prepare(b, cat, c) for c in (a,b_client,a)))
                self.assertEqual([p.body["reasoning_effort"] for p in result], ["max","high","max"])
                self.assertEqual(get.await_count, 2)
                await prepare(b, cat, account(enterprise="other"))
                self.assertEqual(get.await_count, 3)
                cat.ttl = 0
                get.side_effect = httpx.ConnectError("offline")
                for _ in range(2):
                    self.assertEqual((await prepare(b, cat, a)).body["reasoning_effort"], "high")
                self.assertEqual(get.await_count, 4)
                self.assertEqual(GLOBAL_EFFORTS[FLASH], ("high",))

    async def test_failed_manual_refresh_does_not_restore_warm_grant(self):
        with TemporaryDirectory() as d, patch("codebuddy_proxy.workbuddy_catalog.fetch_catalog",
                                              return_value=[entry()]) as get:
            cat = WorkBuddyCatalog(Path(d))
            a, b = account(), request(reasoning_effort="max")
            with patch.object(cat, "_write"):
                self.assertEqual((await prepare(b, cat, a)).body["reasoning_effort"], "max")
                get.side_effect = httpx.ConnectError("offline")
                await cat.get(a, [], refresh=True)
                self.assertEqual((await prepare(b, cat, a)).body["reasoning_effort"], "high")
                self.assertEqual(get.await_count, 2)
                get.side_effect = None
                await cat.get(a, [], refresh=True)
                self.assertEqual((await prepare(b, cat, a)).body["reasoning_effort"], "max")

    async def test_denial_blocks_warm_and_cold_reads_until_revalidated(self):
        for code in (401, 403):
            with self.subTest(code=code), TemporaryDirectory() as d, patch(
                    "codebuddy_proxy.workbuddy_catalog.fetch_catalog", return_value=[entry()]) as get:
                cat = WorkBuddyCatalog(Path(d))
                a, b = account(), request(reasoning_effort="max")
                with patch.object(cat, "_write"):
                    await cat.get(a, [])
                    req = httpx.Request("GET", HOST + "/v3/config")
                    get.side_effect = httpx.HTTPStatusError("denied", request=req,
                                                           response=httpx.Response(code, request=req))
                    await cat.get(a, [], refresh=True)
                    for c in (a, account("b"), account("b")):
                        with self.assertRaises(HTTPException) as ex:
                            await prepare(b, cat, c)
                        self.assertEqual(ex.exception.status_code, 403)
                    self.assertEqual(get.await_count, 3)
                    with self.assertRaises(HTTPException) as ex:
                        await prepare(request(thinking={"type":"disabled"}), cat, a)
                    self.assertEqual(ex.exception.status_code, 403)
                    get.side_effect = httpx.ConnectError("offline")
                    await cat.get(a, [], refresh=True)
                    with self.assertRaises(HTTPException):
                        await prepare(b, cat, a)
                    get.side_effect = None
                    await cat.get(a, [], refresh=True)
                    self.assertEqual((await prepare(b, cat, a)).body["reasoning_effort"], "max")

    async def test_refresh_failure_survives_restart_and_invalidates_other_workers(self):
        with TemporaryDirectory() as d, patch("codebuddy_proxy.workbuddy_catalog.fetch_catalog",
                                              return_value=[entry()]) as get:
            owner, worker = WorkBuddyCatalog(Path(d)), WorkBuddyCatalog(Path(d))
            a, b = account(), request(reasoning_effort="max")
            for store in (owner, worker):
                self.assertEqual((await prepare(b, store, a)).body["reasoning_effort"], "max")
            self.assertEqual(get.await_count, 1)
            req = httpx.Request("GET", HOST + "/v3/config")
            get.side_effect = httpx.HTTPStatusError("denied", request=req,
                                                     response=httpx.Response(403, request=req))
            await owner.get(a, [], refresh=True)
            for store in (worker, WorkBuddyCatalog(Path(d))):
                with self.assertRaises(HTTPException) as ex:
                    await prepare(b, store, a)
                self.assertEqual(ex.exception.status_code, 403)
            self.assertEqual(get.await_count, 2)
            get.side_effect = None
            get.return_value = [entry(["high"])]
            await owner.get(a, [], refresh=True)
            self.assertEqual((await prepare(b, worker, a)).body["reasoning_effort"], "high")
            self.assertEqual(get.await_count, 3)
            self.assertNotIn("fake-a", next(Path(d).glob("*.json")).read_text())

    async def test_cold_rejection_and_transient_failure_survive_restart(self):
        from codebuddy_proxy.workbuddy_catalog import CatalogRejected
        for denied in (True, False):
            with self.subTest(denied=denied), TemporaryDirectory() as d, patch(
                    "codebuddy_proxy.workbuddy_catalog.fetch_catalog", return_value=[entry()]) as get:
                a, b = account(), request(reasoning_effort="low")
                owner = WorkBuddyCatalog(Path(d))
                if not denied:
                    await owner.get(a, [])
                get.side_effect = CatalogRejected("blocked") if denied else httpx.ReadTimeout("offline")
                await owner.get(a, [], refresh=True)
                restarted = WorkBuddyCatalog(Path(d))
                if denied:
                    with self.assertRaises(HTTPException) as ex:
                        await prepare(b, restarted, a)
                    self.assertEqual(ex.exception.status_code, 403)
                else:
                    self.assertEqual((await prepare(b, restarted, a)).body["reasoning_effort"], "high")
                self.assertEqual(get.await_count, 1 if denied else 2)

    async def test_timeout_in_second_worker_cannot_clear_denial(self):
        with TemporaryDirectory() as d, patch("codebuddy_proxy.workbuddy_catalog.fetch_catalog",
                                              return_value=[entry()]) as get:
            first, second = WorkBuddyCatalog(Path(d)), WorkBuddyCatalog(Path(d))
            a, b = account(), request(reasoning_effort="max")
            for cat in (first, second):
                await prepare(b, cat, a)
            req = httpx.Request("GET", HOST + "/v3/config")
            get.side_effect = httpx.HTTPStatusError("denied", request=req,
                                                      response=httpx.Response(403, request=req))
            await first.get(a, [], refresh=True)
            get.side_effect = httpx.ReadTimeout("offline")
            await second.get(a, [], refresh=True)
            for cat in (first, second, WorkBuddyCatalog(Path(d))):
                with self.assertRaises(HTTPException) as exc:
                    await prepare(b, cat, a)
                self.assertEqual(exc.exception.status_code, 403)
            self.assertEqual(get.await_count, 3)

    async def test_older_inflight_success_cannot_clear_denial(self):
        from codebuddy_proxy.workbuddy_catalog import CatalogRejected
        started, release = asyncio.Event(), asyncio.Event()

        async def fetch(*args):
            if not started.is_set():
                started.set()
                await release.wait()
                return [entry()]
            raise CatalogRejected("blocked")

        with TemporaryDirectory() as d, patch("codebuddy_proxy.workbuddy_catalog.fetch_catalog", fetch):
            a, b = account(), request(reasoning_effort="low")
            delayed = asyncio.create_task(prepare(b, WorkBuddyCatalog(Path(d)), a))
            await asyncio.wait_for(started.wait(), 5)
            await WorkBuddyCatalog(Path(d)).get(a, [], refresh=True)
            release.set()
            with self.assertRaises(HTTPException) as ex:
                await delayed
            self.assertEqual(ex.exception.status_code, 403)
            with self.assertRaises(HTTPException):
                await prepare(b, WorkBuddyCatalog(Path(d)), a)

    async def test_hot_hit_checks_file_version_without_reparsing(self):
        with TemporaryDirectory() as d, patch("codebuddy_proxy.workbuddy_catalog.fetch_catalog",
                                              return_value=[entry()]) as get:
            cat = WorkBuddyCatalog(Path(d))
            a, b = account(), request(reasoning_effort="low")
            await prepare(b, cat, a)
            with patch.object(cat, "_read", wraps=cat._read) as read:
                for _ in range(20):
                    self.assertEqual((await prepare(b, cat, a)).body["reasoning_effort"], "low")
                read.assert_not_called()
                self.assertEqual(get.await_count, 1)
                get.return_value = [entry(["high"])]
                await WorkBuddyCatalog(Path(d)).get(a, [], refresh=True)
                self.assertEqual((await prepare(b, cat, a)).body["reasoning_effort"], "high")
                self.assertEqual(read.call_count, 1)

    async def test_disk_errors_keep_the_original_result(self):
        from buddy_agent_auth.providers.codebuddy.client import CodeBuddyError
        from codebuddy_proxy.workbuddy_catalog import CatalogRejected
        for error in (OSError("full"), CodeBuddyError("write failed")):
            with self.subTest(error=type(error)), TemporaryDirectory() as d, patch(
                    "codebuddy_proxy.workbuddy_catalog.fetch_catalog", return_value=[entry()]) as get, patch(
                    "codebuddy_proxy.workbuddy_catalog._atomic_json", side_effect=error):
                a, b = account(), request(reasoning_effort="max")
                cat = WorkBuddyCatalog(Path(d))
                self.assertEqual((await prepare(b, cat, a)).body["reasoning_effort"], "max")
                get.side_effect = httpx.ReadTimeout("offline")
                await cat.get(a, [], refresh=True)
                self.assertEqual((await prepare(b, cat, a)).body["reasoning_effort"], "high")
                get.side_effect = CatalogRejected("denied")
                await cat.get(a, [], refresh=True)
                with self.assertRaises(HTTPException) as ex:
                    await prepare(b, cat, a)
                self.assertEqual(ex.exception.status_code, 403)

    async def test_concurrent_refresh_respects_newer_restrictions(self):
        for newest, expected in (([], None), ([entry(["high"])], "high")):
            for order in ((0, 1), (1, 0)):
                with self.subTest(expected=expected, order=order), TemporaryDirectory() as d:
                    started = [asyncio.Event(), asyncio.Event()]
                    release = [asyncio.Event(), asyncio.Event()]

                    async def fetch(*args):
                        index = int(started[0].is_set())
                        started[index].set()
                        await release[index].wait()
                        return ([entry()], newest)[index]

                    with patch("codebuddy_proxy.workbuddy_catalog.fetch_catalog", fetch):
                        workers = [WorkBuddyCatalog(Path(d)) for _ in range(2)]
                        tasks = []
                        try:
                            for i, worker in enumerate(workers):
                                tasks.append(asyncio.create_task(worker.get(account(), [], refresh=True)))
                                await asyncio.wait_for(started[i].wait(), 5)
                            for i in order:
                                release[i].set()
                                await asyncio.wait_for(tasks[i], 5)
                        finally:
                            for event in release:
                                event.set()
                            await asyncio.gather(*tasks, return_exceptions=True)
                        for worker in [*workers, WorkBuddyCatalog(Path(d))]:
                            models, _ = await worker.get(account(), [])
                            self.assertEqual([m["reasoning"] for m in models], [m["reasoning"] for m in newest])
                            body = request(reasoning_effort="max")
                            if expected is None:
                                with self.assertRaises(HTTPException) as error:
                                    await prepare(body, worker)
                                self.assertEqual(error.exception.status_code, 404)
                            else:
                                result = await prepare(body, worker)
                                self.assertEqual(result.body["reasoning_effort"], expected)

    async def test_unauthorized_catalog_hides_cached_and_builtin_models(self):
        for status in (401, 403):
            with self.subTest(status=status), TemporaryDirectory() as d, patch(
                    "codebuddy_proxy.workbuddy_catalog.fetch_catalog", return_value=[entry()]) as fetch:
                store = WorkBuddyCatalog(Path(d))
                await store.get(account(), [])
                req = httpx.Request("GET", HOST + "/v3/config")
                fetch.side_effect = httpx.HTTPStatusError(
                    "denied", request=req, response=httpx.Response(status, request=req))
                await store.get(account(), [], refresh=True)
                for reader in (store, WorkBuddyCatalog(Path(d))):
                    models, info = await reader.get(account(), [entry()])
                    self.assertEqual(models, [])
                    self.assertEqual(info["source"], "denied")
                fetch.side_effect = None
                models, info = await store.get(account(), [], refresh=True)
                self.assertEqual((models, info["source"]), ([entry()], "live"))

    async def test_invalid_records_do_not_replace_a_warm_catalog(self):
        with TemporaryDirectory() as d, patch(
                "codebuddy_proxy.workbuddy_catalog.fetch_catalog", return_value=[entry()]) as fetch:
            store = WorkBuddyCatalog(Path(d))
            await store.get(account(), [])
            doc = {"agents": [{"name": "cli", "models": [FLASH]}],
                   "models": [dict(entry(), maxInputTokens="bad")]}
            fetch.side_effect = lambda *args: parse_catalog(doc)
            models, info = await store.get(account(), [], refresh=True)
            self.assertEqual(models, [entry()])
            self.assertTrue(info["stale"])
            with self.assertRaises(HTTPException) as error:
                await prepare(request(reasoning_effort="max"), WorkBuddyCatalog(Path(d)))
            self.assertEqual(error.exception.status_code, 502)
            doc["models"] = [dict(entry(), disabled=True)]
            models, info = await store.get(account(), [], refresh=True)
            self.assertEqual((models, info["source"]), ([], "live"))

    async def test_other_process_denial_survives_parent_timeout(self):
        import multiprocessing
        with TemporaryDirectory() as d, patch("codebuddy_proxy.workbuddy_catalog.fetch_catalog",
                                              return_value=[entry()]) as get:
            a, b = account(), request(reasoning_effort="max")
            parent = WorkBuddyCatalog(Path(d))
            self.assertEqual((await prepare(b, parent, a)).body["reasoning_effort"], "max")
            child = multiprocessing.get_context("spawn").Process(target=_deny_in_child, args=(d,))
            child.start()
            try:
                await asyncio.to_thread(child.join, 30)
                self.assertEqual(child.exitcode, 0)
            finally:
                if child.is_alive():
                    child.terminate()
                    child.join()
            get.side_effect = httpx.ReadTimeout("offline")
            await parent.get(a, [], refresh=True)
            with self.assertRaises(HTTPException) as ex:
                await prepare(b, WorkBuddyCatalog(Path(d)), a)
            self.assertEqual(ex.exception.status_code, 403)


def _deny_in_child(directory):
    req = httpx.Request("GET", HOST + "/v3/config")
    error = httpx.HTTPStatusError("denied", request=req, response=httpx.Response(403, request=req))
    with patch("codebuddy_proxy.workbuddy_catalog.fetch_catalog", side_effect=error):
        store = WorkBuddyCatalog(Path(directory))
        _, meta = asyncio.run(store.get(account(), [], refresh=True, for_efforts=True))
        assert meta["source"] == "denied"
