"""Account-bound fingerprint identity for the sandboxed Loomy browser.

Each account gets one seed, bound the first time it is used and reused afterwards,
so the same account always presents the same device. The declared platform
follows the host OS; the rest of the identity drifts from the seed.

No device data leaves this module except as a fingerprint-chromium seed and the
platform name, which are both derived from the account, not from the host.
"""
import hashlib
import os
import sys

from codebuddy_proxy.device_identity import DeviceIdentityStore

# Realistic desktop screens per declared platform. The seed picks one, so the
# value is stable per account and never the host's own resolution.
_SCREENS = {
    'windows': [(1920, 1080, 1.0), (2560, 1440, 1.0), (1366, 768, 1.0),
                (1600, 900, 1.0), (3840, 2160, 1.5), (1920, 1200, 1.0)],
    'darwin': [(1440, 900, 2.0), (1512, 982, 2.0), (1728, 1117, 2.0),
               (2560, 1600, 2.0), (1920, 1080, 1.0)],
    'linux': [(1920, 1080, 1.0), (2560, 1440, 1.0), (1366, 768, 1.0), (1600, 900, 1.0)],
}

# Taskbar/menu bar height reserved from the available area.
_TASKBAR = {'windows': 40, 'darwin': 25, 'linux': 27}


def host_platform() -> str:
    """The platform name fingerprint-chromium accepts for this host."""
    return 'windows' if sys.platform == 'win32' else 'darwin' if sys.platform == 'darwin' else 'linux'


def derive_seed(provider: str, account: str) -> int:
    """A stable 32-bit seed in fingerprint-chromium's accepted range.

    Derived from the account key alone, so a lost binding can be rebuilt to the
    same value; the store still decides which account owns it.
    """
    digest = hashlib.sha256(f'{provider}:{account}'.encode()).digest()
    # Keep it positive and inside the documented 32-bit integer range.
    return int.from_bytes(digest[:4], 'big') % 2_000_000_000 + 1


def derive_screen(seed: int, platform: str) -> dict:
    """Pick one realistic screen for this seed; deterministic, never the host's."""
    pool = _SCREENS[platform]
    width, height, scale = pool[seed % len(pool)]
    reserved = _TASKBAR[platform]
    # A maximised-looking window keeps screen and viewport proportionate.
    return {'width': round(width * .8), 'height': round(height * .8),
            'screenWidth': width, 'screenHeight': height,
            'availWidth': width, 'availHeight': height - reserved,
            'deviceScaleFactor': scale}


def timezone_for(platform: str) -> str | None:
    """The browser timezone, or None to keep the host's.

    Left alone by default: the Loomy consent page is reached from the user's own
    network, so a timezone that disagrees with the exit IP is a stronger signal
    than the host timezone itself. Set LOOMY_SANDBOX_TIMEZONE to override.
    """
    value = os.environ.get('LOOMY_SANDBOX_TIMEZONE')
    return value if value else None


def locale_for(platform: str) -> str | None:
    """The browser locale, or None to keep the host's. Same reasoning as timezone."""
    value = os.environ.get('LOOMY_SANDBOX_LOCALE')
    return value if value else None


class SandboxIdentity:
    def __init__(self, root):
        self.store = DeviceIdentityStore(root)

    def bind(self, account_id: str) -> tuple[int, str]:
        """Return this account's (seed, platform), creating the binding once."""
        if not isinstance(account_id, str) or not account_id:
            raise ValueError('invalid account id')
        seed = derive_seed('loomy', account_id)
        bound = self.store.bind('loomy-sandbox', account_id, str(seed))
        try:
            value = int(bound)
        except (TypeError, ValueError):
            raise ValueError('stored sandbox seed is not an integer') from None
        if not 0 < value < 2**31:
            raise ValueError('stored sandbox seed out of range')
        return value, host_platform()

    def profile(self, account_id: str) -> dict:
        """Everything needed to present one coherent device for this account.

        Screen and timezone derive from the same bound seed, so they stay stable
        across collections and differ between accounts.
        """
        seed, platform = self.bind(account_id)
        screen = derive_screen(seed, platform)
        return {'seed': seed, 'platform': platform, 'screen': screen,
                'timezone': timezone_for(platform), 'locale': locale_for(platform)}

    def forget(self, account_id: str) -> None:
        self.store.remove('loomy-sandbox', account_id)
