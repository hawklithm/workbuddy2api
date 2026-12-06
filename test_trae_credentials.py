import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from codebuddy_proxy.trae_credentials import TraeAccountUnavailable, access_refresh_due, renew_owned_account


def test_refresh_schedule_matches_original_thresholds():
    now = datetime.now(timezone.utc)
    def auth(remaining, lifetime):
        return SimpleNamespace(creds=SimpleNamespace(expired_at=(now + remaining).isoformat(),
            token_release_at=(now + remaining - lifetime).isoformat()))
    assert access_refresh_due(auth(timedelta(hours=23), timedelta(days=5)))
    assert access_refresh_due(auth(timedelta(days=2), timedelta(days=9)))
    assert not access_refresh_due(auth(timedelta(days=3), timedelta(days=6)))


def test_rotation_is_serialized_and_preserves_device(tmp_path):
    from buddy_agent_auth.providers.trae.auth import TraeAuth
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import serialization
    root = tmp_path / 'trae-cn'
    directory = root / 'a'
    directory.mkdir(parents=True)
    key = ec.generate_private_key(ec.SECP256R1()).private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    expired = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    future = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    original = {'auth':{'userId':'u','token':'old','refreshToken':'old-refresh','expiredAt':expired,'refreshExpiredAt':future},
                'device':{'deviceId':'d','machineId':'m','privateKeyPEM':key}}
    path = directory / 'credentials.json'
    path.write_text(json.dumps(original), encoding='utf-8')
    calls = []
    class Accounts:
        def __init__(self): self.root, self.lock = root, threading.RLock()
        def _path(self, account): return directory
    accounts = Accounts()
    def rotate(self):
        calls.append(1)
        self.creds.token = self.creds.jwt = 'new-token'
        self.creds.jwt_exp = (datetime.now(timezone.utc) + timedelta(days=1)).timestamp()
        self.creds.refresh_token = 'new-refresh'
        self.creds.expired_at = future
        self.creds.refresh_expired_at = future
        return {'Token':'new-token','RefreshToken':'new-refresh', 'TokenExpireAt':int(datetime.fromisoformat(future).timestamp() * 1000)}
    def run(_):
        auth = TraeAuth(creds_file=path)
        auth.exchange_refresh_token = rotate.__get__(auth)
        try: return renew_owned_account(accounts, {'id':'a','uid':'u'}, auth)
        finally: auth.http.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(run, range(2))) == ['new-token','new-token']
    saved = json.loads(path.read_text(encoding='utf-8'))
    assert len(calls) == 1 and saved['auth']['refreshToken'] == 'new-refresh'
    assert saved['device'] == original['device']
    assert not (directory / 'refresh-pending.json').exists()


@pytest.mark.parametrize('connection_failure', [True, False])
def test_rotation_failure_distinguishes_unsent_from_uncertain(tmp_path, connection_failure):
    from buddy_agent_auth.providers.trae.auth import TraeAuth
    root = tmp_path / 'trae-cn'; directory = root / 'a'; directory.mkdir(parents=True)
    path = directory / 'credentials.json'
    future = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    expired = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    path.write_text(json.dumps({'auth':{'userId':'u','token':'old','refreshToken':'rt','expiredAt':expired,'refreshExpiredAt':future},'device':{}}), encoding='utf-8')
    class Accounts:
        def __init__(self): self.root = root
        def _path(self, account): return directory
    auth = TraeAuth(creds_file=path)
    auth.load()
    auth.private_key = object()
    def fail():
        if connection_failure: raise httpx.ConnectError('unreachable')
        raise httpx.ReadTimeout('response lost')
    auth.exchange_refresh_token = fail
    try:
        with pytest.raises(TraeAccountUnavailable):
            renew_owned_account(Accounts(), {'id':'a','uid':'u'}, auth)
        assert (directory / 'refresh-pending.json').exists() is not connection_failure
    finally:
        auth.http.close()


def test_login_recovery_clears_only_auth_blocks(tmp_path):
    from codebuddy_proxy.trae_accounts import TraeAccounts
    from codebuddy_proxy.session_routing import SessionRouting
    from codebuddy_proxy.model_routing import FailoverState, failover_state
    import codebuddy_proxy.model_routing as routing
    manager = TraeAccounts(tmp_path)
    account_id = 'a' * 32
    directory = manager._path(account_id)
    directory.mkdir()
    marker = directory / 'refresh-pending.json'
    marker.write_text('{}', encoding='utf-8')
    target = {'provider':'trae','account_id':account_id}
    store = SessionRouting(tmp_path)
    store.record('auth-model', target, 'auth', True)
    store.record('quota-model', target, 'quota', True)
    state = FailoverState()
    previous = routing.failover_state
    routing.failover_state = state
    try:
        state.choose(tmp_path, 'auth-model', target, [target])
        state.record(tmp_path, 'auth-model', target, target, [target], 'auth')
        manager._login_committed(account_id)
        assert not marker.exists()
        assert store.model_status('auth-model')[0] == []
        assert store.model_status('quota-model')[0][0]['reason'] == 'quota'
        assert state.available(tmp_path, 'auth-model', target, [target]) == [target]
    finally:
        routing.failover_state = previous
        manager.pool.shutdown(wait=False)
