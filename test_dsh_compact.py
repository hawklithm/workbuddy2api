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
    app.include_router(create_admin_router(lambda: manager))
    balance = {'remaining': 10}
    async def fetch(manager, target, *, max_age):
        assert target == A and max_age == 10
        return balance
    monkeypatch.setattr(policies, 'fetch_balance', fetch)
    ModelRouting(tmp_path).set_auto_assign('m', True)
    routes = SessionRouting(tmp_path)
    routes.resolve(S, 'm', [A])
    with TestClient(app, base_url='http://localhost', client=('127.0.0.1', 1234)) as client:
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


def test_disable_and_assignment_policy_invalidate_pending_work(control, tmp_path):
    client, routes, balance = control
    store = CompactStore(tmp_path)
    store.configure('workbuddy', 'a', 50, True)
    client.headers.update({'X-Account-Manager': '1', 'X-Dsh-Compact-Key': store.key_path.read_text()})
    routing = ModelRouting(tmp_path)
    routing.set_auto_assign('m', False)
    assert not client.post(API + '/claim', json=QUERY).json()
    routing.set_auto_assign('m', True)
    event = client.post(API + '/claim', json=QUERY).json()['event_id']
    store.configure('workbuddy', 'a', None, False)
    assert not store.finish(S, 'm', event, 'success')
    assert routes.resolve(S, 'm', [A, B]) == A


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


def test_harness_real_loop_and_proxy(tmp_path, monkeypatch):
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
    config.set_auto_assign('m', True)
    config.set_auto_switch('m', True)
    store = CompactStore(tmp_path)
    store.configure('workbuddy', 'a', 50, True)
    manager = SimpleNamespace(store=SimpleNamespace(root=tmp_path), client=None)
    state = proxy.ProxyState(None, None, None, account_manager=manager)
    events = []
    state.write_log = lambda event, **data: events.append((event, data))
    async def candidates(*args, **kwargs):
        return {'m': [A, B]}, 0
    async def balance(manager, target, **kwargs):
        return {'remaining': 31 if target == A else 500}
    async def dispatch(body, protocol, original, state, manager, target):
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
                     'COMPACT_PLUGIN': (integration / 'workbuddy-low-balance.mjs').as_uri()})
            print(run.stdout.decode('utf8', 'replace'))
            assert not run.returncode, run.stderr.decode('utf8', 'replace')
        finally:
            server.should_exit = True
            worker.join(timeout=5)
    changes = [e for kind, e in events if kind == 'session_binding_changed' and e['reason'] == 'compact_success']
    assert len(changes) == 1 and changes[0]['account_id'] == 'b'
