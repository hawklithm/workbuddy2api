import asyncio
import sys
import time
from types import SimpleNamespace
from pathlib import Path

import pytest

from codebuddy_proxy import loomy_sandbox_browser as sandbox
from codebuddy_proxy.loomy_sandbox_identity import (
    SandboxIdentity, derive_screen, derive_seed, drift_cores, drift_screen, host_platform,
    locale_for, timezone_for)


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


def test_host_browser_cannot_be_selected_by_path_or_hardlink(monkeypatch, tmp_path):
    host = tmp_path / 'Google/Chrome/Application/chrome.exe'
    host.parent.mkdir(parents=True)
    host.write_bytes(b'host')
    alias = tmp_path / 'alias.exe'
    alias.hardlink_to(host)
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    for path in (host, alias):
        monkeypatch.setenv('LOOMY_SANDBOX_BROWSER', str(path))
        assert sandbox.sandbox_path() is None


def test_missing_binary_disables_sandbox(monkeypatch, tmp_path):
    monkeypatch.setenv('LOOMY_SANDBOX_BROWSER', str(tmp_path / 'absent.exe'))
    assert sandbox.sandbox_path() is None
    monkeypatch.delenv('LOOMY_SANDBOX_BROWSER')
    # 未设置时回落到标准安装位置；用空目录模拟「本机没装」。
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'empty'))
    (tmp_path / 'empty').mkdir()
    assert sandbox.sandbox_path() is None
    assert sandbox.available() is False


def test_standard_install_is_detected_without_env(monkeypatch, tmp_path):
    """A standard install must be found even when no variable is set."""
    root = tmp_path / 'fp-chromium'
    versioned = root / '144.0.7559.132'
    versioned.mkdir(parents=True)
    binary = versioned / 'chrome.exe'
    binary.write_bytes(b'')
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    monkeypatch.delenv('LOOMY_SANDBOX_BROWSER', raising=False)
    assert sandbox.sandbox_path() == binary
    assert sandbox.available() is True


def test_rejected_version_is_not_auto_detected(monkeypatch, tmp_path):
    """150 deadlocks, so an install of that line must not be picked up."""
    root = tmp_path / 'fp-chromium'
    (root / '150.0.7871.186').mkdir(parents=True)
    (root / '150.0.7871.186' / 'chrome.exe').write_bytes(b'')
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    monkeypatch.delenv('LOOMY_SANDBOX_BROWSER', raising=False)
    assert sandbox.sandbox_path() is None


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
    profile = SandboxIdentity(tmp_path).browser_profile('account-a')
    assert profile == SandboxIdentity(tmp_path).browser_profile('account-a')
    assert profile != SandboxIdentity(tmp_path).browser_profile('account-b')
    assert profile.parent == tmp_path.resolve() / '.loomy-browser'

    async def run():
        page = browser_module.EvidenceBrowser()
        # The stub process exits immediately, so open() is expected to fail;
        # what matters is which binary the launch command named.
        with pytest.raises(RuntimeError):
            await page.open('https://loomy.xunfei.cn/auth/desktop/device-evidence',
                            sandbox=(777, 'windows'), profile_dir=profile)
        assert captured and str(binary) in captured[0]
        assert f'--user-data-dir={profile}' in captured[0]
        await page.close()
        assert profile.is_dir()
        assert '--fingerprint=777' in captured[0]

    asyncio.run(run())


@pytest.mark.parametrize('identity', [None, (777, 'windows')])
def test_evidence_browser_never_launches_host(monkeypatch, tmp_path, identity):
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
    monkeypatch.setattr(sandbox, 'sandbox_path', lambda: None)

    async def run():
        page = browser_module.EvidenceBrowser()
        with pytest.raises(RuntimeError):
            await page.open('https://loomy.xunfei.cn/auth/desktop/device-evidence',
                            sandbox=identity, profile_dir=tmp_path.resolve())
        assert not captured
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


def test_screen_drift_stays_near_the_host():
    """The drifted screen must be a neighbour of the real one, not any size."""
    host = (2560, 1440, 1.5)
    for seed in (1, 2, 3, 488925398, 1923521371):
        got = drift_screen(seed, 'windows', host)
        # Within one size class of the host, not a jump to another category.
        assert abs(got['screenWidth'] - host[0]) <= 1600
        assert abs(got['screenHeight'] - host[1]) <= 900
        assert got['deviceScaleFactor'] in (1.0, 1.5, 2.0)


def test_screen_drift_without_host_still_works():
    got = drift_screen(488925398, 'windows', None)
    assert got['screenWidth'] > 0 and got['screenHeight'] > 0
    assert got['availHeight'] < got['screenHeight']


def test_cores_drift_near_the_host():
    host = 12
    values = {drift_cores(seed, host) for seed in (1, 2, 3, 4, 5, 6, 7, 8)}
    assert values, '没有产生核数'
    for value in values:
        assert 6 <= value <= 18, f'{value} 偏离真实核数太远'
    # 同一种子必须稳定
    assert drift_cores(42, host) == drift_cores(42, host)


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

    async def run():
        page = browser_module.EvidenceBrowser()
        with pytest.raises(RuntimeError):
            await page.open('https://loomy.xunfei.cn/auth/desktop/device-evidence',
                            sandbox=(488925398, 'windows'), profile_dir=tmp_path.resolve())
        seen['emulation'] = page.emulation
        seen['script'] = page.screen_script
        seen['sandboxed'] = page.sandboxed

    asyncio.run(run())
    assert seen['sandboxed'] is False  # The stub process exited before initialization.
    assert seen['emulation'] and seen['emulation'][0][0] == 'Emulation.setDeviceMetricsOverride'
    assert seen['script'] and 'availHeight' in seen['script']


def test_headed_launch_drops_headless_flag(tmp_path):
    args = sandbox.launch_args(Path('chrome.exe'), 12345, 'windows', tmp_path, headless=False)
    assert '--headless=new' not in args
    assert '--fingerprint=12345' in args
    assert '--disable-blink-features=AutomationControlled' in args


def test_headed_emulation_reports_screen_without_resizing():
    """A headed window reports the drifted screen but keeps its own size."""
    calls = dict(sandbox.emulation_for(488925398, 'windows', headed=True))
    metrics = calls['Emulation.setDeviceMetricsOverride']
    assert metrics['dontSetVisibleSize'] is True, '有头模式不应改变窗口大小'
    assert metrics['screenWidth'] > 0
    # 无头时不需要该开关
    headless_metrics = dict(sandbox.emulation_for(488925398, 'windows', headed=False))[
        'Emulation.setDeviceMetricsOverride']
    assert 'dontSetVisibleSize' not in headless_metrics
    script = sandbox.screen_script(488925398, 'windows')
    assert 'availHeight' in script


def test_send_sms_opens_headed_sandbox_and_closes_it(monkeypatch, tmp_path):
    """The challenge must open in a headed sandbox and close when verified."""
    from codebuddy_proxy import loomy_accounts as accounts_module

    opened = []

    class Browser:
        sandboxed = True
        def __init__(self): self.closed = False
        async def open(self, url, *, sandbox=None, profile_dir=None, headless=True, restrict=True):
            opened.append({'url': url, 'sandbox': sandbox, 'profile': profile_dir,
                           'headless': headless, 'restrict': restrict})
        async def close(self): self.closed = True

    monkeypatch.setattr('codebuddy_proxy.loomy_evidence_browser.EvidenceBrowser', Browser)
    monkeypatch.setenv('LOOMY_SANDBOX_BROWSER', str(tmp_path / 'chrome.exe'))
    monkeypatch.setenv('LOOMY_SANDBOX_VERSION', '144.0.7559.132')
    (tmp_path / 'chrome.exe').write_bytes(b'')

    async def workspace(client, path, body=None, *, token=None):
        if path == 'auth/sms-challenges':
            return {'challengeId': 'c' * 43, 'claimToken': 'claim',
                    'verificationUrl': 'https://loomy.xunfei.cn/api/workspace/auth/sms-verification#challengeId=' + 'c' * 43 + '&pageToken=pt',
                    'expiresAt': (time.time() + 300) * 1000}
        if path.endswith('/status'):
            return {'status': 'verified'}
        if path == 'auth/sms-code':
            return {'messageId': 'm1'}
        raise AssertionError(path)

    monkeypatch.setattr(accounts_module.protocol, 'workspace', workspace)

    store = accounts_module.LoomyAccounts(tmp_path)
    monkeypatch.setattr(store.device_evidence.sandbox, 'bind', lambda key: (777, 'windows'))

    async def run():
        result = await store.send_sms('13800138000')
        assert result.get('sandboxed') is True
        assert 'verification_url' not in result
        assert opened and opened[0]['headless'] is False, '验证页未用有头模式打开'
        assert opened[0]['restrict'] is False, '验证页不应被资源白名单拦截'
        assert opened[0]['sandbox'] == (777, 'windows'), '未使用账号绑定身份'
        assert 'sms-verification' in opened[0]['url']
        assert opened[0]['profile'].parent == tmp_path.resolve() / '.loomy-browser'

        # 验证通过后应关闭窗口
        await store.verify_sms(result['job_id'])
        job = store.jobs[result['job_id']]
        assert 'browser' not in job, '验证通过后窗口未释放'
        await store.cancel_sms(result['job_id'])

    asyncio.run(run())


def test_send_sms_blocks_when_sandbox_missing(monkeypatch, tmp_path):
    from codebuddy_proxy import loomy_accounts as accounts_module

    monkeypatch.delenv('LOOMY_SANDBOX_BROWSER', raising=False)
    # 本机若装了标准内核，自动探测会找到；用空 LOCALAPPDATA 模拟未安装。
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'empty'))
    (tmp_path / 'empty').mkdir()
    opened = []

    class Browser:
        async def open(self, *a, **k): opened.append(True)
        async def close(self): pass

    monkeypatch.setattr('codebuddy_proxy.loomy_evidence_browser.EvidenceBrowser', Browser)

    async def workspace(client, path, body=None, *, token=None):
        if path == 'auth/sms-challenges':
            return {'challengeId': 'c' * 43, 'claimToken': 'claim',
                    'verificationUrl': 'https://loomy.xunfei.cn/api/workspace/auth/sms-verification#challengeId=' + 'c' * 43 + '&pageToken=pt',
                    'expiresAt': (time.time() + 300) * 1000}
        if path.endswith('/cancel'):
            return {}
        raise AssertionError(path)

    monkeypatch.setattr(accounts_module.protocol, 'workspace', workspace)
    store = accounts_module.LoomyAccounts(tmp_path)
    store.device_evidence = SimpleNamespace(sandbox=SimpleNamespace(bind=lambda k: (1, 'windows')), close=lambda: None)

    async def run():
        with pytest.raises(accounts_module.AccountManagerError) as exc:
            await store.send_sms('13800138000')
        assert exc.value.status_code == 503
        assert not opened and not store.jobs

    asyncio.run(run())


@pytest.mark.parametrize('target', [None, 'existing'])
def test_login_window_failure_cancels_without_returning_url(tmp_path, monkeypatch, target):
    from codebuddy_proxy import loomy_accounts as accounts
    from codebuddy_proxy import loomy_evidence_browser as browsers
    calls = []

    async def workspace(client, path, *args, **kwargs):
        calls.append(path)
        if path.endswith('/cancel'):
            return {}
        return {'challengeId': 'c', 'claimToken': 'test', 'expiresAt': (time.time()+60)*1000,
                'verificationUrl': 'https://loomy.xunfei.cn/api/workspace/auth/sms-verification#challengeId=c&pageToken=private'}

    class Unconfirmed:
        sandboxed = False
        async def open(self, *args, **kwargs):
            calls.append('open')
        async def close(self):
            calls.append('closed')

    monkeypatch.setattr(sandbox, 'available', lambda: True)
    monkeypatch.setattr(browsers, 'EvidenceBrowser', Unconfirmed)
    monkeypatch.setattr(accounts.protocol, 'workspace', workspace)
    store = accounts.LoomyAccounts(tmp_path)
    monkeypatch.setattr(store, '_load', lambda: [{'id':'existing'}])
    with pytest.raises(accounts.AccountManagerError) as error:
        asyncio.run(store.send_sms('13800138000', target))
    assert error.value.status_code == 503 and 'private' not in error.value.message
    assert calls == ['auth/sms-challenges', 'open', 'closed', 'auth/sms-challenges/c/cancel']
    assert not store.jobs


def test_incomplete_initialization_stops_before_navigation(monkeypatch):
    from codebuddy_proxy.loomy_evidence_browser import EvidenceBrowser
    calls = []
    page = EvidenceBrowser()
    page.emulation = [('init', {}), ('must-not-run', {})]
    async def reject(method, *args):
        calls.append(method)
        raise RuntimeError('test')
    monkeypatch.setattr(page, 'command', reject)
    with pytest.raises(RuntimeError):
        asyncio.run(page._apply_emulation('test'))
    assert calls == ['init'] and not page.sandboxed
