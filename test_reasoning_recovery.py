"""Exercise streaming and fallback with synthetic, non-sensitive SSE events."""
import asyncio
import copy
import json
from types import SimpleNamespace

import pytest
from fastapi.responses import JSONResponse, StreamingResponse

import codebuddy_proxy.__main__ as proxy
from codebuddy_proxy import model_routing, provider_policies
from codebuddy_proxy.model_failover import observe_response
from codebuddy_proxy.reasoning import ReasoningLoopGuard
from codebuddy_proxy.routing_diagnostics import RouteTrace
from codebuddy_proxy.session_routing import SessionRouting, session_key


def frame(**delta):
    data = {'choices': [{'index': 0, 'delta': delta}]}
    return ('data: ' + json.dumps(data, ensure_ascii=False) + '\r\n\r\n').encode()


def cycle(period=79):
    return '临时样本' + 'a' * (period - 4)


@pytest.mark.parametrize('period', [13, 53, 68, 79, 175, 519, 640, 643, 1024])
def test_exact_period_across_irregular_fragments(period):
    guard = ReasoningLoopGuard()
    text = 'unique prefix' + cycle(period) * 700
    for offset in range(0, len(text), 37):
        guard.feed({'choices': [{'delta': {'reasoning': text[offset:offset + 37]}}]})
        if guard.period():
            assert offset + 37 >= max(8192, period * 32)
            assert guard.tail[-period:] == guard.tail[-2 * period:-period]
            assert len(guard.tail) <= guard.MAX_PERIOD * guard.MIN_CYCLES
            break
    else:
        pytest.fail('sustained reasoning loop went undetected')


@pytest.mark.parametrize('prefix', [
    frame(content=cycle() * 1000),
    frame(tool_calls=[{'function': {'arguments': cycle() * 1000}}]),
    frame(function_call={'arguments': cycle() * 1000}),
    frame(refusal='no'),
    b'data: {"choices":[{"index":0,"delta":{}},{"index":1,"delta":{}}]}\n\n',
    b'data: {"choices":[{"index":1,"delta":{}}]}\n\n',
], ids=['answer', 'tool', 'function', 'refusal', 'multi', 'other-index'])
def test_visible_or_ambiguous_stream_always_preserved(prefix):
    assert_passthrough([prefix] + [frame(reasoning_content=cycle())] * 200)


def assert_passthrough(chunks):
    chunks = chunks + [frame(content='正常回答'), b'data: [DONE]\n\n']
    outcomes = []

    async def upstream():
        for chunk in chunks:
            yield chunk

    async def run():
        response = observe_response(StreamingResponse(upstream()), None, 'm', {}, {'provider': 'loomy'},
                                    [], recorder=outcomes.append)
        assert [part async for part in response.body_iterator] == chunks
    asyncio.run(run())
    assert outcomes == ['success']


def test_normal_patterns_and_coalesced_answer_are_not_cut():
    assert_passthrough([frame(reasoning_content=cycle() * 800)])
    assert_passthrough([frame(reasoning_content=' ' * 110)] * 200)
    assert_passthrough([frame(reasoning_content=cycle())] * 100)
    assert_passthrough([frame(reasoning_content=cycle(519))] * 31)
    assert_passthrough([frame(reasoning_content=cycle(1024))] * 31)
    assert_passthrough([frame(reasoning_content=cycle(1025))] * 90)
    assert_passthrough([frame(reasoning_content=f'item {i}: ' + cycle() * 3) for i in range(500)])
    assert_passthrough([frame(reasoning_content=cycle(128))] * 63 +
                       [frame(reasoning_content=cycle(128)) + frame(content='done')])
    assert_passthrough([frame(content=cycle())] * 200)
    assert_passthrough([frame(tool_calls=[{'function': {'arguments': cycle()}}])] * 200)


def test_rotation_survives_resume_and_does_not_block_other_sessions(tmp_path):
    a, b = [{'provider': 'loomy', 'account_id': x} for x in 'ab']
    routes = SessionRouting(tmp_path)
    for session in ('s', 'other'):
        routes.resolve(session, 'm', [a])
    routes.record('m', a, 'reasoning_loop', True, session='s')
    restored = SessionRouting(tmp_path)
    assert restored.resolve('other', 'm', [a, b], auto_switch=True) == a
    assert restored.resolve('s', 'm', [a, b], auto_switch=False) == a
    assert restored.resolve('s', 'm', [a], auto_switch=True) == a
    assert restored.resolve('s', 'm', [a, b], auto_switch=True) == b
    # An old stream finishing after reassignment cannot penalize the new binding.
    restored.record('m', a, 'reasoning_loop', True, session='s')
    assert restored.resolve('s', 'm', [a, b], auto_switch=True) == b
    restored.record('m', b, 'reasoning_loop', True, session='s')
    restored.record('m', b, 'success', True, session='s')
    assert restored.resolve('s', 'm', [a, b], auto_switch=True) == b


def test_background_catalog_noise_is_coalesced_but_recovery_resets(route, monkeypatch):
    failures = [True, True, False, True]

    async def candidates(*args, failed_accounts, **kwargs):
        if failures.pop(0):
            failed_accounts.add(('codearts', 'offline'))
        return {'m': route.targets}, len(failed_accounts)

    route.config.set_auto_assign('m', True)
    monkeypatch.setattr(model_routing, 'list_candidates', candidates)
    for _ in range(4):
        assert asyncio.run(route.send()).status_code == 200
    assert len([k for k, _ in route.events if k == 'model_catalog_incomplete']) == 2


def test_checkin_failure_reports_counts_without_logging_message(tmp_path, monkeypatch):
    from codebuddy_proxy import codearts_accounts, routing_diagnostics

    accounts = codearts_accounts.CodeArtsAccounts(tmp_path)
    events, calls = [], []
    now = [100.]
    monkeypatch.setattr(routing_diagnostics, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    accounts.configure_logging(lambda event, **fields: events.append(fields))

    async def snapshot():
        return {'settings': {'auto_checkin_enabled': True}, 'accounts': [{'id': 'a'}]}

    async def checkin(account, auto):
        calls.append(account)
        raise codearts_accounts.AccountManagerError('private detail', status_code=401)

    monkeypatch.setattr(accounts, 'snapshot', snapshot)
    monkeypatch.setattr(accounts, 'checkin', checkin)
    asyncio.run(accounts.settings({'auto_checkin_enabled': True}))
    for _ in range(7):
        accounts._next_check.clear()
        asyncio.run(accounts.run_pending())
        now[0] += 300
    assert len(calls) == 7 and [e['suppressed_count'] for e in events] == [0, 5]
    assert 'private detail' not in str(events)


def test_split_utf8_loop_closes_upstream_and_logs_once():
    events, outcomes, closed = [], [], []
    trace = RouteTrace(lambda event, **fields: events.append(fields))

    async def upstream():
        try:
            for _ in range(200):
                raw = frame(reasoning_content=cycle())
                split = raw.index('临'.encode()) + 1
                yield raw[:split]
                yield raw[split:-1]
                yield raw[-1:]
            pytest.fail('upstream not stopped')
        finally:
            closed.append(True)

    async def run():
        response = observe_response(StreamingResponse(upstream()), None, 'm', {}, {'provider': 'loomy'},
                                    [], recorder=outcomes.append, trace=trace)
        body = b''.join([part async for part in response.body_iterator])
        values = [line[5:].strip() for line in body.splitlines() if line.startswith(b'data:')]
        assert values[-1] == b'[DONE]'
        decoded = [json.loads(value) for value in values[:-1]]
        assert decoded[-1]['error']['code'] == 'reasoning_loop'
        assert all('choices' in chunk for chunk in decoded[:-1])
    asyncio.run(run())
    assert outcomes == ['reasoning_loop'] and closed == [True]
    assert len(events) == 1 and events[0]['period_chars'] == 79
    assert '临时样本' not in str(events)


@pytest.fixture
def route(tmp_path, monkeypatch):
    targets = [{'provider': 'loomy', 'account_id': account} for account in ('a', 'b')]
    config = model_routing.ModelRouting(tmp_path)
    config.set('m', targets[0])
    config.set_auto_switch('m', True)
    calls, events = [], []
    state = SimpleNamespace(account_runtime=SimpleNamespace(store=SimpleNamespace(root=tmp_path)),
                            inbound_headers={'x-deepseek-harness-session-id': 's'},
                            write_log=lambda kind, **fields: events.append((kind, fields)))

    async def candidates(*args, **kwargs):
        return {'m': targets}, 0

    async def balance(*args, **kwargs):
        return {'remaining': 200}

    async def dispatch(body, protocol, original, state, manager, target):
        calls.append(target['account_id'])
        if len(calls) == 1 and fixture.stream:
            return StreamingResponse(fixture.stream())
        return JSONResponse({'choices': []})

    async def send(protocol='openai'):
        token = proxy._request_state.set(state)
        body = {'model': 'm', 'messages': [], 'stream': True}
        try:
            return await proxy.route_model_chat(body, protocol, body)
        finally:
            proxy._request_state.reset(token)

    monkeypatch.setattr(model_routing, 'list_candidates', candidates)
    monkeypatch.setattr(proxy, '_dispatch_routed_attempt', dispatch)
    monkeypatch.setattr(provider_policies, 'fetch_balance', balance)
    monkeypatch.setattr(provider_policies, 'runtime', provider_policies.PolicyRuntime())
    fixture = SimpleNamespace(config=config, calls=calls, events=events, state=state, send=send,
                              targets=targets, stream=None, sessions=SessionRouting(tmp_path))
    return fixture


@pytest.mark.parametrize('assigned', [True, False])
@pytest.mark.parametrize('failure', ['408', 'loop', '4011'])
def test_committed_stream_changes_only_next_route(route, assigned, failure):
    route.config.set_auto_assign('m', assigned)
    if failure == '4011':
        route.targets[0]['provider'] = 'trae'
        route.config.set('m', route.targets[0])
    if assigned:
        route.sessions.resolve(session_key({}, route.state.inbound_headers), 'm', route.targets[:1])

    async def stream():
        yield frame(reasoning_content='start')
        if failure == 'loop':
            for _ in range(200):
                yield frame(reasoning_content=cycle())
        else:
            yield ('data: {"error":{"code":' + failure + '}}\n\n').encode()

    async def run():
        route.stream = stream
        response = await route.send()
        body = b''.join([part async for part in response.body_iterator])
        assert (b'reasoning_loop' if failure == 'loop' else failure.encode()) in body
        assert route.calls == ['a']
        assert (await route.send()).status_code == 200
        assert route.calls == ['a', 'b']
    asyncio.run(run())


@pytest.mark.parametrize('protocol', ['anthropic', 'responses'])
def test_loop_error_survives_protocol_conversion(route, protocol):
    async def stream():
        for _ in range(200):
            yield frame(reasoning_content=cycle())

    async def run():
        route.stream = stream
        response = await route.send(protocol)
        output = ''.join([part async for part in response.body_iterator])
        assert 'reasoning_loop' in output
        assert 'response.completed' not in output and 'message_stop' not in output
        assert route.calls == ['a']
    asyncio.run(run())


def test_trae_4011_before_content_is_rate_limited(route):
    from codebuddy_proxy.trae_gateway import upstream_error
    error = upstream_error({'code': 4011})
    assert error['type'] == 'rate_limit_error'
    route.targets[0]['provider'] = 'trae'
    route.config.set('m', route.targets[0])

    async def stream():
        yield frame(role='assistant')
        yield 'data: ' + json.dumps({'error': error}) + '\n\n'

    route.stream = stream
    assert asyncio.run(route.send()).status_code == 200
    assert route.calls == ['a', 'b']
    decision = next(data for kind, data in route.events if kind == 'model_route_retry_decision')
    assert decision['outcome'] == 'temporary' and decision['http_status'] == 429


def test_trae_http_4011_preserves_retry_after_and_transport_status(monkeypatch):
    import httpx
    from codebuddy_proxy import trae_gateway

    def handler(request):
        return httpx.Response(503, json={'error': {'code': '4011', 'type': 'upstream_error'}},
                              headers={'Retry-After': '75'})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    result = asyncio.run(trae_gateway._send_trae({'model': 'm'}, {}, 'jwt', 'device', 'machine'))
    assert result.status_code == 429 and result.headers['retry-after'] == '75'
    assert result.provider_failure.transport_status == 503
    assert json.loads(result.body)['error']['type'] == 'rate_limit_error'


def test_failure_and_client_close_do_not_overwrite_each_other(route):
    route.config.set_auto_switch('m', False)
    route.config.set_auto_assign('m', True)

    async def stream():
        yield b'data: {"error":{"code":"408"}}\n\ndata: [DONE]\n\n'

    async def run():
        route.stream = stream
        response = await route.send()
        await anext(response.body_iterator)
        await response.body_iterator.aclose()
        assert [e['outcome'] for k, e in route.events if k == 'model_route_response'] == ['stream_timeout']
        assert not route.sessions.model_status('m')[0]
        assert (await route.send()).status_code == 200
        assert route.calls == ['a', 'a']
    asyncio.run(run())


def test_http_loomy_stream_closes_on_loop_and_keeps_normal_output(tmp_path, monkeypatch):
    """Run both HTTP requests through the app and real Loomy adapter, offline."""
    import httpx
    from fastapi.testclient import TestClient
    from codebuddy_proxy import loomy_gateway

    selected, closed, events = [], [], []
    targets = [{'provider': 'loomy', 'account_id': name} for name in ('a', 'b')]
    config = model_routing.ModelRouting(tmp_path)
    config.set('m', targets[0])
    config.set_auto_assign('m', True)
    config.set_auto_switch('m', True)
    config.set_switch_order('m', targets)
    normal = frame(content=cycle() * 1000) + b'data: [DONE]\n\n'

    async def account(name):
        selected.append(name)
        return {'id': name, 'session': 'synthetic'}

    async def candidates(*args, **kwargs):
        return {'m': targets}, 0

    async def balance(*args, **kwargs):
        return {'remaining': 500}

    class Source(httpx.AsyncByteStream):
        async def __aiter__(self):
            if selected[-1] == 'b':
                yield normal
                return
            # Each read ends one byte into the next multibyte character.
            raw = frame(reasoning_content=cycle())
            cut = raw.index('临'.encode()) + 1
            yield raw[:cut]
            for _ in range(200):
                yield raw[cut:] + raw[:cut]
            pytest.fail('loop was not stopped')

        async def aclose(self):
            closed.append(selected[-1])

    original = httpx.AsyncClient
    transport = httpx.MockTransport(lambda req: httpx.Response(200, stream=Source()))
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=transport, **kw))
    monkeypatch.setattr(loomy_gateway.protocol, 'model_headers', lambda session: {})
    monkeypatch.setattr(model_routing, 'list_candidates', candidates)
    monkeypatch.setattr(provider_policies, 'fetch_balance', balance)
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), client=None, loomy_accounts=SimpleNamespace(get=account))
    state = proxy.ProxyState(None, None, None, account_manager=manager)
    state.write_log = lambda event, **fields: events.append((event, fields))
    monkeypatch.setattr(proxy, 'proxy_state', state)
    # Do not start the production account check-in and background tasks.
    from contextlib import closing
    with closing(TestClient(proxy.app)) as client:
        request = {'headers': {'x-deepseek-harness-session-id': 's'},
                   'json': {'model': 'm', 'messages': [{'role': 'user', 'content': 'ok'}], 'stream': True}}
        first = client.post('/v1/chat/completions', **request)
        lines = [line[5:].strip() for line in first.content.splitlines() if line.startswith(b'data:')]
        assert first.status_code == 200 and lines[-1] == b'[DONE]'
        assert [json.loads(line) for line in lines[:-1]][-1]['error']['code'] == 'reasoning_loop'
        assert selected == closed == ['a']
        assert client.post('/v1/chat/completions', **request).content == normal
        assert selected == closed == ['a', 'b']
    assert [e['outcome'] for k, e in events if k == 'model_route_response'] == ['reasoning_loop', 'success']


@pytest.mark.parametrize('assigned', [False, True])
def test_harness_rechecks_after_failed_compaction_cooldown(route, tmp_path, assigned, monkeypatch):
    from codebuddy_proxy import dsh_compact, session_routing
    now = [10000.0]
    for module in (dsh_compact, session_routing, model_routing):
        monkeypatch.setattr(module, 'time', SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(provider_policies.runtime, 'clock', lambda: now[0])

    async def advance(delay):
        assert 10 <= delay < 11
        now[0] += delay
    monkeypatch.setattr(dsh_compact, 'asyncio', SimpleNamespace(sleep=advance))
    route.config.set_auto_assign('m', assigned)
    route.targets.pop()
    rules = copy.deepcopy(provider_policies.DEFAULT_RULES)
    rules[0].update(on_exhausted='switch', check_balance=False)
    rules[0]['retry']['enabled'] = False
    provider_policies.ProviderPolicies(tmp_path).save(rules, 0)

    async def stream():
        yield b'data: {"error":{"code":429,"message":"busy"}}\n\n'

    async def run():
        route.stream = stream
        route.state.dsh_purpose = 'compaction'
        assert (await route.send()).status_code == 429
        route.state.dsh_purpose = None
        assert (await route.send()).status_code == 200
        assert route.calls == ['a', 'a']
        assert len([k for k, _ in route.events if k == 'dsh_route_wait']) == 1
    asyncio.run(run())


def test_long_quota_and_excluded_accounts_do_not_trigger_wait(route):
    from fastapi import HTTPException
    route.config.set_auto_assign('m', True)
    route.sessions.record('m', route.targets[0], 'quota', True)
    route.sessions.record('m', route.targets[1], 'temporary', True, cooldown=1)
    route.sessions.set_assignment_excluded('m', 'loomy', 'b', True)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(route.send())
    assert exc.value.status_code == 409 and not route.calls
    assert not any(k == 'dsh_route_wait' for k, _ in route.events)


@pytest.mark.parametrize('mode', ['success', 'timeout', 'cancel', 'limited'])
def test_one_probe_owner_and_bounded_wait(tmp_path, monkeypatch, mode):
    policies = provider_policies
    state = policies.PolicyRuntime()
    rule = copy.deepcopy(policies.DEFAULT_RULES[0])
    rule.update(check_balance=False, on_exhausted='switch')
    rule['retry']['max_retries'] = 0
    runner = policies.PolicyRunner(tmp_path, {'revision': 1, 'rules': [rule]}, None, state)
    target = {'provider': 'loomy', 'account_id': 'a'}
    monkeypatch.setattr(policies, 'PROBE_WAIT_SECONDS', .02 if mode == 'timeout' else 2)

    async def run():
        key = state.key(tmp_path, 1, target, 'm')
        state.block(key, policies.Failure(429, 429), 0, rule, exhausted=True)
        probing, waiting, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls = []

        async def send():
            calls.append(1)
            probing.set()
            await finish.wait()
            if mode == 'limited':
                return JSONResponse({'error': {'code': 429}}, status_code=429)
            return JSONResponse({'choices': []})

        def log(kind, **fields):
            if kind == 'provider_probe_wait':
                waiting.set()

        owner = asyncio.create_task(runner.run(send, target, 'm', RouteTrace(), True))
        await asyncio.wait_for(probing.wait(), 1)
        waiter = asyncio.create_task(runner.run(send, target, 'm', RouteTrace(log), True))
        await asyncio.wait_for(waiting.wait(), 1)
        assert len(calls) == 1
        if mode == 'timeout':
            assert (await waiter).status_code == 429
        if mode == 'cancel':
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
        assert state.gates[key]['probe']
        finish.set()
        assert (await owner).status_code == (429 if mode == 'limited' else 200)
        if mode in ('success', 'limited'):
            assert (await waiter).status_code == (429 if mode == 'limited' else 200)
        assert len(calls) == (2 if mode == 'success' else 1)
        assert key not in state.gates or not state.gates[key]['probe']
    asyncio.run(run())

@pytest.mark.parametrize('assigned', [True, False])
def test_trae_rejections_do_not_rotate_or_block_accounts(route, monkeypatch, assigned):
    from codebuddy_proxy import provider_health
    from codebuddy_proxy.trae_gateway import upstream_error

    health = provider_health.ProviderHealth()
    monkeypatch.setattr(provider_health, 'provider_health', health)
    route.targets[:] = [{'provider': 'trae', 'account_id': name} for name in 'abcd']
    route.config.set('m', route.targets[0])
    route.config.set_auto_assign('m', assigned)
    error = upstream_error({'code': 4011, 'message': 'access_rejected [U002]'})
    assert error['type'] == 'permission_error'

    async def reject(*args):
        route.calls.append(args[-1]['account_id'])
        if len(route.calls) == 2:
            return JSONResponse({'choices': []})
        return JSONResponse({'error': error}, status_code=403)

    monkeypatch.setattr(proxy, '_dispatch_routed_attempt', reject)
    result = asyncio.run(route.send())
    assert result.status_code == 403
    assert 'retry-after' not in result.headers
    assert 'U002' in json.loads(result.body)['error']['message']
    assert route.calls == ['a']
    root = route.state.account_runtime.store.root
    assert not health.remaining(root, 'm', 'trae')
    assert not route.sessions.model_status('m')[0]
    assert not model_routing.failover_state.model_status(root, 'm')
    if assigned:
        # 1. 模拟客户端重复请求，不应重新拉取目录或触发模型调用。
        assert 'm' not in route.sessions.binding_counts()
        with monkeypatch.context() as patch:
            patch.setattr(model_routing, 'list_candidates', lambda *a, **kw: pytest.fail('unexpected catalog lookup'))
            for _ in range(5):
                denied = asyncio.run(route.send())
                assert denied.status_code == 403 and b'U002' in denied.body
            assert route.calls == ['a']
        route.sessions.clear_bindings('m')
    assert asyncio.run(route.send()).status_code == 200
    assert route.calls == ['a', 'a']


@pytest.mark.parametrize('after_content', [False, True])
def test_trae_access_rejected_stream_boundary(route, after_content):
    route.targets[0]['provider'] = 'trae'
    route.config.set('m', route.targets[0])
    route.config.set_auto_assign('m', True)
    route.sessions.resolve(session_key({}, route.state.inbound_headers), 'm', route.targets[:1])

    async def stream():
        if after_content:
            yield frame(content='partial')
        yield b'data: {"error":{"code":"4011","message":"access_rejected [U002]"}}\n\n'

    route.stream = stream

    async def run():
        result = await route.send()
        if after_content:
            body = b''.join([part async for part in result.body_iterator])
            assert b'partial' in body and b'U002' in body
        else:
            assert result.status_code == 403
            assert 'U002' in json.loads(result.body)['error']['message']

    asyncio.run(run())
    assert asyncio.run(route.send()).status_code == 403
    assert route.calls == ['a']
    assert not route.sessions.model_status('m')[0]


def test_workbuddy_both_accounts_blocked_retry_header(route, monkeypatch):
    import time
    from fastapi import HTTPException
    clock = [1000.]
    monkeypatch.setattr(time, 'time', lambda: clock[0])
    for item in route.targets:
        item['provider'] = 'workbuddy'
    route.config.set_auto_assign('m', True)
    route.sessions.record('m', route.targets[0], 'restricted', True, cooldown=3600)
    route.sessions.record('m', route.targets[1], 'quota_window', True, cooldown=3602)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(route.send())
    assert exc.value.status_code == 409 and exc.value.headers['Retry-After'] == '3600'
    assert all(label in exc.value.detail for label in ('0/2', '账号受限', '额度窗口限制'))
    assert not route.calls
    clock[0] += 3600
    assert asyncio.run(route.send()).status_code == 200
    assert route.calls == ['a']


def test_switch_limit_returns_remaining_time_and_expires_at_boundary(route, monkeypatch):
    import time
    from fastapi import HTTPException
    clock = [1000.]
    monkeypatch.setattr(time, 'time', lambda: clock[0])
    route.targets[:] = [{'provider': 'loomy', 'account_id': name} for name in 'abcde']
    route.config.set_auto_assign('m', True)
    session = session_key({}, route.state.inbound_headers)
    for _ in range(4):
        target = route.sessions.resolve(session, 'm', route.targets)
        route.sessions.record('m', target, 'quota', True, cooldown=3600)
    clock[0] += 15.25
    with pytest.raises(HTTPException) as exc:
        asyncio.run(route.send())
    assert exc.value.status_code == 409 and exc.value.headers['Retry-After'] == '45'
    assert '额度不足' in exc.value.detail and not route.calls
    clock[0] = 1060
    assert asyncio.run(route.send()).status_code == 200
    assert route.calls == ['e']


def test_trae_u002_http_preserves_longer_retry_hint(monkeypatch):
    import httpx
    from codebuddy_proxy import trae_gateway
    from codebuddy_proxy.model_failover import error_outcome

    def handler(request):
        return httpx.Response(403, json={'error': {'code': 4011, 'message': 'access_rejected [U002]'}},
                              headers={'Retry-After': '480'})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    result = asyncio.run(trae_gateway._send_trae({'model': 'm'}, {}, 'jwt', 'device', 'machine'))
    error = json.loads(result.body)['error']
    assert error['type'] == 'permission_error' and result.status_code == 403
    assert error_outcome(error, 'trae') == 'access_rejected'
    assert result.headers['retry-after'] == '480'
    assert error_outcome(error, 'loomy') == 'error'
    assert error_outcome({'code': 4011, 'message': 'access_rejected [U003]'}, 'trae') == 'temporary'


def test_trae_access_denial_does_not_replay_to_another_provider(route, monkeypatch):
    route.targets[0]['provider'] = 'trae'
    route.config.set('m', route.targets[0])

    async def dispatch(*args):
        route.calls.append(args[-1]['provider'])
        return JSONResponse({'error': {'code': 4011, 'message': 'access_rejected [U002]'}}, status_code=403)

    monkeypatch.setattr(proxy, '_dispatch_routed_attempt', dispatch)
    assert asyncio.run(route.send()).status_code == 403
    assert route.calls == ['trae']


def test_mixed_circuit_balance_and_exclusions_explain_409(route, monkeypatch):
    from fastapi import HTTPException
    from codebuddy_proxy import provider_health
    root = route.state.account_runtime.store.root
    clock = [1000.]
    health = provider_health.ProviderHealth(clock=lambda: clock[0])
    monkeypatch.setattr(provider_health, 'provider_health', health)
    for name in 'abc':
        health.record(root, 'm', 'trae', name, category='503', cooldown=300)
    route.targets[:] = [{'provider':'trae', 'account_id':key} for key in 'abcd'] + [
        {'provider':'loomy', 'account_id':str(i)} for i in range(8)]
    route.config.set_auto_assign('m', True)
    for key in ('6', '7'):
        route.sessions.set_assignment_excluded('m', 'loomy', key, True)

    async def balance(manager, option):
        return {'remaining': 0 if option['account_id'] in '012345' else 100}

    monkeypatch.setattr(provider_policies, 'fetch_balance', balance)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(route.send())
    assert exc.value.status_code == 409 and not route.calls
    assert all(part in exc.value.detail for part in ('0/12', 'trae 熔断 4', '余额不足 6', '已排除 2'))
    assert exc.value.headers['Retry-After'] == '300'
    clock[0] += 300
    assert asyncio.run(route.send()).status_code == 200
    assert route.calls == ['a']


def test_denial_scope_expiry_and_stale_result(tmp_path, monkeypatch):
    from codebuddy_proxy import session_routing as sr
    now = [1000.]
    monkeypatch.setattr(sr, 'time', SimpleNamespace(time=lambda: now[0]))
    routes = SessionRouting(tmp_path)
    a, b = [{'provider': 'trae', 'account_id': i} for i in 'ab']
    routes.resolve('one', 'm', [a])
    routes.resolve('one', 'm', [b])
    assert not routes.reject_binding('one', 'm', a)
    assert routes.resolve('one', 'm', [a, b]) == b
    assert routes.reject_binding('one', 'm', b)
    assert not routes.reject_binding('one', 'm', b)
    # 1. 进程重建后仍生效，其他模型和会话继续使用原账号。
    routes = SessionRouting(tmp_path)
    assert routes.resolve('two', 'm', [b]) == b
    assert routes.resolve('one', 'other', [b]) == b
    now[0] += 59
    with pytest.raises(sr.SessionAccessRejected) as exc:
        routes.resolve('one', 'm', [a, b])
    assert exc.value.args == (1,)
    now[0] += 1
    assert routes.resolve('one', 'm', [a]) == a
    assert routes.reject_binding('one', 'm', a)
    routes.clear_mapping_state(['m'], 'trae', ['a'])
    assert routes.resolve('one', 'm', [a]) == a
