"""Experimental Trae CN chat gateway, based on BuddySwitch's llm_utils_chat protocol."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import os
import threading
import time
import uuid

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from codebuddy_proxy import traffic
from codebuddy_proxy import trae_agent_v3
from codebuddy_proxy.trae_errors import terminal_kind, status_for
from codebuddy_proxy.routing_diagnostics import current_trace, safe_text
from codebuddy_proxy.upstream_timeouts import upstream_timeout

URL = "https://trae-api-cn.mchost.guru/api/agent/v3/llm_utils_chat"
V3_URL = "https://trae-api-cn.mchost.guru" + trae_agent_v3.V3_PATH
APP_ID = trae_agent_v3.APP_ID
VERSION = "0.1.50"
VERSION_CODE = "20260811"
AGENT_V3_PREFERRED_TTL = 60 * 60
AGENT_V3_MAX_ATTEMPTS = 2  # 连接失败最多尝试次数；成功拿到响应头后不重试
AGENT_V3_RETRY_DELAY = 0.2  # 连接重试的基础退避（秒）
router = APIRouter()
logger = logging.getLogger(__name__)

_AGENT_V3_PREFERRED = {}
_AGENT_V3_PREFERRED_LOCK = threading.Lock()


def _account_tag(uid):
    """为日志生成不可逆的账号短标识，避免直接记录账号 UID。"""
    # 1. 与项目其他日志一致，截取 sha256 前 12 位用于跨请求关联。
    return hashlib.sha256(str(uid or '').encode('utf-8')).hexdigest()[:12]


def agent_v3_fallback_enabled():
    """CN 回退开关：默认开启，TRAE_AGENT_V3_FALLBACK=0/false/no/off 关闭。"""
    value = os.environ.get('TRAE_AGENT_V3_FALLBACK')
    return value is None or value.strip().lower() not in ('0', 'false', 'no', 'off')


def agent_v3_preferred(uid, now=None):
    """判断账号是否在 agent v3 成功路径的偏好窗口内。"""
    # 1. 只读检查；过期条目顺手删除，避免长期运行后无界增长。
    if not uid:
        return False
    now = time.time() if now is None else now
    with _AGENT_V3_PREFERRED_LOCK:
        until = _AGENT_V3_PREFERRED.get(uid)
        if until is None or until <= now:
            _AGENT_V3_PREFERRED.pop(uid, None)
            return False
    return True


def remember_agent_v3_preferred(uid, ttl=AGENT_V3_PREFERRED_TTL, now=None):
    """记录该账号 1 小时内的成功路径偏好（仅进程内）。"""
    # 1. 空 UID 或非正 TTL 不记录；写入前清理过期条目。
    if not uid or ttl <= 0:
        return
    now = time.time() if now is None else now
    with _AGENT_V3_PREFERRED_LOCK:
        for key in [key for key, until in _AGENT_V3_PREFERRED.items() if until <= now]:
            _AGENT_V3_PREFERRED.pop(key, None)
        _AGENT_V3_PREFERRED[uid] = now + ttl
    logger.info('Trae agent v3 preference remembered account=%s ttl=%s', _account_tag(uid), ttl)


def forget_agent_v3_preferred(uid):
    """撤销账号的 agent v3 成功路径偏好。"""
    # 1. 仅在确实存在时移除并记录日志，避免重复噪音。
    with _AGENT_V3_PREFERRED_LOCK:
        removed = _AGENT_V3_PREFERRED.pop(uid, None)
    if removed is not None:
        logger.info('Trae agent v3 preference revoked account=%s', _account_tag(uid))


def clear_agent_v3_preferences():
    """清空全部路径偏好（测试与运维使用）。"""
    with _AGENT_V3_PREFERRED_LOCK:
        _AGENT_V3_PREFERRED.clear()


def _emit_trace(event, **fields):
    """在统一路由请求上下文存在时写入诊断事件；独立入口无 trace 时静默跳过。"""
    # 1. 诊断事件字段由调用方保证已脱敏，不记录正文或凭据。
    trace = current_trace.get()
    if trace is not None:
        trace.emit(event, **fields)


class TraeStreamProtocolError(ValueError):
    """A fixed diagnostic code, without response content or credentials."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def stream_error(exc):
    if isinstance(exc, TraeStreamProtocolError):
        code = exc.code
    elif isinstance(exc, httpx.TimeoutException):
        code = 'upstream_timeout'
    elif isinstance(exc, httpx.HTTPError):
        code = 'upstream_transport_error'
    else:
        code = 'upstream_protocol_error'
    logger.warning('Trae stream failed: code=%s exception=%s', code, type(exc).__name__)
    messages = {
        'invalid_sse_json': 'Trae upstream returned an invalid stream event',
        'invalid_sse_shape': 'Trae upstream returned an unsupported stream event',
        'upstream_timeout': 'Trae upstream stream timed out',
        'upstream_transport_error': 'Trae upstream stream connection failed',
        'missing_finish': 'Trae upstream stream ended without a completion event',
        'upstream_protocol_error': 'Trae upstream stream protocol failed',
    }
    return {'message': messages.get(code, messages['upstream_protocol_error']), 'type': 'upstream_error', 'code': code}


def upstream_error(data, status=None, secrets=()):
    """在进入日志和失败策略前清理上游回显。"""
    # 1. 保留整数业务码，文本字段先脱敏再截断。
    if not isinstance(data, dict):
        data = {}
    if isinstance(data.get('error'), dict):
        data = data['error']
    code = data.get('code', data.get('error_code'))
    if type(code) is not int and not (isinstance(code, str) and code.strip()):
        code = status
    if isinstance(code, str):
        code = safe_text(code, 64, secrets)
    reason = next((data[key].strip() for key in ('message', 'msg', 'error_msg', 'error_message')
                   if isinstance(data.get(key), str) and data[key].strip()), None)
    if reason is None:
        reason = {'4011': 'Trae request rate limit exceeded',
                  '4008': 'Trae premium usage limit reached; check credits and usage limits'}.get(
                      str(code), 'Upstream did not provide an error reason')
    kind = safe_text(data.get('type') or data.get('error_type'), 128, secrets)
    terminal = terminal_kind(code, reason)
    if status == 401:
        kind = 'authentication_error'
    elif terminal:
        kind = 'permission_error' if terminal == 'access_rejected' else 'invalid_request_error'
    elif str(code) in ('1001', '20101', '12153'):
        kind = 'authentication_error'
    elif str(code) == '4011' or (not kind and str(code) == '4008'):
        kind = 'rate_limit_error'
    reason = safe_text(reason, 1024, secrets) or 'Upstream request failed'
    label = f'Trae upstream error ({code})' if code is not None else 'Trae upstream error'
    logger.warning('Trae upstream error: code=%s status=%s kind=%s',
                   code if str(code).isdecimal() else 'other', status, terminal or 'upstream')
    return {'message': f'{label}: {reason}',
            'type': kind or 'upstream_error', 'code': code}


def cached_capabilities(accounts, account_id, uid, model):
    """Use only fresh data from the selected CN account. No extra network calls."""
    if not hasattr(accounts, '_path') or not hasattr(accounts, '_records'):
        return {}
    from codebuddy_proxy.trae_models import selected_record, read_cache, TTL_SECONDS
    try:
        record, path = selected_record(accounts, account_id)
        if record['uid'] != uid:
            return {}
        cached = read_cache(path, uid)
        if cached and 0 <= time.time() - cached[0] < TTL_SECONDS:
            return next((item for item in cached[1] if item['id'] == model), {})
    except (KeyError, ValueError, OSError, HTTPException, AttributeError):
        pass
    return {}


def validate_tools(body):
    if body.get('tool_choice') == 'none':
        return
    for tool in body.get('tools', []):
        if not isinstance(tool, dict):
            raise ValueError('invalid tool')
        if tool.get('type', 'function') != 'function':
            continue
        function = tool.get('function')
        if not isinstance(function, dict) or not isinstance(function.get('name'), str) or not function['name'].strip():
            raise ValueError('invalid function')
        schema = function.get('parameters', {})
        if isinstance(schema, str):
            schema = json.loads(schema)
        if not isinstance(schema, dict) or schema.get('type', 'object') != 'object':
            raise ValueError('function parameters must be an object schema')


def validate_chat(body):
    """请求校验不依赖账号，不提前生成会话或复制消息。"""
    # 1. 在读取凭据前拒绝结构错误。
    if not isinstance(body, dict) or not isinstance(body.get("model"), str) or not body["model"].strip():
        raise ValueError("model is required")
    if body["model"].strip().startswith("trae-global/"):
        raise ValueError("unexpected region prefix")
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
        raise ValueError("messages must be an array")
    if "stream" in body and not isinstance(body["stream"], bool):
        raise ValueError("stream must be a boolean")
    if "tools" in body and not isinstance(body["tools"], list):
        raise ValueError("tools must be an array")
    if any(not isinstance(m, dict) for m in body["messages"]):
        raise ValueError("each message must be an object")
    choice = body.get("tool_choice")
    if isinstance(choice, dict) and choice.get("type") == "function" and not isinstance(choice.get("function"), dict):
        raise ValueError("invalid tool_choice")
    validate_tools(body)


def prepare_body(body, uid, device_id, machine_id, capabilities=None):
    # 1. 规范化工具和消息，不改动调用者的原始请求。
    validate_chat(body)
    capabilities = capabilities or {}
    out = copy.deepcopy(body)
    model = out["model"].strip()
    if out.get("tool_choice") == "none":
        out.pop("tools", None)
    aliases = {"deepseek-v4-flash": ("DeepSeek-V4-Flash", "deepseek_v4_flash__dev"),
               "deepseek-v4-pro": ("DeepSeek-V4-Pro", "deepseek_v4_pro__dev"),
               "seed-code-pro-0430": ("Doubao-Seed-2.1-Pro", "Doubao-Seed-2.1-Pro__dev")}
    config, upstream_model = aliases.get(model.lower(), (model, model + "__dev"))
    for message in out["messages"]:
        if isinstance(message.get("content"), str):
            message["content"] = [{"type": "text", "text": message["content"]}]
        if message.get("role") == "assistant" and isinstance(message.get("tool_calls"), list):
            for call in message["tool_calls"]:
                if isinstance(call, dict) and "function" in call:
                    call["function_call"] = call.pop("function")
    for tool in out.get("tools", []):
        function = tool.get("function", {}) if isinstance(tool, dict) else {}
        if isinstance(function, dict) and isinstance(function.get("parameters"), dict):
            function["parameters"] = json.dumps(function["parameters"], ensure_ascii=False, separators=(",", ":"))
    choice = out.get("tool_choice")
    if isinstance(choice, dict):
        kind = choice.get("type")
        out["tool_choice"] = (choice.get("function") or {}).get("name", "auto") if kind == "function" else kind
    if out.get("tool_choice") == "none":
        out.pop("tool_choice", None)
        out.pop("tools", None)
        out.pop("functions", None)
    # Explicit conversation ID is preferred. Otherwise use the first system/user
    # turns so adding subsequent turns does not change upstream session affinity.
    prefix = [next((m for m in out["messages"] if m.get("role") == role), None) for role in ("system", "user")]
    identity = str(out.get("conversation_id") or out.get("session_id") or json.dumps(prefix, ensure_ascii=False, sort_keys=True))
    def sid(salt):
        digest = hashlib.sha256((salt + uid + "|" + identity).encode()).hexdigest()
        return str(uuid.UUID(digest[:32]))
    budget = 168000
    window = capabilities.get('context_length_default')
    reserve = body.get('max_completion_tokens', body.get('max_tokens', 0))
    if type(window) is int and window > 0:
        if type(reserve) is not int or reserve < 0:
            reserve = 0
        if reserve >= window:
            raise ValueError('output budget exceeds model window')
        budget = window - reserve
    effort = out.get('reasoning_effort')
    levels = capabilities.get('reasoning_efforts')
    if levels and isinstance(effort, str):
        level = next((v for v in levels if v.lower() == effort.lower()), None)
        if level is None:
            raise ValueError('unsupported reasoning effort')
        out['reasoning_effort'] = level
    out.update(config_name=config, model_name=upstream_model, function="chat_v3", stream=True,
               conversation_id=sid("conv"), session_id=sid("session"), project_id=sid("project"),
               user_id=uid, device_id=device_id, machine_id=machine_id, workspace_id="e04cdd",
               prompt_max_tokens=budget, mode="FunctionCall", ide_version=VERSION,
               ide_version_code=VERSION_CODE, app_id=APP_ID, package_type="stable_cn")
    return out


def headers(jwt, device_id, machine_id):
    return {"x-ide-token": jwt.removeprefix("Cloud-IDE-JWT "), "x-app-id": APP_ID,
            "x-app-version": "default", "x-app-version-code": VERSION_CODE,
            "x-ide-version": VERSION, "x-ide-version-code": VERSION_CODE,
            "x-ide-version-type": "stable", "x-device-type": "windows", "x-device-brand": "CREFG-XX",
            "x-device-cpu": "Intel", "x-device-id": device_id, "x-machine-id": machine_id,
            "x-os-version": "Windows 11 Home China", "request-traffic-type": "prod",
            "package-type": "stable_cn", "x-lgw-req-sdk-type": "3", "x-lscbd-aid": "787976",
            "x-lscbd-platform": "windows", "x-ss-dp": "787976", "app-version": VERSION,
            "user-agent": "TraeClient/TTNet", "accept": "*/*", "accept-encoding": "identity", "referer": URL}


def load_account(accounts, requested):
    from buddy_agent_auth.providers.trae.auth import TraeAuth
    from codebuddy_proxy.trae_accounts import selected_record
    from codebuddy_proxy.trae_credentials import renew_owned_account, TraeAccountUnavailable, access_refresh_due
    with accounts.lock:
        try:
            record = selected_record(accounts, requested)
        except ValueError:
            if requested:
                raise TraeAccountUnavailable('Trae account no longer available') from None
            raise
        path = accounts._path(record["id"]) / "credentials.json"
        auth = TraeAuth(creds_file=path)
        if getattr(accounts, "directory", None) == "trae-global":
            # 1. 文件被并发删除时禁止回退读取国内客户端。
            auth.storage_path = path
            auth.http.headers["User-Agent"] = "workbuddy2api"
        try:
            try:
                auth.load()
            except (ValueError, FileNotFoundError):
                raise TraeAccountUnavailable('Trae account credentials invalid') from None
            from codebuddy_proxy.trae_credentials import validate_host
            validate_host(accounts, auth)
            if auth.creds.user_id != record["uid"]:
                raise TraeAccountUnavailable("Trae account identity mismatch")
            token = auth.get_jwt() if auth.token_valid() and not access_refresh_due(auth) else renew_owned_account(accounts, record, auth)
            if not token or not auth.device.device_id or not auth.device.machine_id:
                raise TraeAccountUnavailable("Trae account credentials or device identity missing")
            return record["uid"], token, auth.device.device_id, auth.device.machine_id
        finally:
            auth.http.close()


class Converter:
    def __init__(self, model, secrets=()):
        self.secrets = secrets
        self.id, self.model, self.created = "chatcmpl-" + uuid.uuid4().hex, model, int(time.time())
        self.content, self.reasoning, self.usage = "", "", None
        self.tools, self.by_id, self.by_index, self.last = [], {}, {}, None
        self.finished = False
        self.finish_reason = "stop"

    def chunk(self, delta, finish=None):
        return {"id": self.id, "object": "chat.completion.chunk", "created": self.created,
                "model": self.model, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

    def event(self, kind, data):
        if self.finished:
            return []
        if kind == "error":
            self.finished = True
            return [{"error": upstream_error(data, secrets=self.secrets)}]
        if kind == "token_usage":
            self.usage = {k: data[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens") if k in data}
            traffic.observe_chunk({'usage': data})
            return []
        if kind in ("done", "turn_completion"):
            self.finished = True
            finish = "tool_calls" if self.tools else data.get("finish_reason", "stop")
            self.finish_reason = finish
            chunk = self.chunk({}, finish)
            if self.usage is not None:
                chunk["usage"] = self.usage
            return [chunk]
        if kind not in ("output", "thought"):
            return []
        delta = {}
        text = data.get("response", data.get("thought", ""))
        if isinstance(text, str) and text:
            self.content += text
            delta["content"] = text
        reasoning = data.get("reasoning_content", "")
        if isinstance(reasoning, str) and reasoning:
            self.reasoning += reasoning
            delta["reasoning_content"] = reasoning
        calls = []
        for call in data.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            index, cid = call.get("index"), call.get("id") or ""
            slot = self.by_index.get(index) if index is not None else self.by_id.get(cid) if cid else self.last
            if slot is None:
                slot = len(self.tools)
                self.tools.append({"id": "", "name": "", "arguments": ""})
            self.last = slot
            if index is not None:
                self.by_index[index] = slot
            if cid:
                self.by_id[cid] = slot
            target = self.tools[slot]
            part = {"index": slot}
            if cid and not target["id"]:
                target["id"] = cid
                part.update(id=cid, type="function")
            function = call.get("function") or call.get("function_call") or {}
            name, args = function.get("name") or "", function.get("arguments") or ""
            if not isinstance(args, str):
                args = json.dumps(args, ensure_ascii=False, separators=(",", ":"))
            name_delta = name[len(target["name"]):] if name.startswith(target["name"]) else ("" if target["name"].startswith(name) else name)
            target["name"] += name_delta
            args_delta = "" if args == target["arguments"] else args
            target["arguments"] += args_delta
            if name_delta or args_delta:
                part["function"] = {k: v for k, v in (("name", name_delta), ("arguments", args_delta)) if v}
            if len(part) > 1:
                calls.append(part)
        if calls:
            delta["tool_calls"] = calls
        if delta:
            chunk = self.chunk(delta)
            traffic.observe_chunk(chunk)
            return [chunk]
        return []

    def result(self):
        message = {"role": "assistant", "content": self.content or None}
        if self.reasoning:
            message["reasoning_content"] = self.reasoning
        if self.tools:
            message["tool_calls"] = [{"id": t["id"], "type": "function", "function": {"name": t["name"], "arguments": t["arguments"]}} for t in self.tools]
        result = {"id": self.id, "object": "chat.completion", "created": self.created, "model": self.model,
                  "choices": [{"index": 0, "message": message, "finish_reason": self.finish_reason}]}
        if self.usage is not None:
            result["usage"] = self.usage
        return result


async def sse_frames(response):
    """两种协议共用 HTTPX 增量解码，支持多行 data 和无尾空行的末帧。"""
    # 1. 按空行分帧，忽略心跳与未知字段。
    event, data = "", []
    async for line in response.aiter_lines():
        if not line:
            if data or event in ("done", "turn_completion"):
                yield event, "\n".join(data)
            event, data = "", []
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
    if data or event in ("done", "turn_completion"):
        yield event, "\n".join(data)


async def events(response):
    relevant = {'output', 'thought', 'token_usage', 'done', 'turn_completion', 'error'}
    def decode(kind, raw):
        if raw.strip() == '[DONE]' and kind in ('', 'done', 'turn_completion'):
            return 'done', {}
        if kind not in relevant:
            return None
        if not raw.strip() and kind in ('done', 'turn_completion'):
            return kind, {}
        try:
            value = json.loads(raw)
        except ValueError:
            raise TraeStreamProtocolError('invalid_sse_json') from None
        if value is None and kind in ('done', 'turn_completion'):
            value = {}
        if not isinstance(value, dict):
            raise TraeStreamProtocolError('invalid_sse_shape')
        return kind, value
    async for event, raw in sse_frames(response):
        parsed = decode(event, raw)
        if parsed is not None:
            yield parsed


@router.post("/trae/v1/chat/completions")
async def trae_chat(request: Request):
    body = await request.app.state.trae_parse_request_body(request)
    manager = request.app.state.trae_get_account_manager()
    from codebuddy_proxy.provider_policies import standalone_policy
    accounts = getattr(manager,'trae_accounts',None)
    if accounts is None:
        return await forward_trae(body,accounts,request.headers.get('x-trae-account-id'))
    return await standalone_policy(request,'trae',body,accounts,request.headers.get('x-trae-account-id'),
                                   lambda account:forward_trae(body,accounts,account))


async def forward_trae(body, accounts, account_id=None):
    from codebuddy_proxy.trae_credentials import TraeAccountUnavailable
    try:
        # Validate before any account/network operation.
        validate_chat(body)
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(400, "Invalid Trae chat request") from None
    try:
        if accounts is None:
            raise HTTPException(503, "Trae account management unavailable")
        uid, token, device, machine = await asyncio.to_thread(load_account, accounts, account_id)
        capabilities = await asyncio.to_thread(cached_capabilities, accounts, account_id, uid, body['model'].strip())
        try:
            upstream = prepare_body(body, uid, device, machine, capabilities)
        except ValueError:
            raise HTTPException(400, 'Trae 请求超出模型上下文或不支持所选推理档位') from None
    except TraeAccountUnavailable:
        error = HTTPException(401, "Trae account authentication unavailable; renew or sign in again")
        error.trae_local_auth = True
        raise error from None
    except ValueError:
        raise HTTPException(400, "Set a current Trae account or select one with X-Trae-Account-Id; ensure it is logged in") from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(502, "Trae account authentication failed; check account login") from None
    if account_id is None and hasattr(accounts, '_records'):
        with accounts.lock:
            account_id = next((r['id'] for r in accounts._records() if r['uid'] == uid), uid)
    # 2. 入口决定区域，绝不从用户请求体读取目标主机。
    international = getattr(accounts, "directory", None) == "trae-global"
    provider = "trae-global" if international else "trae"
    url = URL
    if international:
        from codebuddy_proxy.trae_official import AGENT
        url = AGENT
        try:
            client = await asyncio.to_thread(lambda: accounts.client)
        except (ValueError, OSError):
            raise HTTPException(503, "未找到 Trae 国际版产品信息") from None
        upstream.update(package_type="stable", ide_version=client.app_version,
                        ide_version_code=client.version_code)
    return await traffic.track(provider, account_id or uid, body["model"],
                               lambda: _send_trae(body, upstream, token, device, machine, url))


async def _post_once(url, outgoing, payload, *, json_body=True):
    """发送一次流式 POST；失败时保留底层异常，由调用方决定是否重试或归一化。"""
    # 1. 每次尝试使用独立客户端，确保异常路径也能释放连接池。
    client = httpx.AsyncClient(timeout=upstream_timeout('trae'))
    try:
        request = client.build_request("POST", url, headers=outgoing,
                                       **({'json': payload} if json_body else {'content': payload}))
        response = await client.send(request, stream=True)
    except asyncio.CancelledError:
        await client.aclose()
        raise
    except BaseException:
        await client.aclose()
        raise
    return client, response


async def _open_upstream(url, outgoing, payload, *, json_body=True, secrets=()):
    """建立 Trae 流式请求；连接异常统一归一化为 HTTP 502。"""
    # 1. 复用单次发送；把底层 httpx/参数异常转为对客户端稳定的 502。
    try:
        return await _post_once(url, outgoing, payload, json_body=json_body)
    except asyncio.CancelledError:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning('Trae upstream open failed type=%s detail=%s',
                       type(exc).__name__, safe_text(str(exc), 200, secrets))
        raise HTTPException(502, "Trae upstream connection failed") from None


def _chat_error_result(error, status, headers, raw_data, secrets):
    """把上游错误转换为带 Failure 元数据的 JSONResponse，供上层路由决策。"""
    # 1. 复用 provider_policies.Failure 解析 Retry-After、业务码与脱敏原因。
    from codebuddy_proxy.provider_policies import Failure
    failure = Failure.build(status, raw_data, headers, secrets=secrets)
    fallback = Failure.build(status, error, headers)
    failure.code = failure.code or fallback.code
    failure.error_type = failure.error_type or fallback.error_type
    if failure.message == 'Upstream request failed':
        failure.message = fallback.message
    # 2. 终态业务码统一交给 trae_errors 判定，确保分类使用与客户端相同的脱敏原因。
    logical = status_for(error, status)
    if terminal_kind(error['code'], error['message']):
        failure.message = error['message']
    if logical != 502 or status < 400:
        failure.status = logical
        failure.error_type = error['type']
    result = JSONResponse({'error': error}, status_code=logical,
                          headers={'Retry-After': failure.retry_after} if failure.delay_hint() is not None else None)
    result.provider_failure = failure
    return result


def _build_v3_request(body, upstream, token, device, machine):
    """组装 agent v3 请求计划；当前请求不适用（带图/非 solo 等）时返回 None。"""
    # 1. 必须能取得账号 UID，否则无法保证与首次拒绝属于同一账号。
    uid = upstream.get('user_id')
    if not isinstance(uid, str) or not uid:
        return None
    raw_jwt = token.removeprefix("Cloud-IDE-JWT ")
    try:
        # 2. 只构建未加封的请求体；每次尝试时再生成新的密文与请求头。
        payload = trae_agent_v3.build_v3_body(body, upstream, uid, raw_jwt, device, machine)
        if payload is None:
            return None
        return {'uid': uid, 'jwt': raw_jwt, 'device': device, 'machine': machine,
                'payload': payload, 'declared': trae_agent_v3.declared_tool_names(body)}
    except Exception as exc:
        logger.warning('Trae agent v3 request not prepared type=%s', type(exc).__name__)
        return None


def _seal_v3_request(plan):
    """为单次 agent v3 尝试生成时间戳、密文与请求头。"""
    # 1. 每次重试都重新加封，避免复用旧时间戳或 nonce。
    now_ms = int(time.time() * 1000)
    sealed = trae_agent_v3.seal(trae_agent_v3.compact_json(plan['payload']), now_ms // 1000)
    if sealed is None:
        return None
    headers = trae_agent_v3.v3_headers(plan['jwt'], plan['uid'], plan['device'], plan['machine'],
                                       sealed, now_ms)
    return headers, sealed.body


async def _open_agent_v3(plan, secrets):
    """发送 agent v3 请求；仅对未建立连接的失败有限重试，成功返回可用流。"""
    account = _account_tag(plan.get('uid'))
    for attempt in range(1, AGENT_V3_MAX_ATTEMPTS + 1):
        # 1. 生成一次性的密文与请求头。
        sealed = _seal_v3_request(plan)
        if sealed is None:
            logger.warning('Trae agent v3 seal failed account=%s', account)
            return None
        headers, sealed_body = sealed
        # 2. 建立连接；连接类失败做一次短退避重试，其余异常直接结束。
        try:
            client, response = await _post_once(V3_URL, headers, sealed_body, json_body=False)
        except asyncio.CancelledError:
            raise
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            logger.warning('Trae agent v3 connect failed account=%s attempt=%s/%s type=%s detail=%s',
                           account, attempt, AGENT_V3_MAX_ATTEMPTS, type(exc).__name__,
                           safe_text(str(exc), 200, secrets))
            if attempt >= AGENT_V3_MAX_ATTEMPTS:
                return None
            await asyncio.sleep(AGENT_V3_RETRY_DELAY * attempt)
            continue
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning('Trae agent v3 transport failed account=%s attempt=%s type=%s detail=%s',
                           account, attempt, type(exc).__name__, safe_text(str(exc), 200, secrets))
            return None
        # 3. 2xx 且非 JSON 视为可用事件流；其余读取有限预览后释放连接。
        status = response.status_code
        content_type = response.headers.get('content-type', '').lower()
        if 200 <= status < 300 and 'application/json' not in content_type:
            return client, response
        preview = ''
        try:
            raw = await response.aread()
            preview = safe_text(raw.decode('utf-8', 'replace'), 300, secrets)
        except (httpx.HTTPError, ValueError):
            pass
        finally:
            await response.aclose()
            await client.aclose()
        logger.warning('Trae agent v3 attempt failed account=%s attempt=%s status=%s response=%s',
                       account, attempt, status, preview or 'empty')
        return None
    return None


async def _deliver_events(body, provider, secrets, response, client, event_stream, headers):
    """把事件流经 Converter 输出为流式或聚合的 OpenAI 响应，并保证连接释放。"""
    converter = Converter(body["model"], secrets)
    # 1. 流式输出：直接转换事件；无论正常结束还是异常都在 finally 关闭上游。
    async def stream():
        # 1. 先发送 role 分片，与现有 Trae/OpenAI 流格式保持一致。
        try:
            yield "data: " + json.dumps(converter.chunk({"role": "assistant"}), ensure_ascii=False) + "\n\n"
            async for kind, data in event_stream:
                for chunk in converter.event(kind, data):
                    yield "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n"
                if converter.finished:
                    break
            # 2. 上游未给终止事件时补错误帧，不把半截输出当成功。
            if not converter.finished:
                error = stream_error(TraeStreamProtocolError('missing_finish'))
                yield 'data: ' + json.dumps({'error': error}, ensure_ascii=False) + '\n\n'
        except (ValueError, httpx.HTTPError) as exc:
            yield 'data: ' + json.dumps({'error': stream_error(exc)}, ensure_ascii=False) + '\n\n'
        finally:
            # 3. 任何路径都释放响应与客户端连接。
            await response.aclose()
            await client.aclose()
        yield "data: [DONE]\n\n"
    if body.get("stream", False):
        from codebuddy_proxy.provider_policies import Failure
        hint = Failure.build(200, {}, headers).response().headers.get('retry-after')
        result = StreamingResponse(stream(), media_type="text/event-stream", headers={'Retry-After': hint} if hint else None)
        from codebuddy_proxy.model_failover import preflight_stream
        return await preflight_stream(result, provider, only_policy=True)
    # 2. 非流式聚合：收到错误事件就返回错误响应，否则聚合完整结果。
    try:
        async for kind, data in event_stream:
            chunks = converter.event(kind, data)
            if chunks and "error" in chunks[0]:
                from codebuddy_proxy.provider_policies import Failure
                status = status_for(chunks[0]['error'], response.status_code)
                result = JSONResponse(chunks[0], status_code=status)
                result.provider_failure = Failure.build(status, chunks[0]['error'], headers,
                                                        transport_status=response.status_code)
                return result
            if converter.finished:
                break
        if not converter.finished:
            raise TraeStreamProtocolError('missing_finish')
        return JSONResponse(converter.result())
    except (ValueError, httpx.HTTPError) as exc:
        stream_error(exc)
        raise HTTPException(502, "Trae upstream stream failed") from None
    finally:
        await response.aclose()
        await client.aclose()


async def _send_trae(body, upstream, token, device, machine, url=URL):
    """按区域发送 Trae 聊天请求；CN 额外接入 agent v3 回退路径。"""
    # 1. 两区共享 SSE 转换器，国际请求不携带国内发行渠道及设备描述。
    outgoing = headers(token, device, machine)
    provider = "trae" if url == URL else "trae-global"
    if url != URL:
        for key in ("x-lscbd-aid", "x-ss-dp", "x-os-version", "x-device-brand", "x-device-cpu"):
            outgoing.pop(key, None)
        outgoing.update({"referer": url, "package-type": upstream["package_type"],
                         "x-ide-version": upstream["ide_version"], "app-version": upstream["ide_version"]})
        for key in ("x-ide-version-code", "x-app-version-code"):
            if upstream["ide_version_code"]:
                outgoing[key] = upstream["ide_version_code"]
            else:
                outgoing.pop(key, None)
    secrets = (token.removeprefix("Cloud-IDE-JWT "), device, machine)
    logger.info("Trae request region=%s stream=%s", provider, body.get("stream", False))
    await traffic.observe_request(upstream)
    # 2. 仅 CN 且开关开启时启用同账号回退；Global 保持原单路径逻辑。
    if url == URL and agent_v3_fallback_enabled():
        return await _send_trae_cn(body, upstream, outgoing, secrets)
    client, response = await _open_upstream(url, outgoing, upstream, secrets=secrets)
    if response.status_code >= 300 or 'application/json' in response.headers.get('content-type', '').lower():
        status = response.status_code
        response_headers = response.headers
        try:
            await response.aread()
            data = response.json()
        except (ValueError, httpx.HTTPError):
            data = {}
        finally:
            await response.aclose()
            await client.aclose()
        error = upstream_error(data, status, secrets)
        return _chat_error_result(error, status, response_headers, data, secrets)
    return await _deliver_events(body, provider, secrets, response, client, events(response), response.headers)


async def _send_trae_cn(body, upstream, outgoing, secrets):
    """CN 聊天路径：HTTP 403 U002 时尝试同账号 agent v3，并记忆 1 小时成功路径。"""
    uid = upstream.get('user_id')
    account = _account_tag(uid)
    v3_request = None
    v3_built = False
    v3_tried = False

    def build_v3():
        """延迟构建 v3 请求计划；本次请求不适用时缓存 None。"""
        nonlocal v3_request, v3_built
        if not v3_built:
            v3_built = True
            v3_request = _build_v3_request(body, upstream, secrets[0], secrets[1], secrets[2])
        return v3_request

    async def attempt_v3(action, **trace_fields):
        """尝试一次 agent v3；失败时记录诊断并返回 None，不抛异常。"""
        nonlocal v3_tried
        # 1. 不适用（带图/非 solo）不算尝试失败，也不改动偏好。
        request_info = build_v3()
        if request_info is None:
            _emit_trace('trae_path_fallback', action=action, outcome='not_applicable',
                        path='agent_v3', account=account, **trace_fields)
            return None
        v3_tried = True
        # 2. 发送并校验可用性；结果写入诊断事件，便于区分首拒与最终结果。
        opened = await _open_agent_v3(request_info, secrets)
        if opened is None:
            _emit_trace('trae_path_fallback', action=action, outcome='failed',
                        path='agent_v3', account=account, **trace_fields)
            return None
        client, response = opened
        logger.info('Trae agent v3 path succeeded action=%s account=%s', action, account)
        _emit_trace('trae_path_fallback', action=action, outcome='success',
                    path='agent_v3', account=account, **trace_fields)
        return client, response, request_info['declared']

    # 1. 偏好期内先走 v3；这次实际尝试失败才撤销偏好并回落到常规路径。
    if agent_v3_preferred(uid):
        logger.info('Trae agent v3 preferred path start account=%s', account)
        attempted = await attempt_v3('preferred_v3')
        if attempted is not None:
            client, response, declared = attempted
            return await _deliver_events(body, 'trae', secrets, response, client,
                                         trae_agent_v3.iter_v3_events(response, declared), response.headers)
        if v3_tried:
            forget_agent_v3_preferred(uid)

    # 2. 常规 llm_utils_chat 路径；HTTP 状态或 JSON 错误体都按失败处理。
    client, response = await _open_upstream(URL, outgoing, upstream, secrets=secrets)
    if response.status_code >= 300 or 'application/json' in response.headers.get('content-type', '').lower():
        status = response.status_code
        response_headers = response.headers
        try:
            await response.aread()
            data = response.json()
        except (ValueError, httpx.HTTPError):
            data = {}
        finally:
            await response.aclose()
            await client.aclose()
        error = upstream_error(data, status, secrets)
        # 3. 仅 HTTP 403 且明确 U002 拒绝、且 v3 适用时，同账号尝试 agent v3 一次。
        if (status == 403 and uid and not v3_tried and build_v3() is not None
                and terminal_kind(error['code'], error['message']) == 'access_rejected'):
            logger.warning('Trae CN U002 rejection, trying agent v3 account=%s status=%s code=%s',
                           account, status, error.get('code'))
            attempted = await attempt_v3('fallback', initial_http_status=status,
                                         initial_code=error.get('code'), initial_type=error.get('type'))
            if attempted is not None:
                client_v3, response_v3, declared = attempted
                remember_agent_v3_preferred(uid)
                return await _deliver_events(body, 'trae', secrets, response_v3, client_v3,
                                             trae_agent_v3.iter_v3_events(response_v3, declared),
                                             response_v3.headers)
            # 4. v3 也没有有效结果：保留首次拒绝，不冷却账号、不建立偏好。
            logger.warning('Trae agent v3 fallback failed, keeping original rejection account=%s', account)
        return _chat_error_result(error, status, response_headers, data, secrets)
    return await _deliver_events(body, 'trae', secrets, response, client, events(response), response.headers)
