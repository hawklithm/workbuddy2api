import json
import os
import subprocess

import pytest

from buddy_agent_auth.providers.codebuddy import account_store, client
from buddy_agent_auth.providers.codebuddy.backend_profile import GLOBAL_PROFILE, resolve_backend


def test_atomic_writers_set_protection_before_writing_and_preserve_old_file_on_failure(tmp_path, monkeypatch):
    path = tmp_path / 'account.json'
    path.write_text('original', encoding='utf-8')
    seen = []

    def deny(temp):
        seen.append(temp.read_bytes())
        raise OSError('ACL denied')

    monkeypatch.setattr(account_store, 'secure_session_file', deny)
    with pytest.raises(client.CodeBuddyError):
        account_store._atomic_json(path, {'token': 'secret'})
    with pytest.raises(client.CodeBuddyError):
        account_store._restore_file(path, b'secret')
    assert seen == [b'', b'']
    assert path.read_text(encoding='utf-8') == 'original'
    assert list(tmp_path.iterdir()) == [path]


def test_session_writer_does_not_replace_existing_file_if_protection_fails(tmp_path, monkeypatch):
    path = tmp_path / 'session.json'
    buddy = client.CodeBuddyClient(backend=resolve_backend(profile=GLOBAL_PROFILE, session_file=path))
    buddy._save_session({'auth': {'accessToken': 'old'}})
    old = path.read_bytes()
    def deny(temp):
        assert temp.read_bytes() == b''
        raise OSError('ACL denied')
    monkeypatch.setattr(client, 'secure_session_file', deny)
    with pytest.raises(client.CodeBuddyError):
        buddy._save_session({'auth': {'accessToken': 'new'}})
    assert path.read_bytes() == old
    assert not list(tmp_path.glob('.session.json.*.tmp'))


@pytest.mark.skipif(os.name != 'nt', reason='Windows ACL check')
def test_windows_acl_is_protected_for_session_and_account_writes(tmp_path):
    session = tmp_path / 'session.json'
    account = tmp_path / 'account.json'
    restored = tmp_path / 'restore.json'
    buddy = client.CodeBuddyClient(backend=resolve_backend(profile=GLOBAL_PROFILE, session_file=session))
    buddy._save_session({'auth': {'accessToken': 'test'}})
    account_store._atomic_json(account, {'token': 'test'})
    account_store._restore_file(restored, b'test')
    script = r'''$ErrorActionPreference = 'Stop'; $acl = [System.IO.File]::GetAccessControl($env:ACL_TEST_PATH)
$userSid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$sids = @($acl.Access | ForEach-Object { $_.IdentityReference.Translate([System.Security.Principal.SecurityIdentifier]).Value })
@{ protected = $acl.AreAccessRulesProtected; sids = $sids; user = $userSid } | ConvertTo-Json -Compress'''
    for path in (session, account, restored):
        env = dict(os.environ, ACL_TEST_PATH=str(path))
        result = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', script],
                                env=env, capture_output=True, text=True, check=True)
        acl = json.loads(result.stdout)
        assert acl['protected']
        assert set(acl['sids']) == {acl['user'], 'S-1-5-18', 'S-1-5-32-544'}
