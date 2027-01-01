"""国际账号直连和显式配置的兼容服务互斥，失败时禁止跨服务回退。"""
import asyncio
import json
import logging
import os
from dataclasses import dataclass, field

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from buddy_agent_auth.providers.codebuddy.login_jobs import AccountManagerError
from codebuddy_proxy import traffic
from codebuddy_proxy.model_failover import preflight_stream
from codebuddy_proxy.routing_diagnostics import safe_text
from codebuddy_proxy.trae_errors import terminal_kind
from codebuddy_proxy.trae_gateway import router, validate_chat, forward_trae, sse_frames
from codebuddy_proxy.upstream_timeouts import upstream_timeout

PREFIX = 'trae-global/'


@dataclass(frozen=True)
class Service:
    """仅由进程环境配置的兼容服务。"""
    url: str  # HTTPS 服务基址
    key: str = field(repr=False)  # 授权密钥，不进入调试输出
    models: tuple[str, ...]  # 允许调用的原始模型 ID


def configured():
    # 1. 配置不完整时也禁止静默切换到账号直连。
    return any(os.getenv("TRAE_GLOBAL_" + key) for key in ("API_BASE", "API_KEY", "MODELS"))


def config():
    # 1. 使用与实际发送相同的 URL 解析器校验目标。
    url = os.getenv('TRAE_GLOBAL_API_BASE', '').strip().rstrip('/')
    key = os.getenv('TRAE_GLOBAL_API_KEY', '').strip()
    names = os.getenv('TRAE_GLOBAL_MODELS', '').split(',')
    models = tuple(dict.fromkeys(name.strip() for name in names if name.strip()))
    try:
        parsed = httpx.URL(url)
        if (parsed.scheme == 'https' and parsed.host and not parsed.userinfo
                and not parsed.query and not parsed.fragment and parsed.port != 0 and key and models
                and key.isascii() and key.isprintable()):
            return Service(url, key, models)
    except (ValueError, httpx.InvalidURL):
        pass
    return None


def model_ids(accounts=None, account_id=None):
    # 1. 保持已配置的兼容服务路由稳定，避免静默改变请求接收方。
    settings = config()
    if settings:
        return settings.models
    if configured() or accounts is None:
        return ()
    try:
        return accounts.models(account_id)
    except (AccountManagerError, OSError) as exc:
        # 2. 损坏的目录不能中断其他供应商的模型发现。
        logging.getLogger(__name__).warning("Trae Global catalog unavailable type=%s", type(exc).__name__)
        if account_id:
            raise HTTPException(503, "国际账号目录不可用") from None
        return ()
    except ValueError:
        raise HTTPException(404, "未找到 Trae 国际版账号") from None


def normalize_error(data, status, key):
    # 1. 清除回显的密钥，再按业务码判断是否拒绝访问。
    raw = data.get('error', data) if isinstance(data, dict) else {}
    raw = raw if isinstance(raw, dict) else {}
    code = safe_text(raw.get('code'), 64, secrets=(key,)) or str(status if status >= 400 else 502)
    message = safe_text(raw.get('message'), secrets=(key,)) or 'Trae Global upstream error'
    kind = terminal_kind(code, message)
    if status == 401:
        category = 'authentication_error'
    elif kind == 'bad_request':
        status, category = 400, 'invalid_request_error'
    elif kind == 'access_rejected' or status == 403:
        status, category = 403, 'permission_error'
    elif status == 400:
        status, category = 400, 'invalid_request_error'
    elif status == 429 or code == '4011':
        status, category = 429, 'rate_limit_error'
    else:
        status, category = 502, 'upstream_error'
    return status, {'type': category, 'code': code, 'message': message}


async def forward_global(body, accounts=None, account_id=None):
    """无兼容配置时，通过已授权的国际账号调用同一套聊天转换器。"""
    # 1. 显式选择国际账号，禁止回落到国内账号。
    settings = config()
    if not settings:
        if configured():
            raise HTTPException(503, "Trae Global 兼容服务配置无效")
        try:
            available = accounts is not None and (account_id or (await asyncio.to_thread(accounts.snapshot))["accounts"])
        except (AccountManagerError, OSError):
            raise HTTPException(503, "国际账号目录不可用") from None
        if available:
            return await forward_trae(body, accounts, account_id)
        raise HTTPException(503, '请先关联 Trae 国际版账号或配置授权的兼容服务')
    if body.get("model") not in settings.models:
        raise HTTPException(404, '未配置该 Trae Global 模型')
    try:
        validate_chat(body)
    except (TypeError, ValueError):
        raise HTTPException(400, 'Invalid function schema') from None
    fields = ('model', 'messages', 'tools', 'tool_choice', 'stream', 'stream_options', 'temperature',
              'top_p', 'stop', 'max_tokens', 'max_completion_tokens', 'reasoning_effort', 'response_format',
              'parallel_tool_calls', 'frequency_penalty', 'presence_penalty', 'seed')
    payload = {k: body[k] for k in fields if k in body}
    return await traffic.track('trae-global', 'configured', payload['model'],
                               lambda: _send(payload, settings.url, settings.key))


async def _send(body, url, key):
    # 1. 流式响应由生成器关闭，其余路径由当前协程关闭。
    await traffic.observe_request(body)
    client = httpx.AsyncClient(timeout=upstream_timeout('trae'), follow_redirects=False)
    response = None
    streaming = False

    async def close():
        if response is not None:
            await response.aclose()
        await client.aclose()

    try:
        req = client.build_request('POST', url + '/chat/completions',
                                   headers={'Authorization': 'Bearer ' + key}, json=body)
        response = await client.send(req, stream=True)
        status = response.status_code
        streaming = body.get('stream') and 'text/event-stream' in response.headers.get('content-type', '')
        if status != 200 or not streaming:
            await response.aread()
            try:
                if 'text/event-stream' in response.headers.get('content-type', ''):
                    # 1. 角色帧之后仍可能出现拒绝，不能只解析第一行。
                    data = {}
                    async for event, raw in sse_frames(response):
                        if raw.strip() == "[DONE]":
                            break
                        item = json.loads(raw)
                        if isinstance(item, dict) and (event == "error" or "error" in item or "code" in item):
                            data = item
                            break
                else:
                    data = response.json()
            except ValueError:
                data = {}
            if status != 200 or not isinstance(data, dict) or 'error' in data or not data.get('choices'):
                logical, error = normalize_error(data, status, key)
                from codebuddy_proxy.provider_policies import Failure
                failure = Failure.build(logical, error, response.headers, transport_status=status)
                headers = {"Retry-After": failure.retry_after} if logical == 429 and failure.delay_hint() is not None else {}
                result = JSONResponse({'error': error}, status_code=logical, headers=headers)
                result.provider_failure = failure
                return result
            if body.get('stream') or 'text/event-stream' in response.headers.get('content-type', ''):
                raise HTTPException(502, 'Trae Global 响应类型与请求不匹配')
            traffic.observe_chunk(data)
            return JSONResponse(data)
    except (ValueError, httpx.HTTPError):
        raise HTTPException(502, 'Trae Global 请求失败') from None
    finally:
        if response is None or response.status_code != 200 or not streaming:
            await close()

    async def frames():
        try:
            async for event, raw in sse_frames(response):
                data = raw.strip()
                if data == '[DONE]':
                    yield 'data: [DONE]\n\n'
                    return
                item = json.loads(data)
                if not isinstance(item, dict):
                    raise ValueError()
                if event == "error" or "error" in item or ("code" in item and "choices" not in item):
                    _, error = normalize_error(item, status, key)
                    yield 'data: ' + json.dumps({'error': error}) + '\n\n'
                    return
                traffic.observe_chunk(item)
                yield 'data: ' + json.dumps(item) + '\n\n'
            raise ValueError()
        except (ValueError, httpx.HTTPError):
            yield 'data: {"error":{"code":"502","message":"Trae Global stream incomplete"}}\n\n'
        finally:
            await close()

    return await preflight_stream(StreamingResponse(frames(), media_type='text/event-stream'),
                                  'trae-global', only_policy=True)


@router.get('/trae-global/v1/models')
async def models_global(request: Request):
    accounts = None if configured() else getattr(request.app.state.trae_get_account_manager(), "trae_global_accounts", None)
    names = await asyncio.to_thread(model_ids, accounts, request.headers.get("x-trae-account-id"))
    return {'object': 'list', 'data': [{'id': m, 'object': 'model', 'owned_by': 'trae-global'}
                                      for m in names]}


@router.post('/trae-global/v1/chat/completions')
async def chat_global(request: Request):
    body = await request.app.state.trae_parse_request_body(request)
    accounts = None if configured() else getattr(request.app.state.trae_get_account_manager(), "trae_global_accounts", None)
    return await forward_global(body, accounts, request.headers.get("x-trae-account-id"))
