from concurrent.futures import ThreadPoolExecutor

from codebuddy_proxy.device_identity import DeviceIdentityStore, random_digest


def test_account_identity_is_atomic_stable_and_provider_scoped(tmp_path):
    def bind(_):
        return DeviceIdentityStore(tmp_path).bind('provider-a', 'account', random_digest())
    with ThreadPoolExecutor(max_workers=8) as pool:
        identities = list(pool.map(bind, range(24)))
    assert len(set(identities)) == 1
    store = DeviceIdentityStore(tmp_path)
    assert store.bind('provider-a', 'account', random_digest()) == identities[0]
    assert store.bind('provider-a', 'other', random_digest()) != identities[0]
    assert store.bind('provider-b', 'account', random_digest()) != identities[0]
    store.remove('provider-a', 'account')
    assert store.bind('provider-a', 'account', random_digest()) != identities[0]
