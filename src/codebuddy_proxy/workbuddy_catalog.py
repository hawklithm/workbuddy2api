"""WorkBuddy model catalogs, scoped by backend, endpoint and account."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import hashlib
import json
import logging
from pathlib import Path
import time

import httpx

from buddy_agent_auth.providers.codebuddy.account_store import _atomic_json, _root_lock
from buddy_agent_auth.providers.codebuddy.client import CodeBuddyError

log = logging.getLogger(__name__)
TTL_SECONDS = 24 * 60 * 60
FAILURE_RETRY_SECONDS = 60


class CatalogRejected(ValueError):
    """The gateway explicitly rejected the catalog, even if HTTP succeeded."""


def parse_catalog(document):
    if isinstance(document, dict) and document.get("code", 0) != 0:
        # Unknown application errors are not evidence of an authorization denial.
        raise ValueError("catalog business error")
    if not isinstance(document, dict):
        raise ValueError("upstream catalog rejected")
    data = document.get("data") if isinstance(document.get("data"), dict) else document
    agents, models = data.get("agents"), data.get("models")
    if not isinstance(agents, list) or not isinstance(models, list):
        raise ValueError("catalog missing agents or models")
    cli = next((a for a in agents if isinstance(a, dict) and a.get("name") == "cli"), None)
    ids = cli.get("models") if cli else None
    if not isinstance(ids, list):
        raise ValueError("catalog missing cli whitelist")
    by_id, disabled = {}, set()
    for item in models:
        if not isinstance(item, dict):
            continue
        mid, inp, out = item.get("id"), item.get("maxInputTokens"), item.get("maxOutputTokens")
        if not isinstance(mid, str) or not mid.strip():
            continue
        if item.get("disabled") is True:
            disabled.add(mid)
            continue
        if type(inp) is not int or inp <= 0 or type(out) is not int or out <= 0:
            continue
        model = dict(item)
        model["supportsImages"] = item.get("supportsImages") is True and item.get("disabledMultimodal") is not True
        by_id[mid] = model
    result, seen = [], set()
    for mid in ids:
        if isinstance(mid, str) and mid in by_id and mid not in disabled and mid not in seen:
            result.append(by_id[mid])
            seen.add(mid)
    # Missing or malformed metadata must not replace good data with an empty grant.
    if not result and any(not isinstance(mid, str) or mid not in disabled for mid in ids):
        raise ValueError("catalog has no usable CLI model records")
    # An explicit empty allow-list or a fully disabled list is authoritative.
    return result


def snapshot_client(client):
    session = client._snapshot_session()[0] if hasattr(client, "_snapshot_session") else client.session
    session = session if isinstance(session, dict) else {}
    auth = session.get("auth") if isinstance(session.get("auth"), dict) else {}
    account = session.get("account") if isinstance(session.get("account"), dict) else {}
    token = auth.get("accessToken")
    if not isinstance(token, str) or not token:
        raise ValueError("no access token")
    region, endpoint = client.profile.key, client.endpoint.rstrip("/")
    if region not in ("domestic", "global"):
        raise ValueError("unsupported backend")
    uid = str(account.get("uid") or "")
    # Token fingerprint is only used when account identity is absent; no token is persisted.
    identity = uid or hashlib.sha256(token.encode()).hexdigest()
    enterprise = str(account.get("enterpriseId") or "")
    key = hashlib.sha256(json.dumps([region, endpoint, identity, enterprise], ensure_ascii=False).encode()).hexdigest()
    return region, endpoint, token, key


async def fetch_catalog(region, endpoint, token):
    if region == "global":
        path, origin, ua = "/v3/config", "https://www.workbuddy.ai", "WorkBuddyAI/5.5.2"
    else:
        path, origin, ua = "/console/enterprises/personal/models", "https://www.codebuddy.cn", "CLI/2.63.2 CodeBuddy/2.63.2"
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json", "Origin": origin,
               "Referer": origin + "/", "User-Agent": ua}
    if region == "global":
        headers.update({"X-Requested-With": "XMLHttpRequest", "X-Product": "SaaS"})
    async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
        response = await client.get(endpoint + path, headers=headers)
        response.raise_for_status()
        return parse_catalog(response.json())


@dataclass(frozen=True)
class _Snapshot:
    models: list | None = None
    fetched_at: float = 0
    failed_at: float = 0
    failure: str = ""
    started_ns: int = 0


def _failure_kind(exc):
    if isinstance(exc, CatalogRejected):
        return "denied"
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status in (401, 403):
            return "denied"
        return "offline" if status >= 500 else "invalid"
    return "offline" if isinstance(exc, (httpx.TransportError, OSError)) else "invalid"


class WorkBuddyCatalog:
    def __init__(self, cache_dir: Path, ttl=TTL_SECONDS, static=False):
        self.cache_dir = Path(cache_dir)
        self.ttl = max(0, ttl)
        self.static = static
        self.memory = {}
        self.locks = {}

    def _path(self, key):
        return self.cache_dir / (key + ".json")

    def _version(self, key):
        try:
            stat = self._path(key).stat()
            return stat.st_ino, stat.st_mtime_ns, stat.st_size
        except FileNotFoundError:
            return None

    def _read(self, key):
        data = json.loads(self._path(key).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("invalid cache")
        stamp, failed = data.get("fetched_at"), data.get("failed_at", 0)
        if any(type(t) not in (int, float) or not 0 <= t <= time.time() + 300
               for t in (stamp, failed)):
            raise ValueError("invalid timestamp")
        failure = data.get("failure", "offline" if failed else "")
        if data.get("denied") is True:
            failure = "denied"
        if failure not in ("", "offline", "denied", "invalid") or bool(failed) != bool(failure):
            raise ValueError("invalid failure state")
        models = data.get("models")
        if stamp:
            if not isinstance(models, list):
                raise ValueError("invalid models")
            ids = [m.get("id") for m in models if isinstance(m, dict)]
            models = parse_catalog({"models": models, "agents": [{"name": "cli", "models": ids}]})
        else:
            models = None
        started = data.get("started_ns", 0)
        if type(started) is not int or started < 0:
            raise ValueError("invalid request timestamp")
        return _Snapshot(models, stamp, failed, failure, started)

    def _write(self, key, state):
        data = {"version": 1, "fetched_at": state.fetched_at, "models": state.models or [],
                "started_ns": state.started_ns}
        if state.failure:
            data.update(failed_at=state.failed_at, failure=state.failure, denied=state.failure == "denied")
        _atomic_json(self._path(key), data)

    def _snapshot(self, key, previous):
        # Atomic replacement changes the file identity. A hot hit needs only stat.
        try:
            version = self._version(key)
            if previous and previous[0] == version:
                return previous
            if version is not None:
                return version, self._read(key)
        except (OSError, ValueError, TypeError):
            pass
        # A missing or unreadable file must not clear a rejection.
        if previous and previous[1].failure in ("denied", "invalid"):
            return previous
        return None, _Snapshot()

    def _publish(self, key, original, models, failure, started_ns):
        # Network I/O stays outside the lock. Recheck the generation before writing.
        current = original
        try:
            with _root_lock(self.cache_dir):
                current = self._snapshot(key, original)
                if current[0] != original[0] and not failure:
                    # Concurrent successful refreshes can finish in either order.
                    # Never replace a rejection with a response already in flight.
                    winner = current[1]
                    if (winner.failure or not winner.started_ns
                            or winner.started_ns >= started_ns):
                        return current
                updated = self._updated(current[1], models, failure, started_ns)
                self._write(key, updated)
                return self._version(key), updated
        except (OSError, CodeBuddyError):
            log.warning("WorkBuddy catalog cache write failed")
            return current[0], self._updated(current[1], models, failure, started_ns)

    @staticmethod
    def _updated(old, models, failure, started_ns):
        if not failure:
            return _Snapshot(models, time.time(), started_ns=started_ns)
        if old.failure == "denied" or (old.failure == "invalid" and failure == "offline"):
            failure = old.failure
        return replace(old, failed_at=time.time(), failure=failure)

    async def get(self, client, fallback, *, refresh=False, for_efforts=False):
        if self.static:
            return fallback, {"source": "builtin", "note": "static models configured"}
        try:
            region, endpoint, token, key = snapshot_client(client)
        except (ValueError, AttributeError, TypeError):
            return fallback, {"source": "builtin", "note": "account credentials unavailable"}
        shared = region == "global" and endpoint == "https://www.workbuddy.ai"
        async with self.locks.setdefault(key, asyncio.Lock()):
            record = self.memory.get(key)
            if shared or record is None:
                record = await asyncio.to_thread(self._snapshot, key, record)
                self.memory[key] = record
            state = record[1]
            now = time.time()
            fresh = state.models is not None and now - state.fetched_at < self.ttl
            due = now - state.failed_at >= FAILURE_RETRY_SECONDS if state.failure else not fresh
            source = "cached"
            if refresh or due:
                models, failure = None, ""
                # Only compared across overlapping requests on this host.
                started_ns = time.perf_counter_ns()
                try:
                    models = await fetch_catalog(region, endpoint, token)
                except (httpx.HTTPError, ValueError, TypeError, OSError) as exc:
                    log.warning("WorkBuddy model catalog fetch failed: %s", type(exc).__name__)
                    failure = _failure_kind(exc)
                if shared or not failure:
                    record = await asyncio.to_thread(self._publish, key, record, models, failure, started_ns)
                else:
                    record = record[0], self._updated(state, models, failure, started_ns)
                self.memory[key] = record
                state = record[1]
                if not state.failure and state.models is models:
                    source = "live"
            if state.failure == "denied" or (for_efforts and state.failure == "invalid"):
                return [], {"source": state.failure, "stale": True}
            if state.models is None:
                return fallback, {"source": "builtin", "stale": True, "note": "upstream unavailable"}
            return state.models, {"source": source, "fetched_at": state.fetched_at,
                                  "stale": bool(state.failure)}
