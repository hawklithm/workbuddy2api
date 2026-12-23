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
from pathlib import Path

from codebuddy_proxy.device_identity import DeviceIdentityStore

# Common desktop resolutions, used only to keep a drifted value realistic.
_COMMON = [(1366, 768), (1440, 900), (1512, 982), (1536, 864), (1600, 900),
           (1680, 1050), (1728, 1117), (1920, 1080), (1920, 1200), (2048, 1152),
           (2560, 1080), (2560, 1440), (2560, 1600), (2880, 1620), (3440, 1440),
           (3840, 2160)]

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


def host_screen() -> tuple[int, int, float] | None:
    """The host's real screen size and scale, or None when it cannot be read.

    Read once per call and never persisted: only the drifted result is stored.
    """
    if sys.platform == 'win32':
        try:
            import ctypes
            user32 = ctypes.windll.user32
            user32.SetProcessDPIAware()
            width, height = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
            dpi = user32.GetDpiForSystem() if hasattr(user32, 'GetDpiForSystem') else 96
            if width > 0 and height > 0:
                return width, height, round(dpi / 96, 2)
        except Exception:
            return None
    return None


def drift_screen(seed: int, platform: str, real: tuple[int, int, float] | None) -> dict:
    """Drift the host screen to a nearby common resolution, stable per seed.

    The host value decides the neighbourhood; the seed decides which member of
    it, so one account always lands on the same screen. Without a host value the
    seed alone picks from the common list.
    """
    if real is None:
        width, height = _COMMON[seed % len(_COMMON)]
        scale = 1.0
    else:
        host_w, host_h, host_scale = real
        # Nearest few resolutions to the host, then the seed picks among them so
        # the result stays plausible instead of jumping to another size class.
        ranked = sorted(_COMMON, key=lambda r: abs(r[0] - host_w) + abs(r[1] - host_h))
        width, height = ranked[seed % min(3, len(ranked))]
        # Keep the host's scale unless the drifted screen is far from it.
        scale = host_scale if abs(width - host_w) <= 400 else 1.0
    reserved = _TASKBAR[platform]
    return {'width': round(width * .8), 'height': round(height * .8),
            'screenWidth': width, 'screenHeight': height,
            'availWidth': width, 'availHeight': height - reserved,
            'deviceScaleFactor': scale}


def derive_screen(seed: int, platform: str, real=None) -> dict:
    """Backwards-compatible wrapper; reads the host when no value is given."""
    return drift_screen(seed, platform, real if real is not None else host_screen())


def drift_cores(seed: int, real: int | None = None) -> int:
    """Drift the host core count within a plausible band, stable per seed."""
    if real is None or real <= 0:
        return 4 + seed % 13
    # Stay within roughly half to one and a half of the real count.
    low = max(2, real // 2)
    high = max(low, int(real * 1.5))
    return low + seed % (high - low + 1)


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

    def browser_profile(self, account_id: str) -> Path:
        """Create and reuse a private persistent profile scoped to one account."""
        if not isinstance(account_id, str) or not account_id:
            raise ValueError('invalid account id')
        parent = self.store.path.parent.resolve() / '.loomy-browser'
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if parent.is_symlink() or parent.resolve() != parent:
            raise ValueError('invalid Loomy browser profile root')
        profile = parent / ('profile-' + hashlib.sha256(account_id.encode()).hexdigest())
        profile.mkdir(mode=0o700, exist_ok=True)
        if profile.is_symlink() or profile.resolve() != profile:
            raise ValueError('invalid Loomy browser profile path')
        return profile

    def forget(self, account_id: str) -> None:
        self.store.remove('loomy-sandbox', account_id)
