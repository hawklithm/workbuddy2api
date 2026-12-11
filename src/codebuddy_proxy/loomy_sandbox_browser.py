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


def sandbox_path() -> Path | None:
    """The configured fingerprint-chromium binary, if it is a usable build."""
    value = os.environ.get('LOOMY_SANDBOX_BROWSER')
    if not value:
        return None
    path = Path(value)
    if not path.is_file():
        return None
    version = os.environ.get('LOOMY_SANDBOX_VERSION', '')
    if version and not _ACCEPTED.match(version):
        return None
    return path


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
