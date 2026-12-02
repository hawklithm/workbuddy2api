"""Process-startup configuration for LLM upstream timeouts (seconds)."""
import asyncio
import json
import math
import os
import time
from pathlib import Path

import httpx

DEFAULTS = {
    'workbuddy': {'connect': 30, 'read': 300},
    'loomy': {'connect': 15, 'read': 300},
    'qoder': {'connect': 15, 'read': 300},
    'trae': {'connect': 15, 'read': 300},
    'dumate': {'connect': 15, 'read': 300},
    'codearts': {'connect': 15, 'read': 300},
}


def load_timeouts(path):
    path = Path(path)
    if not path.exists():
        return {name: dict(values) for name, values in DEFAULTS.items()}
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        if not isinstance(data, dict) or data.keys() - DEFAULTS.keys():
            raise ValueError('expected provider names: ' + ', '.join(DEFAULTS))
        result = {name: dict(values) for name, values in DEFAULTS.items()}
        for name, values in data.items():
            if not isinstance(values, dict) or values.keys() - {'connect', 'read'}:
                raise ValueError(f'{name} must contain only connect and read')
            for key, value in values.items():
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                    raise ValueError(f'{name}.{key} must be a positive finite number')
                result[name][key] = value
        return result
    except (OSError, ValueError) as exc:
        raise ValueError(f'Invalid upstream timeout configuration {path}: {exc}') from exc


CONFIG_PATH = Path(os.environ.get('CODEBUDDY_TIMEOUT_CONFIG', Path.home() / '.workbuddy2api' / 'proxy-timeouts.json'))
TIMEOUTS = load_timeouts(CONFIG_PATH)


def upstream_timeout(provider):
    values = TIMEOUTS[provider]
    # Preserve the previous write/pool timeouts independently of read changes.
    return httpx.Timeout(30 if provider == 'workbuddy' else 120,
                         connect=values['connect'], read=values['read'])


class StreamLimitTimeout(httpx.ReadTimeout):
    def __init__(self, kind):
        self.kind = kind
        super().__init__(f'stream {kind} timeout')


async def timed_lines(lines, idle_seconds, total_seconds):
    """Enforce limits while waiting for the next upstream line."""
    deadline = time.monotonic() + total_seconds
    iterator = lines.__aiter__()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise StreamLimitTimeout('total')
        try:
            line = await asyncio.wait_for(iterator.__anext__(), min(idle_seconds, remaining))
        except StopAsyncIteration:
            return
        except asyncio.TimeoutError:
            raise StreamLimitTimeout('total' if remaining <= idle_seconds else 'idle') from None
        yield line
