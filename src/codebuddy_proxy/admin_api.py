"""Loopback-only admin page and account-management API."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import re
import time
import unicodedata
from importlib import resources
from typing import Any, Callable
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.routing import APIRoute
from fastapi.exceptions import RequestValidationError

from daily_checkin.workbuddy_api import safe_checkin as _safe_checkin

from codebuddy_proxy.account_manager import (
    AccountManager,
    AccountManagerError,
    is_loopback_address,
)


_WRITE_HEADER = "X-Account-Manager"
_MAX_LOGIN_BODY = 4096
_MAX_SETTINGS_BODY = 4096
_PUBLIC_ACCOUNT_FIELDS = (
    "id",
    "backend",
    "endpoint",
    "uid",
    "nickname",
    "active",
    "model_cooldowns",
    "checkin",
)
_PUBLIC_JOB_FIELDS = ("id", "backend", "status", "auth_url", "error", "account_id")



class _NoStoreRoute(APIRoute):
    """Keep admin route failures generic and mark every routed response private."""

    def get_route_handler(self):
        original = super().get_route_handler()

        async def no_store_handler(request: Request) -> Response:
            try:
                response = await original(request)
            except HTTPException as exc:
                detail = exc.detail if isinstance(exc.detail, str) else "请求被拒绝"
                response = JSONResponse({"detail": detail}, status_code=exc.status_code)
            except RequestValidationError:
                response = JSONResponse({"detail": "请求格式无效"}, status_code=400)
            except Exception:
                # Never serialize an exception, provider response, or traceback
                # into a local administrative response.
                response = JSONResponse({"detail": "管理请求失败"}, status_code=500)
            response.headers["Cache-Control"] = "no-store"
            response.headers["Pragma"] = "no-cache"
            return response

        return no_store_handler


def _one_header(request: Request, name: str) -> str | None:
    values = request.headers.getlist(name)
    if len(values) != 1:
        return None
    return values[0]


def _host_identity(raw_host: str, scheme: str) -> tuple[str, int] | None:
    if not raw_host or len(raw_host) > 320 or any(ch.isspace() for ch in raw_host):
        return None
    try:
        parts = urlsplit("//" + raw_host)
        if parts.username is not None or parts.password is not None:
            return None
        if parts.path or parts.query or parts.fragment or not parts.hostname:
            return None
        hostname = parts.hostname.lower()
        if hostname.endswith("."):
            hostname = hostname[:-1]
        if hostname.endswith("."):
            return None
        try:
            address = ipaddress.ip_address(hostname)
            if not address.is_loopback:
                return None
            canonical_host = address.compressed.lower()
        except ValueError:
            if hostname != "localhost":
                return None
            canonical_host = hostname
        port = parts.port
        if port is None:
            port = 443 if scheme.lower() == "https" else 80
        if not 1 <= port <= 65535:
            return None
        return canonical_host, port
    except ValueError:
        return None


def _origin_identity(raw_origin: str) -> tuple[str, str, int] | None:
    if not raw_origin or len(raw_origin) > 512:
        return None
    try:
        parts = urlsplit(raw_origin)
        scheme = parts.scheme.lower()
        if scheme not in {"http", "https"}:
            return None
        if not parts.netloc or parts.path or parts.query or parts.fragment:
            return None
        if parts.username is not None or parts.password is not None or not parts.hostname:
            return None
        host = parts.hostname.lower()
        if host.endswith("."):
            host = host[:-1]
        if host.endswith("."):
            return None
        try:
            address = ipaddress.ip_address(host)
            if not address.is_loopback:
                return None
            host = address.compressed.lower()
        except ValueError:
            if host != "localhost":
                return None
        port = parts.port
        if port is None:
            port = 443 if scheme == "https" else 80
        if not 1 <= port <= 65535:
            return None
        return scheme, host, port
    except ValueError:
        return None


def _check_admin_request(request: Request) -> None:
    peer = request.client.host if request.client is not None else None
    if not is_loopback_address(peer):
        raise HTTPException(status_code=403, detail="仅允许本机访问管理页面")

    raw_host = _one_header(request, "host")
    host = _host_identity(raw_host or "", request.url.scheme)
    if host is None:
        raise HTTPException(status_code=403, detail="管理页面 Host 无效")

    raw_origin = _one_header(request, "origin")
    if raw_origin is None:
        # Missing or duplicated Origin is allowed for reads.  Mutations are
        # separately protected by the dedicated header below.
        if request.headers.getlist("origin"):
            raise HTTPException(status_code=403, detail="管理页面 Origin 无效")
        return

    origin = _origin_identity(raw_origin)
    expected = (request.url.scheme.lower(), host[0], host[1])
    if origin != expected:
        raise HTTPException(status_code=403, detail="跨站管理请求已拒绝")


def _require_write_header(request: Request) -> None:
    if _one_header(request, _WRITE_HEADER) != "1":
        raise HTTPException(status_code=403, detail="缺少管理请求标记")


def _safe_job(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {key: None for key in _PUBLIC_JOB_FIELDS}
    return {key: value.get(key) for key in _PUBLIC_JOB_FIELDS}


def _safe_snapshot(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {
            "accounts": [],
            "active_account_id": None,
            "settings": _safe_settings(None),
            "server_time": time.time(),
        }
    accounts = value.get("accounts")
    safe_accounts = []
    if isinstance(accounts, list):
        for account in accounts:
            if isinstance(account, dict):
                safe = {
                    key: account[key]
                    for key in _PUBLIC_ACCOUNT_FIELDS[:6]
                    if key in account
                }
                safe["model_cooldowns"] = _safe_model_cooldowns(
                    account.get("model_cooldowns")
                )
                safe["checkin"] = _safe_checkin(account.get("checkin"))
                if account.get("login_required") is True:
                    safe["login_required"] = True
                travel = account.get('travel')
                if isinstance(travel, dict):
                    allowed = {'idle', 'traveling', 'arrived', 'departed', 'claimed', 'already_claimed',
                               'daily_limit', 'unknown', 'account_missing', 'unsupported_region',
                               'unsupported_endpoint', 'authentication', 'network', 'invalid_response',
                               'invalid_state', 'business_rejected', 'no_buddy', 'no_location',
                               'location_unavailable', 'not_arrived', 'storage', 'disabled',
                               'outcome_unknown', 'unexpected'}
                    projected = {'ok': travel.get('ok') if type(travel.get('ok')) is bool else None}
                    if type(travel.get('daily_limit_reached')) is bool:
                        projected['daily_limit_reached'] = travel['daily_limit_reached']
                    for key in ('state', 'action', 'error'):
                        field_value = travel.get(key)
                        if isinstance(field_value, str) and (field_value in allowed or re.fullmatch(r'http_[1-5][0-9]{2}', field_value)):
                            projected[key] = field_value
                    safe['travel'] = projected
                safe_accounts.append(safe)
    server_time = value.get("server_time")
    return {
        "accounts": safe_accounts,
        "active_account_id": value.get("active_account_id"),
        "settings": _safe_settings(value.get("settings")),
        "server_time": float(server_time) if _finite_number(server_time) else time.time(),
    }


def _finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, TypeError, ValueError):
        return False


def _safe_model_name(value: Any) -> str | None:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 256
        or not value.strip()
        or any(unicodedata.category(char) in {"Cc", "Cs"} for char in value)
    ):
        return None
    return value


def _safe_model_cooldowns(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result = []
    for record in value:
        if not isinstance(record, dict):
            continue
        model = _safe_model_name(record.get("model"))
        if model is None:
            continue
        result.append(
            {
                "model": model,
                "rate_limited": (
                    record.get("rate_limited")
                    if type(record.get("rate_limited")) is bool
                    else False
                ),
                "cooldown_until": (
                    float(record["cooldown_until"])
                    if _finite_number(record.get("cooldown_until"))
                    else None
                ),
                "cooldown_remaining_seconds": (
                    record["cooldown_remaining_seconds"]
                    if type(record.get("cooldown_remaining_seconds")) is int
                    and record["cooldown_remaining_seconds"] >= 0
                    else 0
                ),
                "last_rate_limited_at": (
                    float(record["last_rate_limited_at"])
                    if _finite_number(record.get("last_rate_limited_at"))
                    else None
                ),
                "cooldown_source": (
                    record.get("cooldown_source")
                    if record.get("cooldown_source") in ("retry_after", "default")
                    else None
                ),
            }
        )
    return result


def _safe_settings(value: Any) -> dict[str, Any]:
    auto_switch = value.get("auto_switch_on_429") if isinstance(value, dict) else None
    auto_checkin = value.get("auto_checkin_enabled") if isinstance(value, dict) else None
    return {
        "auto_switch_on_429": auto_switch if type(auto_switch) is bool else False,
        "auto_checkin_enabled": auto_checkin if type(auto_checkin) is bool else False,
        "default_cooldown_seconds": 60,
    }




class _DuplicateJSONKey(ValueError):
    pass


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJSONKey("duplicate JSON key")
        result[key] = value
    return result


async def _read_json_object(request: Request, max_bytes: int) -> dict[str, Any]:
    chunks: list[bytes] = []
    length = 0
    async for chunk in request.stream():
        length += len(chunk)
        if length > max_bytes:
            raise HTTPException(status_code=413, detail="请求内容过大")
        chunks.append(chunk)
    try:
        payload = json.loads(b"".join(chunks) or b"{}", object_pairs_hook=_unique_object)
    except (json.JSONDecodeError, UnicodeDecodeError, _DuplicateJSONKey):
        raise HTTPException(status_code=400, detail="请求 JSON 无效") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求 JSON 必须为对象")
    return payload


def _raise_manager_error(exc: Exception) -> None:
    if isinstance(exc, AccountManagerError):
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
    if isinstance(exc, KeyError):
        raise HTTPException(status_code=404, detail="未找到请求的账号或任务") from None
    if isinstance(exc, ValueError):
        raise HTTPException(status_code=400, detail="请求参数无效") from None
    raise HTTPException(status_code=500, detail="管理请求失败") from None


def _manager_has_account(manager: Any, account_id: str) -> bool:
    has_account = getattr(manager, "has_account", None)
    if callable(has_account):
        try:
            return bool(has_account(account_id))
        except Exception:
            return False
    try:
        accounts = manager.snapshot().get("accounts", [])
    except Exception:
        return False
    return any(
        isinstance(account, dict) and account.get("id") == account_id
        for account in accounts
    )


def create_admin_router(get_manager: Callable[[], AccountManager], *, event_logger=None) -> APIRouter:
    """Create the loopback-only `/admin` page and `/admin/api` routes."""

    router = APIRouter(route_class=_NoStoreRoute, dependencies=[Depends(_check_admin_request)])
    routing_catalog = {}

    def audit_routing(model, action, before, after, **fields):
        from codebuddy_proxy.routing_diagnostics import RouteTrace
        RouteTrace(event_logger).emit('model_routing_changed', model=model, action=action,
                                     before=before, after=after, source='admin_api', **fields)

    @router.get("/admin", response_class=HTMLResponse)
    @router.get("/admin/", response_class=HTMLResponse, include_in_schema=False)
    async def admin_page() -> Response:
        try:
            html = resources.files("codebuddy_proxy").joinpath("admin.html").read_text(
                encoding="utf-8"
            )
        except (FileNotFoundError, ModuleNotFoundError, OSError):
            raise HTTPException(status_code=503, detail="管理页面暂不可用") from None
        return HTMLResponse(html)

    @router.get('/admin/api/account-notes')
    async def account_notes():
        from codebuddy_proxy.account_notes import AccountNotes
        return {'notes': await asyncio.to_thread(AccountNotes(get_manager().store.root).list)}

    async def require_provider_account(provider, account_id):
        from codebuddy_proxy.model_routing import get_loomy_accounts, get_dumate_accounts, get_codearts_accounts, get_qoder_accounts
        if (provider not in ('workbuddy', 'trae', 'loomy', 'qoder-cn', 'qoder-global', 'dumate', 'codearts')
                or not isinstance(account_id, str) or not account_id or len(account_id) > 256):
            raise HTTPException(400, '供应商或账号无效')
        manager = get_manager()
        if provider == 'workbuddy':
            records = manager.store.list_accounts()
        elif provider == 'trae':
            records = trae_manager().snapshot()['accounts']
        else:
            accounts = (get_loomy_accounts(manager) if provider == 'loomy' else
                        get_dumate_accounts(manager) if provider == 'dumate' else
                        get_codearts_accounts(manager) if provider == 'codearts' else
                        get_qoder_accounts(manager, 'global' if provider == 'qoder-global' else 'cn', create=False))
            records = (await accounts.snapshot())['accounts'] if accounts is not None else []
        if not any(item.get('id') == account_id for item in records):
            raise HTTPException(404, '未找到供应商账号')
        return manager

    @router.get('/admin/api/dsh-compact')
    async def compact_settings():
        from codebuddy_proxy.dsh_compact import CompactStore
        return {'settings': await asyncio.to_thread(CompactStore(get_manager().store.root).settings)}

    @router.put('/admin/api/dsh-compact')
    async def save_compact_settings(request: Request):
        from codebuddy_proxy.dsh_compact import CompactStore, valid_threshold
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_SETTINGS_BODY)
        if set(payload) != {'provider', 'account_id', 'threshold', 'switch_after'}:
            raise HTTPException(400, '请求参数无效')
        threshold, switch = payload['threshold'], payload['switch_after']
        if (threshold is not None and not valid_threshold(threshold)) or type(switch) is not bool:
            raise HTTPException(400, '压缩阈值或切换设置无效')
        provider, account = payload['provider'], payload['account_id']
        manager = await require_provider_account(provider, account)
        await asyncio.to_thread(CompactStore(manager.store.root).configure, provider, account, threshold, switch)
        return payload

    @router.post('/admin/api/dsh-compact/{action}')
    async def compact_control(action: str, request: Request):
        """Validate local plugin claims and receipts without logging the control key."""
        from codebuddy_proxy.dsh_compact import CompactStore, claim_compaction
        from codebuddy_proxy.routing_diagnostics import RouteTrace
        _require_write_header(request)
        manager = get_manager()
        store = CompactStore(manager.store.root)
        # 1. Authenticate before parsing the request or reading session state.
        if not await asyncio.to_thread(store.authorized, _one_header(request, 'x-dsh-compact-key')):
            raise HTTPException(403, '插件未授权')
        data = await _read_json_object(request, _MAX_SETTINGS_BODY)
        session, model = data.get('session_hash'), data.get('model')
        if (not isinstance(session, str) or not re.fullmatch('[a-f0-9]{64}', session)
                or not isinstance(model, str) or not 0 < len(model) <= 256 or not model.isprintable()):
            raise HTTPException(400, '会话或模型无效')
        # 2. Correlate by hash and model, never by the opaque receipt.
        trace = RouteTrace(event_logger, session_hash=session, public_model=model)
        if (action == 'claim' and not set(data) - {'session_hash', 'model', 'idle'}
                and type(data.get('idle', False)) is bool):
            result = await claim_compaction(manager, store, session, model, idle=data.get('idle', False), trace=trace)
            return result or {}
        if (action == 'result' and set(data) == {'session_hash', 'model', 'event_id', 'status'}
                and isinstance(data['event_id'], str) and re.fullmatch('[a-f0-9]{48}', data['event_id'])
                and data['status'] in ('success', 'failed', 'busy', 'skipped')):
            state = await asyncio.to_thread(store.finish, session, model, data['event_id'], data['status'])
            trace.emit('dsh_compact_result', status=data['status'], state=state or 'stale')
            if state is None or data['status'] in ('skipped', 'busy'):
                reason = 'stale_receipt' if state is None else (
                    'harness_busy' if data['status'] == 'busy' else 'no_summary')
                trace.emit('dsh_compact_skipped', reason=reason)
            return {'accepted': state is not None, 'switch_pending': state == 'switch'}
        raise HTTPException(400, '请求参数无效')

    @router.put('/admin/api/account-notes')
    async def save_account_note(request: Request):
        from codebuddy_proxy.account_notes import AccountNotes
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_SETTINGS_BODY)
        if set(payload) != {'provider', 'account_id', 'note'}:
            raise HTTPException(400, '请求参数无效')
        provider, account_id, note = payload['provider'], payload['account_id'], payload['note']
        if not isinstance(note, str) or len(note) > 120 or any(ord(c) < 32 or ord(c) == 127 for c in note):
            raise HTTPException(400, '备注须为不超过 120 个字符的单行文字')
        manager = await require_provider_account(provider, account_id)
        note = note.strip()
        await asyncio.to_thread(AccountNotes(manager.store.root).set, provider, account_id, note)
        return {'provider': provider, 'account_id': account_id, 'note': note}

    @router.get('/admin/api/provider-error-policies')
    async def get_provider_policies():
        import copy
        from codebuddy_proxy.provider_policies import ProviderPolicies, PolicyError, DEFAULT_RULES
        try:
            return {**ProviderPolicies(get_manager().store.root).read(),'default_rules':copy.deepcopy(DEFAULT_RULES)}
        except PolicyError as exc:
            raise HTTPException(503,str(exc)) from None

    @router.put('/admin/api/provider-error-policies')
    async def save_provider_policies(request: Request):
        from codebuddy_proxy.provider_policies import ProviderPolicies, PolicyError
        from codebuddy_proxy.routing_diagnostics import RouteTrace
        _require_write_header(request)
        payload = await _read_json_object(request, 65536)
        if set(payload) != {'revision','rules'}:
            raise HTTPException(400,'请求参数无效')
        try:
            result = ProviderPolicies(get_manager().store.root).save(payload['rules'],payload['revision'])
            RouteTrace(event_logger).emit('provider_policies_changed',policy_revision=result['revision'],
                                         rule_ids=[r['id'] for r in result['rules']],source='admin_api')
            return result
        except PolicyError as exc:
            status = 409 if '其他操作' in str(exc) else 400
            raise HTTPException(status,str(exc)) from None

    @router.post('/admin/api/provider-error-policies/preview')
    async def preview_provider_policy(request: Request):
        from codebuddy_proxy.provider_policies import Failure, match_rule, confirmed_kind, validate_rules, PolicyError
        from codebuddy_proxy.model_failover import error_outcome
        _require_write_header(request)
        payload = await _read_json_object(request,65536)
        if (set(payload) != {'rules','provider','http_status','error','retry_after'}
                or payload.get('provider') not in ('workbuddy','trae','loomy','qoder-cn','qoder-global','dumate','codearts')
                or type(payload.get('http_status')) is not int or not 100 <= payload['http_status'] <= 599
                or not isinstance(payload.get('error'),dict)
                or payload.get('retry_after') is not None and not isinstance(payload['retry_after'],str)):
            raise HTTPException(400,'预览参数无效')
        try:
            validate_rules(payload['rules'])
        except PolicyError as exc:
            raise HTTPException(400,str(exc)) from None
        failure = Failure.build(payload['http_status'],payload['error'],{'retry-after':payload['retry_after']})
        rule = match_rule({'rules':payload['rules']},payload['provider'],failure)
        builtin = confirmed_kind(payload['provider'],failure)
        fallback = error_outcome(failure.error(),payload['provider'])
        if failure.status==429 and fallback=='error':
            fallback='quota'
        return {'rule_id':rule['id'] if rule else None,'business_kind':rule['kind'] if rule else builtin or fallback,
                'basis':'custom_rule' if rule else 'confirmed_builtin' if builtin else 'legacy_default',
                'normalized_status':failure.status,'transport_status':failure.transport_status,
                'check_balance':rule['check_balance'] if rule else False,
                'retry':rule['retry'] if rule else None,'on_exhausted':rule['on_exhausted'] if rule else 'legacy',
                'retry_after_seconds':failure.delay_hint(),'preview_only':True}

    @router.get('/admin/api/overview')
    async def traffic_overview():
        import asyncio
        from codebuddy_proxy.traffic import meter
        return await asyncio.to_thread(meter.snapshot)

    @router.get('/admin/api/overview/history')
    async def traffic_history(start: str, end: str, source: str | None = None, provider: str | None = None, refresh: bool = False):
        import asyncio
        from codebuddy_proxy.usage_history import history_for
        try:
            return await asyncio.to_thread(history_for(get_manager().store.root).snapshot, start, end, source, provider, refresh=refresh)
        except ValueError:
            raise HTTPException(status_code=400, detail='日期范围无效，最多查询 366 天') from None

    @router.get("/admin/api/accounts")
    async def list_accounts() -> dict[str, Any]:
        try:
            return _safe_snapshot(get_manager().snapshot())
        except Exception as exc:
            _raise_manager_error(exc)

    @router.get("/admin/api/model-routing")
    async def get_model_routing(request: Request, refresh: bool = False):
        from codebuddy_proxy.model_routing import ModelRouting, RoutingError, list_candidates, default_candidates
        from codebuddy_proxy.model_mappings import ModelMappings, MappingError, ZeroBalanceModels
        from codebuddy_proxy.session_routing import SessionRouting
        manager = get_manager()
        try:
            routing = ModelRouting(manager.store.root)
            routes = routing.read()
            try:
                candidates, failed = await list_candidates(request.app, manager, refresh)
                catalog_error = None
            except MappingError as exc:
                candidates, failed, catalog_error = {}, 0, str(exc)
            session_store = SessionRouting(manager.store.root)
            counts = session_store.binding_counts() if session_store.path.exists() else {}
            exclusions = session_store.assignment_exclusions() if session_store.path.exists() else {}
            defaults = {model: [{'provider': item['provider'], 'account_id': item['account_id']}
                                for item in default_candidates(options, routes.get(model))]
                        for model, options in candidates.items()}
            routing_catalog.update(root=str(manager.store.root),models=candidates,failed=failed,at=time.time())
            return {'routes': routes, 'auto_switch': routing.read_auto_switch(), 'auto_assign': routing.read_auto_assign(), 'switch_order': routing.read_switch_order(), 'default_switch_order': defaults, 'assignment_exclusions': exclusions, 'binding_counts': counts, 'models': candidates, 'unavailable_sources': failed, 'catalog_error': catalog_error, 'mappings': ModelMappings(manager.store.root).read(), 'zero_balance_models': ZeroBalanceModels(manager.store.root).read()}
        except MappingError as exc:
            raise HTTPException(503, str(exc)) from None
        except RoutingError:
            raise HTTPException(503, '模型路由配置损坏') from None

    @router.get('/admin/api/model-routing/cooldowns')
    async def get_model_cooldowns(model: str):
        from codebuddy_proxy.cooldown_status import model_cooldowns
        from codebuddy_proxy.model_routing import RoutingError
        from codebuddy_proxy.model_mappings import MappingError
        from codebuddy_proxy.provider_policies import PolicyError
        if not model.strip() or len(model)>256 or any(ord(c)<32 for c in model):
            raise HTTPException(400,'模型名称无效')
        try:
            return await model_cooldowns(get_manager(),model,routing_catalog)
        except (RoutingError,PolicyError,MappingError) as exc:
            raise HTTPException(503,str(exc)) from None

    @router.post('/admin/api/model-routing/cooldowns/clear-quota')
    async def clear_model_quota_cooldown(request: Request):
        from codebuddy_proxy.cooldown_status import model_cooldowns, failover_state, runtime
        from codebuddy_proxy.provider_policies import ProviderPolicies, PolicyError
        from codebuddy_proxy.session_routing import SessionRouting
        from codebuddy_proxy.model_routing import RoutingError
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_SETTINGS_BODY)
        if (set(payload) != {'model', 'provider', 'account_id'}
                or any(not isinstance(payload[k], str) or not payload[k].strip() or len(payload[k]) > 256
                       or any(ord(c) < 32 for c in payload[k]) for k in payload)):
            raise HTTPException(400, '请求参数无效')
        manager = get_manager()
        model, provider, account_id = payload['model'], payload['provider'], payload['account_id']
        try:
            details = await model_cooldowns(manager, model, routing_catalog)
            row = next((item for item in details['accounts'] if item['provider'] == provider
                        and item['account_id'] == account_id and item['registered']), None)
            if row is None:
                raise HTTPException(404, '未找到供应商账号')
            root = manager.store.root
            revision = ProviderPolicies(root).read()['revision']
            session = await asyncio.to_thread(SessionRouting(root).clear_quota, model, provider, account_id)
            failover = failover_state.clear_quota(root, model, provider, account_id)
            policy = runtime.clear_quota(root, revision, provider, account_id, row['upstream_model'])
            audit_routing(model, 'clear_quota_cooldown', None, None, provider=provider,
                          account_id=account_id, session=bool(session), failover=failover, policy=policy)
            return {'cleared': bool(session or failover or policy)}
        except (RoutingError, PolicyError) as exc:
            raise HTTPException(503, str(exc)) from None

    @router.put('/admin/api/zero-balance-models')
    async def set_zero_balance_model(request: Request):
        from codebuddy_proxy.model_mappings import ZeroBalanceModels, MappingError
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_SETTINGS_BODY)
        if set(payload) != {'scope', 'upstream', 'enabled'}:
            raise HTTPException(400, '请求参数无效')
        try:
            return {'zero_balance_models': ZeroBalanceModels(get_manager().store.root).set(
                payload['scope'], payload['upstream'], payload['enabled'])}
        except MappingError as exc:
            raise HTTPException(400, str(exc)) from None

    @router.put('/admin/api/model-mappings')
    async def set_model_mapping(request: Request):
        from codebuddy_proxy.model_mappings import ModelMappings, MappingError, validate_mapping
        from codebuddy_proxy.model_routing import list_candidates, failover_state, get_loomy_accounts
        from codebuddy_proxy.session_routing import SessionRouting
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_SETTINGS_BODY)
        if set(payload) != {'scope', 'upstream', 'name'}:
            raise HTTPException(400, '请求参数无效')
        manager = get_manager()
        store = ModelMappings(manager.store.root)
        try:
            mappings = store.read()
            scope, upstream, name = payload['scope'], payload['upstream'], payload['name']
            validate_mapping(scope, upstream, name)
            candidate = {key: dict(value) for key, value in mappings.items()}
            entries = candidate.setdefault(scope, {})
            if name is None or name == upstream: entries.pop(upstream, None)
            else: entries[upstream] = name
            await list_candidates(request.app, manager, mappings=candidate)
            mappings, old, new = store.set(scope, upstream, name)
            if old != new:
                provider = 'workbuddy' if scope.startswith('workbuddy-') else scope
                if provider == 'workbuddy':
                    backend = 'global' if scope.endswith('global') else 'domestic'
                    accounts = [a['id'] for a in manager.store.list_accounts() if a.get('backend') == backend]
                elif provider == 'trae':
                    trae = getattr(manager, 'trae_accounts', None)
                    accounts = [a['id'] for a in trae.snapshot()['accounts']] if trae else []
                elif provider == 'dumate':
                    from codebuddy_proxy.model_routing import get_dumate_accounts
                    dumate = get_dumate_accounts(manager)
                    accounts = [a['id'] for a in (await dumate.snapshot())['accounts']] if dumate else []
                elif provider == 'codearts':
                    from codebuddy_proxy.model_routing import get_codearts_accounts
                    codearts = get_codearts_accounts(manager)
                    accounts = [a['id'] for a in (await codearts.snapshot())['accounts']] if codearts else []
                else:
                    loomy = get_loomy_accounts(manager)
                    accounts = [a['id'] for a in (await loomy.snapshot())['accounts']] if loomy else []
                failover_state.invalidate_accounts(manager.store.root, {old, new}, {(provider, account) for account in accounts})
                session_store = SessionRouting(manager.store.root)
                if session_store.path.exists():
                    session_store.clear_mapping_state({old, new}, provider, accounts)
            return {'mappings': mappings}
        except MappingError as exc:
            raise HTTPException(400, str(exc)) from None

    @router.put("/admin/api/model-routing")
    async def set_model_routing(request: Request):
        from codebuddy_proxy.model_routing import ModelRouting, RoutingError, list_candidates, failover_state
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_SETTINGS_BODY)
        if set(payload) != {'model', 'target'} or not isinstance(payload['model'], str):
            raise HTTPException(400, '请求参数无效')
        model, target = payload['model'], payload['target']
        manager = get_manager()
        if target is not None:
            if (not isinstance(target, dict) or set(target) != {'provider', 'account_id'}
                    or target.get('provider') not in ('workbuddy', 'trae', 'loomy', 'qoder-cn', 'qoder-global', 'dumate', 'codearts') or not isinstance(target.get('account_id'), str)):
                raise HTTPException(400, '请求参数无效')
            candidates, _ = await list_candidates(request.app, manager)
            if not any(item['provider'] == target['provider'] and item['account_id'] == target['account_id'] for item in candidates.get(model, [])):
                raise HTTPException(409, '所选账号的模型列表中没有该模型')
        try:
            routing = ModelRouting(manager.store.root)
            before = routing.read().get(model)
            routes = routing.set(model, target)
            failover_state.clear(manager.store.root, model)
            from codebuddy_proxy.session_routing import SessionRouting
            session_store = SessionRouting(manager.store.root)
            if session_store.path.exists():
                session_store.clear_bindings(model)
            audit_routing(model, 'route', before, target, failover_reset=True, session_bindings_cleared=True)
            return {'routes': routes}
        except RoutingError:
            raise HTTPException(400, '模型路由配置无效') from None

    @router.put('/admin/api/model-routing/auto-switch')
    async def set_model_auto_switch(request: Request):
        from codebuddy_proxy.model_routing import ModelRouting, RoutingError, failover_state
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_SETTINGS_BODY)
        if set(payload) != {'model', 'enabled'} or not isinstance(payload['model'], str) or type(payload['enabled']) is not bool:
            raise HTTPException(400, '请求参数无效')
        root = get_manager().store.root
        try:
            routing = ModelRouting(root)
            before = routing.read_auto_switch().get(payload['model'], False)
            flags = routing.set_auto_switch(payload['model'], payload['enabled'])
            failover_state.clear(root, payload['model'])
            audit_routing(payload['model'], 'auto_switch', before, payload['enabled'], failover_reset=True)
            return {'auto_switch': flags}
        except RoutingError:
            raise HTTPException(400, '模型自动切换配置无效') from None

    @router.put('/admin/api/model-routing/switch-order')
    async def set_model_switch_order(request: Request):
        from codebuddy_proxy.model_routing import ModelRouting, RoutingError, list_candidates, validate_switch_order
        _require_write_header(request)
        payload = await _read_json_object(request, 32768)
        if set(payload) != {'model', 'order'}:
            raise HTTPException(400, '请求参数无效')
        manager = get_manager()
        try:
            model, order = payload['model'], payload['order']
            validate_switch_order(model, order)
            routing = ModelRouting(manager.store.root)
            before = routing.read_switch_order().get(model, [])
            if order:
                candidates, _ = await list_candidates(request.app, manager)
                allowed = {(item['provider'], item['account_id']) for item in candidates.get(model, [])}
                allowed.update((item['provider'], item['account_id']) for item in before)
                if any((item['provider'], item['account_id']) not in allowed for item in order):
                    raise HTTPException(409, '部分账号已不可用或未确认支持此模型，请刷新后重试')
            orders = routing.set_switch_order(model, order)
            audit_routing(model, 'switch_order', before, order, failover_reset=False)
            return {'switch_order': orders}
        except RoutingError as exc:
            raise HTTPException(400, str(exc)) from None

    @router.put('/admin/api/model-routing/auto-assign')
    async def set_model_auto_assign(request: Request):
        from codebuddy_proxy.model_routing import ModelRouting, RoutingError
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_SETTINGS_BODY)
        if set(payload) != {'model', 'enabled'} or not isinstance(payload['model'], str) or type(payload['enabled']) is not bool:
            raise HTTPException(400, '请求参数无效')
        root = get_manager().store.root
        try:
            routing = ModelRouting(root)
            before = routing.read_auto_assign().get(payload['model'], False)
            flags = routing.set_auto_assign(payload['model'], payload['enabled'])
            audit_routing(payload['model'], 'auto_assign', before, payload['enabled'], failover_reset=False)
            return {'auto_assign': flags}
        except RoutingError:
            raise HTTPException(400, '模型自动分配配置无效') from None

    @router.put('/admin/api/model-routing/assignment-account')
    async def set_assignment_account(request: Request):
        from codebuddy_proxy.model_routing import list_candidates
        from codebuddy_proxy.session_routing import SessionRouting
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_SETTINGS_BODY)
        if (set(payload) != {'model', 'provider', 'account_id', 'enabled'}
                or not isinstance(payload['model'], str) or not payload['model'].strip() or len(payload['model']) > 256
                or payload['provider'] not in ('workbuddy', 'trae', 'loomy', 'qoder-cn', 'qoder-global', 'dumate', 'codearts')
                or not isinstance(payload['account_id'], str) or not payload['account_id']
                or type(payload['enabled']) is not bool):
            raise HTTPException(400, '请求参数无效')
        manager = get_manager()
        candidates, _ = await list_candidates(request.app, manager)
        if not any(item['provider'] == payload['provider'] and item['account_id'] == payload['account_id']
                   for item in candidates.get(payload['model'], [])):
            raise HTTPException(409, '未确认该账号支持此模型')
        store = SessionRouting(manager.store.root)
        store.set_assignment_excluded(payload['model'], payload['provider'], payload['account_id'], not payload['enabled'])
        return {'assignment_exclusions': store.assignment_exclusions()}

    @router.get("/admin/api/accounts/{account_id}/models")
    async def account_models(account_id: str, request: Request, refresh: bool = False) -> dict[str, Any]:
        manager = get_manager()
        if not _manager_has_account(manager, account_id):
            raise HTTPException(status_code=404, detail="未找到该账号")
        try:
            client = manager.store.get_client(account_id)
            return await request.app.state.admin_workbuddy_models(client, refresh)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=502, detail="获取模型列表失败") from None

    def checkin_result(manager, account_id, result):
        # 1. 只返回确定的授权状态，不向界面传递原始异常。
        safe = _safe_checkin(result)
        if safe["status"] == "error" and account_id in getattr(manager, "login_required", set)():
            safe.update(login_required=True, error="凭据已失效，请重新登录")
        return safe

    @router.get("/admin/api/accounts/{account_id}/credits")
    async def account_credits(account_id: str):
        from codebuddy_proxy.account_credits import CreditsError, workbuddy_credits
        manager = get_manager()
        if not _manager_has_account(manager, account_id):
            raise HTTPException(status_code=404, detail="未找到该账号")
        try:
            client = manager.store.get_client(account_id)
            from codebuddy_proxy.balance_cache import balance_cache
            return await balance_cache.get(manager.store.root, 'workbuddy', account_id, lambda: workbuddy_credits(client), refresh=True)
        except CreditsError as exc:
            status = {"login_required": 401, "authentication_error": 401, "rate_limited": 429}.get(str(exc), 502)
            return JSONResponse({'error': str(exc)}, status_code=status)
        except Exception:
            return JSONResponse({'error': 'query_failed'}, status_code=502)

    @router.get("/admin/api/settings")
    async def get_settings() -> dict[str, Any]:
        try:
            return _safe_settings(get_manager().get_settings())
        except Exception as exc:
            _raise_manager_error(exc)

    @router.patch("/admin/api/settings")
    async def patch_settings(request: Request) -> dict[str, Any]:
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_SETTINGS_BODY)
        allowed_settings = {"auto_switch_on_429", "auto_checkin_enabled"}
        if (
            not payload
            or not set(payload).issubset(allowed_settings)
            or any(type(value) is not bool for value in payload.values())
        ):
            raise HTTPException(
                status_code=400,
                detail="仅接受非空布尔值账号管理设置",
            )
        try:
            updated = get_manager().set_settings(
                payload.get("auto_switch_on_429"),
                auto_checkin_enabled=payload.get("auto_checkin_enabled"),
            )
            return _safe_settings(updated)
        except Exception as exc:
            _raise_manager_error(exc)

    def travel_service():
        service = getattr(get_manager(), 'travel', None)
        if service is None:
            raise HTTPException(status_code=503, detail='旅行服务不可用')
        return service

    @router.get('/admin/api/travel/settings')
    async def travel_settings():
        return {'enabled': travel_service().enabled()}

    @router.patch('/admin/api/travel/settings')
    async def update_travel_settings(request: Request):
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_SETTINGS_BODY)
        if set(payload) != {'enabled'} or type(payload['enabled']) is not bool:
            raise HTTPException(status_code=400, detail='旅行设置必须是布尔值')
        try:
            return travel_service().set_enabled(payload['enabled'])
        except OSError:
            raise HTTPException(status_code=503, detail='旅行设置保存失败') from None

    @router.get('/admin/api/accounts/{account_id}/travel')
    async def travel_status(account_id: str):
        manager = get_manager()
        if not _manager_has_account(manager, account_id):
            raise HTTPException(status_code=404, detail='未找到该账号')
        return await travel_service().status(account_id)

    @router.post('/admin/api/accounts/{account_id}/travel')
    async def travel_execute(account_id: str, request: Request):
        _require_write_header(request)
        manager = get_manager()
        if not _manager_has_account(manager, account_id):
            raise HTTPException(status_code=404, detail='未找到该账号')
        return await travel_service().run_account(account_id)

    @router.get(
        "/admin/api/accounts/{account_id}/checkin-status", response_model=None
    )
    async def checkin_status(account_id: str) -> dict[str, Any] | JSONResponse:
        manager = get_manager()
        if not _manager_has_account(manager, account_id):
            raise HTTPException(status_code=404, detail="未找到该账号")
        try:
            result = await manager.checkins.check_status(
                account_id, reason="manual_status"
            )
            return checkin_result(manager, account_id, result)
        except Exception:
            return JSONResponse(
                _safe_checkin({"status": "error", "error": "签到状态查询失败"}),
                status_code=502,
            )

    @router.post("/admin/api/accounts/{account_id}/checkin", response_model=None)
    async def checkin(account_id: str, request: Request) -> dict[str, Any] | JSONResponse:
        _require_write_header(request)
        manager = get_manager()
        if not _manager_has_account(manager, account_id):
            raise HTTPException(status_code=404, detail="未找到该账号")
        try:
            result = await manager.checkins.check_in(account_id, reason="manual")
            return checkin_result(manager, account_id, result)
        except Exception:
            return JSONResponse(
                _safe_checkin({"status": "error", "error": "签到请求失败"}),
                status_code=502,
            )

    @router.post("/admin/api/accounts/{account_id}/activate")
    async def activate_account(account_id: str, request: Request) -> dict[str, bool]:
        _require_write_header(request)
        try:
            get_manager().activate(account_id)
            return {"ok": True}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.delete("/admin/api/accounts/{account_id}")
    async def delete_account(account_id: str, request: Request) -> dict[str, bool]:
        _require_write_header(request)
        try:
            get_manager().delete(account_id)
            return {"ok": True}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post("/admin/api/logins", status_code=202)
    async def start_login(request: Request) -> JSONResponse:
        _require_write_header(request)
        chunks: list[bytes] = []
        length = 0
        async for chunk in request.stream():
            length += len(chunk)
            if length > _MAX_LOGIN_BODY:
                raise HTTPException(status_code=413, detail="请求内容过大")
            chunks.append(chunk)
        try:
            payload = json.loads(b"".join(chunks) or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise HTTPException(status_code=400, detail="请求 JSON 无效") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("backend"), str):
            raise HTTPException(status_code=400, detail="backend 必须为 domestic 或 global")
        account_id = payload.get("account_id")
        if account_id is not None and (not isinstance(account_id, str) or not account_id):
            raise HTTPException(status_code=400, detail="account_id 无效")
        try:
            if account_id is None:
                job = _safe_job(get_manager().start_login(payload["backend"]))
            else:
                job = _safe_job(get_manager().start_login(payload["backend"], account_id=account_id))
            return JSONResponse(job, status_code=202)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.get("/admin/api/logins/{job_id}")
    async def get_login(job_id: str) -> dict[str, Any]:
        try:
            return _safe_job(get_manager().get_login(job_id))
        except Exception as exc:
            _raise_manager_error(exc)

    @router.delete("/admin/api/logins/{job_id}")
    async def cancel_login(job_id: str, request: Request) -> dict[str, Any]:
        _require_write_header(request)
        try:
            return _safe_job(get_manager().cancel_login(job_id))
        except Exception as exc:
            _raise_manager_error(exc)

    def trae_manager(region="cn"):
        manager = get_manager()
        # 1. 区域仅影响账号管理，签到和余额接口仍限定国内版。
        if region not in ("cn", "global"):
            raise ValueError("无效的 Trae 区域")
        with manager._lock:
            if region == "global":
                from codebuddy_proxy.trae_official import GlobalAccounts
                if getattr(manager, "trae_global_accounts", None) is None:
                    manager.trae_global_accounts = GlobalAccounts(manager.store.root)
                return manager.trae_global_accounts
            result = getattr(manager, "trae_accounts", None)
            if result is None:
                from codebuddy_proxy.trae_accounts import TraeAccounts
                result = TraeAccounts(manager.store.root)
                manager.trae_accounts = result
            return result

    @router.get("/admin/api/trae/accounts")
    async def trae_list(region: str = "cn"):
        try:
            return trae_manager(region).snapshot()
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post("/admin/api/trae/accounts/{account_id}/activate")
    async def trae_activate(account_id: str, request: Request, region: str = "cn"):
        _require_write_header(request)
        try:
            return trae_manager(region).activate(account_id)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.get("/admin/api/trae/accounts/{account_id}/credits")
    async def trae_account_credits(account_id: str):
        from codebuddy_proxy.account_credits import CreditsError, trae_credits
        manager = trae_manager()
        with manager.lock:
            if not any(record['id'] == account_id for record in manager._records()):
                raise HTTPException(status_code=404, detail="未找到该账号")
        try:
            from codebuddy_proxy.balance_cache import balance_cache
            return await balance_cache.get(get_manager().store.root, 'trae', account_id, lambda: trae_credits(manager, account_id), refresh=True)
        except CreditsError as exc:
            return JSONResponse({'error': str(exc)}, status_code=502)
        except Exception:
            return JSONResponse({'error': 'query_failed'}, status_code=502)

    @router.post("/admin/api/trae/logins", status_code=202)
    async def trae_login(request: Request, region: str = "cn"):
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_LOGIN_BODY)
        if set(payload) - {"account_id"} or ("account_id" in payload and (not isinstance(payload["account_id"], str) or not payload["account_id"])):
            raise HTTPException(status_code=400, detail="请求参数无效")
        try:
            return trae_manager(region).start_login(payload.get("account_id"))
        except Exception as exc:
            _raise_manager_error(exc)

    @router.get("/admin/api/trae/logins/{job_id}")
    async def trae_login_status(job_id: str, region: str = "cn"):
        try:
            manager = trae_manager(region)
            job = manager.job(job_id)
            if region == "cn" and job["status"] == "succeeded":
                await manager.ensure_scheduled(job["account_id"])
            return job
        except Exception as exc:
            _raise_manager_error(exc)

    @router.delete("/admin/api/trae/logins/{job_id}")
    async def trae_cancel_login(job_id: str, request: Request, region: str = "cn"):
        _require_write_header(request)
        try:
            return trae_manager(region).job(job_id, cancel=True)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.delete("/admin/api/trae/accounts/{account_id}")
    async def trae_delete(account_id: str, request: Request, region: str = "cn"):
        _require_write_header(request)
        try:
            await trae_manager(region).delete(account_id)
            return {"ok": True}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.get("/admin/api/trae/accounts/{account_id}/checkin-status")
    async def trae_status(account_id: str):
        try:
            return await trae_manager().checkin(account_id)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post("/admin/api/trae/accounts/{account_id}/checkin")
    async def trae_claim(account_id: str, request: Request):
        _require_write_header(request)
        try:
            return await trae_manager().checkin(account_id, claim=True)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.patch("/admin/api/trae/settings")
    async def trae_settings(request: Request):
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_SETTINGS_BODY)
        if set(payload) != {"auto_checkin_enabled"} or type(payload["auto_checkin_enabled"]) is not bool:
            raise HTTPException(status_code=400, detail="请求参数无效")
        try:
            return await trae_manager().set_auto(payload["auto_checkin_enabled"])
        except Exception as exc:
            _raise_manager_error(exc)

    def qoder_manager(request: Request):
        manager = get_manager()
        region = 'global' if request.url.path.split('/')[3] == 'qoder-global' else 'cn'
        attribute = 'qoder_global_accounts' if region == 'global' else 'qoder_accounts'
        with manager._lock:
            result = getattr(manager, attribute, None)
            if result is None:
                from codebuddy_proxy.qoder_accounts import QoderAccounts
                result = QoderAccounts(manager.store.root, region)
                setattr(manager, attribute, result)
            return result

    @router.get('/admin/api/qoder/accounts')
    @router.get('/admin/api/qoder-global/accounts')
    async def qoder_list(request: Request):
        try:
            return await qoder_manager(request).snapshot()
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/qoder/logins', status_code=202)
    @router.post('/admin/api/qoder-global/logins', status_code=202)
    async def qoder_login(request: Request):
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_LOGIN_BODY)
        if set(payload) - {'account_id'} or ('account_id' in payload and (not isinstance(payload['account_id'], str) or not payload['account_id'])):
            raise HTTPException(status_code=400, detail='请求参数无效')
        try:
            return await qoder_manager(request).start_login(payload.get('account_id'))
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/qoder/logins/{job_id}/poll')
    @router.post('/admin/api/qoder-global/logins/{job_id}/poll')
    async def qoder_login_status(job_id: str, request: Request):
        _require_write_header(request)
        try:
            return await qoder_manager(request).job(job_id)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.delete('/admin/api/qoder/logins/{job_id}')
    @router.delete('/admin/api/qoder-global/logins/{job_id}')
    async def qoder_cancel_login(job_id: str, request: Request):
        _require_write_header(request)
        try:
            return await qoder_manager(request).job(job_id, cancel=True)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.delete('/admin/api/qoder/accounts/{account_id}')
    @router.delete('/admin/api/qoder-global/accounts/{account_id}')
    async def qoder_delete(account_id: str, request: Request):
        _require_write_header(request)
        try:
            await qoder_manager(request).delete(account_id)
            return {'ok': True}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.get('/admin/api/qoder/accounts/{account_id}/checkin-status')
    @router.get('/admin/api/qoder-global/accounts/{account_id}/checkin-status')
    async def qoder_status(account_id: str, request: Request):
        try:
            return await qoder_manager(request).checkin(account_id)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/qoder/accounts/{account_id}/checkin')
    @router.post('/admin/api/qoder-global/accounts/{account_id}/checkin')
    async def qoder_claim(account_id: str, request: Request):
        _require_write_header(request)
        try:
            return await qoder_manager(request).checkin(account_id, claim=True)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.get('/admin/api/qoder/accounts/{account_id}/credits')
    @router.get('/admin/api/qoder-global/accounts/{account_id}/credits')
    async def qoder_credits(account_id: str, request: Request):
        try:
            from codebuddy_proxy.balance_cache import balance_cache
            provider = 'qoder-global' if request.url.path.split('/')[3] == 'qoder-global' else 'qoder-cn'
            return await balance_cache.get(get_manager().store.root, provider, account_id,
                                           lambda: qoder_manager(request).operate(account_id, 'credits'), refresh=True)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.get('/admin/api/qoder/accounts/{account_id}/models')
    @router.get('/admin/api/qoder-global/accounts/{account_id}/models')
    async def qoder_models(account_id: str, request: Request, refresh: bool = False):
        try:
            from codebuddy_proxy.qoder_gateway import models_for_account
            return await models_for_account(qoder_manager(request), account_id, refresh)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.patch('/admin/api/qoder/settings')
    @router.patch('/admin/api/qoder-global/settings')
    async def qoder_settings(request: Request):
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_SETTINGS_BODY)
        try:
            return await qoder_manager(request).settings(payload)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/qoder/accounts/{account_id}/active')
    @router.post('/admin/api/qoder-global/accounts/{account_id}/active')
    async def qoder_active(account_id: str, request: Request):
        _require_write_header(request)
        try:
            await qoder_manager(request).set_active(account_id)
            return {'ok': True}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/qoder/accounts/{account_id}/keepalive')
    @router.post('/admin/api/qoder-global/accounts/{account_id}/keepalive')
    async def qoder_keepalive(account_id: str, request: Request):
        _require_write_header(request)
        try:
            return await qoder_manager(request).operate(account_id, 'keepalive')
        except Exception as exc:
            _raise_manager_error(exc)

    def codearts_manager():
        from codebuddy_proxy.model_routing import get_codearts_accounts
        return get_codearts_accounts(get_manager(), create=True)

    def safe_codearts_checkin(value):
        if not isinstance(value, dict):
            return None
        return {key: value[key] for key in ('status', 'message', 'checked_at', 'campaign_id', 'claimable') if key in value}

    def safe_codearts_auth(value):
        if not isinstance(value, dict):
            return None
        source = value.get('source') if value.get('source') in ('desktop', 'oauth') else None
        status = value.get('status') if value.get('status') in ('valid', 'expired', 'renewal_due', 'reauthorize', 'unavailable') else 'unavailable'
        expires_at = value.get('expires_at')
        if not isinstance(expires_at, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})', expires_at):
            expires_at = None
        reason = value.get('reason') if value.get('reason') in ('rejected', 'unconfirmed', 'connection_retry') else None
        return {'source': source, 'status': status, 'expires_at': expires_at, 'reason': reason}

    @router.get('/admin/api/codearts/accounts')
    async def codearts_list():
        try:
            data = await codearts_manager().snapshot()
            return {'accounts': [{**{k: a[k] for k in ('id', 'nickname') if k in a},
                                  'checkin': safe_codearts_checkin(a.get('checkin')),
                                  'auth': safe_codearts_auth(a.get('auth'))} for a in data['accounts']],
                    'settings': {'auto_checkin_enabled': data.get('settings', {}).get('auto_checkin_enabled') is True},
                    'active_account_id': data.get('active_account_id')}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.get('/admin/api/codearts/desktop-profiles')
    async def codearts_profiles():
        try:
            data = await codearts_manager().list_desktop_profiles()
            return {'profiles': [{k: p[k] for k in ('profile_id', 'nickname', 'usable', 'linked', 'linked_account_id') if k in p}
                                 for p in data['profiles']]}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/codearts/logins', status_code=202)
    async def codearts_login(request: Request):
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_LOGIN_BODY)
        if (set(payload) - {'account_id'} or
                ('account_id' in payload and (not isinstance(payload['account_id'], str) or not payload['account_id']))):
            raise HTTPException(400, '请求参数无效')
        try:
            job = await codearts_manager().start_login(payload.get('account_id'))
            return {key: job[key] for key in ('job_id', 'authorization_url', 'expires_in') if key in job}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/codearts/logins/{job_id}/poll')
    async def codearts_login_status(job_id: str, request: Request):
        _require_write_header(request)
        try:
            result = await codearts_manager().login_job(job_id)
            return {key: result[key] for key in ('status', 'account_id', 'message') if key in result}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.delete('/admin/api/codearts/logins/{job_id}')
    async def codearts_cancel_login(job_id: str, request: Request):
        _require_write_header(request)
        try:
            result = await codearts_manager().login_job(job_id, cancel=True)
            return {key: result[key] for key in ('status', 'account_id', 'message') if key in result}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/codearts/import-desktop')
    async def codearts_import(request: Request):
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_LOGIN_BODY)
        if (set(payload) - {'profile_id', 'account_id'} or
                not isinstance(payload.get('profile_id'), str) or not payload['profile_id'] or
                ('account_id' in payload and (not isinstance(payload['account_id'], str) or not payload['account_id']))):
            raise HTTPException(400, '请求参数无效')
        try:
            data = await codearts_manager().import_desktop(payload['profile_id'], payload.get('account_id'))
            return {'account_id': data['account_id']}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.delete('/admin/api/codearts/accounts/{account_id}')
    async def codearts_delete(account_id: str, request: Request):
        _require_write_header(request)
        try:
            await codearts_manager().delete(account_id)
            return {'ok': True}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/codearts/accounts/{account_id}/active')
    async def codearts_active(account_id: str, request: Request):
        _require_write_header(request)
        try:
            await codearts_manager().set_active(account_id)
            return {'ok': True}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.get('/admin/api/codearts/accounts/{account_id}/models')
    async def codearts_models(account_id: str, refresh: bool = False):
        try:
            from codebuddy_proxy.codearts_gateway import models_for_account
            return await models_for_account(codearts_manager(), account_id, refresh)
        except HTTPException:
            raise
        except Exception as exc:
            _raise_manager_error(exc)

    @router.get('/admin/api/codearts/accounts/{account_id}/credits')
    async def codearts_credits(account_id: str):
        try:
            from codebuddy_proxy.codearts_gateway import credits_for_account
            from codebuddy_proxy.balance_cache import balance_cache
            data = await balance_cache.get(get_manager().store.root, 'codearts', account_id,
                                           lambda: credits_for_account(codearts_manager(), account_id), refresh=True)
            return safe_dumate_credits(data)
        except HTTPException:
            raise
        except Exception as exc:
            _raise_manager_error(exc)

    @router.get('/admin/api/codearts/accounts/{account_id}/checkin-status')
    async def codearts_checkin_status(account_id: str):
        try:
            return safe_codearts_checkin(await codearts_manager().checkin_status(account_id))
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/codearts/accounts/{account_id}/checkin')
    async def codearts_checkin(account_id: str, request: Request):
        _require_write_header(request)
        try:
            return safe_codearts_checkin(await codearts_manager().checkin(account_id))
        except Exception as exc:
            _raise_manager_error(exc)

    @router.patch('/admin/api/codearts/settings')
    async def codearts_settings(request: Request):
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_SETTINGS_BODY)
        if set(payload) != {'auto_checkin_enabled'} or type(payload['auto_checkin_enabled']) is not bool:
            raise HTTPException(400, '请求参数无效')
        try:
            data = await codearts_manager().settings(payload)
            return {'auto_checkin_enabled': data.get('auto_checkin_enabled') is True}
        except Exception as exc:
            _raise_manager_error(exc)

    def dumate_manager():
        manager = get_manager()
        with manager._lock:
            result = getattr(manager, 'dumate_accounts', None)
            if result is None:
                from codebuddy_proxy.dumate_accounts import DumateAccounts
                result = DumateAccounts(manager.store.root)
                manager.dumate_accounts = result
            return result

    def safe_dumate_credits(value):
        if not isinstance(value, dict):
            return None
        keys = ('remaining', 'total', 'used', 'partial', 'unknown_count', 'checked_at')
        result = {key: value[key] for key in keys if key in value}
        packages = value.get('packages')
        if isinstance(packages, list):
            result['packages'] = [{key: item[key] for key in ('name', 'remaining', 'total', 'used', 'status', 'expire_at', 'expires_at', 'expired') if key in item}
                                  for item in packages if isinstance(item, dict)]
        return result

    def safe_dumate_checkin(value):
        if not isinstance(value, dict):
            return None
        return {key: value[key] for key in ('status', 'message', 'checked_at') if key in value}

    @router.get('/admin/api/dumate/accounts')
    async def dumate_list():
        try:
            snapshot = await dumate_manager().snapshot()
            return {'accounts': [{**{key: account[key] for key in ('id', 'nickname', 'profile_id') if key in account},
                                  'credits': safe_dumate_credits(account.get('credits')),
                                  'checkin': safe_dumate_checkin(account.get('checkin'))}
                                 for account in snapshot['accounts']],
                    'settings': {'auto_checkin_enabled': snapshot.get('settings', {}).get('auto_checkin_enabled') is True},
                    'active_account_id': snapshot.get('active_account_id')}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.get('/admin/api/dumate/desktop-profiles')
    async def dumate_profiles():
        try:
            snapshot = await dumate_manager().list_desktop_profiles()
            return {'profiles': [{key: profile[key] for key in ('profile_id', 'nickname', 'active', 'linked', 'usable') if key in profile}
                                 for profile in snapshot['profiles']]}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/dumate/logins', status_code=202)
    async def dumate_login(request: Request):
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_LOGIN_BODY)
        if (set(payload) - {'account_id'} or
                ('account_id' in payload and (not isinstance(payload['account_id'], str) or not payload['account_id']))):
            raise HTTPException(400, '请求参数无效')
        try:
            result = await dumate_manager().start_login(payload.get('account_id'))
            return {key: result[key] for key in ('job_id',) if key in result}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/dumate/logins/{job_id}/poll')
    async def dumate_login_status(job_id: str, request: Request):
        _require_write_header(request)
        try:
            result = await dumate_manager().login_job(job_id)
            return {key: result[key] for key in ('status', 'account_id', 'message') if key in result}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.delete('/admin/api/dumate/logins/{job_id}')
    async def dumate_cancel_login(job_id: str, request: Request):
        _require_write_header(request)
        try:
            result = await dumate_manager().login_job(job_id, cancel=True)
            return {key: result[key] for key in ('status', 'account_id', 'message') if key in result}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/dumate/import-desktop')
    async def dumate_import(request: Request):
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_LOGIN_BODY)
        if (set(payload) - {'profile_id', 'account_id'} or
                not isinstance(payload.get('profile_id'), str) or not payload['profile_id'] or
                ('account_id' in payload and (not isinstance(payload['account_id'], str) or not payload['account_id']))):
            raise HTTPException(400, '请求参数无效')
        try:
            result = await dumate_manager().import_desktop(payload['profile_id'], payload.get('account_id'))
            return {'account_id': result['account_id']}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.delete('/admin/api/dumate/accounts/{account_id}')
    async def dumate_delete(account_id: str, request: Request):
        _require_write_header(request)
        try:
            await dumate_manager().delete(account_id)
            return {'ok': True}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/dumate/accounts/{account_id}/active')
    async def dumate_active(account_id: str, request: Request):
        _require_write_header(request)
        try:
            await dumate_manager().set_active(account_id)
            return {'ok': True}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.get('/admin/api/dumate/accounts/{account_id}/models')
    async def dumate_models(account_id: str, refresh: bool = False):
        try:
            from codebuddy_proxy.dumate_gateway import models_for_account
            return await models_for_account(dumate_manager(), account_id, refresh)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.get('/admin/api/dumate/accounts/{account_id}/credits')
    async def dumate_credits(account_id: str):
        try:
            from codebuddy_proxy.balance_cache import balance_cache
            data = await balance_cache.get(get_manager().store.root, 'dumate', account_id,
                                           lambda: dumate_manager().credits(account_id), refresh=True)
            return safe_dumate_credits(data)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.get('/admin/api/dumate/accounts/{account_id}/checkin-status')
    async def dumate_checkin_status(account_id: str):
        try:
            return safe_dumate_checkin(await dumate_manager().checkin_status(account_id))
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/dumate/accounts/{account_id}/checkin')
    async def dumate_checkin(account_id: str, request: Request):
        _require_write_header(request)
        try:
            return safe_dumate_checkin(await dumate_manager().checkin(account_id))
        except Exception as exc:
            _raise_manager_error(exc)

    @router.patch('/admin/api/dumate/settings')
    async def dumate_settings(request: Request):
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_SETTINGS_BODY)
        if set(payload) != {'auto_checkin_enabled'} or type(payload['auto_checkin_enabled']) is not bool:
            raise HTTPException(400, '请求参数无效')
        try:
            result = await dumate_manager().settings(payload)
            return {'auto_checkin_enabled': result.get('auto_checkin_enabled') is True}
        except Exception as exc:
            _raise_manager_error(exc)

    def loomy_manager():
        manager = get_manager()
        with manager._lock:
            result = getattr(manager, 'loomy_accounts', None)
            if result is None:
                from codebuddy_proxy.loomy_accounts import LoomyAccounts
                result = LoomyAccounts(manager.store.root)
                manager.loomy_accounts = result
            return result

    @router.get('/admin/api/loomy/accounts')
    async def loomy_list():
        try:
            return await loomy_manager().snapshot()
        except Exception as exc:
            _raise_manager_error(exc)

    @router.patch('/admin/api/loomy/settings')
    async def loomy_settings(request: Request):
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_SETTINGS_BODY)
        if set(payload) != {'auto_checkin_enabled'} or type(payload['auto_checkin_enabled']) is not bool:
            raise HTTPException(400, '请求参数无效')
        try:
            return await loomy_manager().settings(payload)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/loomy/accounts/{account_id}/device-evidence')
    async def loomy_device_evidence_start(account_id: str, request: Request):
        _require_write_header(request)
        # A browser link cannot enforce isolation, even if a sandbox is installed.
        try:
            return await loomy_manager().device_evidence.start_manual(account_id)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/loomy/accounts/{account_id}/device-evidence/poll')
    async def loomy_device_evidence_poll(account_id: str, request: Request):
        _require_write_header(request)
        try:
            return await loomy_manager().device_evidence.poll(account_id)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.delete('/admin/api/loomy/accounts/{account_id}/device-evidence')
    async def loomy_device_evidence_cancel(account_id: str, request: Request):
        _require_write_header(request)
        try:
            return await loomy_manager().device_evidence.cancel(account_id)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/loomy/sms')
    async def loomy_sms(request: Request):
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_LOGIN_BODY)
        if set(payload) - {'phone', 'account_id'} or not isinstance(payload.get('phone'), str) or ('account_id' in payload and (not isinstance(payload['account_id'], str) or not payload['account_id'])):
            raise HTTPException(400, '请求参数无效')
        try:
            return await loomy_manager().send_sms(payload['phone'], payload.get('account_id'))
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/loomy/sms/verify')
    async def loomy_sms_verify(request: Request):
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_LOGIN_BODY)
        if set(payload) != {'job_id'} or not isinstance(payload['job_id'], str):
            raise HTTPException(400, '请求参数无效')
        try:
            return await loomy_manager().verify_sms(payload['job_id'])
        except Exception as exc:
            _raise_manager_error(exc)

    @router.delete('/admin/api/loomy/sms/{job_id}')
    async def loomy_sms_cancel(job_id: str, request: Request):
        _require_write_header(request)
        try:
            return await loomy_manager().cancel_sms(job_id)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/loomy/login')
    async def loomy_login(request: Request):
        _require_write_header(request)
        payload = await _read_json_object(request, _MAX_LOGIN_BODY)
        if set(payload) != {'job_id', 'code'} or not all(isinstance(payload[k], str) and payload[k] for k in ('job_id', 'code')):
            raise HTTPException(400, '请求参数无效')
        try:
            return await loomy_manager().login(payload['job_id'], payload['code'])
        except Exception as exc:
            _raise_manager_error(exc)

    @router.delete('/admin/api/loomy/accounts/{account_id}')
    async def loomy_delete(account_id: str, request: Request):
        _require_write_header(request)
        try:
            await loomy_manager().delete(account_id)
            return {'ok': True}
        except Exception as exc:
            _raise_manager_error(exc)

    @router.get('/admin/api/loomy/accounts/{account_id}/checkin-status')
    async def loomy_status(account_id: str):
        try:
            return await loomy_manager().checkin_status(account_id)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.get('/admin/api/loomy/accounts/{account_id}/credits')
    async def loomy_credits(account_id: str):
        try:
            from codebuddy_proxy.balance_cache import balance_cache
            return await balance_cache.get(get_manager().store.root, 'loomy', account_id,
                                           lambda: loomy_manager().credits(account_id), refresh=True)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/loomy/accounts/{account_id}/checkin')
    async def loomy_checkin(account_id: str, request: Request):
        _require_write_header(request)
        try:
            return await loomy_manager().checkin(account_id)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.get('/admin/api/loomy/accounts/{account_id}/reward-verification')
    async def loomy_reward_challenge(account_id: str):
        try:
            return await loomy_manager().reward_challenge(account_id)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.post('/admin/api/loomy/accounts/{account_id}/reward-verification')
    async def loomy_reward_verify(account_id: str, request: Request):
        _require_write_header(request)
        payload = await _read_json_object(request, 20000)
        try:
            return await loomy_manager().verify_reward(account_id, payload)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.delete('/admin/api/loomy/accounts/{account_id}/reward-verification')
    async def loomy_reward_cancel(account_id: str, request: Request):
        _require_write_header(request)
        try:
            return await loomy_manager().cancel_reward(account_id)
        except Exception as exc:
            _raise_manager_error(exc)

    @router.api_route(
        "/admin/{unmatched_path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
        include_in_schema=False,
    )
    async def unknown_admin_path() -> Response:
        return JSONResponse({"detail": "未找到管理接口"}, status_code=404)

    return router
