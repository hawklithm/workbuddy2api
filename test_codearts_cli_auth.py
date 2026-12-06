import os
import subprocess
from unittest.mock import Mock

from codebuddy_proxy import codearts_cli_auth as auth


def test_no_cli_does_not_start_subprocess(monkeypatch):
    monkeypatch.setattr(auth, "_find_cli", lambda: None)
    run = Mock()
    monkeypatch.setattr(auth.subprocess, "run", run)
    assert auth.main(["console-login"]) == 2
    run.assert_not_called()


def test_console_login_delegates_only_to_official_cli(monkeypatch):
    monkeypatch.setattr(auth, "_find_cli", lambda: "/installed/codearts")
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(auth.subprocess, "run", run)
    assert auth.main(["console-login"]) == 0
    run.assert_called_once_with(["/installed/codearts", "console", "login"], check=False)


def test_check_rejects_missing_pair_and_never_prints_keys(monkeypatch, capsys):
    monkeypatch.setattr(auth, "_find_cli", lambda: "/installed/codearts")
    monkeypatch.setenv("CODEARTS_CLI_AK", "fake-access-key")
    monkeypatch.delenv("CODEARTS_CLI_SK", raising=False)
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(auth.subprocess, "run", run)
    assert auth.main(["check"]) == 2
    run.assert_not_called()
    monkeypatch.setenv("CODEARTS_CLI_SK", "fake-secret-key")
    assert auth.main(["check"]) == 0
    run.assert_called_once_with(
        ["/installed/codearts", "models"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, timeout=30, check=False,
    )
    assert "fake-" not in capsys.readouterr().out


def test_check_does_not_claim_auth_on_failure_or_timeout(monkeypatch, capsys):
    monkeypatch.setattr(auth, "_find_cli", lambda: "/installed/codearts")
    monkeypatch.setenv("CODEARTS_CLI_AK", "a")
    monkeypatch.setenv("CODEARTS_CLI_SK", "b")
    run = Mock(side_effect=[subprocess.CompletedProcess([], 9), subprocess.TimeoutExpired([], 30)])
    monkeypatch.setattr(auth.subprocess, "run", run)
    assert auth.main(["check"]) == 1
    assert auth.main(["check"]) == 1
    output = capsys.readouterr().out
    assert "failed" in output and "timed out" in output and "succeeded" not in output


def test_cli_lookup_ignores_relative_and_checkout_paths(monkeypatch, tmp_path):
    install = tmp_path / "installed"
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.chdir(checkout)
    monkeypatch.setenv("PATH", os.pathsep.join((".", str(checkout), str(install))))
    which = Mock(return_value=None)
    monkeypatch.setattr(auth.shutil, "which", which)
    assert auth._find_cli() is None
    assert which.call_args.kwargs["path"] == str(install)
