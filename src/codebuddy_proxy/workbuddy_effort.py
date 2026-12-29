"""Resolve the current WorkBuddy Global Flash effort for one routed attempt."""
from fastapi import HTTPException

from codebuddy_proxy.workbuddy_compat import EFFORTS

FLASH = "deepseek-v4.1-flash"


class FlashRequestError(HTTPException):
    """Local validation failure; do not retry or charge against provider health."""


async def resolve_flash_effort(client, catalog, body, defaults=None) -> str | None:
    """None leaves the existing compatibility path in charge. Never mutate shared tables."""
    if (str(body.get("model") or "").strip() != FLASH
            or client.profile.key != "global"
            or getattr(client, "endpoint", "").rstrip("/") != "https://www.workbuddy.ai"):
        return None
    thinking = body.get("thinking")
    disabled = isinstance(thinking, dict) and str(thinking.get("type")).strip() == "disabled"
    if not disabled:
        values = [body[k] for k in ("reasoning_effort", "reasoningEffort") if k in body]
        if not values:
            values = [(defaults or {}).get(FLASH) or "high"]
        if any(not isinstance(v, str) or v.strip() not in EFFORTS for v in values):
            raise FlashRequestError(400, "Invalid Flash reasoning effort")
        requested = values[0].strip()
        if any(v.strip() != requested for v in values):
            raise FlashRequestError(400, "Conflicting Flash reasoning efforts")
    if catalog is None or catalog.static:
        return None if disabled else "high"  # no additional capability in explicit static mode

    models, meta = await catalog.get(client, [], for_efforts=True)
    if meta.get("source") == "denied":
        raise FlashRequestError(403, "Flash catalog access denied")
    if meta.get("source") == "invalid":
        raise FlashRequestError(502, "Flash catalog unavailable")
    if meta.get("source") not in ("live", "cached"):
        return None if disabled else "high"  # preserve the legacy fallback on a cold catalog failure
    entry = next((m for m in models if m.get("id") == FLASH), None)
    if entry is None:
        raise FlashRequestError(404, "Flash unavailable in this account's CLI catalog")
    if disabled:
        config = entry.get("reasoning")
        if isinstance(config, dict) and config.get("canDisableThinking") is False:
            raise FlashRequestError(400, "Flash does not support disabling thinking")
        return None  # existing normalization removes both spellings
    if entry.get("supportsReasoning") is False:
        raise FlashRequestError(400, "Flash reasoning unavailable")
    reasoning = entry.get("reasoning")
    if not isinstance(reasoning, dict):
        raise FlashRequestError(400, "Missing Flash reasoning capabilities")
    levels = reasoning.get("supportedEfforts")
    if "supportedEfforts" not in reasoning:
        # A single default cannot authorize additional levels.
        if (reasoning.get("defaultEffort") or reasoning.get("effort")) == "high":
            return "high"
        raise FlashRequestError(400, "No compatible Flash effort declared")
    if not isinstance(levels, list) or not levels or any(
            not isinstance(x, str) or not x.strip() for x in levels):
        raise FlashRequestError(400, "Invalid Flash effort list")
    allowed = {x.strip() for x in levels if x.strip() in EFFORTS}
    if (meta.get("stale") is False and requested in ("low", "high", "max")
            and requested in allowed):
        return requested
    # Keep medium, minimal, off and xhigh at their historical Global mapping.
    if "high" in allowed:
        return "high"
    raise FlashRequestError(400, "No compatible Flash effort declared")
