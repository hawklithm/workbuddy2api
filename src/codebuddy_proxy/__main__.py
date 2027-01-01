"""Local OpenAI/Responses/Anthropic compatible proxy for CodeBuddy.

High-performance async implementation with FastAPI + httpx.

Features:
- High concurrency: 1000+ concurrent requests
- Low memory footprint: ~5KB per request
- Robust timeout handling with async iterators

Usage with uv:
    uv run --with workbuddy2api python -m codebuddy_proxy
    uv run --with workbuddy2api python -m codebuddy_proxy --desensitize
    uv run --with workbuddy2api python -m codebuddy_proxy --host 0.0.0.0 --port 8787
"""

import argparse
import asyncio
import copy
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from functools import partial
import hashlib
import importlib.resources
import json
import logging
import logging.handlers
import os
import pathlib
import platform
import re
import sys
import time
import uuid
from contextlib import AsyncExitStack
from typing import Any, Optional

import httpx
from fastapi import FastAPI, Request, HTTPException
from codebuddy_proxy.tool_pairing import ToolPairingError
from fastapi.responses import JSONResponse, StreamingResponse
import uvicorn
from codebuddy_proxy.dsml_parser import DSMLStreamBuffer

from codebuddy_proxy.backend_profile import (
    BackendProfile,
    ResolvedBackend,
    DOMESTIC_PROFILE,
    resolve_backend,
    resolve_backend_from_args,
)
from codebuddy_proxy.codebuddy_client_demo import CodeBuddyClient, CodeBuddyError, _load_json_bytes
from codebuddy_proxy.workbuddy_checkin import create_legacy_router
from codebuddy_proxy.upstream_request import ChatRequestPreparer
from codebuddy_proxy.upstream_timeouts import upstream_timeout, timed_lines, StreamLimitTimeout
from codebuddy_proxy.session_context import SessionContext, SESSION_ID_HEADERS
from codebuddy_proxy.prompt_rewrite import PromptRewriter, should_degrade
from codebuddy_proxy.reasoning import ReasoningNormalizer
from codebuddy_proxy.protocol_response import format_nonstream_response
from codebuddy_proxy.process_diagnostics import ProcessDiagnostics
from codebuddy_proxy.admin_api import create_admin_router
from codebuddy_proxy.workbuddy_catalog import WorkBuddyCatalog, TTL_SECONDS as MODEL_CATALOG_TTL
from codebuddy_proxy import traffic
from codebuddy_proxy.workbuddy_effort import resolve_flash_effort
from codebuddy_proxy.routing_diagnostics import RouteTrace, current_trace, trace_fields, session_hash, error_fields, safe_text, log_fields

# 尝试导入高级功能模块（可选）
try:
    from codebuddy_proxy.desensitize import desensitize_body
    HAS_DESENSITIZE = True
except ImportError:
    HAS_DESENSITIZE = False
    def desensitize_body(body, **kwargs):
        return body

try:
    from codebuddy_proxy.responses_projection import project_responses_chat_body
    HAS_PROJECTION = True
except ImportError:
    HAS_PROJECTION = False
    def project_responses_chat_body(body):
        return body, {}

# 导入协议转换器
try:
    from codebuddy_proxy.responses_adapter import responses_request_to_chat, ResponsesStreamConverter, ResponsesContextError, ToolTranslationError
    HAS_RESPONSES_ADAPTER = True
except ImportError:
    HAS_RESPONSES_ADAPTER = False
    def responses_request_to_chat(body): 
        raise RuntimeError("responses_adapter not available - cannot convert /v1/responses requests")
    ResponsesStreamConverter = None

try:
    from codebuddy_proxy.anthropic_adapter import anthropic_to_chat, AnthropicStreamConverter
    HAS_ANTHROPIC_ADAPTER = True
except ImportError:
    HAS_ANTHROPIC_ADAPTER = False
    def anthropic_to_chat(body): 
        raise RuntimeError("anthropic_adapter not available - cannot convert /v1/messages requests")
    AnthropicStreamConverter = None



# ============================================================================
# 日志配置
# ============================================================================

class ObservedTimedRotatingFileHandler(logging.handlers.TimedRotatingFileHandler):
    """Rotate at midnight or by size, preserving multiple files for each day."""

    def __init__(self, *args, max_bytes=50 * 1024 * 1024, **kwargs):
        self.max_bytes = max_bytes
        super().__init__(*args, **kwargs)
        # Python 3.12 uses a full suffix match; recognize old and new names.
        self.extMatch = re.compile(r'^\d{4}-\d{2}-\d{2}(?:\.\d{20})?$')

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        if super().shouldRollover(record):
            return True
        if self.max_bytes <= 0:
            return False
        if self.stream is None:
            self.stream = self._open()
        self.stream.seek(0, os.SEEK_END)
        size = self.stream.tell()
        data = (self.format(record) + self.terminator).encode(self.encoding or 'utf-8', errors=self.errors or 'strict')
        return size > 0 and size + len(data) > self.max_bytes

    def rotation_filename(self, default_name: str) -> str:
        # Timestamp suffixes keep same-day archives ordered and prevent overwrites.
        suffix = time.time_ns()
        candidate = f'{default_name}.{suffix:020d}'
        while os.path.exists(candidate):
            suffix += 1
            candidate = f'{default_name}.{suffix:020d}'
        return candidate

    def handleError(self, record: logging.LogRecord) -> None:
        monitor = globals().get("process_diagnostics")
        exc = sys.exc_info()[1]
        if monitor is not None and exc is not None:
            monitor.log_failure("file_logger", exc)
        super().handleError(record)


def setup_logging(log_dir: pathlib.Path) -> logging.Logger:
    """按天或大小滚动，保留 30 个备份文件。"""
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "proxy.log"
    
    logger = logging.getLogger("codebuddy_proxy")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.handlers.clear()
    
    handler = ObservedTimedRotatingFileHandler(
        log_file, when='midnight', interval=1, backupCount=30, encoding='utf-8'
    )
    handler.suffix = "%Y-%m-%d"
    formatter = logging.Formatter(
        '%(asctime)s [%(levelname)s] %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    
    return logger


def setup_json_logging(log_file: pathlib.Path) -> logging.Logger:
    """按天或大小滚动，保留 30 个备份文件。"""
    logger = logging.getLogger("codebuddy_proxy.jsonl")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.handlers.clear()

    handler = ObservedTimedRotatingFileHandler(
        log_file, when="midnight", interval=1, backupCount=30, encoding="utf-8"
    )
    handler.suffix = "%Y-%m-%d"
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)

    return logger


def now_s() -> int:
    return int(time.time())


APP_VERSION = "2.0.9"


def get_runtime_info() -> dict[str, str]:
    """Use the same release identifier for logs, OpenAPI and source checkouts."""
    return {
        "app_version": APP_VERSION,
        "system_version": platform.platform(),
        "python_version": platform.python_version(),
        "machine": platform.machine(),
    }


# ============================================================================
# 全局状态管理
# ============================================================================

class ProxyState:
    """管理 proxy 的全局状态：认证、日志、配置。"""
    
    def __init__(
        self,
        client: CodeBuddyClient,
        mock_dir: pathlib.Path | None,
        log_file: pathlib.Path | None,
        enable_desensitize: bool = False,
        enable_optimize_context: bool = False,
        verbose_llm: bool = False,
        logger: logging.Logger | None = None,
        json_logger: logging.Logger | None = None,
        account_manager=None,
        prompt_rewriter=None,
        model_efforts=None,
        model_catalog=None,
    ):
        self._client = client
        self.account_manager = account_manager
        self.account_runtime = account_manager
        self.managed_auth = account_manager is not None
        self.mock_dir = mock_dir
        self.log_file = log_file
        self.enable_desensitize = enable_desensitize
        self.prompt_rewriter = prompt_rewriter or PromptRewriter()
        self.model_efforts = model_efforts or {}
        cache_root = getattr(getattr(account_manager, "store", None), "root", None)
        self.model_catalog = model_catalog or WorkBuddyCatalog(
            pathlib.Path(cache_root) / "model-catalog" if cache_root else pathlib.Path.home() / ".workbuddy2api" / "model-catalog",
            static=mock_dir is not None,
        )
        self.enable_optimize_context = enable_optimize_context
        self.verbose_llm = verbose_llm
        self.logger = logger
        self.json_logger = json_logger
        self.runtime_info = get_runtime_info()
        self.started_at = time.time()
        checkins = getattr(account_manager, "checkins", None)
        if checkins is not None:
            checkins.configure_logging(self.log_checkin)
        travel = getattr(account_manager, "travel", None)
        if travel is not None:
            travel.configure_logging(self.log_checkin)

    def log_checkin(self, event: str, **fields) -> None:
        """Send safe check-in events to existing files and the process console."""
        self.write_log(event, **fields)
        summary = json.dumps(log_fields(fields), ensure_ascii=False)
        if self.logger is not None:
            self.logger.info("%s: %s", event, summary)
        try:
            print(f"[Checkin] {event} {summary}", flush=True)
        except (OSError, UnicodeError):
            pass

    @property
    def client(self):
        if self.account_manager is not None:
            return self.account_manager.client or self._client
        return self._client

    @client.setter
    def client(self, value):
        self._client = value

    def for_request(self):
        """Pin the account before any await, including refresh and billing retries."""
        snapshot = copy.copy(self)
        snapshot._client = self.client
        snapshot.account_manager = None
        return snapshot
    
    def ensure_auth(self) -> None:
        """确保已认证；认证失败（token 过期/网络错误/登录未完成）返回结构化 401 而非 500。"""
        if self.mock_dir is not None:
            return
        try:
            if self.managed_auth:
                from codebuddy_proxy.workbuddy_auth import ensure
                ensure(self.client)
            else:
                self.client.ensure_authenticated()
        except HTTPException:
            raise  # 已是结构化异常，原样透传（如 503 proxy not initialized）
        except Exception as exc:
            raise HTTPException(
                status_code=401,
                detail={
                    "error": {
                        "message": "认证失败：请在 /admin 关联或切换账号，或重新登录（--login）",
                        "type": "authentication_error",
                        "details": type(exc).__name__ if self.managed_auth else str(exc)[:200],
                    }
                },
            )
    
    def write_log(self, event: str, **kwargs) -> None:
        if self.json_logger is None:
            return
        try:
            record = {
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "event": event,
                **self.runtime_info,
                **trace_fields(),
                **kwargs,
            }
            self.json_logger.info(json.dumps(log_fields(record), ensure_ascii=False))
        except Exception as exc:
            monitor = globals().get("process_diagnostics")
            if monitor is not None:
                monitor.log_failure("jsonl_write", exc)
    
    def write_body_log(self, event: str, body: bytes, **kwargs) -> None:
        """Correlate payloads without retaining full SSE data or split credentials."""
        if self.json_logger is None:
            return
        try:
            record = {
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "event": event,
                **self.runtime_info,
                "body_bytes": len(body),
                "body_sha256": hashlib.sha256(body).hexdigest()[:16],
                **kwargs
            }
            self.json_logger.info(json.dumps(log_fields(record), ensure_ascii=False))
        except Exception as exc:
            monitor = globals().get("process_diagnostics")
            if monitor is not None:
                monitor.log_failure("jsonl_body_write", exc)


# ============================================================================
# FastAPI 应用
# ============================================================================

app = FastAPI(title="CodeBuddy Proxy (FastAPI)", version=APP_VERSION)

# 全局状态（在 main() 中初始化）
proxy_state: ProxyState | None = None
process_diagnostics: ProcessDiagnostics | None = None
_request_state: ContextVar[Any] = ContextVar("account_request_state", default=None)


@app.middleware("http")
async def pin_account_at_request_entry(request: Request, call_next):
    # Capture before body parsing or other awaits. Each downstream task also
    # inherits this context, including streaming responses.
    if proxy_state is None or not request.url.path.startswith("/v1/"):
        return await call_next(request)
    state = proxy_state.for_request() if isinstance(proxy_state, ProxyState) else copy.copy(proxy_state)
    state.dsh_purpose = request.headers.get('x-deepseek-harness-purpose')
    state.dsh_loop_retry = request.headers.get('x-deepseek-harness-loop-retry')
    state.inbound_headers = {key: value for key, value in request.headers.items()
                             if key.lower() in SESSION_ID_HEADERS or key.lower() in ('x-run-id', 'x-loomy-turn-id')}
    token = _request_state.set(state)
    try:
        return await call_next(request)
    finally:
        _request_state.reset(token)


@app.middleware('http')
async def trace_routed_request(request: Request, call_next):
    if request.method != 'POST' or request.url.path not in (
        '/v1/chat/completions', '/v1/responses', '/v1/messages',
        '/trae/v1/chat/completions', '/trae-global/v1/chat/completions', '/loomy/v1/chat/completions',
    ):
        return await call_next(request)
    trace = RouteTrace(getattr(proxy_state, 'write_log', None), method=request.method,
                       path=request.url.path, session_hash=session_hash({}, request.headers))
    token = current_trace.set(trace)
    try:
        return await call_next(request)
    finally:
        current_trace.reset(token)


async def install_process_asyncio_diagnostics() -> None:
    """Capture unhandled background task errors in the active Uvicorn loop."""
    if process_diagnostics is not None:
        process_diagnostics.install_asyncio(asyncio.get_running_loop())
        process_diagnostics.install_signal_observers()


app.router.add_event_handler("startup", install_process_asyncio_diagnostics)


async def start_account_checkin() -> None:
    if isinstance(proxy_state, ProxyState) and proxy_state.account_manager is not None:
        await proxy_state.account_manager.checkins.start()
        travel = getattr(proxy_state.account_manager, "travel", None)
        if travel is not None:
            await travel.start()
        try:
            from codebuddy_proxy.trae_accounts import TraeAccounts
            manager = proxy_state.account_manager
            if getattr(manager, "trae_accounts", None) is None:
                manager.trae_accounts = TraeAccounts(manager.store.root)
            configure = getattr(manager.trae_accounts, "configure_logging", None)
            if callable(configure):
                configure(proxy_state.log_checkin)
            await manager.trae_accounts.start()
        except Exception as exc:
            try:
                from daily_checkin.trae_diagnostics import safe_error_fields
                proxy_state.log_checkin("trae_checkin_failure", brand="trae_cn", stage="host_start",
                                        reason="startup", **safe_error_fields(exc))
            except Exception:
                pass
            logging.getLogger(__name__).warning("Trae account automation could not start")
        # 1. 独立初始化，国际账号目录异常不能中断国内自动签到。
        try:
            from codebuddy_proxy.trae_official import GlobalAccounts
            manager = proxy_state.account_manager
            if getattr(manager, "trae_global_accounts", None) is None and hasattr(manager, "store"):
                manager.trae_global_accounts = GlobalAccounts(manager.store.root)
        except Exception as exc:
            logging.getLogger(__name__).warning("Trae Global init failed type=%s", type(exc).__name__)


app.router.add_event_handler("startup", start_account_checkin)

# Trae automation is opt-in because its local login is independent of WorkBuddy.
_trae_checkin_service = None


async def start_trae_checkin() -> None:
    global _trae_checkin_service
    native = os.environ.get("DAILYCHECKIN_TRAE_NATIVE") == "1"
    creds = os.environ.get("DAILYCHECKIN_TRAE_CREDS") or None
    if not native and not creds:
        return
    try:
        from daily_checkin.trae_scheduler import create_service
        service = await asyncio.to_thread(
            create_service, native=native, creds=creds,
            device_id_source=os.environ.get("DAILYCHECKIN_TRAE_DEVICE_ID_SOURCE", "get-device-id"))
        if isinstance(proxy_state, ProxyState):
            service.configure_logging(proxy_state.log_checkin)
        await service.start()
        _trae_checkin_service = service
    except Exception:
        logging.getLogger(__name__).warning(
            "Trae automatic check-in could not start; check the configured account and device source")


async def close_trae_checkin() -> None:
    global _trae_checkin_service
    service, _trae_checkin_service = _trae_checkin_service, None
    if service is not None:
        await service.close()


app.router.add_event_handler("startup", start_trae_checkin)
app.router.add_event_handler("shutdown", close_trae_checkin)


async def start_qoder_services():
    if not isinstance(proxy_state, ProxyState) or proxy_state.account_manager is None:
        return
    from codebuddy_proxy.model_routing import get_qoder_accounts
    for region in ('cn', 'global'):
        accounts = get_qoder_accounts(proxy_state.account_manager, region)
        accounts.configure_logging(proxy_state.log_checkin)
        await accounts.start()


async def close_qoder_services():
    if not isinstance(proxy_state, ProxyState) or proxy_state.account_manager is None:
        return
    for attr in ('qoder_accounts', 'qoder_global_accounts'):
        accounts = getattr(proxy_state.account_manager, attr, None)
        if accounts is not None:
            await accounts.close()


app.router.add_event_handler('startup', start_qoder_services)
app.router.add_event_handler('shutdown', close_qoder_services)


async def start_dumate_services():
    if not isinstance(proxy_state, ProxyState) or proxy_state.account_manager is None:
        return
    from codebuddy_proxy.model_routing import get_dumate_accounts
    accounts = get_dumate_accounts(proxy_state.account_manager, create=True)
    accounts.configure_logging(proxy_state.log_checkin)
    await accounts.start()


async def close_dumate_services():
    if not isinstance(proxy_state, ProxyState) or proxy_state.account_manager is None:
        return
    accounts = getattr(proxy_state.account_manager, 'dumate_accounts', None)
    if accounts is not None:
        await accounts.close()


app.router.add_event_handler('startup', start_dumate_services)
app.router.add_event_handler('shutdown', close_dumate_services)


async def start_loomy_services():
    if not isinstance(proxy_state, ProxyState) or proxy_state.account_manager is None:
        return
    from codebuddy_proxy.model_routing import get_loomy_accounts
    accounts = get_loomy_accounts(proxy_state.account_manager, create=True)
    accounts.configure_logging(proxy_state.log_checkin)
    await accounts.start()


async def close_loomy_services():
    if not isinstance(proxy_state, ProxyState) or proxy_state.account_manager is None:
        return
    accounts = getattr(proxy_state.account_manager, 'loomy_accounts', None)
    if accounts is not None:
        await accounts.close()


app.router.add_event_handler('startup', start_loomy_services)
app.router.add_event_handler('shutdown', close_loomy_services)


async def start_codearts_services():
    if not isinstance(proxy_state, ProxyState) or proxy_state.account_manager is None:
        return
    from codebuddy_proxy.model_routing import get_codearts_accounts
    accounts = get_codearts_accounts(proxy_state.account_manager, create=True)
    accounts.configure_logging(proxy_state.log_checkin)
    await accounts.start()


async def close_codearts_services():
    if not isinstance(proxy_state, ProxyState) or proxy_state.account_manager is None:
        return
    accounts = getattr(proxy_state.account_manager, 'codearts_accounts', None)
    if accounts is not None:
        await accounts.close()


app.router.add_event_handler('startup', start_codearts_services)
app.router.add_event_handler('shutdown', close_codearts_services)


async def close_account_manager() -> None:
    if isinstance(proxy_state, ProxyState) and proxy_state.account_manager is not None:
        trae_accounts = getattr(proxy_state.account_manager, "trae_accounts", None)
        if trae_accounts is not None:
            await trae_accounts.close()
        global_accounts = getattr(proxy_state.account_manager, "trae_global_accounts", None)
        if global_accounts is not None:
            await global_accounts.close()
        travel = getattr(proxy_state.account_manager, "travel", None)
        if travel is not None:
            await travel.close()
        await proxy_state.account_manager.checkins.close()
        proxy_state.account_manager.close()


app.router.add_event_handler("shutdown", close_account_manager)


def get_state() -> ProxyState:
    if proxy_state is None:
        raise HTTPException(status_code=503, detail={"error": {"message": "proxy not initialized", "type": "internal_error"}})
    return proxy_state


def get_request_state():
    pinned = _request_state.get()
    if pinned is not None:
        return pinned
    state = get_state()
    return state.for_request() if isinstance(state, ProxyState) else state


def get_account_manager():
    manager = getattr(get_state(), "account_manager", None)
    if manager is None:
        raise HTTPException(status_code=503, detail="Account management is unavailable in this mode")
    return manager


app.include_router(create_admin_router(get_account_manager, event_logger=lambda event, **fields: get_state().write_log(event, **fields)))


# ============================================================================
# 辅助函数
# ============================================================================

def body_summary(body: dict[str, Any]) -> dict[str, Any]:
    messages = body.get("messages") or []
    message_summary = []
    for item in messages:
        if not isinstance(item, dict):
            continue
        content = item.get("content", "")
        if isinstance(content, str):
            content_length = len(content)
            content_type = "text"
        elif isinstance(content, list):
            content_length = sum(
                len(str(part.get("text", ""))) for part in content if isinstance(part, dict)
            )
            content_type = "parts"
        else:
            content_length = 0
            content_type = type(content).__name__
        message_summary.append({
            "role": item.get("role"),
            "content_type": content_type,
            "content_length": content_length,
        })
    return {
        "model": body.get("model"),
        "stream": bool(body.get("stream")),
        "message_count": len(messages),
        "messages": message_summary,
        "tool_count": len(body.get("tools") or []),
    }


# 安全词检测统一关键词（中英混合）
_SAFETY_KEYWORDS = ("sensitive", "cannot respond", "敏感内容", "无法响应", "unable to")

def is_policy_blocked(text: str) -> bool:
    """检测文本是否包含安全策略拦截标记"""
    return any(marker in text.lower() for marker in _SAFETY_KEYWORDS)


def text_summary(value: str) -> dict[str, Any]:
    return {
        "content_length": len(value),
        "content_sha256": hashlib.sha256(value.encode("utf-8")).hexdigest()[:16],
        "safety_message_detected": is_policy_blocked(value),
    }


def diagnostic(event: str, **kwargs) -> None:
    """输出诊断日志到 logger。"""
    state = get_state()
    if state.logger:
        state.logger.info(f"{event}: {json.dumps(log_fields(kwargs), ensure_ascii=False)}")



# ============================================================================
# 远程配置缓存
# ============================================================================

class RemoteConfigCache:
    """远程配置缓存（带 TTL）- 匹配 VS Code 插件的逻辑"""

    def __init__(
        self,
        client: CodeBuddyClient | str | None = None,
        ttl: int = 300,
        *,
        url: str | None = None,
    ):
        # ``url=`` and a positional string were accepted by older callers.
        # Convert them once to a client, while all actual requests below use
        # the proxy state's resolved client so the base URL cannot diverge.
        if url is not None:
            if client is not None:
                raise TypeError("RemoteConfigCache 不能同时指定 client 和 url")
            client = url
        if isinstance(client, str):
            client = CodeBuddyClient(endpoint=client)
        self.client = client or CodeBuddyClient()
        self.ttl = ttl
        self._cache: Optional[dict[str, Any]] = None
        self._last_fetch: float = 0
    
    async def get_config(self) -> dict[str, Any]:
        """获取配置（带缓存）
        
        匹配插件逻辑:
        - 如果没有 enterpriseId，返回空配置
        - 端点: /console/enterprises/{enterpriseId}/config/models
        - 响应格式: { data: { data: [...models] } }
        - 超时: 5 秒
        - 失败返回空配置（不抛出异常）
        """
        now = time.time()
        
        # 缓存有效
        if self._cache and (now - self._last_fetch) < self.ttl:
            age = now - self._last_fetch
            diagnostic("remote_config_cache_hit", age_seconds=age, ttl=self.ttl)
            return self._cache
        
        # 获取远程配置
        state = get_state()
        
        # 检查是否有 enterpriseId（匹配插件逻辑）
        session = state.client.session
        account = session.get("account", {})
        enterprise_id = account.get("enterpriseId")
        
        if not enterprise_id:
            # 个人版用户：返回空配置（匹配插件的 if (!enterpriseId) return []）
            diagnostic("remote_config_skipped", reason="no enterprise id", account_type=account.get("type", "unknown"))
            return {}
        
        # 企业版用户：调用动态 API
        try:
            # 构造 URL（匹配插件逻辑）
            path = state.client.enterprise_models_path(str(enterprise_id))
            full_url = state.client.build_url(path)
            
            diagnostic("remote_config_fetch_attempt", url=full_url, enterprise_id=enterprise_id)
            
            # 构造请求头（包含认证信息）
            headers = state.client.auth_headers()
            headers["User-Agent"] = "Mozilla/5.0 (compatible; Genie-IDE/1.0)"
            headers["Accept"] = "application/json"
            
            # 发起请求（超时 5 秒，匹配插件）
            async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, read=5.0)) as client:
                resp = await client.get(full_url, headers=headers)
                
                if resp.status_code == 200:
                    # 解析响应（匹配插件：response.data.data）
                    response_data = resp.json()
                    
                    # 提取模型列表
                    models = []
                    if isinstance(response_data, dict):
                        # 尝试 response.data.data 结构
                        data_field = response_data.get("data")
                        if isinstance(data_field, dict):
                            models = data_field.get("data", [])
                        elif isinstance(data_field, list):
                            models = data_field
                    
                    # 标记模型类型（匹配插件逻辑）
                    if models:
                        models = [
                            {
                                **model,
                                "modelType": "enterprise" if (model.get("id") or "").startswith("custom:") else "built-in"
                            }
                            for model in models
                        ]
                    
                    config = {"models": models}
                    self._cache = config
                    self._last_fetch = now
                    
                    diagnostic(
                        "remote_config_fetch_success",
                        url=full_url,
                        models_count=len(models),
                        enterprise_id=enterprise_id
                    )
                    return config
                
                else:
                    diagnostic("remote_config_fetch_failed", url=full_url, status_code=resp.status_code)
                    return {}
        
        except Exception as e:
            # 匹配插件逻辑：捕获异常后返回空数组
            diagnostic("remote_config_fetch_error", url=full_url, error=str(e))
            return {}


# 全局实例（在 main() 中初始化）
remote_config_cache: Optional[RemoteConfigCache] = None


def build_model_list_static() -> list[dict[str, Any]]:
    """构建静态模型列表（兜底配置）"""
    # 从 CodeBuddy 扩展 product.json 提取的真实模型列表（2026-07-13 版本）
    # 共 25 个模型，涵盖 DeepSeek、GLM、Kimi、Hunyuan、Claude 等
    return [
        # 默认模型
        {"id": "default", "name": "Default", "vendor": "codebuddy", "max_input": 168000, "max_output": 32000, "tool_call": True, "images": False},
        
        # GLM 系列
        {"id": "glm-4.7", "name": "GLM-4.7", "vendor": "zhipu", "max_input": 200000, "max_output": 48000, "tool_call": True, "images": False, "reasoning": True, "desc": "GLM-4.7 model, Well-rounded model for everyday use"},
        {"id": "glm-4.6", "name": "GLM-4.6", "vendor": "zhipu", "max_input": 168000, "max_output": 32000, "tool_call": True, "images": False, "desc": "Advanced language model with strong reasoning capabilities"},
        
        # DeepSeek 系列
        {"id": "deepseek-v3-2-volc", "name": "DeepSeek-V3.2", "vendor": "deepseek", "max_input": 96000, "max_output": 32000, "tool_call": True, "images": False, "reasoning": True, "desc": "DeepSeek-V3.2, good for daily use"},
        {"id": "deepseek-v3-1-volc", "name": "DeepSeek-V3-1-Terminus", "vendor": "deepseek", "max_input": 96000, "max_output": 32000, "tool_call": True, "images": False, "desc": "DeepSeek's flagship model, good for planning, debugging, coding, and more"},
        {"id": "deepseek-v3-1-lkeap", "name": "DeepSeek-V3-1", "vendor": "deepseek", "max_input": 96000, "max_output": 32000, "tool_call": True, "images": False, "desc": "DeepSeek's flagship model. Good for planning, debugging, coding, and more"},
        {"id": "deepseek-v3-1", "name": "DeepSeek-V3.1", "vendor": "deepseek", "max_input": 96000, "max_output": 32000, "tool_call": True, "images": False, "desc": "DeepSeek's flagship model. Good for planning, debugging, coding, and more"},
        {"id": "deepseek-v3-0324-lkeap", "name": "DeepSeek-V3-0324", "vendor": "deepseek", "max_input": 112000, "max_output": 16000, "tool_call": True, "images": False, "desc": "DeepSeek's flagship model, good for planning, debugging, coding, and more"},
        {"id": "deepseek-r1-0528-lkeap", "name": "DeepSeek-R1-0528", "vendor": "deepseek", "max_input": 96000, "max_output": 16000, "tool_call": True, "images": False, "desc": "Open-source reasoning model from DeepSeek, optimised for logic & math"},
        
        # Kimi 系列
        {"id": "kimi-k2-instruct-taiji", "name": "Kimi-K2", "vendor": "moonshot", "max_input": 31000, "max_output": 8192, "tool_call": True, "images": False},
        
        # Hunyuan (混元) 系列 - 对话模型
        {"id": "completion-gf", "name": "completion-gf", "vendor": "tencent", "max_input": 200000, "max_output": 8192, "tool_call": True, "images": False},
        {"id": "hunyuan-chat", "name": "Hunyuan-Turbos", "vendor": "tencent", "max_input": 200000, "max_output": 8192, "tool_call": True, "images": False, "desc": "Tencent's lightweight, fast general-purpose model"},
        {"id": "hunyuan-2.0-instruct", "name": "Hunyuan-2.0-Instruct", "vendor": "tencent", "max_input": 128000, "max_output": 16000, "tool_call": True, "images": False, "reasoning": True},
        
        # Claude 系列
        {"id": "default-1.1", "name": "Claude-3.7-Sonnet", "vendor": "anthropic", "max_input": None, "max_output": 8192, "tool_call": True, "images": True},
        {"id": "default-1.2", "name": "Claude-4.0-Sonnet", "vendor": "anthropic", "max_input": 200000, "max_output": 24000, "tool_call": True, "images": True, "desc": "Great for daily use. Good at most things"},
        
        # Hunyuan 视觉模型
        {"id": "hunyuan-turbos-vision", "name": "hunyuan-turbos-vision", "vendor": "tencent", "max_input": 16000, "max_output": 16000, "tool_call": True, "images": True},
        {"id": "hunyuan-t1-vision", "name": "hunyuan-turbos-vision", "vendor": "tencent", "max_input": 16000, "max_output": 24000, "tool_call": True, "images": True},
        
        # 补全模型（仅用于代码补全，不适合对话）
        {"id": "hunyuan-3b", "name": "hunyuan-3b", "vendor": "tencent", "max_input": None, "max_output": 256, "tool_call": False, "images": False},
        {"id": "hunyuan-7b-dense", "name": "hunyuan-7b", "vendor": "tencent", "max_input": None, "max_output": 256, "tool_call": False, "images": False},
        {"id": "codewise-7b-021", "name": "codewise-7b-021", "vendor": "anthropic", "max_input": None, "max_output": 256, "tool_call": False, "images": False},
        {"id": "codewise-completions", "name": "codewise-completions", "vendor": "anthropic", "max_input": None, "max_output": 256, "tool_call": False, "images": False},
        {"id": "deepseek-r1-0528", "name": "deepseek-r1", "vendor": "tencent", "max_input": None, "max_output": 256, "tool_call": False, "images": False},
        {"id": "deepseek-v3-0324-taco-completion", "name": "deepseek-v3-0324", "vendor": "tencent", "max_input": None, "max_output": 256, "tool_call": False, "images": False},
        {"id": "deepseek-v3-0324", "name": "deepseek-v3", "vendor": "tencent", "max_input": None, "max_output": 8192, "tool_call": False, "images": False},
        {"id": "codewise-navi-v1-2-taco", "name": "codewise-navi-v1-2-taco", "vendor": "tencent", "max_input": None, "max_output": 256, "tool_call": False, "images": False},
    ]



def _profile_for_models(
    backend: BackendProfile | ResolvedBackend | None = None,
) -> BackendProfile:
    if isinstance(backend, ResolvedBackend):
        return backend.profile
    if isinstance(backend, BackendProfile):
        return backend
    if proxy_state is not None:
        return proxy_state.client.profile
    return DOMESTIC_PROFILE


def _local_diagnostic(event: str, **kwargs: Any) -> None:
    """Emit diagnostics when the app is initialized, but stay unit-testable."""

    if proxy_state is not None and proxy_state.logger:
        diagnostic(event, **kwargs)


def load_models_from_local_config(
    backend: BackendProfile | ResolvedBackend | None = None,
) -> list[dict[str, Any]]:
    """Load and normalize the selected profile's package model resource.

    A missing or malformed resource is an error.  In particular, global mode
    must never silently expose the domestic model catalog.
    """

    profile = _profile_for_models(backend)
    resource_name = profile.models_resource
    try:
        resource = importlib.resources.files("codebuddy_proxy").joinpath(resource_name)
        with resource.open("r", encoding="utf-8") as stream:
            config_data = json.load(stream)
        models = config_data.get("models", [])
        if not isinstance(models, list):
            raise ValueError("models 字段必须是数组")
        normalized_models = [normalize_model_format(model) for model in models]
    except Exception as exc:
        _local_diagnostic(
            "local_config_error",
            backend=profile.key,
            resource=resource_name,
            error=safe_text(str(exc), 1000),
        )
        raise CodeBuddyError(
            f"无法加载 backend={profile.key} 的模型资源 {resource_name}: {exc}"
        ) from exc

    _local_diagnostic(
        "local_config_loaded",
        backend=profile.key,
        resource=resource_name,
        models_count=len(normalized_models),
    )
    return normalized_models


def normalize_model_format(remote_model: dict[str, Any]) -> dict[str, Any]:
    """规范化模型格式为 Codex 兼容的内部格式"""
    model_id = remote_model.get("id", "unknown")
    name = remote_model.get("name", model_id)
    vendor = remote_model.get("vendor", "unknown")
    
    # 提取 token 限制（支持多种字段名）
    max_input = (
        remote_model.get("max_input") or 
        remote_model.get("maxInputTokens") or
        remote_model.get("context_window")
    )
    max_output = (
        remote_model.get("max_output") or 
        remote_model.get("maxOutputTokens") or
        remote_model.get("max_context_window")
    )
    
    # 提取能力标志
    tool_call = (
        remote_model.get("tool_call", False) or 
        remote_model.get("supportsToolCall", False) or
        remote_model.get("supportsTools", False) or
        remote_model.get("supports_parallel_tool_calls", False)
    )
    images = (
        remote_model.get("images", False) or 
        remote_model.get("supportsImages", False)
    )
    reasoning = (
        remote_model.get("reasoning", False) or
        remote_model.get("supportsReasoning", False)
    )
    
    # 提取描述（支持中英文）
    description = (
        remote_model.get("descriptionZh") or 
        remote_model.get("descriptionEn") or
        remote_model.get("description") or 
        remote_model.get("desc")
    )
    
    reasoning_config = remote_model.get("reasoning")
    reasoning_config = reasoning_config if isinstance(reasoning_config, dict) else {}
    levels = reasoning_config.get("supportedEfforts")
    levels = [level.strip() for level in levels if isinstance(level, str) and level.strip()] if isinstance(levels, list) else []
    default_effort = reasoning_config.get("defaultEffort") or reasoning_config.get("effort")
    return {
        "id": model_id,
        "name": name,
        "vendor": vendor,
        "max_input": max_input,
        "max_output": max_output,
        "tool_call": tool_call,
        "images": images,
        "reasoning": reasoning,
        "reasoning_levels": levels,
        "reasoning_explicit": isinstance(remote_model.get("reasoning"), dict),
        "default_reasoning_level": default_effort if isinstance(default_effort, str) else None,
        "desc": description,
        "tags": remote_model.get("tags", []),
        "modelType": remote_model.get("modelType"),
        "credits": remote_model.get("credits"),
    }

async def build_model_list_dynamic() -> list[dict[str, Any]]:
    """从远程配置构建模型列表（带降级）"""
    
    try:
        # 获取远程配置
        if not remote_config_cache:
            diagnostic("dynamic_models_disabled", reason="remote_config_cache not initialized")
            return build_model_list_static()
        
        remote_config = await remote_config_cache.get_config()
        
        if not remote_config:
            diagnostic("dynamic_models_fallback", reason="empty remote config")
            return build_model_list_static()
        
        # 提取模型和白名单
        remote_models = remote_config.get("models", [])
        available_model_ids = set(remote_config.get("availableModels", []))
        
        diagnostic(
            "dynamic_models_fetched",
            remote_models_count=len(remote_models),
            whitelist_count=len(available_model_ids)
        )
        
        # 创建模型字典（id -> model）
        static_models = build_model_list_static()
        models_dict = {m["id"]: m for m in static_models}
        
        # 合并远程模型（覆盖静态配置）
        for remote_model in remote_models:
            model_id = remote_model.get("id")
            if model_id:
                models_dict[model_id] = normalize_model_format(remote_model)
        
        diagnostic("dynamic_models_merged", total_models=len(models_dict))
        
        # 应用白名单过滤（如果有）
        if available_model_ids:
            filtered_models = []
            for model_id, model in models_dict.items():
                # 保留条件（参考 VS Code 插件逻辑）:
                # 1. 用户自定义模型
                # 2. 企业模型
                # 3. 在白名单中的模型
                tags = model.get("tags", [])
                vendor = model.get("vendor")
                model_type = model.get("modelType")
                
                if (
                    "custom" in tags or
                    vendor == "user" or
                    model_type == "enterprise" or
                    model_id in available_model_ids
                ):
                    filtered_models.append(model)
            
            diagnostic(
                "dynamic_models_filtered",
                filtered_count=len(filtered_models),
                total_count=len(models_dict)
            )
            return filtered_models
        else:
            # 无白名单，返回全部
            diagnostic("dynamic_models_no_whitelist", total_count=len(models_dict))
            return list(models_dict.values())
    
    except Exception as e:
        diagnostic("dynamic_models_error", error=str(e))
        return build_model_list_static()



def model_to_codex_format(m: dict[str, Any]) -> dict[str, Any]:
    """将简化模型对象转换为完整的 Codex ModelInfo 格式"""
    return {
        # 基础标识
        "id": m["id"],
        "slug": m["id"],
        "display_name": m.get("name", m["id"]),
        "description": m.get("desc"),
        "object": "model",
        "created": 1720872952,  # 2026-07-13 的时间戳
        "owned_by": m.get("vendor", "codebuddy"),
        
        # Reasoning 支持
        "default_reasoning_level": m.get("default_reasoning_level"),
        "supported_reasoning_levels": ([{"effort": level, "description": level} for level in m["reasoning_levels"]]
                                       if m.get("reasoning_levels") else ([{"effort": "High", "description": "High"}] if m.get("reasoning") and not m.get("reasoning_explicit") else [])),
        "default_reasoning_summary": "auto",
        "supports_reasoning_summary_parameter": True,
        
        # Shell 和工具能力
        "shell_type": "default",
        "apply_patch_tool_type": None,
        "web_search_tool_type": "text",
        "experimental_supported_tools": [],
        "supports_parallel_tool_calls": m.get("tool_call", False),
        
        # 可见性和优先级
        "visibility": "list",
        "supported_in_api": True,
        "priority": 1,
        
        # 上下文窗口
        "context_window": m.get("max_input"),
        "max_context_window": m.get("max_output"),
        "auto_compact_token_limit": None,
        "effective_context_window_percent": 95,
        
        # 输出截断策略
        "truncation_policy": {
            "mode": "bytes",
            "limit": 10000
        },
        
        # 多模态支持
        "input_modalities": ["text", "image"] if m.get("images") else ["text"],
        "supports_image_detail_original": False,
        
        # Verbosity
        "support_verbosity": False,
        "default_verbosity": None,
        
        # 其他功能开关
        "include_skills_usage_instructions": False,
        "include_plugin_usage_instructions": False,
        "include_apps_usage_instructions": True,
        
        # 速度层级和服务层级
        "additional_speed_tiers": [],
        "service_tiers": [],
        "default_service_tier": None,
        
        # 可选元数据
        "availability_nux": None,
        "model_messages": None,
        
        # 向后兼容的 base_instructions (遗留字段)
        "base_instructions": "You are a helpful AI assistant.",
    }


def log_client_request(method: str, path: str, body: dict[str, Any] | None) -> None:
    """Log client request with verbosity control."""
    state = get_state()
    
    if state.verbose_llm:
        state.write_log("client_request", method=method, path=path, body=body_summary(body or {}))
    else:
        if body:
            summary = body_summary(body)
            state.write_log("client_request_summary", method=method, path=path, **summary)
        else:
            state.write_log("client_request_summary", method=method, path=path)


def log_upstream_request(protocol: str, body: dict[str, Any]) -> None:
    """Log upstream request with verbosity control."""
    state = get_state()
    
    if state.verbose_llm:
        state.write_log("upstream_request", protocol=protocol,
                       method="POST", path="/v2/chat/completions", body=body_summary(body))
        diagnostic("upstream_request", protocol=protocol, **body_summary(body))
    else:
        messages = body.get("messages") or []
        total_chars = sum(
            len(str(m.get("content", "")))
            for m in messages
            if isinstance(m, dict)
        )
        summary = {
            "model": body.get("model"),
            "message_count": len(messages),
            "tool_count": len(body.get("tools") or []),
            "stream": bool(body.get("stream")),
            "total_chars": total_chars
        }
        state.write_log("upstream_request_summary", protocol=protocol, **summary)
        diagnostic("upstream_request_summary", protocol=protocol, **summary)


def log_upstream_response(protocol: str, text: str, **stats) -> None:
    """Log upstream response with verbosity control."""
    state = get_state()
    
    common = {
        "protocol": protocol,
        **text_summary(text),
        **stats
    }
    
    diagnostic("response", **common)
    event = f"stream_{stats.get('outcome', 'completed')}" if stats.get("stream") else "response"
    state.write_log(event, **common)


# ============================================================================
# 端点：/health
# ============================================================================

@app.get("/health")
async def health():
    """Use the authentication client's expiry rules without refreshing credentials."""
    from buddy_agent_auth.providers.codebuddy.client import _expiry_ms
    state = get_state()
    auth = {} if state.mock_dir is not None else (state.client.session.get("auth") or {})
    expires = _expiry_ms(auth)
    return {
        "status": "ok",
        "authenticated": bool(auth.get("accessToken")),
        "token_valid": bool(auth.get("accessToken")) and (not expires or expires > int(time.time() * 1000)),
        "uptime_seconds": int(time.time() - state.started_at),
        "backend": state.client.profile.key,
        "upstream_endpoint": state.client.endpoint,
    }


# Compatibility routes are implemented and maintained by DailyCheckin.
app.include_router(create_legacy_router(get_request_state, diagnostic))


# ============================================================================
# 端点：/v1/models
# ============================================================================

async def workbuddy_models_for_client(client, model_catalog, refresh=False):
    fallback = load_models_from_local_config(client.backend)
    raw_models, catalog = await model_catalog.get(client, fallback, refresh=refresh)
    data = fallback if catalog["source"] == "builtin" else [normalize_model_format(model) for model in raw_models]
    return {"models": [model_to_codex_format(model) for model in data],
            "catalog": {"backend": client.profile.key, **catalog}}


async def admin_workbuddy_models(client, refresh=False):
    return await workbuddy_models_for_client(client, get_state().model_catalog, refresh)


app.state.admin_workbuddy_models = admin_workbuddy_models


@app.get("/v1/models")
async def list_models(refresh: bool = False):
    state = get_request_state()
    manager = getattr(state, 'account_runtime', None)
    root = getattr(getattr(manager, 'store', None), 'root', None)
    if root is None:
        result = await workbuddy_models_for_client(state.client, state.model_catalog, refresh)
    else:
        from codebuddy_proxy.model_routing import ModelRouting, RoutingError, provider_defaults, add_loomy_default, get_loomy_accounts, list_candidates, automatic_target
        try:
            routes = ModelRouting(root).read()
            defaults = await add_loomy_default(manager, provider_defaults(manager, state.client))
        except RoutingError:
            raise HTTPException(503, '模型路由配置损坏') from None
        except Exception:
            raise HTTPException(503, '供应商默认账号不可用') from None
        from codebuddy_proxy.model_mappings import ModelMappings, MappingError
        try:
            candidates, failed = await list_candidates(app, manager, refresh, defaults, include_metadata=True)
            mappings = ModelMappings(root).read()
            routed_candidates = (await list_candidates(app, manager, refresh, mappings=mappings))[0] if mappings and routes else None
        except MappingError as exc:
            raise HTTPException(503, str(exc)) from None
        models = []
        for name, options in candidates.items():
            target = automatic_target(name, candidates)
            chosen = next(option for option in options if option['provider'] == target['provider'] and option['account_id'] == target['account_id'])
            entry = chosen['metadata']
            if target['provider'] in ('trae', 'loomy', 'qoder-cn', 'qoder-global', 'dumate', 'codearts'):
                entry = model_to_codex_format({'id': name, 'name': entry.get('display_name') or name,
                                               'vendor': target['provider'], 'max_input': entry.get('context_length')})
            else:
                entry = {**entry, 'id': name}
            models.append(entry)
        result = {'models': models, 'catalog': {'source': 'provider_catalogs', 'unavailable_sources': failed}}
        known = {model['id']: index for index, model in enumerate(models)}
        trae = getattr(manager, 'trae_accounts', None)
        for name, target in routes.items():
            if routed_candidates is not None and not any(
                option['provider'] == target['provider'] and option['account_id'] == target['account_id']
                for option in routed_candidates.get(name, [])
            ):
                continue
            if target['provider'] == 'workbuddy':
                exists = manager.has_account(target['account_id'])
            elif target['provider'] == 'trae':
                exists = trae is not None and any(a['id'] == target['account_id'] for a in trae.snapshot()['accounts'])
            elif target['provider'] == 'codearts':
                from codebuddy_proxy.model_routing import get_codearts_accounts
                accounts = get_codearts_accounts(manager)
                exists = accounts is not None and any(a['id'] == target['account_id'] for a in (await accounts.snapshot())['accounts'])
            elif target['provider'] == 'dumate':
                from codebuddy_proxy.model_routing import get_dumate_accounts
                accounts = get_dumate_accounts(manager)
                exists = accounts is not None and any(a['id'] == target['account_id'] for a in (await accounts.snapshot())['accounts'])
            elif target['provider'].startswith('qoder-'):
                from codebuddy_proxy.model_routing import get_qoder_accounts
                accounts = get_qoder_accounts(manager, target['provider'][6:])
                exists = any(a['id'] == target['account_id'] for a in (await accounts.snapshot())['accounts'])
            else:
                loomy = get_loomy_accounts(manager)
                exists = loomy is not None and any(a['id'] == target['account_id'] for a in (await loomy.snapshot())['accounts'])
            if exists:
                # A shared model name may have different capabilities per provider.
                # Do not advertise the default account's metadata for a routed account.
                entry = model_to_codex_format({'id': name, 'name': name, 'vendor': target['provider']})
                if name in known:
                    result['models'][known[name]] = entry
                else:
                    known[name] = len(result['models'])
                    result['models'].append(entry)

    global_accounts = getattr(manager, "trae_global_accounts", None)
    for name in await asyncio.to_thread(trae_global.model_ids, global_accounts):
        public = trae_global.PREFIX + name
        if not any(item.get('id') == public for item in result['models']):
            result['models'].append(model_to_codex_format({'id': public, 'name': public, 'vendor': 'trae-global'}))
    # 记录模型列表请求
    diagnostic(
        "models_list_request",
        backend=state.client.profile.key,
        resource=state.client.profile.models_resource,
        models_count=len(result["models"]),
        source=result["catalog"]["source"]
    )
    
    return result


# ============================================================================
# 请求体解析（兼容非 UTF-8 编码，避免 UnicodeDecodeError 抛 500）
# ============================================================================

async def parse_request_body(request: Request) -> dict[str, Any]:
    """按认证客户端的编码规则解析请求，拒绝无法转发的 JSON 结构。"""
    # 1. 统一兼容 UTF-8 和旧版 Windows 客户端的 GBK 请求。
    try:
        body = _load_json_bytes(await request.body())
    except (ValueError, RecursionError):
        raise HTTPException(400, detail={"error": {
            "type": "invalid_request_body", "message": "请求体不是有效的 JSON",
        }}) from None

    # 2. 在日志汇总、模型查找和协议转换之前检查公共字段。
    if (not isinstance(body, dict)
            or ("model" in body and not isinstance(body["model"], str))
            or any(body.get(key) is not None and not isinstance(body[key], list)
                   for key in ("messages", "tools"))):
        raise HTTPException(400, detail={"error": {
            "type": "invalid_request_body", "message": "请求体必须是对象，model 为字符串，messages 和 tools 为数组",
        }})
    return body


# Register separately so Trae never shares WorkBuddy's model routing or account state.
from codebuddy_proxy.trae_gateway import router as trae_gateway_router
from codebuddy_proxy import trae_global
import codebuddy_proxy.trae_models  # noqa: F401 - registers model routes on the same router
app.state.trae_parse_request_body = parse_request_body
app.state.trae_get_account_manager = get_account_manager
app.include_router(trae_gateway_router)
from codebuddy_proxy.loomy_gateway import router as loomy_gateway_router
app.include_router(loomy_gateway_router)


async def route_model_chat(body, protocol, original=None):
    state = get_request_state()
    trace = (current_trace.get() or RouteTrace(getattr(state, 'write_log', None))).bind(
        public_model=safe_text(body.get('model'), 256), protocol=protocol,
        session_hash=session_hash(original if isinstance(original, dict) else body, getattr(state, 'inbound_headers', {})))
    token = current_trace.set(trace)
    try:
        name = body.get('model')
        if isinstance(name, str) and name.startswith(trae_global.PREFIX):
            from codebuddy_proxy.model_failover import expose_model, observe_response
            upstream = name[len(trae_global.PREFIX):]
            manager = getattr(state, 'account_runtime', None)
            result = await trae_global.forward_global({**body, 'model': upstream},
                                                       getattr(manager, 'trae_global_accounts', None))
            result = observe_response(result, None, name, {}, {'provider': 'trae-global'}, [],
                                      recorder=lambda outcome: None, trace=trace.bind(provider='trae-global'))
            return _format_provider_response(expose_model(result, upstream, name), protocol, original, body)
        return await _route_model_chat(body, protocol, original)
    except HTTPException as exc:
        trace.emit('model_route_failed', http_status=exc.status_code,
                   gateway_reason=safe_text(exc.detail), retry_after=(exc.headers or {}).get('Retry-After'),
                   **error_fields(exc.detail))
        raise
    except Exception as exc:
        trace.emit('model_route_failed', error_type=type(exc).__name__)
        raise
    finally:
        current_trace.reset(token)


async def _dispatch_routed_attempt(upstream_body, protocol, original, state, manager, target):
    from codebuddy_proxy.model_routing import get_loomy_accounts
    account_id = target['account_id']
    if target['provider'] == 'workbuddy':
        try:
            client = manager.store.get_client(account_id)
        except Exception:
            raise HTTPException(409, '模型路由指向的 WorkBuddy 账号不可用') from None
        routed = copy.copy(state)
        routed.traffic_account_id = account_id
        routed._client = client
        routed.account_manager = None
        routed.account_runtime = None
        token = _request_state.set(routed)
        try:
            response = await forward_chat(upstream_body, protocol, original=original)
        finally:
            _request_state.reset(token)
    elif target['provider'] == 'trae':
        from codebuddy_proxy.trae_gateway import forward_trae
        accounts = getattr(manager, 'trae_accounts', None)
        if accounts is None:
            raise HTTPException(409, '模型路由指向的 Trae 账号不可用')
        with accounts.lock:
            if not any(item['id'] == account_id for item in accounts._records()):
                raise HTTPException(409, '模型路由指向的 Trae 账号不可用')
        response = await forward_trae(upstream_body, accounts, account_id)
    elif target['provider'] == 'codearts':
        from codebuddy_proxy.model_routing import get_codearts_accounts
        from codebuddy_proxy.codearts_gateway import forward_codearts
        accounts = get_codearts_accounts(manager)
        if accounts is None:
            raise HTTPException(409, '模型路由指向的 CodeArts 账号不可用')
        response = await forward_codearts(upstream_body, accounts, account_id)
    elif target['provider'] == 'dumate':
        from codebuddy_proxy.model_routing import get_dumate_accounts
        from codebuddy_proxy.dumate_gateway import forward_dumate
        accounts = get_dumate_accounts(manager)
        if accounts is None:
            raise HTTPException(409, '模型路由指向的 DuMate 账号不可用')
        response = await forward_dumate(upstream_body, accounts, account_id)
    elif target['provider'].startswith('qoder-'):
        from codebuddy_proxy.model_routing import get_qoder_accounts
        from codebuddy_proxy.qoder_gateway import forward_qoder
        accounts = get_qoder_accounts(manager, target['provider'][6:])
        context = SessionContext.from_request(original if isinstance(original, dict) else upstream_body,
                                              getattr(state, 'inbound_headers', {}), upstream_body)
        response = await forward_qoder({**upstream_body, 'session_id': context.conversation_id}, accounts, account_id)
    else:
        from codebuddy_proxy.loomy_gateway import forward_loomy, loom_run_id
        accounts = get_loomy_accounts(manager)
        if accounts is None:
            raise HTTPException(409, '模型路由指向的 Loomy 账号不可用')
        context = SessionContext.from_request(original if isinstance(original, dict) else upstream_body,
                                              getattr(state, 'inbound_headers', {}), upstream_body)
        run_id = loom_run_id(original if isinstance(original, dict) else upstream_body, getattr(state, 'inbound_headers', {}))
        response = await forward_loomy(upstream_body, accounts, account_id, context.conversation_id, run_id) if run_id else await forward_loomy(upstream_body, accounts, account_id, context.conversation_id)
    return response


async def _route_model_chat(body, protocol, original=None):
    """Pin an explicit target or a model-capable provider's default account."""
    from codebuddy_proxy.model_routing import ModelRouting, RoutingError, provider_defaults, add_loomy_default, list_candidates, automatic_target, failover_state
    import math
    from codebuddy_proxy.model_failover import (
        observe_response, error_outcome, preflight_stream, expose_model, no_candidate_response,
    )
    from codebuddy_proxy.session_routing import SessionRouting, SessionRoutingError, SessionAccessRejected, session_key, cooldown_summary
    state = get_request_state()
    trace = current_trace.get()
    manager = getattr(state, 'account_runtime', None)
    root = getattr(getattr(manager, 'store', None), 'root', None)
    if root is None:
        return await forward_chat(body, protocol, original=original)
    from codebuddy_proxy.provider_policies import ProviderPolicies, PolicyRunner, PolicyError, fetch_balance
    from codebuddy_proxy.provider_health import provider_health
    from codebuddy_proxy.routing_limits import MAX_REQUEST_ACCOUNTS
    from codebuddy_proxy.dsh_compact import wait_for_temporary_route
    headers = getattr(state, 'inbound_headers', {})
    harness = headers.get('x-deepseek-harness-session-id')
    recovery = getattr(state, 'dsh_loop_retry', None)
    if harness and not getattr(state, 'dsh_purpose', None) and recovery in ('1', '2'):
        # Restrict the override to this one recovery request. Keep user defaults intact.
        effort = {}
        if recovery == '2':
            effort = {key: 'medium' for key in ('reasoning_effort', 'reasoningEffort')
                      if body.get(key) in ('high', 'xhigh')}
            body = {**body, **effort}
        trace.emit('dsh_loop_retry', retry=int(recovery), effort_reduced=bool(effort))

    def routing_loads(options):
        inflight = traffic.meter.routing_load()
        loads = {}
        for option in options:
            target = {'provider': option['provider'], 'account_id': option['account_id']}
            pair = (target['provider'], target['account_id'])
            upstream_model = option.get('upstream_model', body.get('model'))
            loads[pair] = {'inflight': inflight.get(pair, 0),
                           'recent_429': policy_runner.runtime.recent_limit_count(root, policy_runner.document['revision'], target, upstream_model)}
        return loads

    def model_cooling_error(options):
        eligible = {failover_state.pair(option) for option in options}
        cooling = [item for item in failover_state.model_status(root, name)
                   if failover_state.pair(item) in eligible and item['blocked_until'] > time.time()]
        if not eligible or len(cooling) != len(eligible):
            return None
        reasons = cooldown_summary(item['reason'] for item in cooling)
        return SessionRoutingError(f'该模型的候选账号均在冷却中，可用 0/{len(eligible)}，{reasons}',
                                   retry_at=min(item['blocked_until'] for item in cooling))

    def healthy_candidates(options, circuits=None):
        statuses = {provider: provider_health.status(root, name, provider)
                    for provider in {item['provider'] for item in options}}
        blocked = {provider: delay for provider, (delay, _) in statuses.items() if delay > 0}
        if not blocked:
            return options
        usable = [item for item in options if item['provider'] not in blocked]
        if circuits is not None:
            circuits.update({provider: time.time() + delay for provider, delay in blocked.items()})
        trace.emit('provider_circuit_filter', providers=list(blocked), candidate_count=len(options),
                   remaining_seconds=max(blocked.values()), usable_count=len(usable))
        if options and not usable:
            seconds = math.ceil(min(blocked.values()))
            raise HTTPException(503, f'模型供应商暂时不可用，可用 0/{len(options)}，{seconds} 秒后可重试',
                                headers={'Retry-After': str(seconds)})
        return usable

    name = body.get('model')
    if not isinstance(name, str) or not name.strip():
        raise HTTPException(400, '必须指定模型名称')
    relogin = await asyncio.to_thread(SessionRouting(root).login_required)

    async def balance_candidates(options):
        if relogin:
            eligible = [o for o in options if o['provider'] != 'workbuddy' or o['account_id'] not in relogin]
            if options and not eligible:
                raise HTTPException(409, 'WorkBuddy 账号凭据已失效，请重新登录')
            options = eligible
        from codebuddy_proxy.balance_cache import confirmed_empty
        from codebuddy_proxy.model_mappings import provider_scope
        chargeable = [option for option in options
                      if option.get('upstream_model', name) not in zero_balance_models.get(
                          provider_scope(option['provider'], option.get('backend')), ())]
        async def query(option):
            try:
                return await asyncio.wait_for(fetch_balance(manager, option), 3)
            except Exception:
                return None
        results = await asyncio.gather(*(query(option) for option in chargeable))
        empty = {(option['provider'], option['account_id']) for option, result in zip(chargeable, results)
                 if confirmed_empty(result)}
        if empty:
            trace.emit('model_balance_filter', candidate_count=len(options), excluded_count=len(empty))
        return [option for option in options if (option['provider'], option['account_id']) not in empty], empty
    try:
        policy_runner = PolicyRunner(root,ProviderPolicies(root).read(),lambda target: fetch_balance(manager,target))
    except PolicyError as exc:
        raise HTTPException(503,str(exc)) from None
    try:
        from codebuddy_proxy.model_mappings import ModelMappings, MappingError, ZeroBalanceModels
        mappings = ModelMappings(root).read()
        zero_balance_models = ZeroBalanceModels(root).read()
        routing = ModelRouting(root)
        target = routing.read().get(name)
        configured_target = target
        auto_switch = routing.read_auto_switch().get(name, False)
        auto_assign = routing.read_auto_assign().get(name, False)
        trace.emit('model_route_config', configured_target=target, auto_switch=auto_switch,
                   auto_assign=auto_assign, scope='session' if auto_assign else 'model',
                   switch_order=routing.read_switch_order().get(name, []))
    except (RoutingError, MappingError):
        raise HTTPException(503, '模型路由配置损坏') from None
    if auto_assign:
        try:
            session = session_key(original if isinstance(original, dict) else body, getattr(state, 'inbound_headers', {}))
            session_routes = SessionRouting(root, event_logger=trace.emit)

            def cached_denial(exc):
                # 1. 这是本地抑制的重复请求，日志中不虚构上游状态。
                remaining = exc.args[0]
                trace.emit('model_route_response', stage='session_denial', outcome='access_rejected',
                           http_status=403, action='suppress_repeat', cooldown_seconds=remaining)
                return JSONResponse({'error': {'code': 4011, 'type': 'permission_error',
                    'message': f'Trae access_rejected [U002]，本会话暂停该模型 {remaining} 秒，本次未发送至上游'}},
                    status_code=403)

            # 2. 在查询目录和余额前拦截重复请求，分配事务中还需复查并发拒绝。
            await asyncio.to_thread(session_routes.check_denial, session, name)
            failed_accounts = set()
            all_candidates, failed = await list_candidates(app, manager, mappings=mappings, failed_accounts=failed_accounts)
            from codebuddy_proxy.routing_diagnostics import catalog_failures
            background = (failed and len(failed_accounts) == failed
                          and all(provider == 'codearts' for provider, _ in failed_accounts)
                          and all_candidates.get(name)
                          and not any(o['provider'] == 'codearts' for o in all_candidates[name]))
            skipped = catalog_failures.report((str(root), name), frozenset(failed_accounts) if background else None)
            if failed and (not background or skipped is not None):
                trace.emit('model_catalog_incomplete', failed_count=failed, suppressed_count=skipped or 0,
                           failed_accounts=[{'provider': p, 'account_id': a} for p, a in sorted(failed_accounts)[:20]])
            options = all_candidates.get(name, [])
            failed_accounts.difference_update(('workbuddy', account) for account in relogin)
            circuits = {}
            total = len(options)
            if auto_switch:
                options = healthy_candidates(options, circuits)
            filtered = total - len(options)
            options, empty = await balance_candidates(options)
            switch_priority = routing.order_candidates(name, options, configured_target) if auto_switch else None
            async def resolve_session(attempted=None):
                return await asyncio.to_thread(
                    session_routes.resolve, session, name, options,
                    failed_accounts=failed_accounts, auto_switch=auto_switch, attempted=attempted,
                    switch_order=switch_priority, live_loads=routing_loads(options))

            try:
                target = await resolve_session()
            except SessionRoutingError as exc:
                # Wait outside the transaction, once, before any upstream send.
                if not harness or not await wait_for_temporary_route(exc.retry_at, trace):
                    raise
                target = await resolve_session()
        except HTTPException:
            raise
        except SessionAccessRejected as exc:
            return cached_denial(exc)
        except SessionRoutingError as exc:
            if exc.excluded_count is not None:
                reasons = []
                if circuits:
                    reasons.append(f"{', '.join(sorted(circuits))} 熔断 {filtered} 个")
                if empty:
                    reasons.append(f'余额不足 {len(empty)} 个')
                if exc.excluded_count:
                    reasons.append(f'自动分配已排除 {exc.excluded_count} 个，请检查模型详情中的账号设置')
                if failed_accounts:
                    reasons.append(f'{len(failed_accounts)} 个账号的模型目录未确认')
                detail = '，'.join([str(exc), f'可用 0/{total}', *reasons])
                exc = SessionRoutingError(detail, retry_at=min(circuits.values(), default=None))
            raise HTTPException(409, str(exc), headers=exc.headers) from None
        except Exception:
            raise HTTPException(503, '无法分配会话账号或获取模型列表') from None
    candidates = {}
    if target is None:
        try:
            defaults = await add_loomy_default(manager, provider_defaults(manager, state.client))
            if not any(defaults.values()):
                raise HTTPException(401, detail={'error': {'type': 'authentication_error', 'message': '请先关联供应商账号并设置默认账号'}})
            candidates, failed = await list_candidates(app, manager, defaults=defaults, **({'mappings': mappings} if mappings else {}))
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, '无法获取供应商模型列表') from None
        target = automatic_target(name, candidates)
        if target is None:
            if failed:
                raise HTTPException(503, '供应商模型列表不可用，无法确定模型路由')
            raise HTTPException(404, '默认供应商账号均未提供该模型，请配置模型路由')
    initial = target
    if not auto_assign:
        options = []
    # Only an unmapped default may use the account manager's 429 setting.
    # Decide before catalog errors can turn off model-level failover.
    default_workbuddy = (target['provider'] == 'workbuddy' and configured_target is None
                         and not auto_assign and not auto_switch and hasattr(manager, 'handle_rate_limit'))
    eligible_accounts = None
    if auto_switch and not auto_assign:
        try:
            all_candidates, _ = await list_candidates(app, manager, **({'mappings': mappings} if mappings else {}))
            available_options, empty_accounts = await balance_candidates(healthy_candidates(all_candidates.get(name, [])))
            options = routing.order_candidates(name, available_options, initial)
            if (initial['provider'], initial['account_id']) in empty_accounts and not options:
                raise HTTPException(409, '该模型没有可用的候选账号：账号积分余额为零')
            target = failover_state.choose(root, name, initial, options)
            if options:
                available = failover_state.available(root, name, initial, options)
                if harness and not available:
                    eligible = {failover_state.pair(option) for option in options}
                    retry_at = min((item['blocked_until'] for item in failover_state.model_status(root, name)
                                    if item['reason'] == 'temporary' and failover_state.pair(item) in eligible),
                                   default=None)
                    if await wait_for_temporary_route(retry_at, trace):
                        available = failover_state.available(root, name, initial, options)
                if not available:
                    trace.emit('model_route_unavailable', reason='all_candidates_cooling',
                               candidate_count=len(options), **failover_state.describe(root, name))
                    error = model_cooling_error(options) or SessionRoutingError('该模型的候选账号均在冷却中，请稍后重试')
                    raise HTTPException(429, str(error), headers=error.headers)
                if not any(o['provider'] == target['provider'] and o['account_id'] == target['account_id'] for o in available):
                    target = {'provider': available[0]['provider'], 'account_id': available[0]['account_id']}
        except HTTPException:
            raise
        except Exception as exc:
            # Keep the configured target when catalogs are unavailable.
            trace.emit('model_route_catalog_unavailable', error_type=type(exc).__name__,
                       effective_auto_switch=False, configured_target=initial)
            auto_switch = False
    attempted = set()
    if mappings and not auto_assign and not options:
        try:
            all_candidates, _ = await list_candidates(app, manager, mappings=mappings)
            options = all_candidates.get(name, [])
        except Exception:
            raise HTTPException(503, '无法确认映射模型的账号目录') from None
    trace.emit('model_route_selected', configured_target=configured_target, initial_target=initial, selected_target=target,
               auto_switch=auto_switch, auto_assign=auto_assign, candidate_count=len(options),
               effective_switch_order=[{'provider': item['provider'], 'account_id': item['account_id']}
                                       for item in (switch_priority if auto_assign and switch_priority is not None else options)[:100]],
               selection_reason='session_binding' if auto_assign else 'retained_failover_target' if target != initial else 'configured_or_default',
               **(failover_state.describe(root, name) if auto_switch and not auto_assign else {}))
    # Keep the public model and Harness identity across aliases and failover.
    # A summary request must not replace the main request's compaction target.
    compact_session = None
    if not auto_assign and not getattr(state, 'dsh_purpose', None) and harness:
        compact_session = session_hash({}, {'x-deepseek-harness-session-id': harness})
    candidate_count = len(options)
    while True:
        account_id = target['account_id']
        pair = (target['provider'], account_id)
        if pair[0] == 'workbuddy' and account_id in relogin:
            raise HTTPException(409, 'WorkBuddy 账号凭据已失效，请重新登录')
        attempted.add(pair)
        candidate = next((item for item in options if (item['provider'], item['account_id']) == pair), None)
        if candidate is None:
            candidate = next((item for item in candidates.get(name, []) if (item['provider'], item['account_id']) == pair), None)
        if mappings and candidate is None:
            raise HTTPException(409, '所选账号未确认支持该映射模型')
        upstream_model = candidate.get('upstream_model', name) if candidate else name
        upstream_body = {**body, 'model': upstream_model}
        attempt_trace = trace.bind(provider=target['provider'], account_id=account_id,
                                   upstream_model=upstream_model, attempt=len(attempted))
        attempt_trace.emit('model_route_attempt')
        if compact_session:
            from codebuddy_proxy.dsh_compact import CompactStore
            try:
                await asyncio.to_thread(CompactStore(root).record_target, compact_session, name, *pair)
            except Exception as exc:
                attempt_trace.emit('dsh_compact_skipped', reason='target_record_error', error_type=type(exc).__name__)

        def record_outcome(outcome, cooldown=None, *, target=target, candidate=candidate, attempt_trace=attempt_trace):
            denied = outcome == 'access_rejected'
            if denied and (not auto_assign or target['provider'] != 'trae'):
                return False
            if outcome in ('policy_handled', 'bad_request'):
                return
            # A single stalled stream can outlast the entire generic error window.
            # Block only future requests and keep the existing auto-switch opt-in.
            if outcome == 'reasoning_loop':
                attempt_trace.emit('model_route_retry_decision', outcome=outcome,
                                   action='prefer_alternative' if auto_switch else 'retain_binding')
            elif outcome in ('stream_timeout', 'trae_rate_limit'):
                attempt_trace.emit('model_route_retry_decision', outcome=outcome,
                                   action='cooldown_next_request' if auto_switch else 'retain_binding',
                                   cooldown_seconds=60 if auto_switch else None)
                outcome, cooldown = 'temporary', 60
            if outcome == 'temporary' and cooldown is None:
                outcome = 'error'
            try:
                from codebuddy_proxy.model_mappings import provider_scope
                scope = provider_scope(target['provider'], candidate.get('backend') if candidate else None)
                if ModelMappings(root).read().get(scope, {}) != mappings.get(scope, {}):
                    attempt_trace.emit('model_account_outcome', outcome=outcome,
                                       state_update_applied=False, state_update_reason='mapping_changed')
                    return
                # 1. HTTP 和流中途拒绝共用条件解绑，不写入账号级冷却。
                if denied:
                    changed = session_routes.reject_binding(session, name, target)
                    attempt_trace.emit('model_account_outcome', outcome=outcome, state_update_applied=changed,
                                       action='release_binding' if changed else 'ignore_stale_denial')
                    return changed
                details = {}
                if auto_assign:
                    session_routes.record(name, target, outcome, auto_switch, session=session, cooldown=cooldown)
                elif auto_switch:
                    details = failover_state.record(root, name, initial, target, options, outcome, cooldown=cooldown) or {}
                attempt_trace.emit('model_account_outcome', outcome=outcome, cooldown_seconds=cooldown,
                                   auto_switch=auto_switch, auto_assign=auto_assign, **details)
                if details.get('selection_changed'):
                    attempt_trace.emit('model_failover_changed', outcome=outcome,
                                       selection_effect='future_attempts', **details)
            except Exception:
                logging.getLogger(__name__).warning('Failed to record account availability', exc_info=True)

        attempt_token = current_trace.set(attempt_trace)
        try:
            response = await policy_runner.run(
                partial(_dispatch_routed_attempt, upstream_body, protocol, original, state, manager, target),
                target, upstream_model, attempt_trace, auto_switch)
        except HTTPException as exc:
            from codebuddy_proxy.provider_policies import confirmed_kind
            normalized_failure = getattr(exc,'provider_failure',None)
            detail = normalized_failure.error() if normalized_failure else exc.detail.get('error', exc.detail) if isinstance(exc.detail, dict) else {}
            outcome = (confirmed_kind(target['provider'],normalized_failure) if normalized_failure else None) or error_outcome(detail, target['provider'])
            if exc.status_code == 401:
                outcome = 'auth'
            elif exc.status_code == 429 and outcome == 'error':
                outcome = 'temporary'
            attempt_trace.emit('model_route_response', stage='http_exception', http_status=exc.status_code,
                               outcome=outcome, gateway_reason=safe_text(exc.detail), retry_after=(exc.headers or {}).get('Retry-After'),
                   **error_fields(exc.detail))
            if exc.status_code >= 500 and outcome == 'error':
                opened = provider_health.record(root, name, target['provider'], account_id, category=str(exc.status_code))
                if opened:
                    attempt_trace.emit('provider_circuit_opened', cooldown_seconds=opened,
                                       reason='distinct_account_upstream_failures')
            if not auto_switch or outcome not in ('quota', 'quota_window', 'auth', 'restricted'):
                if (auto_switch or auto_assign) and (exc.status_code in (401, 403, 429) or exc.status_code >= 500):
                    record_outcome('error' if outcome == 'temporary' else outcome)
                raise
            response = JSONResponse({'error': detail}, status_code=exc.status_code, headers=exc.headers)
            if getattr(exc, 'trae_local_auth', False):
                response.trae_local_auth = True
            if normalized_failure is not None:
                response.provider_failure = normalized_failure
        finally:
            current_trace.reset(attempt_token)

        if getattr(response,'policy_terminal',False):
            break
        if default_workbuddy and response.status_code == 429 and upstream_model == name:
            # 1. A provider policy that handled this response already exited above.
            # Confirm support once, only when the user enabled account switching.
            if eligible_accounts is None:
                eligible_accounts = set()
                if manager.get_settings()['auto_switch_on_429']:
                    try:
                        catalog, _ = await list_candidates(app, manager, mappings=mappings, workbuddy_only=True)
                        eligible_accounts = {item['account_id'] for item in catalog.get(name, [])
                                             if item.get('upstream_model', name) == name}
                    except Exception as exc:
                        attempt_trace.emit('model_route_catalog_unavailable', error_type=type(exc).__name__)
            # 2. Record even the last 429, without activating an unused account.
            next_id = await rate_limited_account(
                state, response.headers.get('Retry-After'), {a for _, a in attempted},
                model=name, account_id=account_id,
                eligible_accounts=eligible_accounts if len(attempted) < MAX_REQUEST_ACCOUNTS else set())
            if next_id:
                target = {'provider': 'workbuddy', 'account_id': next_id}
                attempt_trace.emit('model_route_fallback', next_provider='workbuddy',
                                   next_account_id=next_id, outcome='rate_limited')
                continue
        if auto_switch and isinstance(response, StreamingResponse):
            response = await preflight_stream(response, target['provider'])
        outcome = getattr(response,'policy_switch_outcome',None)
        error = response.provider_failure.error() if outcome is not None else None
        if outcome is None and isinstance(response, JSONResponse) and response.status_code >= 400:
            try:
                payload = json.loads(response.body)
                error = payload.get('error', payload.get('detail', {}))
                if isinstance(error, dict) and isinstance(error.get('error'), dict):
                    error = error['error']
                from codebuddy_proxy.provider_policies import confirmed_kind
                normalized_failure = getattr(response,'provider_failure',None)
                outcome = (confirmed_kind(target['provider'],normalized_failure) if normalized_failure else None) or error_outcome(error, target['provider'])
            except (ValueError, TypeError, AttributeError):
                outcome = 'error'
            if response.status_code == 401:
                outcome = 'auth'
            elif response.status_code == 429 and outcome == 'error':
                outcome = 'temporary'
            if response.status_code >= 500 and outcome == 'error':
                opened = provider_health.record(root, name, target['provider'], account_id, category=str(response.status_code))
                if opened:
                    attempt_trace.emit('provider_circuit_opened', cooldown_seconds=opened,
                                       reason='distinct_account_upstream_failures')

        explicit_limit = (target['provider'], error_fields(error).get('upstream_code')) in (
            ('dumate', 'user_rate_limit_exceeded'), ('trae', '4011'), ('trae', '4008'))
        if auto_switch and outcome == 'temporary' and not hasattr(response, 'policy_switch_outcome') and not explicit_limit:
            attempt_trace.emit('model_route_retry_decision', outcome=outcome, action='retain_binding',
                               reason='temporary_failure_without_explicit_switch_policy')
            record_outcome('error')
            return response

        if outcome in ('access_rejected', 'bad_request'):
            failure = getattr(response, 'provider_failure', None)
            changed = bool(record_outcome(outcome))
            attempt_trace.emit('model_route_response', stage='upstream_rejected', outcome=outcome,
                               http_status=response.status_code,
                               upstream_status=getattr(failure, 'transport_status', response.status_code),
                               action='return_error', state_update_applied=changed, **error_fields(error))
            return response

        if auto_switch and outcome in ('quota', 'quota_window', 'auth', 'restricted', 'temporary'):
            from codebuddy_proxy.model_failover import cooldown_details
            cooldown_info = ({'cooldown_seconds':response.policy_cooldown,'cooldown_source':'provider_policy'}
                             if hasattr(response,'policy_cooldown') else cooldown_details(response, error, outcome))
            if outcome == 'auth' and getattr(response, 'trae_local_auth', False):
                cooldown_info = {'cooldown_seconds': 30 * 86400, 'cooldown_source': 'trae_local_auth'}
            attempt_trace.emit('model_route_retry_decision', outcome=outcome,
                               http_status=response.status_code, **error_fields(error), **cooldown_info)
            record_outcome(outcome, cooldown_info['cooldown_seconds'])
            if len(attempted) >= MAX_REQUEST_ACCOUNTS:
                attempt_trace.emit('model_route_unavailable', reason='attempt_budget', outcome=outcome,
                                   attempted_count=len(attempted), candidate_count=candidate_count)
                return no_candidate_response(response, len(attempted), candidate_count,
                                             '本次请求已达到账号尝试上限', reason_code='attempt_budget')
            next_target = None
            retry_headers = None
            unavailable_reason = '候选账号已尝试或处于冷却中'
            if auto_assign:
                try:
                    next_target = await resolve_session(attempted)
                except SessionAccessRejected as exc:
                    return cached_denial(exc)
                except SessionRoutingError as exc:
                    unavailable_reason = str(exc)
                    retry_headers = exc.headers
            else:
                available = failover_state.available(root, name, initial, options, attempted)
                if available:
                    next_target = {'provider': available[0]['provider'], 'account_id': available[0]['account_id']}
                elif (cooling := model_cooling_error(options)) is not None:
                    unavailable_reason, retry_headers = str(cooling), cooling.headers
            if next_target is not None:
                attempt_trace.emit('model_route_fallback', next_provider=next_target['provider'],
                                   next_account_id=next_target['account_id'], outcome=outcome,
                                   same_request_retry=True)
                target = next_target
                continue
            attempt_trace.emit('model_route_unavailable', reason='no_remaining_candidate', outcome=outcome,
                               attempted_count=len(attempted),candidate_count=candidate_count,unavailable_reason=unavailable_reason)
            return no_candidate_response(response, len(attempted), candidate_count, unavailable_reason, retry_headers=retry_headers)

        response = observe_response(response, root, name, initial, target, options,
                                    recorder=record_outcome if auto_switch or auto_assign else lambda outcome: None,
                                    trace=attempt_trace,
                                    classifier=partial(policy_runner.stream_outcome, target=target, model=upstream_model,
                                                       trace=attempt_trace, mark_unavailable=record_outcome, allow_switch=auto_switch))
        response = expose_model(response, upstream_model, name)
        if target['provider'] == 'workbuddy':
            return response
        break
    return _format_provider_response(response, protocol, original, body)


def _format_provider_response(response, protocol, original, body):
    if protocol == 'openai':
        return response
    if isinstance(response, JSONResponse):
        if response.status_code >= 400:
            return response
        data = json.loads(response.body)
        formatted = format_nonstream_response(data, protocol, original, lambda: int(time.time()))
        if protocol == 'responses' and str(body.get('model', '')).startswith(trae_global.PREFIX):
            formatted.setdefault('model', body['model'])
        return JSONResponse(formatted)
    converter = (ResponsesStreamConverter(model=body.get('model', 'auto'), original=original)
                 if protocol == 'responses' else AnthropicStreamConverter((original or {}).get('model', 'default')))
    async def converted_stream():
        import codecs
        failed = False

        async def values():
            decoder = codecs.getincrementaldecoder('utf-8')()
            pending = ''
            data_lines = []
            async for raw in response.body_iterator:
                pending += decoder.decode(raw) if isinstance(raw, bytes) else raw
                lines = pending.split('\n')
                pending = lines.pop()
                for line in lines:
                    line = line.rstrip('\r')
                    if not line:
                        if data_lines:
                            yield '\n'.join(data_lines)
                            data_lines.clear()
                    elif line.startswith('data:'):
                        data_lines.append(line[5:].removeprefix(' '))
            pending += decoder.decode(b'', final=True)
            if pending.startswith('data:'):
                data_lines.append(pending[5:].removeprefix(' ').rstrip('\r'))
            if data_lines:
                yield '\n'.join(data_lines)

        try:
            async for value in values():
                if value.strip() == '[DONE]':
                    continue
                chunk = json.loads(value)
                if 'error' in chunk:
                    failed = True
                    error = chunk['error']
                    message = str(error.get('message', 'Upstream returned an error'))
                    code = error.get('code')
                    events = (converter.fail(str(code) if code is not None else 'upstream_error', message)
                              if protocol == 'responses' else [('error', {'type': 'error', 'error': {'type': 'api_error', 'message': message, 'code': code}})])
                else:
                    events = converter.feed_chunk(chunk)
                for event, data in events:
                    yield f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                if failed:
                    break
            if not failed:
                for event, data in converter.finish():
                    yield f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        finally:
            await response.body_iterator.aclose()
    return StreamingResponse(converted_stream(), media_type='text/event-stream')

# ============================================================================
# 端点：/v1/chat/completions
# ============================================================================

@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await parse_request_body(request)

    log_client_request("POST", "/v1/chat/completions", body)
    diagnostic("request", protocol="openai", **body_summary(body))
    
    return await route_model_chat(body, "openai")


# ============================================================================
# 端点：/v1/responses
# ============================================================================

@app.post("/v1/responses")
async def create_response(request: Request):
    state = get_request_state()
    body = await parse_request_body(request)
    
    log_client_request("POST", "/v1/responses", body)
    
    # 转换 Responses → Chat
    try:
        chat_body = responses_request_to_chat(body)
    except (ResponsesContextError, ToolTranslationError) as exc:
        raise HTTPException(status_code=400, detail={
            "error": {"type": "unsupported_context", "message": str(exc)}
        }) from exc
    except ToolPairingError as exc:
        diagnostic("tool_pairing_rejected", protocol="responses", reason=exc.reason,
                   call_count=len(exc.call_ids))
        raise HTTPException(status_code=422, detail=exc.as_detail()) from exc
    
    # 消息压缩优化（如果启用）
    state.session_context = SessionContext.from_request(body, getattr(state, "inbound_headers", {}), chat_body)
    if state.enable_optimize_context and HAS_PROJECTION:
        chat_body, proj_stats = project_responses_chat_body(chat_body)
        diagnostic("projection_applied", protocol="responses", **proj_stats)
    
    # 过滤无效的工具定义
    tools = chat_body.get("tools", [])
    if tools:
        original_count = len(tools)
        filtered_tools = []
        filtered_names = []
        
        for tool in tools:
            # 1. 过滤非 function 类型
            if tool.get("type") != "function":
                filtered_names.append(f"{tool.get('type', 'unknown')} (非function类型)")
                continue
            
            # 2. 过滤空 parameters
            func = tool.get("function", {})
            params = func.get("parameters", {})
            if not params or not isinstance(params, dict) or len(params) == 0:
                filtered_names.append(f"{func.get('name', 'unknown')} (空parameters)")
                continue
            
            # 3. 检查 parameters 是否有 type 字段
            if "type" not in params:
                filtered_names.append(f"{func.get('name', 'unknown')} (缺少type)")
                continue
            
            filtered_tools.append(tool)
        
        chat_body["tools"] = filtered_tools
        
        if filtered_names:
            diagnostic("tools_filtered", 
                      original=original_count, 
                      kept=len(filtered_tools), 
                      filtered=filtered_names)
    
    diagnostic("request", protocol="responses", **body_summary(chat_body))
    return await route_model_chat(chat_body, "responses", original=body)


# ============================================================================
# 端点：/v1/messages
# ============================================================================

@app.post("/v1/messages")
async def create_message(request: Request):
    body = await parse_request_body(request)
    
    log_client_request("POST", "/v1/messages", body)
    
    # 转换 Anthropic → Chat
    try:
        chat_body = anthropic_to_chat(body)
    except ToolPairingError as exc:
        diagnostic("tool_pairing_rejected", protocol="anthropic", reason=exc.reason,
                   call_count=len(exc.call_ids))
        raise HTTPException(status_code=422, detail=exc.as_detail()) from exc
    diagnostic("request", protocol="anthropic", **body_summary(chat_body))
    
    return await route_model_chat(chat_body, "anthropic", original=body)


# ============================================================================
# 核心：转发请求到上游
# ============================================================================

def _normalize_tool_choice(tool_choice: Any) -> Any:
    """把 OpenAI 的 object 形式 tool_choice 转成上游接受的 string 形式。

    上游 CodeBuddy 后端（Go）的 Request.tool_choice 字段是 string 类型，
    OpenAI 标准里 `{"type":"function","function":{"name":"X"}}` 这种 object
    形式（强制调用函数 X）会触发 400：cannot unmarshal object into ...
    of type string。此处转换为等价的函数名字符串 "X"（实测上游接受且语义一致）。
    """
    if isinstance(tool_choice, dict):
        name = (tool_choice.get("function") or {}).get("name")
        if name:
            return name
        # {"type": "function"} 但缺 name：退化为 required（强制调用工具）
        if tool_choice.get("type") == "function":
            return "required"
    return tool_choice


def _retry_after_header(response) -> dict[str, str]:
    retry_after = getattr(response, "headers", {}).get("Retry-After")
    return {"Retry-After": retry_after} if retry_after is not None else {}


async def forward_chat(
    body: dict[str, Any],
    protocol: str,
    original: dict[str, Any] | None = None
) -> StreamingResponse | JSONResponse:
    """Forward with bounded account failover before sending a client response."""
    state = get_request_state()
    manager = getattr(state, "account_runtime", None)
    state = copy.copy(state)
    state.session_context = getattr(state, "session_context", None) or SessionContext.from_request(
        original if original is not None else body, getattr(state, "inbound_headers", {}), body,
    )
    attempted: set[str] = set()
    max_attempts = 1
    if manager is not None:
        max_attempts = max(1, len(manager.snapshot()["accounts"]))
    for attempt in range(max_attempts):
        response = await _forward_chat_once(body, protocol, original, state)
        if response.status_code != 429:
            return response
        next_id = await rate_limited_account(
            state, response.headers.get("Retry-After"), attempted, model=body.get("model"),
        )
        if next_id is None or attempt + 1 == max_attempts:
            return response
        state._client = manager.store.get_client(next_id)
        state.traffic_account_id = next_id
        state.account_manager = None
    return response


async def rate_limited_account(state, retry_after, attempted, *, model, account_id=None, eligible_accounts=None):
    """Record a 429 against its original account, even after a manual switch."""
    manager = getattr(state, "account_runtime", None)
    if manager is None:
        return None
    try:
        # 1. Never attribute a delayed response to the newly active account.
        client = manager.store.get_client(account_id) if account_id is not None else state.client
        account_id = manager.account_id_for_client(client)
        if account_id is not None:
            attempted.add(account_id)
        # 2. Use the manager's locked cooldown and same-region selection logic.
        candidate = await asyncio.to_thread(
            manager.handle_rate_limit, client, retry_after, model=model,
            excluded_account_ids=set(attempted), eligible_account_ids=eligible_accounts,
        )
        next_id = manager.account_id_for_client(candidate) if candidate is not None else None
        state.write_log(
            "account_rate_limited", account_id=account_id, model=model, switched_to=next_id,
        )
        return next_id if next_id not in attempted else None
    except Exception as exc:
        # Persistence or selection failures must not hide the provider's 429.
        state.write_log("account_rate_limit_record_failed", error_type=type(exc).__name__)
        return None


async def _forward_chat_once(body, protocol, original, state):
    account_id = getattr(state, 'traffic_account_id', None)
    manager = getattr(state, 'account_runtime', None)
    if account_id is None and manager is not None and hasattr(manager, 'account_id_for_client'):
        account_id = manager.account_id_for_client(state.client)
    provider = 'workbuddy-global' if getattr(getattr(state.client, 'profile', None), 'key', '') == 'global' else 'workbuddy'
    return await traffic.track(provider, account_id, body.get('model', 'auto'),
                               lambda: _forward_chat_once_impl(body, protocol, original, state))


def _observe_workbuddy_send(http, state, model, request_id):
    if not isinstance(state, ProxyState) or not isinstance(state.client, CodeBuddyClient):
        return
    client = state.client

    async def observe(request):
        try:
            fields = await asyncio.to_thread(client.authorization_status, request.headers.get("authorization"))
        except Exception as exc:
            fields = dict(matches_disk=None, check_error=type(exc).__name__)
        state.write_log("workbuddy_auth_send", request_id=request_id, model=model,
                        account_id=getattr(state, "traffic_account_id", None), **fields)

    async def rejected(response):
        if response.status_code == 401:
            challenge = response.headers.get("www-authenticate", "").lower()
            state.write_log("workbuddy_auth_rejected", request_id=request_id, model=model,
                            account_id=getattr(state, "traffic_account_id", None),
                            invalid_token="invalid_token" in challenge,
                            session_revoked="session" in challenge and "revoked" in challenge)

    http.event_hooks["request"].append(observe)
    http.event_hooks["response"].append(rejected)


async def _forward_chat_once_impl(body, protocol, original, state, *, auth_retried=False):
    """One account attempt; any returned stream has already passed HTTP preflight."""
    if isinstance(state, ProxyState) and state.managed_auth:
        await asyncio.to_thread(state.ensure_auth)
    else:
        state.ensure_auth()
    
    diagnostic("upstream_request", protocol=protocol, **body_summary(body))
    
    flash_effort = await resolve_flash_effort(
        state.client, getattr(state, "model_catalog", None), body,
        getattr(state, "model_efforts", None),
    )
    prepared = ChatRequestPreparer(
        client=state.client,
        enable_desensitize=state.enable_desensitize,
        desensitize_body=desensitize_body,
        normalize_tool_choice=_normalize_tool_choice,
        diagnostic=diagnostic,
        prompt_rewriter=getattr(state, "prompt_rewriter", None),
        session_context=getattr(state, "session_context", None),
        model_efforts=getattr(state, "model_efforts", None),
        flash_effort=flash_effort,
    ).prepare(body, protocol)
    stream, upstream_body, url, headers = (
        prepared.stream, prepared.body, prepared.url, prepared.headers,
    )
    await traffic.observe_request(upstream_body)

    async def renew():
        if (auth_retried or not isinstance(state, ProxyState) or not state.managed_auth
                or not isinstance(state.client, CodeBuddyClient)):
            return False
        from codebuddy_proxy.workbuddy_auth import recover
        fields = {}
        changed = await asyncio.to_thread(recover, state.client, headers.get("Authorization"), "llm", fields)
        state.write_log("workbuddy_auth_401", account_id=getattr(state, "traffic_account_id", None),
                        model=upstream_body.get("model"), credential_changed=changed, **fields)
        return changed

    # Keep the original diagnostics after gateway-specific header injection.
    if state.logger:
        ide_headers = {k: v for k, v in headers.items()
                       if k.startswith("X-IDE-") or k == "X-Product-Version" or k == "X-Machine-Id"}
        diagnostic("upstream_ide_headers", **ide_headers)

    if stream:
        # 上游响应头必须在客户端 StreamingResponse 开始之前读取，否则 400 会被包装成 200。
        upstream_client = httpx.AsyncClient(timeout=upstream_timeout('workbuddy'))
        preflight_request_id = uuid.uuid4().hex
        _observe_workbuddy_send(upstream_client, state, upstream_body.get("model"), preflight_request_id)

        async def open_preflight_response():
            # Build a fresh request for each connect attempt; a request that
            # received headers (including 4xx) must never be replayed.
            upstream_request = upstream_client.build_request(
                "POST", url, headers=headers, json=upstream_body
            )
            return await upstream_client.send(upstream_request, stream=True)

        try:
            upstream_response = await retry_upstream_connection(
                open_preflight_response, url, protocol, preflight_request_id,
            )
        except httpx.HTTPError as exc:
            await upstream_client.aclose()
            status = 504 if isinstance(exc, httpx.TimeoutException) else 502
            diagnostic("upstream_connection_error", protocol=protocol, status=status, error=safe_text(str(exc), 1000))
            return JSONResponse(
                status_code=status,
                content={"error": {
                    "type": "upstream_error",
                    "message": f"Upstream connection failed: {exc}",
                    "code": status,
                }},
            )
        except BaseException:
            await upstream_client.aclose()
            raise

        if upstream_response.status_code != 200:
            try:
                error_body = await upstream_response.aread()
                if upstream_response.status_code == 401 and await renew():
                    await upstream_client.aclose()
                    return await _forward_chat_once_impl(body, protocol, original, state, auth_retried=True)
                error_text = error_body.decode("utf-8", errors="replace")
                diagnostic("upstream_error", protocol=protocol,
                           status=upstream_response.status_code, request_id=preflight_request_id,
                           error_bytes=len(error_body))
                try:
                    error_json = json.loads(error_text)
                except (ValueError, TypeError):
                    error_json = {}
                upstream_code = error_json.get("code") if isinstance(error_json, dict) else None
                error_message = (
                    error_json.get("msg") or error_json.get("message") or error_text
                    if isinstance(error_json, dict) else error_text
                )
                rewriter = getattr(state, "prompt_rewriter", None)
                if (rewriter is not None and prepared.prompt_scope and rewriter.mode == "passthrough"
                        and not getattr(state, "prompt_degrade_attempted", False)
                        and should_degrade(upstream_response.status_code, error_text, prepared.sanitized)
                        and rewriter.trigger(prepared.prompt_scope)):
                    await upstream_response.aclose()
                    await upstream_client.aclose()
                    state.prompt_degrade_attempted = True
                    diagnostic("prompt_degraded", protocol=protocol)
                    return await _forward_chat_once_impl(body, protocol, original, state, auth_retried=auth_retried)
                error_info = {
                    "type": "upstream_error",
                    "message": str(error_message)[:1000],
                    "code": upstream_code or upstream_response.status_code,
                }
                fields = error_fields(error_json)
                for source,dest in (('upstream_code','code'),('upstream_error_type','type'),('upstream_reason','message'),('upstream_request_id','request_id')):
                    if source in fields:
                        error_info[dest] = fields[source]
                error_payload = (
                    {"type": "error", "error": error_info}
                    if protocol == "anthropic" else {"error": error_info}
                )
                result = JSONResponse(
                    status_code=upstream_response.status_code, content=error_payload,
                    headers=_retry_after_header(upstream_response),
                )
                from codebuddy_proxy.provider_policies import Failure
                result.provider_failure = Failure.build(upstream_response.status_code,error_json or error_info,_retry_after_header(upstream_response))
                return result
            finally:
                await upstream_response.aclose()
                await upstream_client.aclose()

        return StreamingResponse(
            stream_upstream(
                url, headers, upstream_body, protocol, original,
                prepared_upstream=(upstream_client, upstream_response),
                request_id=preflight_request_id,
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "close"},
        )

    # 非流式：聚合后返回
    try:
        pin = _request_state.set(state)
        try:
            collected = await collect_upstream(url, headers, upstream_body, protocol)
        finally:
            _request_state.reset(pin)
    except HTTPException as exc:
        if exc.status_code == 401 and await renew():
            return await _forward_chat_once_impl(body, protocol, original, state, auth_retried=True)
        rewriter = getattr(state, "prompt_rewriter", None)
        if (rewriter is not None and prepared.prompt_scope and rewriter.mode == "passthrough"
                and not getattr(state, "prompt_degrade_attempted", False)
                and should_degrade(exc.status_code, json.dumps(exc.detail, ensure_ascii=False), prepared.sanitized)
                and rewriter.trigger(prepared.prompt_scope)):
            diagnostic("prompt_degraded", protocol=protocol)
            state.prompt_degrade_attempted = True
            return await _forward_chat_once_impl(body, protocol, original, state, auth_retried=auth_retried)
        if exc.status_code != 429:
            raise
        response = JSONResponse(
            status_code=429, content={"detail": exc.detail}, headers=exc.headers,
        )
        if hasattr(exc,'provider_failure'):
            response.provider_failure = exc.provider_failure
        return response
    return JSONResponse(content=convert_nonstream(collected, protocol, original))


# ============================================================================
# 异步流式转发（核心改进）
# ============================================================================

def _build_openai_flush_chunk(residual: str, last_chunk_id: str,
                              last_chunk_created: int, last_chunk_model: str) -> dict:
    """构造流结束 flush 时发出的 OpenAI ChatCompletionChunk。

    必须补全顶层 id/object/created/model 字段，否则严格解析的客户端
    （如 grok）会报 `serialization error: missing field id`。
    """
    return {
        "id": last_chunk_id,
        "object": "chat.completion.chunk",
        "created": last_chunk_created,
        "model": last_chunk_model,
        "choices": [{
            "index": 0,
            "delta": {"content": residual},
        }],
    }


def exception_details(exc: BaseException) -> dict[str, Any]:
    """Keep bounded cause/group details, including native socket error codes."""
    chain: list[dict[str, Any]] = []
    seen: set[int] = set()

    def visit(error: BaseException, parent: int | None = None, relation: str = "root") -> None:
        if id(error) in seen or len(chain) >= 16:
            return
        seen.add(id(error))
        index = len(chain)
        item: dict[str, Any] = {
            "type": type(error).__name__, "message": safe_text(str(error), 1000),
            "parent": parent, "relation": relation,
        }
        for key in ("errno", "winerror"):
            value = getattr(error, key, None)
            if isinstance(value, int):
                item[key] = value
        chain.append(item)
        cause = error.__cause__
        if cause is not None:
            visit(cause, index, "cause")
        # HTTPX/HTTPCore can suppress a context while mapping transport errors.
        # It still contains the original socket error and is needed for diagnostics.
        if error.__context__ is not None:
            relation = "suppressed_context" if error.__suppress_context__ else "context"
            visit(error.__context__, index, relation)
        # getattr also supports AnyIO's exception-group backport on Python 3.10.
        for child in getattr(error, "exceptions", ()):
            if isinstance(child, BaseException):
                visit(child, index, "group_member")

    visit(exc)
    return {"error_type": type(exc).__name__, "exception_chain": chain}


async def retry_upstream_connection(open_response, url, protocol, request_id):
    """Retry only failures to establish a connection, before any HTTP response."""
    state = get_state()
    target = httpx.URL(url)
    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            return await open_response()
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            retrying = attempt < max_attempts
            delay = 0.5 * 2 ** (attempt - 1) if retrying else 0
            event = "upstream_connect_retry" if retrying else "upstream_connect_failed"
            details = {
                "protocol": protocol, "request_id": request_id,
                "upstream_host": target.host,
                "upstream_port": target.port or (443 if target.scheme == "https" else 80),
                "attempt": attempt, "max_attempts": max_attempts,
                "retry_delay": delay, "error": safe_text(str(exc), 1000), **exception_details(exc),
            }
            diagnostic(event, **details)
            state.write_log(event, **details)
            if not retrying:
                raise
            await asyncio.sleep(delay)


@asynccontextmanager
async def open_upstream_stream(client, url, headers, body, protocol, request_id):
    """Open the stream with bounded connect retries; never replay a response."""
    async with AsyncExitStack() as stack:
        response = await retry_upstream_connection(
            lambda: stack.enter_async_context(
                client.stream("POST", url, headers=headers, json=body)
            ),
            url, protocol, request_id,
        )
        yield response


@asynccontextmanager
async def _prepared_upstream_response(client: httpx.AsyncClient, response: httpx.Response):
    """Take ownership of the already-open HTTP response and client."""
    try:
        yield response
    finally:
        await response.aclose()
        await client.aclose()


async def stream_upstream(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    protocol: str,
    original: dict[str, Any] | None,
    prepared_upstream: tuple[httpx.AsyncClient, httpx.Response] | None = None,
    request_id: str | None = None,
):
    """异步流式转发上游响应到客户端。
    
    关键改进：
    1. 使用 httpx.AsyncClient 异步请求
    2. aiter_lines() 自动处理行分割和超时
    3. 记录流开始/进度/完成日志
    """
    state = get_state()
    stream_start_time = time.time()
    request_id = request_id or uuid.uuid4().hex
    outcome = "cancelled"
    
    # 【日志】流开始
    state.write_log("stream_started", protocol=protocol, timestamp=stream_start_time,
                    request_id=request_id)
    diagnostic("stream_started", protocol=protocol, request_id=request_id)
    
    
    anthropic_state = AnthropicStreamConverter(
        (original or {}).get("model", "default")
    ) if protocol == "anthropic" and AnthropicStreamConverter else None
    
    # Responses 协议转换器（使用传入的 body 参数）
    responses_state = ResponsesStreamConverter(
        model=body.get("model", "auto"), original=original
    ) if protocol == "responses" and ResponsesStreamConverter else None
    
    # DSML 缓冲区（用于处理可能的文本标记格式工具调用）
    dsml_buffer = DSMLStreamBuffer()
    reasoning_normalizer = ReasoningNormalizer()
    
    # 【修复 B1】原生流式 tool_calls name 缓存
    # 上游首 chunk 带完整 name，后续 chunk name 为空但有 arguments 分片
    # 维护 name 缓存防止空值覆盖
    native_tool_name_by_index: dict[int, str] = {}
    
    # 【修复】跟踪上游实际状态码，避免finally块硬编码status=200导致日志误导
    actual_status = None
    response_text = ""
    chunk_count = 0
    done_seen = False
    # 1. Never keep a second copy of an entire stream for diagnostics.
    raw_bytes = 0
    last_progress_log = stream_start_time
    detected_tool_calls = []
    # 【修复 C3】记录最后一个上游 chunk 的元数据，供流结束 flush 时复用，
    # 保证 final_chunk 补全 OpenAI ChatCompletionChunk 必需的顶层字段
    last_chunk_id: str = ""
    last_chunk_created: int = 0
    last_chunk_model: str = ""
    try:
        # Existing direct stream_upstream callers remain supported. The HTTP
        # endpoint supplies a pre-opened response to preserve upstream status.
        timeout_config = upstream_timeout('workbuddy')
        async with (nullcontext() if prepared_upstream else httpx.AsyncClient(timeout=timeout_config)) as client:
            async with (
                _prepared_upstream_response(*prepared_upstream)
                if prepared_upstream else open_upstream_stream(client, url, headers, body, protocol, request_id)
            ) as resp:
                actual_status = resp.status_code
                if resp.status_code != 200:
                    outcome = "failed"
                    error_body = await resp.aread()
                    error_text = error_body.decode("utf-8", "replace")
                    
                    
                    # 【诊断】记录 400 错误时的工具定义
                    if resp.status_code == 400:
                        tools = body.get("tools", [])
                        diagnostic("upstream_400_error",
                                   status=resp.status_code,
                                   request_id=request_id, tool_count=len(tools))
                    diagnostic("upstream_error", protocol=protocol,
                        status=resp.status_code,
                        request_id=request_id, error_bytes=len(error_body))
                    
                    # 返回结构化错误（包含详细信息）
                    if protocol == "anthropic":
                        # Anthropic error format
                        error_event = {
                            "type": "error",
                            "error": {
                                "type": "api_error",
                                "message": f"Upstream API error (HTTP {resp.status_code}): {error_text[:200]}"
                            }
                        }
                        yield f"event: error\ndata: {json.dumps(error_event, ensure_ascii=False)}\n\n".encode()
                    else:
                        # OpenAI error format
                        error_chunk = {
                            "error": {
                                "message": f"Upstream API error (HTTP {resp.status_code})",
                                "type": "upstream_error",
                                "code": resp.status_code,
                                "details": error_text[:500]
                            }
                        }
                        yield f"data: {json.dumps(error_chunk, ensure_ascii=False)}\n\n".encode()
                    
                    return
                
                outcome = "incomplete"
                diagnostic("upstream_response", protocol=protocol, status=resp.status_code)
                
                # 【配置】超时策略 - 双重超时机制
                # 1. 空闲超时（idle timeout）：连续N秒没有新chunk → 超时
                # 2. 总时长上限（total duration）：绝对时长限制，防止无限期占用
                client_timeout = body.get("max_stream_duration")
                client_idle_timeout = body.get("max_idle_duration")
                
                # 空闲超时默认使用 WorkBuddy 读取超时，客户端可配置（10-300秒）
                if client_idle_timeout is not None:
                    MAX_IDLE_DURATION = min(max(int(client_idle_timeout), 10), 300)
                else:
                    MAX_IDLE_DURATION = upstream_timeout('workbuddy').read
                
                # 总时长上限：默认30分钟，客户端可配置（最大2小时）
                if client_timeout is not None:
                    MAX_TOTAL_DURATION = min(max(int(client_timeout), 60), 7200)
                else:
                    MAX_TOTAL_DURATION = 1800  # 30分钟绝对上限
                
                async for line in timed_lines(resp.aiter_lines(), MAX_IDLE_DURATION, MAX_TOTAL_DURATION):

                    # 【日志】进度记录（每10个chunk且间隔5秒）
                    if chunk_count > 0 and chunk_count % 10 == 0:
                        now = time.time()
                        if now - last_progress_log >= 5:
                            diagnostic("stream_progress", protocol=protocol,
                                chunks=chunk_count,
                                elapsed=round(now - stream_start_time, 2))
                            last_progress_log = now
                    line = line.strip()
                    if state.verbose_llm:
                        raw_bytes += len(line.encode("utf-8"))
                    
                    if not line.startswith("data:"):
                        continue
                    
                    data = line[5:].strip()
                    if data == "[DONE]":
                        done_seen = True
                        break
                    
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue

                    if not isinstance(chunk, dict):
                        continue
                    if chunk.get("error"):
                        upstream_error = chunk["error"]
                        if isinstance(upstream_error, dict):
                            message = str(upstream_error.get("message") or upstream_error)
                        else:
                            message = str(upstream_error)
                        diagnostic("upstream_stream_error_event", protocol=protocol,
                                   chunks=chunk_count)
                        if protocol == "responses" and responses_state:
                            for event_name, event_data in responses_state.fail(
                                "upstream_stream_error", message
                            ):
                                if event_name == 'response.failed' and isinstance(upstream_error,dict):
                                    from codebuddy_proxy.provider_policies import Failure
                                    event_data['response']['error'].update(Failure.build(200,upstream_error).error())
                                yield f"event: {event_name}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n".encode()
                        elif protocol == "anthropic":
                            payload = {"type": "error", "error": {
                                "type": "api_error", "message": message
                            }}
                            if isinstance(upstream_error,dict):
                                from codebuddy_proxy.provider_policies import Failure
                                payload['error'].update(Failure.build(200,upstream_error).error())
                            yield f"event: error\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()
                        else:
                            yield f"data: {json.dumps({'error': upstream_error}, ensure_ascii=False)}\n\n".encode()
                        return

                    chunk = reasoning_normalizer.normalize(chunk)
                    if chunk is None:
                        continue
                    traffic.observe_chunk(chunk)
                    chunk_count += 1
                    
                    # 【修复 C3】记录最后一个上游 chunk 的元数据，供流结束 flush 复用
                    if chunk.get("id"):
                        last_chunk_id = chunk["id"]
                    if chunk.get("created"):
                        last_chunk_created = chunk["created"]
                    if chunk.get("model"):
                        last_chunk_model = chunk["model"]
                    
                    # 提取当前 chunk 的原生 tool_calls（三种协议共享）。
                    # 注意：必须在协议分支之前定义，responses/anthropic 分支
                    # 的 B2 覆盖条件也会引用它（原生 tool_calls 存在时不覆盖）。
                    native_tool_calls = (
                        ((chunk.get("choices") or [{}])[0].get("delta") or {}).get("tool_calls")
                    )
                    
                    # 根据协议转换事件
                    if protocol == "openai":
                        # 【修复 Bug B3】删除空 finish_reason 字段
                        # 上游可能返回 "finish_reason": "" 或 null，导致客户端序列化失败
                        # 完全删除该字段，只保留真实的 stop/tool_calls/length/content_filter
                        if "choices" in chunk:
                            for choice in chunk["choices"]:
                                if "finish_reason" in choice and (choice["finish_reason"] == "" or choice["finish_reason"] is None):
                                    del choice["finish_reason"]
                        
                        # 【修复 Bug 2】原生流式 tool_calls name 缓存
                        # 首 chunk 带完整 name，后续 chunk name 为空但带 arguments 分片，
                        # 这里按 index 缓存 name 并回填（native_tool_calls 已在协议分支前提取）
                        if native_tool_calls:
                            for tc in native_tool_calls:
                                idx = tc.get("index", 0)
                                fn = tc.get("function") or {}
                                nm = fn.get("name") or ""
                                
                                # 首次出现非空 name：记录到缓存
                                if nm:
                                    native_tool_name_by_index[idx] = nm
                                # 后续空 name：从缓存回填
                                elif idx in native_tool_name_by_index:
                                    if "function" not in tc:
                                        tc["function"] = {}
                                    tc["function"]["name"] = native_tool_name_by_index[idx]
                        
                        # 提取 content 并通过 DSML 缓冲区处理
                        chunk_content = str(
                            ((chunk.get("choices") or [{}])[0].get("delta") or {}).get("content") or ""
                        )
                        
                        if chunk_content:
                            # 使用 DSML 缓冲区处理（清理标记，检测工具调用）
                            cleaned_content, chunk_tool_calls = dsml_buffer.add_chunk(chunk_content)
                            
                            # 累积清理后的文本
                            if cleaned_content:
                                response_text += cleaned_content
                            
                            # 记录检测到的工具调用
                            if chunk_tool_calls:
                                detected_tool_calls.extend(chunk_tool_calls)
                            
                            # 修改 chunk 中的 content 为清理后的内容
                            if "choices" in chunk and len(chunk["choices"]) > 0:
                                if "delta" not in chunk["choices"][0]:
                                    chunk["choices"][0]["delta"] = {}
                                chunk["choices"][0]["delta"]["content"] = cleaned_content
                        
                        # 【修复 Bug B2】仅当 chunk 不含原生 tool_calls 时，才使用 DSML 解析的工具调用
                        # DSML 用于兜底：处理上游以文本标记返回工具调用的场景
                        # 如果 chunk 已有原生 delta.tool_calls，原样透传，绝不覆盖
                        if detected_tool_calls and dsml_buffer.should_emit_tool_calls() and not native_tool_calls:
                            if "choices" in chunk and len(chunk["choices"]) > 0:
                                chunk["choices"][0]["finish_reason"] = "tool_calls"
                                # 将检测到的工具调用转换为 OpenAI 格式
                                chunk["choices"][0]["delta"]["tool_calls"] = [
                                    {
                                        "index": idx,
                                        "id": f"call_{uuid.uuid4().hex[:24]}",
                                        "type": "function",
                                        "function": {
                                            "name": tc["name"],
                                            "arguments": json.dumps(tc["input"], ensure_ascii=False)
                                        }
                                    }
                                    for idx, tc in enumerate(detected_tool_calls)
                                ]
                        
                        yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode()
                    
                    elif protocol == "responses" and responses_state:
                        # 【修复】提取 content 并通过 DSML 缓冲区处理
                        chunk_content = str(
                            ((chunk.get("choices") or [{}])[0].get("delta") or {}).get("content") or ""
                        )
                        
                        if chunk_content:
                            # 使用 DSML 缓冲区处理（清理标记，检测工具调用）
                            cleaned_content, chunk_tool_calls = dsml_buffer.add_chunk(chunk_content)
                            
                            # 累积清理后的文本
                            if cleaned_content:
                                response_text += cleaned_content
                            
                            # 记录检测到的工具调用
                            if chunk_tool_calls:
                                detected_tool_calls.extend(chunk_tool_calls)
                            
                            # 修改 chunk 中的 content 为清理后的内容
                            if "choices" in chunk and len(chunk["choices"]) > 0:
                                if "delta" not in chunk["choices"][0]:
                                    chunk["choices"][0]["delta"] = {}
                                chunk["choices"][0]["delta"]["content"] = cleaned_content
                            
                            # 【修复 Bug B2】仅当 chunk 不含原生 tool_calls 时，才使用 DSML 解析的工具调用
                            if chunk_tool_calls and dsml_buffer.should_emit_tool_calls() and not native_tool_calls:
                                if "choices" in chunk and len(chunk["choices"]) > 0:
                                    chunk["choices"][0]["finish_reason"] = "tool_calls"
                                    chunk["choices"][0]["delta"]["tool_calls"] = [
                                        {
                                            "index": idx,
                                            "id": f"call_{uuid.uuid4().hex[:24]}",
                                            "type": "function",
                                            "function": {
                                                "name": tc["name"],
                                                "arguments": json.dumps(tc["input"], ensure_ascii=False)
                                            }
                                        }
                                        for idx, tc in enumerate(detected_tool_calls)
                                    ]
                        
                        # 使用 ResponsesStreamConverter 转换事件（此时 chunk 已经被清理）
                        events = responses_state.feed_chunk(chunk)
                        for event_name, event_data in events:
                            yield f"event: {event_name}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n".encode()
                    elif protocol == "anthropic" and anthropic_state:
                        # 提取 content 并通过 DSML 缓冲区处理
                        chunk_content = str(
                            ((chunk.get("choices") or [{}])[0].get("delta") or {}).get("content") or ""
                        )
                        
                        if chunk_content:
                            # 使用 DSML 缓冲区处理（清理标记，检测工具调用）
                            cleaned_content, chunk_tool_calls = dsml_buffer.add_chunk(chunk_content)
                            
                            # 累积清理后的文本
                            if cleaned_content:
                                response_text += cleaned_content
                            
                            # 记录检测到的工具调用
                            if chunk_tool_calls:
                                detected_tool_calls.extend(chunk_tool_calls)
                            
                            # ✅ 关键修复：在传递给 AnthropicStreamConverter 之前，先修改 chunk
                            if "choices" in chunk and len(chunk["choices"]) > 0:
                                if "delta" not in chunk["choices"][0]:
                                    chunk["choices"][0]["delta"] = {}
                                # 使用清理后的内容替换原始内容
                                chunk["choices"][0]["delta"]["content"] = cleaned_content
                            
                            # 【修复 Bug B2】仅当 chunk 不含原生 tool_calls 时，才使用 DSML 解析的工具调用
                            if chunk_tool_calls and dsml_buffer.should_emit_tool_calls() and not native_tool_calls:
                                if "choices" in chunk and len(chunk["choices"]) > 0:
                                    chunk["choices"][0]["finish_reason"] = "tool_calls"
                                    chunk["choices"][0]["delta"]["tool_calls"] = [
                                        {
                                            "index": idx,
                                            "id": call.get("id", f"call_{uuid.uuid4().hex[:24]}"),
                                            "type": "function",
                                            "function": {
                                                "name": call["function"]["name"],
                                                "arguments": call["function"]["arguments"]
                                            }
                                        }
                                        for idx, call in enumerate(chunk_tool_calls)
                                    ]
                        
                        # 转换为 Anthropic 事件（此时 chunk 已经被清理）
                        events = anthropic_state.feed_chunk(chunk)
                        for event_name, event_data in events:
                            yield f"event: {event_name}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n".encode()
                
                # 未看到上游 [DONE]：不能把断流/超时伪装成成功完成。
                if not done_seen:
                    diagnostic("upstream_stream_incomplete", protocol=protocol, chunks=chunk_count)
                    if protocol == "responses" and responses_state:
                        for event_name, event_data in responses_state.fail(
                            "upstream_stream_incomplete", "Upstream stream ended without [DONE]"
                        ):
                            yield f"event: {event_name}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n".encode()
                    elif protocol == "anthropic":
                        yield b'event: error\ndata: {"type":"error","error":{"type":"api_error","message":"Upstream stream ended without [DONE]"}}\n\n'
                    else:
                        yield b'data: {"error":{"type":"upstream_error","message":"Upstream stream ended without [DONE]"}}\n\n'
                    return

                # 发送结束事件
                if protocol == "responses" and responses_state:
                    # 【修复】流结束前强制刷新 DSML 缓冲区残留内容
                    residual = dsml_buffer.flush()
                    if residual:
                        for event_name, event_data in responses_state.feed_chunk({
                            "choices": [{"index": 0, "delta": {"content": residual}}]
                        }):
                            yield f"event: {event_name}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n".encode()
                    # 使用 ResponsesStreamConverter 的 finish() 方法发出完整事件序列
                    for event_name, event_data in responses_state.finish():
                        yield f"event: {event_name}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n".encode()
                    
                    # 【修复】发送SSE流结束标记，防止客户端持续等待
                    yield b"data: [DONE]\n\n"
                
                elif protocol == "anthropic" and anthropic_state:
                    # 【修复】流结束前强制刷新 DSML 缓冲区残留内容
                    residual = dsml_buffer.flush()
                    if residual:
                        for event_name, event_data in anthropic_state.feed_chunk({
                            "choices": [{"index": 0, "delta": {"content": residual}}]
                        }):
                            yield f"event: {event_name}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n".encode()
                    for event_name, event_data in anthropic_state.finish():
                        yield f"event: {event_name}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n".encode()
                    
                    # 【修复】发送SSE流结束标记，防止客户端持续等待（与Responses协议保持一致）
                    # 虽然Anthropic有message_stop事件，但明确的[DONE]标记能确保客户端立即处理最后的内容
                    yield b"data: [DONE]\n\n"
                
                elif protocol == "openai":
                    # 【修复】流结束前强制刷新 DSML 缓冲区残留内容，避免含 '<' 的
                    # 普通文本（如文档中举例的工具调用标签）被永久扣留而截断输出
                    residual = dsml_buffer.flush()
                    if residual:
                        response_text += residual
                        final_chunk = _build_openai_flush_chunk(
                            residual, last_chunk_id, last_chunk_created, last_chunk_model
                        )
                        yield f"data: {json.dumps(final_chunk, ensure_ascii=False)}\n\n".encode()
                    yield b"data: [DONE]\n\n"

        outcome = "completed" if done_seen else "incomplete"

    except httpx.TimeoutException as exc:
        if isinstance(exc, StreamLimitTimeout):
            event = "stream_idle_timeout" if exc.kind == "idle" else "stream_total_duration_exceeded"
            diagnostic(event, protocol=protocol, chunks=chunk_count, elapsed=round(time.time() - stream_start_time, 2))
            state.write_log(event, protocol=protocol, chunks=chunk_count, elapsed=round(time.time() - stream_start_time, 2))
        outcome = "failed"
        # 【日志】超时
        details = {"request_id": request_id, **exception_details(exc)}
        diagnostic("stream_timeout", protocol=protocol, chunks=chunk_count,
            elapsed=round(time.time() - stream_start_time, 2), error=safe_text(str(exc), 1000), **details)
        state.write_log("stream_timeout", protocol=protocol, chunks=chunk_count,
                        error=safe_text(str(exc), 1000), **details)
        
        error_msg = f"stream timeout after {chunk_count} chunks"
        if protocol == "responses" and responses_state:
            for event_name, event_data in responses_state.fail("upstream_timeout", error_msg):
                yield f"event: {event_name}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n".encode()
        elif protocol == "anthropic":
            payload = {"type": "error", "error": {"type": "api_error", "message": error_msg}}
            yield f"event: error\ndata: {json.dumps(payload)}\n\n".encode()
        else:
            yield f"data: {json.dumps({'error': {'type': 'timeout_error', 'message': error_msg}})}\n\n".encode()
    
    except Exception as exc:
        outcome = "failed"
        # 【日志】其他错误
        details = {"request_id": request_id, **exception_details(exc)}
        diagnostic("stream_error", protocol=protocol, chunks=chunk_count,
            elapsed=round(time.time() - stream_start_time, 2), error=safe_text(str(exc), 1000), **details)
        state.write_log("stream_error", protocol=protocol, chunks=chunk_count,
                        error=safe_text(str(exc), 1000), **details)
        
        error_msg = f"Upstream stream error: {exc}"
        if protocol == "responses" and responses_state:
            for event_name, event_data in responses_state.fail("upstream_stream_error", error_msg):
                yield f"event: {event_name}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n".encode()
        elif protocol == "anthropic":
            payload = {"type": "error", "error": {"type": "api_error", "message": error_msg}}
            yield f"event: error\ndata: {json.dumps(payload)}\n\n".encode()
        else:
            yield f"data: {json.dumps({'error': {'type': 'upstream_error', 'message': error_msg}})}\n\n".encode()
    
    except (asyncio.CancelledError, GeneratorExit):
        outcome = "cancelled"
        raise

    finally:
        # 【日志】流完成
        if state.verbose_llm:
            # 2. Correlate stream size with the request and completion summary.
            state.write_log("upstream_response", protocol=protocol, request_id=request_id,
                            body_bytes=raw_bytes, status=actual_status, method="POST", path="/v2/chat/completions")
        
        logged_text = (
            anthropic_state.text if anthropic_state
            else responses_state.text if responses_state
            else response_text
        )
        stream_duration = round(time.time() - stream_start_time, 2)
        
        log_upstream_response(protocol, logged_text, stream=True,
                            chunk_count=chunk_count, duration=stream_duration,
                            upstream_done=done_seen, outcome=outcome,
                            request_id=request_id, status=actual_status)


# ============================================================================
# 异步聚合流式响应
# ============================================================================

async def collect_upstream(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    protocol: str
) -> dict[str, Any]:
    """聚合上游流式响应为单个 JSON 对象（非流式场景）。"""
    state = get_state()
    request_id = uuid.uuid4().hex
    
    usage = None
    finish_reason = None
    content = ""
    reasoning = ""
    reasoning_normalizer = ReasoningNormalizer()
    tool_calls_dict: dict[int, dict] = {}  # 使用 dict 按 index 累加
    done_seen = False
    # DSML 缓冲区
    dsml_buffer = DSMLStreamBuffer()
    
    try:
        # Use the configured WorkBuddy upstream timeouts.
        timeout_config = upstream_timeout('workbuddy')
        async with httpx.AsyncClient(timeout=timeout_config) as client:
            _observe_workbuddy_send(client, get_request_state(), body.get("model"), request_id)
            async with open_upstream_stream(client, url, headers, body, protocol, request_id) as resp:
                if resp.status_code != 200:
                    error_body = await resp.aread()
                    rejection = HTTPException(
                        status_code=resp.status_code,
                        detail={"error": {"message": error_body.decode("utf-8", "replace")[:500], "type": "upstream_error"}},
                        headers=_retry_after_header(resp),
                    )
                    from codebuddy_proxy.provider_policies import Failure
                    try:
                        raw_error = json.loads(error_body[:8192])
                    except (ValueError,UnicodeError):
                        raw_error = rejection.detail
                    rejection.provider_failure = Failure.build(resp.status_code,raw_error,_retry_after_header(resp))
                    raise rejection
                
                async for line in resp.aiter_lines():
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue
                    
                    data = line[5:].strip()
                    if data == "[DONE]":
                        done_seen = True
                        break
                    
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    
                    if chunk.get("error"):
                        from codebuddy_proxy.provider_policies import Failure
                        rejection = HTTPException(status_code=502, detail={"error": {
                            "type": "upstream_error", "message": "Upstream emitted an error event"}})
                        rejection.provider_failure = Failure.build(200,chunk['error'],_retry_after_header(resp))
                        raise rejection
                    chunk = reasoning_normalizer.normalize(chunk)
                    if chunk is None:
                        continue
                    traffic.observe_chunk(chunk)
                    usage = chunk.get("usage") or usage
                    
                    for choice in chunk.get("choices") or []:
                        finish_reason = choice.get("finish_reason") or finish_reason
                        delta = choice.get("delta") or {}
                        reasoning += delta.get("reasoning_content") or ""
                        
                        # 处理 content（可能包含 DSML）
                        if delta.get("content"):
                            chunk_content = delta["content"]
                            
                            # 使用 DSML 缓冲区处理
                            cleaned_content, detected_tool_calls = dsml_buffer.add_chunk(chunk_content)
                            
                            # 调试日志：记录 DSML 解析结果
                            if detected_tool_calls:
                                diagnostic("dsml_detected", 
                                          tool_count=len(detected_tool_calls),
                                          tools=[tc["function"]["name"] for tc in detected_tool_calls])
                            
                            # 累积清理后的 content
                            if cleaned_content:
                                content += cleaned_content
                            
                            # 如果检测到 tool_calls，添加到 dict 中
                            if detected_tool_calls:
                                for detected_call in detected_tool_calls:
                                    # 找到下一个可用的 index
                                    next_idx = len(tool_calls_dict)
                                    tool_calls_dict[next_idx] = detected_call
                        
                        # 处理原生 tool_calls（使用 dict 累加，避免预填充）
                        if delta.get("tool_calls"):
                            for tc in delta["tool_calls"]:
                                idx = tc.get("index", 0)
                                if idx not in tool_calls_dict:
                                    tool_calls_dict[idx] = {
                                        "id": "", 
                                        "type": "function", 
                                        "function": {"name": "", "arguments": ""}
                                    }
                                
                                if tc.get("id"):
                                    tool_calls_dict[idx]["id"] = tc["id"]
                                if tc.get("function", {}).get("name"):
                                    tool_calls_dict[idx]["function"]["name"] = tc["function"]["name"]
                                if tc.get("function", {}).get("arguments"):
                                    tool_calls_dict[idx]["function"]["arguments"] += tc["function"]["arguments"]
    
    except httpx.HTTPError as exc:
        details = {"protocol": protocol, "request_id": request_id,
                   "error": safe_text(str(exc), 1000), **exception_details(exc)}
        diagnostic("upstream_error", **details)
        state.write_log("upstream_error", **details)
        raise HTTPException(status_code=502, detail={"error": {"message": f"upstream error: {exc}", "type": "upstream_error"}})
    
    if not done_seen:
        raise HTTPException(status_code=502, detail={"error": {
            "type": "upstream_error", "message": "Upstream stream ended without [DONE]"}})
    content += dsml_buffer.flush()

    # 转换为 list 并过滤掉无效的 tool_calls（name 为空的）
    tool_calls = [
        v for k, v in sorted(tool_calls_dict.items()) 
        if v["function"]["name"]
    ]
    
    # 如果检测到 DSML tool_calls，修改 finish_reason
    if tool_calls and dsml_buffer.should_emit_tool_calls():
        finish_reason = "tool_calls"
    
    
    log_upstream_response(protocol, content, stream=False, request_id=request_id)
    return {
        "id": "chatcmpl-" + uuid.uuid4().hex,
        "object": "chat.completion",
        "created": now_s(),
        "model": body.get("model", "auto"),
        "choices": [{
            "index": 0,
            "message": {
                "role": "assistant",
                "content": content,
                **({"reasoning_content": reasoning} if reasoning else {}),
                "tool_calls": tool_calls if tool_calls else None
            },
            "finish_reason": finish_reason or "stop"
        }],
        "usage": usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    }


# ============================================================================
# 协议转换
# ============================================================================

def convert_nonstream(data: dict[str, Any], protocol: str, original: dict[str, Any] | None) -> dict[str, Any]:
    """Convert a collected response via the protocol's registered formatter."""
    return format_nonstream_response(data, protocol, original, now_s)


# ============================================================================
# 启动
# ============================================================================

def run_http_server(*, host: str, port: int, windows_loop: str = "selector") -> None:
    """Avoid Windows Proactor's noisy WinError 64 accept failures.

    Newer Uvicorn versions choose a Proactor loop explicitly, ignoring the
    asyncio event-loop policy. Older versions use that policy instead. Use
    the corresponding selector mechanism without affecting non-Windows hosts.
    """
    options: dict[str, Any] = {"host": host, "port": port, "log_level": "warning"}
    if sys.platform == "win32" and windows_loop == "selector":
        if hasattr(uvicorn.Config, "get_loop_factory"):
            options["loop"] = asyncio.SelectorEventLoop
        else:
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    uvicorn.run(app, **options)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CodeBuddy local API proxy")
    parser.add_argument("--host", default=os.getenv("CODEBUDDY_PROXY_HOST", "127.0.0.1"),
                        help="监听地址")
    parser.add_argument("--port", type=int, default=int(os.getenv("CODEBUDDY_PROXY_PORT", "8787")),
                        help="监听端口")
    parser.add_argument(
        "--windows-loop",
        choices=("selector", "proactor"),
        default="selector",
        help="仅 Windows 生效：默认 selector 避免 WinError 64；可选 proactor 保留原行为",
    )
    parser.add_argument(
        "--global",
        dest="global_mode",
        action="store_true",
        help="使用国际版 CodeBuddy（默认使用国内版）",
    )
    parser.add_argument(
        "--endpoint",
        default=None,
        help="CodeBuddy 后端地址；显式值优先于 profile 默认值和 CODEBUDDY_ENDPOINT",
    )
    parser.add_argument("--session-file", type=pathlib.Path,
                        help="会话文件路径（默认按 backend profile 隔离）")
    parser.add_argument(
        "--accounts-dir", type=pathlib.Path,
        default=pathlib.Path.home() / ".workbuddy2api" / "accounts",
        help="独立账号库目录；管理页位于 /admin",
    )
    parser.add_argument("--mock-dir", type=pathlib.Path,
                        help="只使用指定目录中的真实响应 fixture，不访问 CodeBuddy 后端")
    default_log_file = pathlib.Path(
        os.getenv(
            "CODEBUDDY_PROXY_LOG_FILE",
            str(pathlib.Path.home() / ".workbuddy2api" / "codebuddy-proxy.jsonl"),
        )
    ).expanduser()
    parser.add_argument(
        "--log-file",
        type=pathlib.Path,
        default=default_log_file,
        help="记录结构化诊断的 JSONL 文件（默认 ~/.workbuddy2api/codebuddy-proxy.jsonl）",
    )
    parser.add_argument("--desensitize", action="store_true",
                        help="启用脱敏处理，对 system 消息中的敏感词插入零宽空格（缓解审核误拦）")
    parser.add_argument("--prompt-mode", choices=("passthrough", "custom"), default="passthrough",
                        help="提示词模式：保留客户端指令，或使用网关自定义 system")
    parser.add_argument("--prompt-file", type=pathlib.Path,
                        help="custom 模式的 UTF-8 system 提示词文件")
    parser.add_argument("--model-efforts-file", type=pathlib.Path,
                        help="模型默认思考档位 JSON 对象文件")
    parser.add_argument("--optimize-context", action="store_true",
                        help="启用消息压缩优化（仅 /v1/responses），大幅减少 token 使用（适用于 Codex CLI 等长上下文场景）")
    parser.add_argument("--login", action="store_true",
                        help="启动时执行浏览器登录/账户查询")
    parser.add_argument("--no-browser", action="store_true",
                        help="登录时不自动打开浏览器")
    parser.add_argument("--verbose-llm", action="store_true",
                        help="log per-message metadata and stream sizes without raw LLM content")
    parser.add_argument(
        "--static-models",
        action="store_true",
        help="仅使用当前 backend 的本地模型资源，不请求上游模型目录",
    )
    parser.add_argument(
        "--config-cache-ttl",
        type=int,
        default=int(os.getenv("CODEBUDDY_CONFIG_CACHE_TTL", str(MODEL_CATALOG_TTL))),
        help="WorkBuddy 模型目录缓存时间（秒，默认 86400）",
    )
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    args = build_parser().parse_args(argv)
    args.log_file = args.log_file.expanduser()
    return args


def initialize_account_manager(args, resolved_backend):
    """Import legacy identities once and restore a persisted active account.

    Reading legacy files never refreshes or rewrites them. A forced login
    always uses a temporary session, so --login cannot overwrite an old user.
    """
    from codebuddy_proxy.account_store import AccountStore
    from codebuddy_proxy.account_manager import AccountManager

    store = AccountStore(args.accounts_dir)
    from buddy_agent_auth.providers.codebuddy.bootstrap import prepare_account_store
    prepare_account_store(
        store, resolved_backend, global_mode=args.global_mode, endpoint=args.endpoint,
        session_file=args.session_file, login=args.login, no_browser=args.no_browser,
        environment_endpoint=os.getenv("CODEBUDDY_ENDPOINT"), client_class=CodeBuddyClient,
        on_incompatible=lambda backend: print(
            f"Skipped incompatible legacy session for {backend}", file=sys.stderr),
    )
    manager = AccountManager(store)
    # The empty fallback preserves the requested profile for health/models.
    # Managed requests cannot start browser login or write to a legacy file.
    fallback = CodeBuddyClient(backend=resolve_backend(
        profile=resolved_backend.profile, endpoint=resolved_backend.endpoint,
        session_file=store.root / ".unlinked-session.json", environment={},
    ))
    return manager, manager.client or fallback


def _run_proxy(args: argparse.Namespace) -> int:
    global proxy_state
    try:
        from importlib.metadata import version, PackageNotFoundError
        try:
            auth_version = version("buddy-agent-auth")
        except PackageNotFoundError:
            auth_version = "source"
        missing = [name for name in ("authorization_status", "refresh_rejected")
                   if not callable(getattr(CodeBuddyClient, name, None))]
        if missing and args.mock_dir is None:
            raise ValueError(f"buddy-agent-auth {auth_version} 缺少 {', '.join(missing)}，请更新认证包")
        resolved_backend = resolve_backend_from_args(args)
        prompt_rewriter = PromptRewriter(getattr(args, "prompt_mode", "passthrough"), getattr(args, "prompt_file", None))
        model_efforts = {}
        if getattr(args, "model_efforts_file", None):
            model_efforts = json.loads(args.model_efforts_file.read_text(encoding="utf-8"))
            if not isinstance(model_efforts, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in model_efforts.items()):
                raise ValueError("model efforts must be a JSON object of string values")
        manager = None
        if args.mock_dir is not None:
            client = CodeBuddyClient(backend=resolved_backend)
        else:
            manager, client = initialize_account_manager(args, resolved_backend)
    except (CodeBuddyError, ValueError, OSError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    
    # 设置日志
    log_dir = args.log_file.parent if args.log_file else pathlib.Path("logs")
    logger = setup_logging(log_dir)
    json_logger = setup_json_logging(args.log_file)
    from codebuddy_proxy.usage_history import history_for
    traffic.meter.history = history_for(manager.store.root).record if manager is not None else None
    
    # 创建全局状态
    proxy_state = ProxyState(
        client=client,
        mock_dir=args.mock_dir,
        log_file=args.log_file,
        enable_desensitize=args.desensitize,
        enable_optimize_context=args.optimize_context,
        verbose_llm=args.verbose_llm,
        logger=logger,
        json_logger=json_logger,
        account_manager=manager,
        prompt_rewriter=prompt_rewriter,
        model_efforts=model_efforts,
        model_catalog=WorkBuddyCatalog(
            pathlib.Path(manager.store.root if manager is not None else pathlib.Path.home() / ".workbuddy2api") / "model-catalog",
            ttl=args.config_cache_ttl,
            static=args.static_models or args.mock_dir is not None,
        ),
    )
    proxy_state.write_log(
        "startup",
        buddy_auth_version=auth_version,
        buddy_auth_module=CodeBuddyClient.__module__,
        host=args.host,
        port=args.port,
        backend=client.profile.key,
        upstream_endpoint=client.endpoint,
        session_file=str(client.session_file),
        models_resource=client.profile.models_resource,
    )
    logger.info(
        "Backend profile=%s endpoint=%s session_file=%s models_resource=%s",
        client.profile.key,
        client.endpoint,
        client.session_file,
        client.profile.models_resource,
    )
    logger.info(
        "Runtime: app_version=%s system_version=%s python_version=%s machine=%s",
        proxy_state.runtime_info["app_version"],
        proxy_state.runtime_info["system_version"],
        proxy_state.runtime_info["python_version"],
        proxy_state.runtime_info["machine"],
    )
    
    # 保留旧远程配置类供兼容调用；模型目录使用 WorkBuddyCatalog。
    global remote_config_cache
    remote_config_cache = None
    logger.info(
        "Model catalog fallback: backend=%s resource=%s",
        client.profile.key,
        client.profile.models_resource,
    )
    print(
        f"[Model Catalog Fallback] backend={client.profile.key}, "
        f"resource={client.profile.models_resource}"
    )
    
    # 启动信息输出到 stdout
    print(f"CodeBuddy proxy listening on http://{args.host}:{args.port}")
    print("Endpoints: /v1/models /v1/chat/completions /v1/responses /v1/messages /health")
    if manager is not None:
        print(f"Account manager: http://127.0.0.1:{args.port}/admin (local access only)")
    
    # 同时记录到日志
    logger.info(f"CodeBuddy proxy listening on http://{args.host}:{args.port}")
    logger.info("Endpoints: /v1/models /v1/chat/completions /v1/responses /v1/messages /health")
    
    # 启动 uvicorn
    try:
        run_http_server(host=args.host, port=args.port, windows_loop=args.windows_loop)
    finally:
        if manager is not None:
            manager.close()
    return 0


def main() -> int:
    global process_diagnostics
    args = parse_args()
    monitor = ProcessDiagnostics(args.log_file.parent)
    process_diagnostics = monitor
    try:
        return monitor.run(lambda: _run_proxy(args))
    finally:
        process_diagnostics = None


if __name__ == "__main__":
    raise SystemExit(main())
