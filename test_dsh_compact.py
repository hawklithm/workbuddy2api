"""Isolated low-balance policy, receipt and routing checks."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from codebuddy_proxy.admin_api import create_admin_router
from codebuddy_proxy.dsh_compact import CompactStore, complete_balance
from codebuddy_proxy.model_routing import ModelRouting
from codebuddy_proxy.session_routing import SessionRouting, session_key

A = {'provider': 'workbuddy', 'account_id': 'a'}
B = {'provider': 'workbuddy', 'account_id': 'b'}
S = session_key({'session_id': 'one'}, {})
QUERY = {'session_hash': S, 'model': 'm'}
API = '/admin/api/dsh-compact'


@pytest.fixture
def control(tmp_path, monkeypatch):
    import codebuddy_proxy.provider_policies as policies
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path, list_accounts=lambda: [{'id':'a'}, {'id':'b'}]))
    app = FastAPI()
    logs = []
    app.include_router(create_admin_router(lambda: manager, event_logger=lambda event, **data: logs.append((event, data))))
    balance = {'remaining': 10}
    async def fetch(manager, target, *, max_age):
        assert target == A and max_age == 10
        return balance
    monkeypatch.setattr(policies, 'fetch_balance', fetch)
    ModelRouting(tmp_path).set_auto_assign('m', True)
    routes = SessionRouting(tmp_path)
    routes.resolve(S, 'm', [A])
    with TestClient(app, base_url='http://localhost', client=('127.0.0.1', 1234)) as client:
        client.compact_logs = logs
        yield client, routes, balance


@pytest.mark.parametrize('switch', [True, False])
def test_config_claim_and_switch(control, tmp_path, switch):
    client, routes, balance = control
    rule = {**A, 'threshold': 10, 'switch_after': switch}
    assert client.put(API, json=rule).status_code == 403
    client.headers['X-Account-Manager'] = '1'
    for invalid in [0, -1, '10', True, 1e20]:
        assert client.put(API, json={**rule, 'threshold': invalid}).status_code == 400
    assert client.put(API, json={**rule, 'account_id':'missing'}).status_code == 404
    assert client.put(API, json=rule).status_code == 200
    assert client.get(API).json()['settings'] == [rule]
    assert client.post(API + '/claim', json=QUERY).status_code == 403
    client.headers['X-Dsh-Compact-Key'] = CompactStore(tmp_path).key_path.read_text()
    def claim():
        return client.post(API + '/claim', json=QUERY).json()
    assert claim() == {}
    balance['remaining'] = 0
    assert claim() == {}
    balance['remaining'] = 9.5
    balance['partial'] = True
    assert claim() == {}
    balance['partial'] = False
    event = claim()['event_id']
    assert not claim()
    assert routes.resolve(S, 'm', [A, B]) == A
    result = {**QUERY, 'event_id': event, 'status': 'success'}
    assert not client.post(API + '/result', json={**result, 'model': 'wrong'}).json()['accepted']
    assert client.post(API + '/result', json=result).json() == {'accepted': True, 'switch_pending': switch}
    assert not client.post(API + '/result', json=result).json()['accepted']
    assert not claim()
    routes.set_assignment_excluded('m', 'workbuddy', 'b', True)
    assert routes.resolve(S, 'm', [A, B]) == A
    routes.set_assignment_excluded('m', 'workbuddy', 'b', False)
    assert routes.resolve(S, 'm', [A, B]) == (B if switch else A)
    if not switch:
        balance['remaining'] = 100
        assert not claim()
        balance['remaining'] = 5
        assert claim()['event_id'] != event
    assert client.put(API, json={**rule, 'threshold': None}).status_code == 200
    assert not client.get(API).json()['settings']
    assert not claim()


@pytest.mark.parametrize('data', [None, {}, {'remaining': -1}, {'remaining': True}, {'remaining': float('nan')},
                                  {'remaining': 3, 'status': 'unknown'}, {'remaining': 8, 'partial': True}])
def test_incomplete_balance_ignored(data):
    assert complete_balance(data) is None


def test_rearm_on_first_increase_below_threshold(control, tmp_path):
    client, _, balance = control
    store = CompactStore(tmp_path)
    store.configure('workbuddy', 'a', 50, False)
    client.headers.update({'X-Account-Manager': '1', 'X-Dsh-Compact-Key': store.key_path.read_text()})

    def claim(remaining, **fields):
        balance.clear()
        balance.update(remaining=remaining, **fields)
        return client.post(API + '/claim', json=QUERY).json()

    def finish(result):
        data = {**QUERY, 'event_id': result['event_id'], 'status': 'success'}
        assert client.post(API + '/result', json=data).json()['accepted']

    finish(claim(9))
    assert not claim(9)
    assert not claim(5)
    assert not claim(1, partial=True)
    assert not claim(8, status='error')
    assert not claim(5)
    assert not claim(4)
    finish(claim(4.01))
    assert not claim(4.01)
    assert not claim(0)
    finish(claim(1))
    assert not claim(1)
    assert not claim(50)
    finish(claim(49))


def test_session_suppression_survives_rotation_rule_edit_and_restart(tmp_path):
    store = CompactStore(tmp_path)
    store.configure('workbuddy', 'a', 10, True)
    store.configure('workbuddy', 'b', 50, False)
    store.routes.resolve(S, 'm', [A])
    store.routes.resolve(S, 'other', [B])
    event = store.claim(S, 'm', store.policy(S, 'm'), 8)
    policy_b = store.policy(S, 'other')
    assert not store.claim(S, 'other', policy_b, 40)
    assert store.finish(S, 'm', event, 'success') == 'switch'
    assert store.routes.resolve(S, 'm', [A, B]) == B
    store.configure('workbuddy', 'a', None, False)
    store.configure('workbuddy', 'a', 20, True)
    store.routes.clear_bindings('m')
    store.routes.resolve(S, 'm', [B])
    store = CompactStore(tmp_path)
    assert not store.claim(S, 'm', policy_b, 41)
    assert not store.claim(S, 'other', policy_b, 42)
    store.routes.resolve('two', 'm', [A])
    policy_a = store.policy('two', 'm')
    second = store.claim('two', 'm', policy_a, 6)
    assert store.finish('two', 'm', second, 'success') == 'switch'
    assert not store.claim(S, 'm', policy_b, 35)
    assert not store.claim('two', 'm', policy_a, 20)
    assert store.claim(S, 'm', policy_b, 35)
    assert store.routes.resolve('two', 'm', [A, B]) == B
    assert store.routes.resolve('two', 'm', [A]) == A
    assert store.routes.resolve('two', 'm', [A, B]) == A


def test_upgrade_keeps_old_success_until_observed_increase(tmp_path):
    from contextlib import closing
    store = CompactStore(tmp_path)
    store.configure('workbuddy', 'a', 10, False)
    store.routes.resolve(S, 'm', [A])
    policy = store.policy(S, 'm')
    with closing(store.routes.connect()) as db:
        db.execute('DROP TABLE compact_holds')
        db.execute('DROP TABLE compact_balances')
        db.execute("INSERT INTO compact_events VALUES (?, 'm', 'workbuddy', 'a', 'old', 'done', 0)", (S,))
    assert not store.claim(S, 'm', policy, 7)
    assert not store.claim(S, 'm', policy, 6)
    assert store.claim(S, 'm', policy, 6.5)


def test_fresh_queries_update_baseline_but_stale_results_do_not(tmp_path, monkeypatch):
    import asyncio
    import codebuddy_proxy.provider_policies as policies
    from codebuddy_proxy.balance_cache import balance_cache
    from codebuddy_proxy.dsh_compact import claim_compaction

    store = CompactStore(tmp_path)
    store.configure('workbuddy', 'a', 10, False)
    ModelRouting(tmp_path).set_auto_assign('m', True)
    store.routes.resolve(S, 'm', [A])
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path))
    values = iter([9, 4, 5, 3])

    async def fetch(*args):
        return {'remaining': next(values)}

    monkeypatch.setattr(policies, '_fetch_balance', fetch)

    async def check():
        async def claim():
            return await claim_compaction(manager, store, S, 'm')
        first = await claim()
        assert store.finish(S, 'm', first['event_id'], 'success') == 'done'
        assert not await claim()
        await balance_cache.get(tmp_path, 'workbuddy', 'a', fetch, refresh=True)
        await policies.fetch_balance(manager, A, max_age=0)
        await policies.fetch_balance(manager, A, max_age=0)
        second = await claim()
        assert second['remaining'] == 3
        assert store.finish(S, 'm', second['event_id'], 'success') == 'done'
        data, _ = balance_cache.peek(tmp_path, 'workbuddy', 'a')
        stamp = balance_cache.observed_ns(tmp_path, 'workbuddy', 'a', data)
        store.observe('workbuddy', 'a', 2, stamp + 1)
        assert not await claim()
        assert not store.claim(S, 'm', store.policy(S, 'm'), 2)

    asyncio.run(check())


def test_model_route_overrides_dormant_binding_and_rejects_late_receipts(control, tmp_path):
    client, routes, balance = control
    store = CompactStore(tmp_path)
    store.configure('workbuddy', 'a', 50, True)
    client.headers.update({'X-Account-Manager': '1', 'X-Dsh-Compact-Key': store.key_path.read_text()})
    routing = ModelRouting(tmp_path)
    routing.set_auto_assign('m', False)
    store.record_target(S, 'm', 'workbuddy', 'b')
    assert not client.post(API + '/claim', json=QUERY).json()
    assert client.compact_logs[-1][1]['reason'] == 'account_disabled'
    store.record_target(S, 'm', 'workbuddy', 'a')
    event = client.post(API + '/claim', json=QUERY).json()['event_id']
    store.record_target(S, 'm', 'workbuddy', 'b')
    store.record_target(S, 'm', 'workbuddy', 'a')
    assert not store.finish(S, 'm', event, 'success')
    routing.set_auto_assign('m', True)
    assert routes.resolve(S, 'm', [A, B]) == A
    assert store.policy(S, 'm')[-1] == 'session'
    event = client.post(API + '/claim', json=QUERY).json()['event_id']
    store.configure('workbuddy', 'a', None, False)
    assert not store.finish(S, 'm', event, 'success')
    assert routes.resolve(S, 'm', [A, B]) == A


def test_skip_diagnostics_and_model_route_cleanup(control, tmp_path, monkeypatch):
    client, routes, balance = control
    store = CompactStore(tmp_path)
    store.configure('workbuddy', 'a', 10, True)
    client.headers.update({'X-Account-Manager': '1', 'X-Dsh-Compact-Key': store.key_path.read_text()})
    query = {**QUERY, 'model': 'plain'}

    def skipped(reason):
        assert client.post(API + '/claim', json=query).json() == {}
        event, fields = client.compact_logs[-1]
        assert event == 'dsh_compact_skipped' and fields['reason'] == reason
        assert fields['session_hash'] == S and fields['public_model'] == 'plain'
        assert 'event_id' not in fields
        return fields

    skipped('no_route')
    store.record_target(S, 'plain', 'workbuddy', 'a')
    fields = skipped('at_or_above_threshold')
    assert fields['scope'] == 'model' and fields['threshold'] == fields['remaining'] == 10
    assert fields['provider'] == 'workbuddy' and fields['account_id'] == 'a'
    balance.update(remaining=0)
    skipped('zero_balance')
    balance.update(remaining=8, partial=True)
    skipped('partial_balance')
    balance.update(partial=False)
    event = client.post(API + '/claim', json=query).json()['event_id']
    skipped('session_busy')
    result = {**query, 'event_id': event, 'status': 'skipped'}
    assert client.post(API + '/result', json=result).json()['accepted']
    assert client.compact_logs[-1][1]['reason'] == 'no_summary'
    skipped('retry_cooldown')
    routes.clear_bindings('plain')
    skipped('no_route')
    store.record_target(S, 'plain', 'workbuddy', 'a')
    async def timeout(*args, **kwargs):
        raise TimeoutError('private detail')
    monkeypatch.setattr('codebuddy_proxy.provider_policies.fetch_balance', timeout)
    assert 'private detail' not in str(skipped('balance_timeout'))

    async def changed_target(*args, **kwargs):
        store.record_target(S, 'plain', 'workbuddy', 'b')
        return {'remaining': 3}
    monkeypatch.setattr('codebuddy_proxy.provider_policies.fetch_balance', changed_target)
    skipped('route_or_rule_changed')
    skipped('account_disabled')


def test_model_targets_isolate_sessions_and_guard_shared_accounts(tmp_path):
    store = CompactStore(tmp_path)
    store.configure('loomy', 'a', 100, False)
    store.configure('loomy', 'b', 50, False)
    other = session_key({'session_id': 'two'}, {})
    for session in (S, other):
        store.record_target(session, 'plain', 'loomy', 'a')
    policy = store.policy(S, 'plain')
    event = store.claim(S, 'plain', policy, 70)
    assert event
    assert store.try_claim(other, 'plain', policy, 70) == (None, 'account_busy')
    store.record_target(other, 'plain', 'loomy', 'b')
    store.record_target(S, 'plain', 'loomy', 'a')
    assert store.finish(S, 'plain', event, 'success') == 'done'
    assert store.policy(other, 'plain')[1] == 'b'
    assert not store.policy(other, 'another-model')
    store.routes.clear_mapping_state(['plain'], 'loomy', ['b'])
    assert not store.policy(other, 'plain')
    assert store.policy(S, 'plain') == policy


def test_loomy_mapped_model_uses_actual_fallback_without_session_assignment(tmp_path, monkeypatch):
    from fastapi.responses import JSONResponse
    import codebuddy_proxy.__main__ as proxy
    from codebuddy_proxy.model_mappings import ModelMappings
    model = 'hy4-flash-0.5'
    accounts = [{'provider': 'loomy', 'account_id': account} for account in ('a', 'b')]
    config = ModelRouting(tmp_path)
    config.set(model, accounts[0])
    config.set_auto_switch(model, True)
    ModelMappings(tmp_path).set('loomy', 'Hy4-Flash', model)
    store = CompactStore(tmp_path)
    store.configure('loomy', 'b', 100, True)
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), client=None)
    state = proxy.ProxyState(None, None, None, account_manager=manager)
    logs = []
    state.write_log = lambda event, **data: logs.append((event, data))
    attempts = []

    async def candidates(*args, **kwargs):
        return {model: [dict(t, upstream_model='Hy4-Flash') for t in accounts]}, 0

    async def balance(manager, target, **kwargs):
        return {'remaining': 93 if target['account_id'] == 'b' else 500}

    async def dispatch(body, protocol, original, state, manager, target):
        assert body['model'] == 'Hy4-Flash'
        attempts.append(target['account_id'])
        if len(attempts) == 1:
            return JSONResponse({'error': {'code': '402', 'type': 'insufficient_quota',
                                            'message': '积分余额不足，请获取积分后再试'}}, status_code=402)
        return JSONResponse({'choices': []})

    monkeypatch.setattr(proxy, 'proxy_state', state)
    monkeypatch.setattr('codebuddy_proxy.model_routing.list_candidates', candidates)
    monkeypatch.setattr('codebuddy_proxy.provider_policies.fetch_balance', balance)
    monkeypatch.setattr(proxy, '_dispatch_routed_attempt', dispatch)
    client = TestClient(proxy.app, base_url='http://localhost', client=('127.0.0.1', 1234))
    headers = {'X-DeepSeek-Harness-Session-Id': 'one'}
    body = {'model': model, 'messages': []}
    assert client.post('/v1/chat/completions', headers=headers, json=body).status_code == 200
    assert attempts == ['a', 'b']
    assert not store.routes.binding_counts() and not config.read_auto_assign()
    query = {**QUERY, 'model': model}
    control_headers = {'X-Account-Manager': '1', 'X-Dsh-Compact-Key': store.key_path.read_text()}
    claim = client.post(API + '/claim', headers=control_headers, json=query).json()
    assert claim['remaining'] == 93 and claim['threshold'] == 100
    assert any(e == 'dsh_compact_requested' and f['account_id'] == 'b' for e, f in logs)
    # Summary routing must not replace the source of the pending receipt.
    config.set_auto_switch(model, False)
    headers['X-DeepSeek-Harness-Purpose'] = 'compaction'
    assert client.post('/v1/chat/completions', headers=headers, json=body).status_code == 200
    assert attempts[-1] == 'a'
    result = {**query, 'event_id': claim['event_id'], 'status': 'success'}
    assert client.post(API + '/result', headers=control_headers, json=result).json() == {
        'accepted': True, 'switch_pending': False}
    assert not client.post(API + '/claim', headers=control_headers, json=query).json()
    assert logs[-1][1]['reason'] == 'awaiting_balance_increase'


def test_rotation_waits_for_budget_and_cooldown_without_repeating_summary(tmp_path, monkeypatch):
    import codebuddy_proxy.session_routing as sessions
    store = CompactStore(tmp_path)
    store.configure('workbuddy', 'a', 50, True)
    resolve = store.routes.resolve
    resolve(S, 'm', [A])
    policy = store.policy(S, 'm')
    event = store.claim(S, 'm', policy, 45)
    assert store.finish(S, 'm', event, 'success') == 'switch'
    store.routes.record('m', B, 'quota', True)
    assert resolve(S, 'm', [A, B]) == A
    store.routes.clear_quota('m', 'workbuddy', 'b')
    with monkeypatch.context() as patch:
        patch.setattr(sessions, 'MAX_SESSION_SWITCHES', 0)
        assert resolve(S, 'm', [A, B]) == A
    assert resolve(S, 'm', [A, B]) == B
    assert resolve(S, 'm', [A]) == A
    assert not store.claim(S, 'm', policy, 35)
    assert resolve(S, 'm', [A, B]) == A


def test_balance_age_for_running_and_idle_checks(monkeypatch):
    import asyncio
    from codebuddy_proxy.balance_cache import BalanceCache
    import codebuddy_proxy.balance_cache as cache_module
    now = [100.]
    monkeypatch.setattr(cache_module, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    async def check():
        cache = BalanceCache()
        async def fetch():
            return now[0]
        args = ('root', 'workbuddy', 'a', fetch)
        assert await cache.get(*args) == 100
        now[0] += 9
        assert await cache.get(*args, max_age=10) == 100
        now[0] += 2
        assert await cache.get(*args) == 100
        assert await cache.get(*args, max_age=10) == 111
        now[0] += 1
        assert await cache.get(*args, max_age=0) == 112
    asyncio.run(check())


def test_shared_account_single_lease_and_stale_ack(tmp_path, monkeypatch):
    import codebuddy_proxy.dsh_compact as module
    now = [5000.]
    monkeypatch.setattr(module.time, 'time', lambda: now[0])
    store = CompactStore(tmp_path)
    store.configure('workbuddy', 'a', 50, True)
    sessions = ['a', 'b', 'c', 'd']
    for s in sessions:
        store.routes.resolve(s, 'm', [A])
    policy = store.policy('a', 'm')
    with ThreadPoolExecutor(max_workers=4) as pool:
        events = list(pool.map(lambda s: store.claim(s, 'm', policy, 12), sessions))
    assert sum(bool(event) for event in events) == 1
    event = next(e for e in events if e)
    s = sessions[events.index(event)]
    now[0] += module.LEASE_SECONDS + 1
    assert not store.finish(s, 'm', event, 'success')
    second = store.claim(s, 'm', policy, 12)
    assert store.finish(s, 'm', second, 'failed') == 'retry'
    assert not store.claim(s, 'm', policy, 12)
    assert store.routes.resolve(s, 'm', [A, B]) == A
    now[0] += module.RETRY_SECONDS + 1
    third = store.claim(s, 'm', policy, 12)
    assert third
    store.routes.resolve(s, 'm', [B])
    store.routes.resolve(s, 'm', [A])
    assert not store.finish(s, 'm', third, 'success')
    assert store.routes.resolve(s, 'm', [A, B]) == A


@pytest.mark.parametrize('assigned', [True, False])
def test_harness_real_loop_and_proxy(tmp_path, monkeypatch, assigned):
    """Use real Harness loop, compaction, plugin, FastAPI and SQLite; fake provider I/O only."""
    import os
    import shutil
    import socket
    import subprocess
    import threading
    import time
    from pathlib import Path
    import uvicorn
    from fastapi.responses import JSONResponse
    import codebuddy_proxy.__main__ as proxy
    import codebuddy_proxy.model_routing as routing
    import codebuddy_proxy.provider_policies as policies

    harness = Path(os.environ.get('DSH_CHECKOUT', 'F:/deepseek-harness'))
    if not (harness / 'node_modules/tsx').exists() or not shutil.which('node'):
        pytest.skip('Set DSH_CHECKOUT to a Harness source checkout with tsx installed')
    config = ModelRouting(tmp_path)
    if assigned:
        config.set_auto_assign('m', True)
        config.set_auto_switch('m', True)
        config.set_auto_assign('loops', True)
        config.set_auto_switch('loops', True)
    else:
        config.set('m', A)
    store = CompactStore(tmp_path)
    store.configure('workbuddy', 'a', 50, True)
    store.configure('workbuddy', 'b', 50, True)
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), client=None)
    state = proxy.ProxyState(None, None, None, account_manager=manager)
    events = []
    state.write_log = lambda event, **data: events.append((event, data))
    attempts = []
    async def candidates(*args, **kwargs):
        return {'m': [A, B], 'loops': [dict(A, account_id='x'), dict(B, account_id='y')]}, 0
    async def balance(manager, target, **kwargs):
        return {'remaining': 31 if target == A else 40}
    async def dispatch(body, protocol, original, state, manager, target):
        if body['model'] == 'loops' and not state.dsh_purpose:
            from fastapi.responses import StreamingResponse
            attempts.append((target['account_id'], body['reasoning_effort']))
            if len(attempts) in (2, 3):
                async def repeating():
                    for _ in range(100):
                        yield 'data: {"choices":[{"delta":{"reasoning_content":"' + 'abcd' * 32 + '"}}]}\n\n'
                return StreamingResponse(repeating())
        return JSONResponse({'account': target['account_id'], 'choices': []})
    monkeypatch.setattr(proxy, 'proxy_state', state)
    monkeypatch.setattr(routing, 'list_candidates', candidates)
    monkeypatch.setattr(policies, 'fetch_balance', balance)
    monkeypatch.setattr(proxy, '_dispatch_routed_attempt', dispatch)
    integration = Path(__file__).resolve().parent / 'integrations/deepseek-harness'
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        address = 'http://127.0.0.1:' + str(sock.getsockname()[1])
        server = uvicorn.Server(uvicorn.Config(proxy.app, lifespan='off', log_level='error', ws='none'))
        worker = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        worker.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(.02)
            assert server.started
            run = subprocess.run(['node', '--import', 'tsx/esm', '--input-type=module'], cwd=harness,
                input=(integration / 'test-low-balance.mjs').read_bytes(), capture_output=True, timeout=40,
                env={**os.environ, 'WORKBUDDY_DSH_KEY_FILE': str(store.key_path), 'TEST_SERVER': address,
                     'TEST_ASSIGNED': str(int(assigned)), 'COMPACT_PLUGIN': (integration / 'workbuddy-low-balance.mjs').as_uri()})
            print(run.stdout.decode('utf8', 'replace'))
            assert not run.returncode, run.stderr.decode('utf8', 'replace')
        finally:
            server.should_exit = True
            worker.join(timeout=5)
    changes = [e for kind, e in events if kind == 'session_binding_changed' and e['reason'] == 'compact_success']
    if assigned:
        assert len(changes) == 1 and changes[0]['account_id'] == 'b'
        assert attempts == [('x', 'high'), ('x', 'high'), ('y', 'high'), ('x', 'medium')]
        assert [e['retry'] for k, e in events if k == 'dsh_loop_retry'] == [1, 2]
    else:
        assert not changes and not store.routes.binding_counts()
        assert any(k == 'dsh_compact_requested' and e['scope'] == 'model' for k, e in events)


def test_key_creation_is_atomic_and_existing_keys_are_reused(tmp_path, monkeypatch):
    from buddy_agent_auth.providers.codebuddy import account_store

    def deny(path):
        assert path.read_bytes() == b""
        raise OSError("ACL denied")

    store = CompactStore(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(account_store, "secure_session_file", deny)
        with pytest.raises(account_store.CodeBuddyError):
            store.configure("workbuddy", "a", 10, False)
    assert not store.key_path.exists()
    assert not store.settings()
    store.configure("workbuddy", "a", 10, False)
    key = store.key_path.read_text()
    store.configure("workbuddy", "b", 5, True)
    assert store.authorized(key)


def test_unrepresentable_balance_does_not_break_routing():
    from codebuddy_proxy.balance_cache import confirmed_empty
    data = {"remaining": 10 ** 500}
    assert complete_balance(data) is None
    assert not confirmed_empty(data)
