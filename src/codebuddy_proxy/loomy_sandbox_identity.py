"""Account-bound fingerprint identity for the sandboxed Loomy browser.

Each account gets one seed, bound the first time it is used and reused afterwards,
so the same account always presents the same device. The declared platform
follows the host OS; the rest of the identity drifts from the seed.

No device data leaves this module except as a fingerprint-chromium seed and the
platform name, which are both derived from the account, not from the host.
"""
import hashlib
import sys

from codebuddy_proxy.device_identity import DeviceIdentityStore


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

    def forget(self, account_id: str) -> None:
        self.store.remove('loomy-sandbox', account_id)
