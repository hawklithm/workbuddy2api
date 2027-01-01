"""WorkBuddy 的账号级认证入口。仅返回脱敏诊断字段。"""
import asyncio
import logging
from pathlib import Path

import httpx

from buddy_agent_auth.providers.codebuddy.client import LoginRequired, revoked_grant
from codebuddy_proxy.session_routing import SessionRouting

logger = logging.getLogger(__name__)


async def billing_query(client, path, send):
    """积分与签到状态均为只读查询，暂时性网络故障最多重试一次。"""
    # 1. 仅允许调用方传入固定业务路径，日志不记录 URL、响应正文或异常文本。
    _, account = account_context(client)
    for attempt in (1, 2):
        try:
            response = await send()
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
            logger.warning("WorkBuddy billing account=%.12s path=%s attempt=%d error=%s",
                           account or "standalone", path, attempt, type(exc).__name__)
            if attempt == 2:
                raise
        else:
            status = response.status_code
            if status < 400:
                return response
            retry = attempt == 1 and status in (502, 503, 504) and "retry-after" not in response.headers
            logger.warning("WorkBuddy billing account=%.12s path=%s attempt=%d http=%d retry=%s",
                           account or "standalone", path, attempt, status, retry)
            if not retry:
                return response
        # 2. 认证恢复和限流分别交给账号管理逻辑，不在此处重复提交。
        await asyncio.sleep(0.5)


def billing_base(client, domain=""):
    """仅将官方国内默认地址映射到账单域，保留自定义端点的路径边界。"""
    # 1. 绝不允许账号字段指定任意请求地址。
    endpoint = client.endpoint.rstrip("/")
    if client.profile.key == "domestic" and endpoint.lower() == "https://copilot.tencent.com":
        if str(domain).lower().strip() in ("workbuddy.cn", "www.workbuddy.cn"):
            return "https://www.workbuddy.cn"
        return "https://www.codebuddy.cn"
    return endpoint


def account_context(client):
    """只从托管凭据路径解析账号，不依赖当前选中的账号。"""
    # 1. 临时登录文件与独立客户端不写入路由库。
    path = getattr(client, "session_file", None)
    if isinstance(path, Path) and path.name.startswith("account-acct_") and path.suffix == ".json":
        return SessionRouting(path.parent), path.stem.removeprefix("account-")
    return None, None


def _mark_login(client, authorization):
    """仅标记实际被拒绝的账号凭据。"""
    # 1. 复用路由库的文件版本校验，迟到的旧请求不得污染新登录。
    routes, account = account_context(client)
    return bool(routes and routes.require_login(client, account, authorization))


def ensure(client):
    """三条链路发请求前共用相同的登录状态和到期续期逻辑。"""
    # 1. 已明确吊销的会话不再发网络请求，文件被替换后自动解除。
    routes, account = account_context(client)
    if routes and account in routes.login_required():
        raise LoginRequired("需要重新登录")
    try:
        client.ensure_authenticated(open_browser=False, allow_login=False)
    except LoginRequired as exc:
        _mark_login(client, getattr(exc, "authorization", None))
        raise


def recover(client, authorization, source, fields=None):
    """每次业务请求最多恢复一次；只允许使用与原请求不同的访问令牌重试。"""
    # 1. 不向日志写入授权头、响应正文或异常原文。
    fields = {} if fields is None else fields
    try:
        changed = client.refresh_rejected(authorization)
    except Exception as exc:
        reason = exc.__cause__ if isinstance(exc, LoginRequired) and exc.__cause__ else exc
        fields.update(error_type=type(exc).__name__, refresh_status=getattr(reason.__cause__, "code", None),
                      invalid_grant="invalid_grant" in str(reason).lower(), refresh_revoked=revoked_grant(reason))
        if isinstance(exc, LoginRequired) or fields["refresh_revoked"]:
            try:
                fields["login_required"] = _mark_login(client, authorization)
            except Exception as failure:
                fields["persistence_error"] = type(failure).__name__
        changed = False
    # 2. 记录来源和分类，便于核对同一账号的并发刷新。
    _, account = account_context(client)
    logger.info("WorkBuddy auth source=%s account=%.12s changed=%s login_required=%s failure=%s",
                source, account or "standalone", changed, fields.get("login_required", False),
                fields.get("error_type", "-"))
    return changed
