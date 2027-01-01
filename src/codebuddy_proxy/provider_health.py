"""Short-lived, provider/model-wide protection for correlated upstream failures."""
import threading
import time
from codebuddy_proxy.routing_limits import PROVIDER_WINDOW_SECONDS, PROVIDER_FAILURE_ACCOUNTS, PROVIDER_COOLDOWN_SECONDS


class ProviderHealth:
    def __init__(self, clock=time.monotonic, window=PROVIDER_WINDOW_SECONDS, threshold=PROVIDER_FAILURE_ACCOUNTS, cooldown=PROVIDER_COOLDOWN_SECONDS):
        self.clock, self.window, self.threshold, self.cooldown = clock, window, threshold, cooldown
        self.lock = threading.Lock()
        self.failures = {}
        self.blocked = {}

    def record(self, root, model, provider, account, category='upstream_5xx', *, cooldown=None):
        key = (str(root), model, provider)
        sample_key = (*key, category)
        now = self.clock()
        with self.lock:
            for old_key, old_samples in list(self.failures.items()):
                if not any(now - stamp <= self.window for stamp in old_samples.values()):
                    self.failures.pop(old_key, None)
            for old_key, (until, _) in list(self.blocked.items()):
                if until <= now:
                    self.blocked.pop(old_key, None)
            samples = self.failures.setdefault(sample_key, {})
            samples = {name: stamp for name, stamp in samples.items() if now - stamp <= self.window}
            samples[account] = now
            self.failures[sample_key] = samples
            if len(samples) >= self.threshold:
                delay = cooldown if cooldown is not None else self.cooldown
                if now + delay >= self.blocked.get(key, (0, None))[0]:
                    self.blocked[key] = (now + delay, category)
                self.failures.pop(sample_key, None)
                return self.blocked[key][0] - now
        return 0

    def remaining(self, root, model, provider):
        return self.status(root, model, provider)[0]

    def status(self, root, model, provider):
        key = (str(root), model, provider)
        with self.lock:
            until, category = self.blocked.get(key, (0, None))
            remaining = until - self.clock()
            if remaining <= 0:
                self.blocked.pop(key, None)
                return 0, None
            return remaining, category


provider_health = ProviderHealth()
