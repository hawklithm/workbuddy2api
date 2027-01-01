"""Bounded process startup settings for automatic routing protection."""
import os


def _integer(name, default, minimum, maximum):
    try:
        value = int(os.environ.get(name, default))
    except (ValueError, TypeError):
        return default
    return min(maximum, max(minimum, value))


ERROR_WINDOW_SECONDS = _integer('CODEBUDDY_ERROR_WINDOW_SECONDS', 300, 10, 86400)
ERROR_THRESHOLD = _integer('CODEBUDDY_ERROR_THRESHOLD', 5, 1, 100)
SWITCH_WINDOW_SECONDS = _integer('CODEBUDDY_SWITCH_WINDOW_SECONDS', 60, 1, 86400)
MAX_SESSION_SWITCHES = _integer('CODEBUDDY_MAX_SESSION_SWITCHES', 3, 1, 100)
MAX_REQUEST_ACCOUNTS = _integer('CODEBUDDY_MAX_REQUEST_ACCOUNTS', 3, 1, 100)
TRAE_ACCESS_COOLDOWN = _integer('CODEBUDDY_TRAE_ACCESS_COOLDOWN', 300, 60, 86400)
PROVIDER_WINDOW_SECONDS = _integer('CODEBUDDY_PROVIDER_WINDOW_SECONDS', 120, 10, 86400)
PROVIDER_FAILURE_ACCOUNTS = _integer('CODEBUDDY_PROVIDER_FAILURE_ACCOUNTS', 3, 2, 100)
PROVIDER_COOLDOWN_SECONDS = _integer('CODEBUDDY_PROVIDER_COOLDOWN_SECONDS', 30, 1, 86400)
