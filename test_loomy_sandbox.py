import asyncio
import sys
from pathlib import Path

import pytest

from codebuddy_proxy import loomy_sandbox_browser as sandbox
from codebuddy_proxy.loomy_sandbox_identity import (
    SandboxIdentity, derive_screen, derive_seed, host_platform, locale_for, timezone_for)


def test_seed_is_stable_and_in_range():
    first = derive_seed('loomy', 'account-a')
    assert first == derive_seed('loomy', 'account-a')
    assert 0 < first < 2**31
    assert derive_seed('loomy', 'account-b') != first
    assert derive_seed('other', 'account-a') != first


def test_binding_is_per_account_and_survives_reopen(tmp_path):
    first = SandboxIdentity(tmp_path).bind('account-a')
    second = SandboxIdentity(tmp_path).bind('account-a')
    other = SandboxIdentity(tmp_path).bind('account-b')
    assert first == second
    assert first != other
    seed, platform = first
    assert seed == derive_seed('loomy', 'account-a')
    assert platform == host_platform()


def test_forget_allows_rebinding(tmp_path):
    identity = SandboxIdentity(tmp_path)
    identity.bind('account-a')
    identity.forget('account-a')
    assert identity.bind('account-a') == (derive_seed('loomy', 'account-a'), host_platform())


def test_invalid_account_is_rejected(tmp_path):
    with pytest.raises(ValueError):
        SandboxIdentity(tmp_path).bind('')
    with pytest.raises(ValueError):
        SandboxIdentity(tmp_path).bind(None)


def test_launch_args_carry_identity_and_hide_automation(tmp_path):
    args = sandbox.launch_args(Path('chrome.exe'), 12345, 'windows', tmp_path, headless=True)
    assert '--fingerprint=12345' in args
    assert '--fingerprint-platform=windows' in args
    assert '--disable-blink-features=AutomationControlled' in args
    assert f'--user-data-dir={tmp_path}' in args
    assert '--headless=new' in args


def test_launch_args_reject_bad_input(tmp_path):
    with pytest.raises(ValueError):
        sandbox.launch_args(Path('chrome.exe'), 0, 'windows', tmp_path, headless=True)
    with pytest.raises(ValueError):
        sandbox.launch_args(Path('chrome.exe'), 2**31, 'windows', tmp_path, headless=True)
    with pytest.raises(ValueError):
        sandbox.launch_args(Path('chrome.exe'), 1, 'beos', tmp_path, headless=True)


def test_only_the_144_line_is_accepted(monkeypatch, tmp_path):
    binary = tmp_path / 'chrome.exe'
    binary.write_bytes(b'')
    monkeypatch.setenv('LOOMY_SANDBOX_BROWSER', str(binary))
    monkeypatch.setenv('LOOMY_SANDBOX_VERSION', '144.0.7559.132')
    assert sandbox.sandbox_path() == binary
    # 150 deadlocks on canvas, so it must not be used.
    monkeypatch.setenv('LOOMY_SANDBOX_VERSION', '150.0.7871.186')
    assert sandbox.sandbox_path() is None
    monkeypatch.delenv('LOOMY_SANDBOX_VERSION')
    assert sandbox.sandbox_path() == binary


def test_missing_binary_falls_back(monkeypatch, tmp_path):
    monkeypatch.setenv('LOOMY_SANDBOX_BROWSER', str(tmp_path / 'absent.exe'))
    assert sandbox.sandbox_path() is None
    monkeypatch.delenv('LOOMY_SANDBOX_BROWSER')
    assert sandbox.sandbox_path() is None
    assert sandbox.available() is False


def test_evidence_browser_uses_sandbox_when_bound(monkeypatch, tmp_path):
    """A bound identity must reach the launch command; an unbound one must not."""
    from codebuddy_proxy import loomy_evidence_browser as browser_module

    captured = []

    class Process:
        returncode = 1
        def poll(self): return 1
        def wait(self, timeout=None): return 0

    def spawn(args, **kwargs):
        captured.append(list(args))
        return Process()

    binary = tmp_path / 'chrome.exe'
    binary.write_bytes(b'')
    monkeypatch.setenv('LOOMY_SANDBOX_BROWSER', str(binary))
    monkeypatch.setenv('LOOMY_SANDBOX_VERSION', '144.0.7559.132')
    monkeypatch.setattr(browser_module.subprocess, 'Popen', spawn)
    monkeypatch.setattr(browser_module.tempfile, 'mkdtemp', lambda **k: str(tmp_path / 'loomy-evidence-test'))
    monkeypatch.setattr(browser_module.tempfile, 'gettempdir', lambda: str(tmp_path))
    (tmp_path / 'loomy-evidence-test').mkdir()

    async def run():
        page = browser_module.EvidenceBrowser()
        # The stub process exits immediately, so open() is expected to fail;
        # what matters is which binary the launch command named.
        with pytest.raises(RuntimeError):
            await page.open('https://loomy.xunfei.cn/auth/desktop/device-evidence', sandbox=(777, 'windows'))
        assert captured and str(binary) in captured[0]
        assert '--fingerprint=777' in captured[0]

    asyncio.run(run())


def test_evidence_browser_falls_back_to_host(monkeypatch, tmp_path):
    from codebuddy_proxy import loomy_evidence_browser as browser_module

    captured = []

    class Process:
        returncode = 1
        def poll(self): return 1
        def wait(self, timeout=None): return 0

    def spawn(args, **kwargs):
        captured.append(list(args))
        return Process()

    monkeypatch.delenv('LOOMY_SANDBOX_BROWSER', raising=False)
    monkeypatch.setattr(browser_module.subprocess, 'Popen', spawn)
    monkeypatch.setattr(browser_module, '_browser_executable', lambda: 'host-chrome')
    monkeypatch.setattr(browser_module.tempfile, 'mkdtemp', lambda **k: str(tmp_path / 'loomy-evidence-test'))
    monkeypatch.setattr(browser_module.tempfile, 'gettempdir', lambda: str(tmp_path))
    (tmp_path / 'loomy-evidence-test').mkdir()

    async def run():
        page = browser_module.EvidenceBrowser()
        with pytest.raises(RuntimeError):
            await page.open('https://loomy.xunfei.cn/auth/desktop/device-evidence')
        assert captured and captured[0][0] == 'host-chrome'
        assert not any(a.startswith('--fingerprint') for a in captured[0])
        assert page.sandboxed is False

    asyncio.run(run())


def test_screen_drifts_with_seed_and_keeps_a_taskbar():
    first = derive_screen(488925398, 'windows')
    again = derive_screen(488925398, 'windows')
    other = derive_screen(1923521371, 'windows')
    assert first == again, '同一 seed 屏幕不稳定'
    assert first != other, '不同 seed 屏幕相同'
    assert first['availHeight'] < first['screenHeight'], '可用高度没有预留任务栏'
    assert first['width'] <= first['screenWidth'] and first['height'] <= first['screenHeight']
    assert first['deviceScaleFactor'] > 0
    # 不能恰好等于无头默认值，否则等于没伪装。
    assert (first['screenWidth'], first['screenHeight']) != (800, 600)


def test_screen_pool_is_platform_specific():
    mac = derive_screen(488925398, 'darwin')
    win = derive_screen(488925398, 'windows')
    assert mac['deviceScaleFactor'] >= 1
    assert (mac['screenWidth'], mac['screenHeight']) != (win['screenWidth'], win['screenHeight'])


def test_emulation_covers_screen_and_optional_timezone(monkeypatch):
    calls = sandbox.emulation_for(488925398, 'windows')
    methods = [m for m, _ in calls]
    assert 'Emulation.setDeviceMetricsOverride' in methods
    metrics = dict(calls)['Emulation.setDeviceMetricsOverride']
    assert metrics['screenWidth'] == derive_screen(488925398, 'windows')['screenWidth']
    assert metrics['mobile'] is False

    # 时区默认不动：与出口 IP 不一致比用宿主时区更可疑。
    monkeypatch.delenv('LOOMY_SANDBOX_TIMEZONE', raising=False)
    monkeypatch.delenv('LOOMY_SANDBOX_LOCALE', raising=False)
    assert timezone_for('windows') is None and locale_for('windows') is None
    assert 'Emulation.setTimezoneOverride' not in [m for m, _ in sandbox.emulation_for(1, 'windows')]

    monkeypatch.setenv('LOOMY_SANDBOX_TIMEZONE', 'Asia/Shanghai')
    monkeypatch.setenv('LOOMY_SANDBOX_LOCALE', 'zh-CN')
    methods = [m for m, _ in sandbox.emulation_for(1, 'windows')]
    assert 'Emulation.setTimezoneOverride' in methods
    assert 'Emulation.setLocaleOverride' in methods


def test_screen_script_sets_available_area():
    script = sandbox.screen_script(488925398, 'windows')
    expected = derive_screen(488925398, 'windows')
    assert 'availWidth' in script and 'availHeight' in script
    assert str(expected['availHeight']) in script
    assert 'Object.defineProperty' in script


def test_evidence_browser_applies_emulation_for_sandbox(monkeypatch, tmp_path):
    """The sandbox path must carry emulation and the screen script; host must not."""
    from codebuddy_proxy import loomy_evidence_browser as browser_module

    seen = {}

    class Process:
        returncode = 1
        def poll(self): return 1
        def wait(self, timeout=None): return 0

    monkeypatch.setenv('LOOMY_SANDBOX_BROWSER', str(tmp_path / 'chrome.exe'))
    monkeypatch.setenv('LOOMY_SANDBOX_VERSION', '144.0.7559.132')
    (tmp_path / 'chrome.exe').write_bytes(b'')
    monkeypatch.setattr(browser_module.subprocess, 'Popen', lambda a, **k: Process())
    monkeypatch.setattr(browser_module.tempfile, 'mkdtemp', lambda **k: str(tmp_path / 'loomy-evidence-test'))
    monkeypatch.setattr(browser_module.tempfile, 'gettempdir', lambda: str(tmp_path))
    (tmp_path / 'loomy-evidence-test').mkdir()

    async def run():
        page = browser_module.EvidenceBrowser()
        with pytest.raises(RuntimeError):
            await page.open('https://loomy.xunfei.cn/auth/desktop/device-evidence',
                            sandbox=(488925398, 'windows'))
        seen['emulation'] = page.emulation
        seen['script'] = page.screen_script
        seen['sandboxed'] = page.sandboxed

    asyncio.run(run())
    assert seen['sandboxed'] is True
    assert seen['emulation'] and seen['emulation'][0][0] == 'Emulation.setDeviceMetricsOverride'
    assert seen['script'] and 'availHeight' in seen['script']
