"""Launch the Loomy evidence browser inside a fingerprint sandbox.

Prefers a fingerprint-chromium build (144.x) and falls back to the host browser
when none is configured. The fallback keeps consent working on machines without
the sandbox build, but it exposes the real device; callers that must not leak
should check :func:`available` first.

Only the 144 line is accepted: 150 deadlocks on the first canvas read, which is
exactly what the TDID SDK does during device collection.
"""
from __future__ import annotations

import os
from pathlib import Path
import re

# 150 deadlocks on canvas; require the 144 line unless the caller overrides.
_ACCEPTED = re.compile(r'^14[0-9]\.')


def _default_binaries():
    """Install locations checked when no environment variable is set.

    Environment variables are easy to lose (a shell started before they were
    written never sees them), so a standard install is found by path as well.
    """
    candidates = []
    local = os.environ.get('LOCALAPPDATA')
    if local:
        root = Path(local) / 'fp-chromium'
        candidates.append(root / 'chrome.exe')
        if root.is_dir():
            # Versioned layout: fp-chromium/<version>/chrome.exe, newest first.
            for entry in sorted(root.iterdir(), key=lambda p: p.name, reverse=True):
                if entry.is_dir() and _ACCEPTED.match(entry.name):
                    candidates.append(entry / 'chrome.exe')
    return candidates


def sandbox_path() -> Path | None:
    """The configured fingerprint-chromium binary, if it is a usable build."""
    value = os.environ.get('LOOMY_SANDBOX_BROWSER')
    if value:
        path = Path(value)
        if not path.is_file():
            return None
        version = os.environ.get('LOOMY_SANDBOX_VERSION', '')
        if version and not _ACCEPTED.match(version):
            return None
        return path
    # No explicit setting: use a standard install if one is present.
    for candidate in _default_binaries():
        if candidate.is_file():
            return candidate
    return None


def available() -> bool:
    return sandbox_path() is not None


def launch_args(executable: Path, seed: int, platform: str, profile: Path, headless: bool) -> list[str]:
    """Chromium arguments for one sandboxed collection.

    ``--fingerprint`` makes the build present a coherent identity drawn from the
    seed; the platform follows the host unless the caller says otherwise.
    """
    if not isinstance(seed, int) or not 0 < seed < 2**31:
        raise ValueError('invalid sandbox seed')
    if platform not in ('windows', 'darwin', 'linux'):
        raise ValueError('invalid sandbox platform')
    args = [str(executable)]
    if headless:
        args.append('--headless=new')
    args += ['--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0',
             f'--user-data-dir={profile}', '--no-first-run', '--no-default-browser-check',
             '--deny-permission-prompts', '--disable-background-networking', '--disable-sync',
             '--mute-audio', '--disable-blink-features=AutomationControlled',
             f'--fingerprint={seed}', f'--fingerprint-platform={platform}']
    return args


def emulation_for(seed: int, platform: str, *, headed: bool = False) -> list[tuple[str, dict]]:
    """CDP calls that fill the gaps fingerprint-chromium leaves.

    The build spoofs canvas, GPU and CPU but not screen size, DPR, timezone or
    locale. These derive from the same seed, so they stay consistent with the
    identity the build already presents.

    A headed window must keep its real size: overriding metrics there would make
    the window and the reported screen disagree, and the person solving the
    challenge would see a mis-sized page.
    """
    from codebuddy_proxy.loomy_sandbox_identity import derive_screen, locale_for, timezone_for

    screen = derive_screen(seed, platform)
    calls = []
    if not headed:
        calls.append(('Emulation.setDeviceMetricsOverride', {
            'width': screen['width'], 'height': screen['height'],
            'deviceScaleFactor': screen['deviceScaleFactor'], 'mobile': False,
            'screenWidth': screen['screenWidth'], 'screenHeight': screen['screenHeight'],
        }))
    timezone = timezone_for(platform)
    if timezone:
        calls.append(('Emulation.setTimezoneOverride', {'timezoneId': timezone}))
    locale = locale_for(platform)
    if locale:
        calls.append(('Emulation.setLocaleOverride', {'locale': locale}))
    return calls


def screen_script(seed: int, platform: str) -> str:
    """Screen properties CDP cannot set.

    ``setDeviceMetricsOverride`` takes ``screenWidth``/``screenHeight`` but
    silently ignores available-area fields, so the taskbar reservation is
    applied here. Values come from the same seed as the rest of the identity.
    """
    from codebuddy_proxy.loomy_sandbox_identity import derive_screen

    screen = derive_screen(seed, platform)
    return (
        "(function(){"
        f"Object.defineProperty(Screen.prototype,'availWidth',{{configurable:true,get:()=>{screen['availWidth']}}});"
        f"Object.defineProperty(Screen.prototype,'availHeight',{{configurable:true,get:()=>{screen['availHeight']}}});"
        "})();"
    )
