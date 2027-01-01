"""Trae CN agent v3 (`create_agent_task`) fallback protocol.

Ported from BuddySwitch's ``agent_v3.rs`` (Issue #347). It builds the encrypted
agent-task request, signs it with the per-request salt, and translates the task
event stream into the same ``output`` / ``token_usage`` / ``done`` / ``error``
events the existing chat converter already consumes.

Only used for Trae CN when ``llm_utils_chat`` returns an explicit endpoint
rejection. Images and non-solo channels are not supported and make
``build_v3_body`` return ``None`` so the caller keeps the original error.
"""
from __future__ import annotations

import base64
import datetime as _dt
import json
import os
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from functools import lru_cache

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

V3_PATH = "/api/agent/v3/create_agent_task"
V3_PLUGIN_CHANNEL = "stable_cn"
APP_ID = "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8"

# Defaults from BuddySwitch core versions.rs. Env overrides win, then a locally
# installed Trae CN client that is not older than the default.
DEFAULT_V3_IDE_VERSION = "3.4.38"
DEFAULT_V3_IDE_VERSION_CODE = "20261124"
ENV_V3_IDE_VERSION = "TRAE_AGENT_V3_IDE_VERSION"
ENV_V3_IDE_VERSION_CODE = "TRAE_AGENT_V3_IDE_VERSION_CODE"

# Built-in client obfuscation key (not an account credential). Must stay byte
# identical to the reference implementations; a single wrong byte makes the
# upstream reject every request with "crypto decrypt failed".
BASE_KEY_HEX = "6195f24ca4d430f8a4833de7db8dac37d148a084e7464a351ffa68585c16b955"

AGENT_V3_AVAILABLE_TOOL_SLOTS = 16
AGENT_V3_TOOL_SLOT_PREFIX = "__trae_client_tool_slot_"
TOOL_RESULT_FOLLOWUP_NOTE = (
    "[System] The tool result(s) above are the completed results of the tool calls "
    "made for this turn. Do NOT call the same tool with the same arguments again. "
    "If you now have enough information to answer the user, reply directly in plain text."
)

_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


class V3Unsupported(ValueError):
    """Content that cannot be carried by the agent v3 protocol."""


@dataclass(frozen=True)
class Sealed:
    """一次加封的结果；``body`` 直接作为请求体，``pin``/``at`` 写入请求头。"""

    body: str  # base64(nonce ‖ ciphertext ‖ tag)
    pin: str  # salt 的十六进制，对应 X-Request-Pin
    at: str  # 秒级时间戳，对应 X-Requested-At


def compact_json(value) -> str:
    """与 Rust serde_json::to_string 对齐的紧凑 UTF-8 JSON。"""
    # 1. 统一分隔符并保留中文原样，供请求体、渲染变量与工具参数复用。
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _base_key() -> bytes:
    """返回参考实现内置的 32 字节根密钥。"""
    return bytes.fromhex(BASE_KEY_HEX)


def seal_with(plain: str, at: int, salt: bytes, nonce: bytes) -> Sealed | None:
    """用指定 salt/nonce 加封（测试使用确定性参数）。"""
    # 1. 用 salt 异或根密钥前 8 字节派生会话密钥。
    if len(salt) != 8 or len(nonce) != 12:
        return None
    key = bytearray(_base_key())
    for index in range(8):
        key[index] ^= salt[index]
    try:
        # 2. AES-256-GCM：AAD 为秒级时间戳，密文与 tag 由 cryptography 一并拼接。
        encrypted = AESGCM(bytes(key)).encrypt(nonce, plain.encode("utf-8"), str(at).encode("ascii"))
        body = base64.b64encode(nonce + encrypted).decode("ascii")
    except Exception:
        return None
    return Sealed(body=body, pin=salt.hex(), at=str(at))


def seal(plain: str, at: int) -> Sealed | None:
    """每次请求生成新的随机 salt/nonce 后加封。"""
    # 1. 使用系统安全随机源，避免重放同一密文。
    return seal_with(plain, at, secrets.token_bytes(8), secrets.token_bytes(12))


def unseal(body: str, pin: str, at: str) -> str | None:
    """``seal`` 的逆运算（测试与诊断使用）。"""
    # 1. 先校验形状，再按 salt 派生密钥解密。
    try:
        blob = base64.b64decode(body, validate=True)
        if len(blob) < 12 + 16:
            return None
        salt = bytes.fromhex(pin)
        if len(salt) != 8:
            return None
        key = bytearray(_base_key())
        for index in range(8):
            key[index] ^= salt[index]
        # 2. AAD 必须与加封时一致，否则 GCM 校验失败。
        plain = AESGCM(bytes(key)).decrypt(blob[:12], blob[12:], at.encode("ascii"))
        return plain.decode("utf-8")
    except Exception:
        return None


def parse_semver_tuple(raw: str) -> tuple[int, int, int] | None:
    """解析 ``3.4.4`` / ``v3.5.0-beta`` 为 ``(major, minor, patch)``。"""
    # 1. 去掉前缀 v 与预发布后缀，只接受严格三段数字。
    text = raw.strip()
    if text[:1] in ("v", "V"):
        text = text[1:]
    core = re.split(r"[-+]", text, maxsplit=1)[0].strip()
    parts = core.split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        return None
    return int(parts[0]), int(parts[1]), int(parts[2])


def parse_yyyymmdd(raw: str) -> int | None:
    """解析 8 位日期版本码（限定 2020–2099 年）。"""
    # 1. 校验长度、数字形状与合理日期范围。
    text = raw.strip()
    if len(text) != 8 or not text.isdigit():
        return None
    year, month, day = int(text[:4]), int(text[4:6]), int(text[6:8])
    if not (2020 <= year <= 2099 and 1 <= month <= 12 and 1 <= day <= 31):
        return None
    return int(text)


@lru_cache(maxsize=1)
def _detected_local() -> tuple[str, str]:
    """读取本机已安装 Trae CN 客户端的版本与版本码；读取失败返回空串。"""
    # 1. 复用 buddy-agent-auth 的客户端元数据读取，不自行解析 product.json。
    try:
        from buddy_agent_auth.providers.trae.client_metadata import installed_client
        client = installed_client()
        version = getattr(client, "app_version", "") or ""
        code = getattr(client, "version_code", "") or ""
        return str(version), str(code)
    except Exception:
        return "", ""


def _resolve_version(env_value: str | None, detected: str | None, default: str, kind: str) -> str:
    """按环境变量 > 本机探测（不旧于默认值）> 默认值的优先级解析版本。"""
    # 1. 显式环境变量优先级最高。
    if env_value and env_value.strip():
        return env_value.strip()
    # 2. 本机探测值需通过防降级校验才覆盖默认值。
    if detected and detected.strip():
        candidate = detected.strip()
        if kind == "semver":
            default_value = parse_semver_tuple(default)
            value = parse_semver_tuple(candidate)
            if value is not None and default_value is not None and value >= default_value:
                return candidate[1:] if candidate[:1] in ("v", "V") else candidate
        else:
            default_value = parse_yyyymmdd(default)
            value = parse_yyyymmdd(candidate)
            if value is not None and default_value is not None and value >= default_value:
                return candidate
    # 3. 都不可用时回落稳定常量。
    return default


def v3_ide_version() -> str:
    """agent v3 出站 IDE 版本（环境变量 > 本机探测 >= 默认值）。"""
    # 1. 读取探测缓存并用统一的防降级规则解析。
    detected, _ = _detected_local()
    return _resolve_version(os.environ.get(ENV_V3_IDE_VERSION), detected, DEFAULT_V3_IDE_VERSION, "semver")


def v3_ide_version_code() -> str:
    """agent v3 出站配套版本码，口径与 ``v3_ide_version`` 一致。"""
    # 1. 只接受合法的 YYYYMMDD，且不早于默认版本。
    _, detected = _detected_local()
    return _resolve_version(os.environ.get(ENV_V3_IDE_VERSION_CODE), detected, DEFAULT_V3_IDE_VERSION_CODE, "date")


def _uuid_hex() -> str:
    """返回 32 位十六进制随机串。"""
    return uuid.uuid4().hex


def _random_hex(length: int) -> str:
    """返回指定长度的随机十六进制串（用系统安全随机源）。"""
    # 1. 向上取整字节后截断；比循环拼接 UUID 更直接。
    return secrets.token_hex((length + 1) // 2)[:length]


def _shanghai_date_and_time(now_ms: int) -> tuple[str, str]:
    """返回北京时间 ``(YYYY-MM-DD, YYYYMMDD HH:MM:SS, Weekday)``。"""
    try:
        # 1. 固定 UTC+8，避免依赖运行机器的本地时区与 locale。
        zone = _dt.timezone(_dt.timedelta(hours=8))
        local = _dt.datetime.fromtimestamp(now_ms / 1000, tz=zone)
        return local.strftime("%Y-%m-%d"), f"{local.strftime('%Y%m%d %H:%M:%S')}, {_WEEKDAYS[local.weekday()]}"
    except (OverflowError, OSError, ValueError):
        return "", ""


def v3_headers(jwt: str, uid: str, device_id: str, machine_id: str,
               sealed: Sealed, now_ms: int | None = None) -> dict[str, str]:
    """生成 v3 出站请求头；调用方不得把结果整体写入日志。"""
    # 1. 生成独立的 trace / 请求 ID，三项 trace 头共享同一个 trace id。
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    a, b, c = _uuid_hex(), _uuid_hex(), _uuid_hex()
    trace = a[:16] + b[:16]
    span = c[:16]
    request_uuid = str(uuid.uuid4())
    version = v3_ide_version()
    version_code = v3_ide_version_code()
    # 2. 凭据同时走 Authorization / X-Cloudide-Token / X-Ide-Token 三条通道。
    return {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Accept-Encoding": "identity",
        "User-Agent": "TraeClient/TTNet",
        "Authorization": f"Cloud-IDE-JWT {jwt}",
        "X-Cloudide-Token": jwt,
        "X-Ide-Token": jwt,
        "X-Uid": uid,
        "X-App-Id": APP_ID,
        "App-Version": version,
        "X-App-Version": version,
        "X-Ide-Version": version,
        "X-Ide-Version-Code": version_code,
        "X-App-Version-Code": version_code,
        "X-Ide-Version-Type": "stable",
        "X-Plugin-Channel": V3_PLUGIN_CHANNEL,
        "Package-Type": "stable_cn",
        "X-Device-Id": device_id,
        "X-Machine-Id": machine_id,
        "X-Device-Type": "windows",
        "X-Device-Cpu": "Intel",
        "X-OS-Version": "Windows 11 Pro",
        "X-Device-Brand": "All%20Series",
        "Request-Traffic-Type": "prod",
        "X-User-Region": "CN",
        "X-Harness": "1",
        "X-Bridge-Transport": "aha",
        "X-Agent-Host-Type": "0",
        "X-Lgw-Req-Sdk-Type": "3",
        "X-Custom-Trace-Id": trace,
        "Traceparent": f"00-{trace}-{span}-01",
        "X-Flow-Traceparent": f"04-{trace}-{span}-01",
        "X-Request-Id": f"req_{request_uuid}",
        "X-Trae-Request-Id": request_uuid,
        "X-Request-Pin": sealed.pin,
        "X-Requested-At": sealed.at,
        "X-Requested-At-Ms": str(now_ms),
    }


# ---------------------------------------------------------------------------
# Request body assembly
# ---------------------------------------------------------------------------

def _dict(value) -> dict:
    """安全地取字典，非字典返回空字典。"""
    return value if isinstance(value, dict) else {}


def _str(value) -> str:
    """安全地取字符串，非字符串返回空串。"""
    return value if isinstance(value, str) else ""


def offered_tools(raw: dict) -> list[dict]:
    """按 ``tool_choice`` 过滤并去重调用方声明的工具。"""
    # 1. tool_choice=none 时不向 v3 暴露任何真实工具。
    choice = raw.get("tool_choice")
    if choice == "none":
        return []
    # 2. 指定具体函数时只保留该函数；auto/required/any 或缺省保留全部。
    only = ""
    if isinstance(choice, dict):
        function = choice.get("function")
        name = function.get("name") if isinstance(function, dict) else None
        if not isinstance(name, str):
            name = choice.get("name")
        only = _str(name).strip()
    elif isinstance(choice, str) and choice not in ("", "auto", "required", "any"):
        only = choice.strip()
    out = []
    tools = raw.get("tools")
    if not isinstance(tools, list):
        return out
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = _str(function.get("name")).strip()
        if not name or (only and name != only):
            continue
        if any(existing["name"] == name for existing in out):
            continue
        parameters = function.get("parameters")
        out.append({
            "name": name,
            "description": _str(function.get("description")),
            "parameters": parameters if isinstance(parameters, dict)
            else {"type": "object", "properties": {}},
        })
    return out


def declared_tool_names(raw: dict) -> set[str]:
    """返回调用方声明的工具名集合，用于解包 run_mcp / client_ 前缀。"""
    return {tool["name"] for tool in offered_tools(raw)}


def content_text(content) -> str:
    """把消息 content 拍平成纯文本；遇到图片抛 V3Unsupported。"""
    # 1. 字符串与空值直接返回。
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    # 2. 多段内容逐段提取文本；任何图片结构都拒绝走 v3。
    if isinstance(content, list):
        chunks = []
        for part in content:
            if isinstance(part, str):
                chunks.append(part)
            elif isinstance(part, dict):
                kind = _str(part.get("type"))
                if kind in ("image_url", "image", "input_image") or "image_url" in part or "image" in part:
                    raise V3Unsupported("image content")
                text = part.get("text") if isinstance(part.get("text"), str) else (
                    part.get("content") if isinstance(part.get("content"), str) else None)
                if text is not None:
                    chunks.append(text)
        return "\n".join(chunks)
    # 3. 单个对象形态兼容 text/content 两个字段。
    if isinstance(content, dict):
        if "image_url" in content or "image" in content:
            raise V3Unsupported("image content")
        if isinstance(content.get("text"), str):
            return content["text"]
        if isinstance(content.get("content"), str):
            return content["content"]
        return ""
    return ""


def _collect_tool_name(call, out: dict[str, str]) -> None:
    """收集 tool_call_id → 工具名，供 tool 消息补齐缺失的 name。"""
    # 1. 忽略非对象与缺字段的调用。
    if not isinstance(call, dict):
        return
    function = call.get("function") if "function" in call else call
    if not isinstance(function, dict):
        return
    name = _str(function.get("name"))
    call_id = _str(call.get("id"))
    if call_id and name:
        out[call_id] = name


def _args_to_text(args) -> str:
    """把工具参数转成提示词里展示的文本。"""
    # 1. 字符串原样保留，其余结构序列化为紧凑 JSON。
    if args is None:
        return ""
    if isinstance(args, str):
        return args
    return compact_json(args)


def _tool_call_note(call) -> str:
    """生成历史助手消息里的工具调用说明行。"""
    # 1. 兼容新旧两种 tool_calls 结构；非对象调用保留空占位。
    if not isinstance(call, dict):
        return "\n[Assistant called tool  (call_id=) with arguments: ]"
    function = call.get("function") if "function" in call else call
    name = _str(function.get("name")) if isinstance(function, dict) else ""
    call_id = _str(call.get("id"))
    args = function.get("arguments") if isinstance(function, dict) else None
    return f"\n[Assistant called tool {name} (call_id={call_id}) with arguments: {_args_to_text(args)}]"


def _tool_note(names: list[str]) -> str | None:
    """生成附加在提示词末尾的工具声明提示。"""
    # 1. 没有声明工具时不附加。
    if not names:
        return None
    return (
        f"Available tools: {','.join(names)}.\nOnly these can be run in this conversation. "
        "Call one through run_mcp, with server_name \"client\" and tool_name exactly as written here. "
        "A call to any other name fails, even if an earlier turn made one."
    )


def _has_tool_result(messages: list) -> bool:
    """本轮消息是否带回工具结果。"""
    return any(isinstance(message, dict) and message.get("role") in ("tool", "function") for message in messages)


def available_tool_list_for_upstream(tool_names: list[str]) -> list[str]:
    """生成 ``available_tool_list``；不足 16 项时用占位名补齐，避免上游 U002。"""
    # 1. 真实工具名加 client_ 前缀并去重。
    names: list[str] = []
    for name in tool_names:
        name = name.strip()
        if not name:
            continue
        label = f"client_{name}"
        if label not in names:
            names.append(label)
    # 2. 补足固定槽位：上游实测 0–9 项会 403，16 项以上稳定通过。
    length = max(AGENT_V3_AVAILABLE_TOOL_SLOTS, len(names))
    return [names[index] if index < len(names) else f"{AGENT_V3_TOOL_SLOT_PREFIX}{index}" for index in range(length)]


def flatten_messages(messages: list) -> tuple[str, str | None] | None:
    """把 OpenAI 消息数组拍平成 v3 的单段 prompt 与 system 指令。"""
    # 1. 先收集 tool_call_id → 工具名映射，供后续 tool 消息补名。
    system_parts: list[str] = []
    blocks: list[str] = []
    tool_names: dict[str, str] = {}
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = _str(message.get("role"))
        if role in ("assistant", "model"):
            calls = message.get("tool_calls")
            if isinstance(calls, list):
                for call in calls:
                    _collect_tool_name(call, tool_names)
            call = message.get("function_call")
            if isinstance(call, dict):
                _collect_tool_name(call, tool_names)

    # 2. 按角色拼接对话块；system/developer 汇总为独立 system 指令。
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = _str(message.get("role"))
        text = content_text(message.get("content")).strip()
        if role in ("system", "developer"):
            if text:
                system_parts.append(text)
        elif role == "user":
            blocks.append(f"User: {text}")
        elif role in ("assistant", "model"):
            block = "Assistant:" if not text else f"Assistant: {text}"
            calls = message.get("tool_calls")
            if isinstance(calls, list):
                for call in calls:
                    block += _tool_call_note(call)
            call = message.get("function_call")
            if isinstance(call, dict):
                block += _tool_call_note(call)
            blocks.append(block)
        elif role in ("tool", "function"):
            call_id = _str(message.get("tool_call_id"))
            name = message.get("name") if isinstance(message.get("name"), str) else None
            if name is None:
                name = tool_names.get(call_id)
            suffix = f", name={name}" if name else ""
            blocks.append(f"Tool result (call_id={call_id}{suffix}):\n{text}")
        else:
            if text:
                blocks.append(f"{role}: {text}")

    # 3. 只有 system 没有对话内容时视为不适用 v3。
    if not blocks:
        return None
    system = "\n\n".join(system_parts) if system_parts else None
    return "\n\n".join(blocks), system


def build_v3_body(raw: dict, prepared: dict, uid: str, jwt: str,
                  device_id: str, machine_id: str, now_ms: int | None = None) -> dict | None:
    """组装 v3 请求体；带图、非 solo 通道或无有效消息时返回 None。"""
    # 1. 输入校验与消息拍平；不适用时让调用方保留原错误。
    if not isinstance(raw, dict) or not isinstance(prepared, dict):
        return None
    messages = raw.get("messages")
    if not isinstance(messages, list):
        return None
    try:
        flattened = flatten_messages(messages)
    except V3Unsupported:
        return None
    if flattened is None:
        return None
    flat_prompt, system = flattened

    # 2. 拼接本轮 prompt：历史消息 + 工具声明提示 + 工具结果续接提示。
    offered = offered_tools(raw)
    tool_names = [tool["name"] for tool in offered]
    prompt_parts = [flat_prompt]
    note = _tool_note(tool_names)
    if note:
        prompt_parts.append(note)
    if _has_tool_result(messages):
        prompt_parts.append(TOOL_RESULT_FOLLOWUP_NOTE)
    prompt = "\n\n".join(prompt_parts)

    # 3. 解析模型与通道；git_ai / multimodal 不承载在 agent task 上。
    function = _str(prepared.get("function")).strip() or "solo_agent"
    if function in ("git_ai", "multimodal"):
        return None
    agent_type = "code_reviewer" if function == "code_reviewer" else "solo_agent"

    model_name_field = _str(prepared.get("model_name"))
    config_name = _str(prepared.get("config_name")).strip() or \
        (_str(prepared.get("model")).strip()) or (_str(raw.get("model")).strip())
    if config_name:
        base_model = config_name
    else:
        base_model = model_name_field.strip()
        if base_model.endswith("__dev"):
            base_model = base_model[:-5]
        if base_model.endswith("__max"):
            base_model = base_model[:-5]
    if not base_model:
        return None

    is_max = prepared.get("is_max_mode") is True and model_name_field.endswith("__max")

    # 4. 会话标识、时间与工具声明。
    conversation_id = _str(prepared.get("conversation_id")).strip() or str(uuid.uuid4())
    session_id = _random_hex(24)
    user_input_id = _random_hex(24)
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    date, current_time = _shanghai_date_and_time(now_ms)

    if not offered:
        mcp_tool_list = []
        mcp_tool_name = {}
    else:
        mcp_tool_list = [{
            "server_name": "client",
            "defer_loading_server_name": "client",
            "tools": [{
                "name": tool["name"],
                "full_label": f"client_{tool['name']}",
                "description": tool["description"],
                "input_schema": compact_json(tool["parameters"]),
            } for tool in offered],
        }]
        mcp_tool_name = {"client": tool_names}

    # 5. SOLO 渲染变量；字段集合与官方客户端保持一致。
    variables = {
        "agent_name": "Agent",
        "agent_type": agent_type,
        "is_solo_mode": True,
        "is_in_chat_mode": False,
        "is_in_plan_v2": True,
        "finish_tool_name": "finish",
        "response_can_be_text": True,
        "native_function_call": True,
        "is_auto_mode": False,
        "powered_by": base_model,
        "date": date,
        "current_time": current_time,
        "user_timezone": "Asia/Shanghai",
        "workspace_folder": "",
        "workspace_folders": "",
        "workspace_rule": "",
        "global_rule": "",
        "left_turns": None,
        "enable_multi_agent_reader": False,
        "sub_agents": None,
        "parent_agent_instruction": None,
        "user_auto_run_prompt": None,
        "custom_agent_prompt": system,
        "system_type": "Windows",
        "locale": "zh-cn",
        "language_settings": "zh-cn",
        "environment_context": "",
        "os_version": "Windows 11 Pro",
        "available_commands": None,
        "actived_environments": "",
        "supported_environments": "",
        "init_env_enabled": "true",
        "has_terminal_info": True,
        "max_terminals_count": 5,
        "available_terminals_count": 0,
        "available_terminals": "<available_terminal>\nNo available terminals. Running command will automatically create a new terminal.\n</available_terminal>",
        "terminal_shell_type": "powershell7+",
        "memory_info": None,
        "project_chat_memory_folder": "",
        "chat_memory_folder": "",
        "project_id_for_chat_memory": "",
        "enable_chat_memory_with_history": False,
        "enable_todo_list": True,
        "empty_todo_list": True,
        "current_filename": "",
        "brand": "Trae",
        "hash_workspace": False,
        "hash_code": 0,
        "hash_file": 0,
        "hash_folder": 0,
        "is_command": False,
        "identifier": "",
        "is_inline_chat": False,
        "badge_clickable": True,
        "workspace_path": "",
        "file_path": None,
        "is_workspace_folder_changed": False,
        "is_worktree": False,
        "home_dir": "",
        "unique_user_id": uid if not device_id.strip() else device_id,
        "workspace_id": "",
        "user_data_dir": "",
        "skills_dir": None,
        "vm_session_base_dir": None,
        "work_dir": None,
        "upload_dir": None,
        "design_libraries_dir": None,
        "enable_terminal_tool": None,
        "enable_plan_mode": None,
        "language": "",
        "raw_input": prompt,
        "input": prompt,
        "doc_type": "",
        "sandbox_mode_enabled": "true",
        "sandbox_filesystem_config": "",
        "sandbox_network_config": None,
        "ralph_loop_context": None,
        "is_scheduled_task": None,
    }
    render_variables_text = compact_json(variables)
    query = compact_json([{"type": "text", "data": {"content": prompt}}])
    user_query = query

    # 6. 顶层任务字段；extra.auth_token 只入出站请求体，禁止写入日志。
    body = {
        "agent_id": None,
        "tunnel_id": None,
        "is_custom_model": False,
        "provider": "",
        "conversation_id": conversation_id,
        "session_id": session_id,
        "user_id": uid,
        "device_id": device_id,
        "ide_version": v3_ide_version(),
        "plugin_channel": V3_PLUGIN_CHANNEL,
        "agent_type": agent_type,
        "function": function,
        "config_name": base_model,
        "model_name": base_model,
        "config_source": 1,
        "agent_version": "v3",
        "mode_type": 1 if is_max else 0,
        "is_solo_mode": True,
        "session_type": "side_chat",
        "permission_profile_id": "auto_approval",
        "extra": {"auth_token": jwt, "user_scope": "marscode"},
    }
    # 7. 思考档位：off/none 不发；Max 档注入百万上下文与输出预算。
    effort = None
    for candidate in (
        prepared.get("reasoning_effort_level"),
        _dict(prepared.get("model_info")).get("reasoning_effort_level"),
        prepared.get("reasoning_effort"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            effort = candidate.strip()
            break
    if effort and effort.lower() not in ("off", "none"):
        body["reasoning_effort_level"] = effort
    body.update({
        "query": query,
        "user_input": {
            "id": user_input_id,
            "messages": [{"type": "text", "text_content": prompt}],
            "query": user_query,
        },
        "available_tool_list": available_tool_list_for_upstream(tool_names),
        "history_id_list": [],
        "missing_history": None,
        "mcp_tool_list": mcp_tool_list,
        "mcp_tool_name": mcp_tool_name,
        "render_context": {"variables": render_variables_text, "references": {}},
        "request_seq": 1,
        "queue_id": None,
        "custom_agent_list": [],
        "custom_subagent_info": {},
        "extra_config": {
            "disable_parallel_agent": True,
            "enable_todo_list": True,
            "enable_core_memory": False,
            "enable_ask_user_question_tool_user_config": True,
            "enable_init_command_user_config": False,
            "enable_chat_memory_user_config": False,
            "enable_cloud_memory_client_config": False,
            "disable_exit_plan_mode_tool": True,
            "visible_session_ids": None,
            "hooks_configured": False,
        },
        "skill_list": [],
        "skill_list_changed": False,
        "access_type": 0,
        "is_remote_req": False,
        "mcp_folder_base_path": "",
        "enable_decouple_model_extra_config": True,
        "history_message_limit": 600,
        "raw_rules": [{
            "file_path": "SYSTEM_INSTRUCTIONS.md",
            "content": system or "",
            "rule_type": "always_apply",
        }],
    })
    # 8. 仅 Max 档写入上下文窗口与预算；普通请求沿用客户端 max_tokens。
    prepared_max_tokens = prepared.get("max_tokens")
    if not isinstance(prepared_max_tokens, int) or isinstance(prepared_max_tokens, bool) or prepared_max_tokens <= 0:
        prepared_max_tokens = None
    if is_max:
        body["max_tokens"] = prepared_max_tokens if prepared_max_tokens is not None else 64000
        body["context_window_size"] = 1_000_000
        body["prompt_max_tokens"] = 936_000
        body["model_selection_strategy"] = "max"
        body["model_auto_selection"] = {
            "strategy": "max",
            "fallback_to_advance_model": None,
            "entitlement_id": None,
        }
    elif prepared_max_tokens is not None:
        body["max_tokens"] = prepared_max_tokens
    return body


# ---------------------------------------------------------------------------
# Event stream parser: v3 task events -> gateway events
# ---------------------------------------------------------------------------

def _str_of(value: dict, keys: tuple[str, ...]) -> str | None:
    """按候选键顺序取第一个非空字符串。"""
    # 1. 忽略非字符串与纯空白值。
    for key in keys:
        candidate = value.get(key)
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _code_i64(value) -> int | None:
    """把业务码宽松解析为整数（兼容数字字符串）；无法解析返回 None。"""
    # 1. bool 是 int 子类，需排除。
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _error_of(data: dict, raw: str) -> tuple[int, str] | None:
    """从错误事件里提取 ``(code, message)``；无有效信息返回 None。"""
    # 1. 依次兼容 message/msg/error.message/error 字符串，最后回落到原始帧。
    error = data.get("error")
    message = None
    for candidate in (data.get("message"), data.get("msg"),
                      error.get("message") if isinstance(error, dict) else None,
                      error if isinstance(error, str) else None):
        if isinstance(candidate, str):
            message = candidate
            break
    if message is None:
        message = raw
    # 2. 顶层 code 存在时不回退到 error.code；解析失败按 0 处理。
    if "code" in data:
        code = data.get("code")
    elif isinstance(error, dict):
        code = error.get("code")
    else:
        code = None
    parsed = _code_i64(code)
    if parsed is None:
        parsed = 0
    if message == "" and parsed == 0:
        return None
    return parsed, message


def normalize_finish(data: dict) -> str:
    """把上游 finish_reason / stop_reason 归一成 OpenAI finish_reason。"""
    # 1. 缺省 stop；各类别名收敛到 stop / tool_calls / length / content_filter。
    raw = data.get("finish_reason")
    if not isinstance(raw, str):
        raw = data.get("stop_reason")
    if not isinstance(raw, str):
        raw = "stop"
    raw = raw.strip().lower()
    if raw in ("", "stop", "end_turn", "stop_sequence"):
        return "stop"
    if raw in ("tool_use", "tool_calls", "function_call"):
        return "tool_calls"
    if raw in ("length", "max_tokens", "max_output_tokens"):
        return "length"
    if raw in ("content_filter", "refusal"):
        return "content_filter"
    return raw


def _number(value) -> int:
    """把非负数值转成 int；布尔与非法值按 0 处理。"""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)) and value >= 0:
        return int(value)
    return 0


def normalize_usage(data: dict) -> dict | None:
    """把多套用量字段归一成 OpenAI usage 形状；全零时返回 None。"""
    # 1. 兼容用法包在 data.usage 或直接平铺在 data 上。
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else data
    if not isinstance(usage, dict):
        return None

    def num(keys):
        # 与参考实现一致：命中第一个数值型候选就返回，即使值为 0 也不再往后找。
        for key in keys:
            if key in usage:
                value = usage.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    return max(0, int(value))
        return 0

    # 2. 计算主用量、缓存用量与推理用量，total 取显式值与和值中的较大者。
    prompt = num(("prompt_tokens", "input_tokens"))
    completion = num(("completion_tokens", "output_tokens"))
    cache_read = max(
        num(("cache_read_input_tokens", "cached_tokens", "prompt_cache_hit_tokens")),
        _number(_dict(usage.get("prompt_tokens_details")).get("cached_tokens")),
    )
    cache_creation = num(("cache_creation_input_tokens", "cache_write_input_tokens"))
    reasoning = max(
        num(("reasoning_tokens",)),
        _number(_dict(usage.get("completion_tokens_details")).get("reasoning_tokens")),
    )
    total = max(num(("total_tokens",)), prompt + completion)
    if prompt == 0 and completion == 0 and total == 0 and cache_read == 0 and cache_creation == 0:
        return None
    # 3. 保留原始字段，补齐标准字段与可选明细字段。
    out = dict(usage)
    out["prompt_tokens"] = prompt
    out["completion_tokens"] = completion
    out["total_tokens"] = total
    if cache_read > 0:
        out["cache_read_input_tokens"] = cache_read
    if cache_creation > 0:
        out["cache_creation_input_tokens"] = cache_creation
    if reasoning > 0:
        out["reasoning_tokens"] = reasoning
    return out


def _is_key_by_key_pieces(pieces: list) -> bool:
    """判断参数分片是否是逐 key 发送的对象序列（而非整段 JSON 的碎片）。"""
    # 1. 后续分片出现对象或以 { 开头，视为逐 key 发送。
    if len(pieces) < 2:
        return False
    for piece in pieces[1:]:
        if isinstance(piece, dict):
            return True
        if isinstance(piece, str) and piece.lstrip().startswith("{"):
            return True
    # 2. 否则所有分片都必须能独立解析为 JSON 对象。
    for piece in pieces:
        if isinstance(piece, dict):
            continue
        if isinstance(piece, str):
            try:
                if isinstance(json.loads(piece), dict):
                    continue
            except ValueError:
                pass
        return False
    return True


def merge_args(pieces: list) -> dict:
    """按 key 合并对象分片：字符串后片以前片为前缀则替换，否则拼接。"""
    # 1. 逐片解析对象，按 key 维护累计字符串与原始非字符串值。
    states: list[dict] = []
    for piece in pieces:
        if isinstance(piece, dict):
            obj = piece
        elif isinstance(piece, str):
            try:
                parsed = json.loads(piece)
            except ValueError:
                parsed = None
            obj = parsed if isinstance(parsed, dict) else None
        else:
            obj = None
        if not isinstance(obj, dict):
            continue
        for key, value in obj.items():
            state = next((item for item in states if item["key"] == key), None)
            if state is None:
                state = {"key": key, "text": "", "raw": None}
                states.append(state)
            if isinstance(value, str):
                if not value:
                    continue
                if state["text"] and value.startswith(state["text"]):
                    state["text"] = value
                else:
                    state["text"] += value
            else:
                state["raw"] = value
    # 2. 字符串优先，空字符串回落原始值。
    return {state["key"]: state["text"] if state["text"] else state["raw"] for state in states}


def _strip_client_prefix(name: str, declared: set[str]) -> str:
    """若去掉 ``client_`` 前缀后的名字在声明集合中，则返回去前缀名字。"""
    if name not in declared and name.startswith("client_") and name[7:] in declared:
        return name[7:]
    return name


def unwrap_call(name: str, args, declared: set[str]) -> tuple[str, dict]:
    """把 ``run_mcp`` 包装调用解成 ``(真实工具名, 参数对象)``。"""
    # 1. 非 run_mcp 调用：仅去掉可选的 client_ 前缀。
    name = name.strip()
    if name != "run_mcp":
        return _strip_client_prefix(name, declared), args
    # 2. run_mcp：取内层 tool_name/name；参数对象缺省为空。
    if not isinstance(args, dict):
        return name, {}
    inner = args.get("tool_name") if isinstance(args.get("tool_name"), str) else None
    if not inner:
        inner = args.get("name") if isinstance(args.get("name"), str) else ""
    inner = inner.strip()
    if not inner:
        return name, args
    inner = _strip_client_prefix(inner, declared)
    # 3. 内层参数兼容 args/arguments 字符串或对象；非法形状收敛为空对象。
    if "args" in args:
        raw = args.get("args")
    elif "arguments" in args:
        raw = args.get("arguments")
    else:
        raw = None
    if isinstance(raw, str):
        try:
            candidate = json.loads(raw)
        except ValueError:
            candidate = {"arguments": raw}
    else:
        candidate = raw
    inner_args = candidate if isinstance(candidate, dict) else {}
    return inner, inner_args


def _declared_name(name: str, declared: set[str]) -> str:
    """把模型返回的工具名对齐到调用方声明的名字（先精确，后忽略大小写/标点）。"""
    # 1. 未声明工具或已精确命中时原样返回。
    if not declared or name in declared:
        return name

    def plain(text: str) -> str:
        return "".join(ch.lower() for ch in text if ch.isascii() and ch.isalnum())

    # 2. 宽松比对：忽略大小写与非字母数字字符。
    target = plain(name)
    for candidate in declared:
        if plain(candidate) == target:
            return candidate
    return name


@dataclass
class _V3Call:
    """累积中的单个工具调用。"""

    id: str = ""  # 上游 toolcall_id，缺失时在输出阶段生成 call_v3_N
    name: str = ""  # run_mcp 或真实工具名
    pieces: list = field(default_factory=list)  # 参数分片：字符串或对象


class V3Parser:
    """把 v3 任务 SSE 行缓冲翻译为网关事件 ``(kind, data)``。"""

    def __init__(self, declared: set[str] | None = None):
        self.declared = set(declared or ())  # 调用方声明的工具名集合
        self.event = ""  # 当前 SSE 帧的 event 名
        self.data = ""  # 当前 SSE 帧累积的 data 文本
        self.calls: list[_V3Call] = []  # 尚未 flush 的工具调用
        self.call_index: dict[str, int] = {}  # id:/name: → calls 下标
        self.done_sent = False  # 是否已输出终止帧；之后丢弃一切输入
        self.tool_id_seq = 0  # 为缺失 id 的工具调用生成序号

    def feed_line(self, line: str) -> list[tuple[str, dict]]:
        """喂入一行 SSE 文本；空行触发当前帧派发。"""
        # 1. 已终止后忽略后续行，避免错误后的迟到帧被当成输出。
        out: list[tuple[str, dict]] = []
        if self.done_sent:
            return out
        line = line.rstrip("\r")
        # 2. 累积 event:/data: 字段，其余行忽略。
        if line == "":
            self._dispatch(out)
            return out
        if line.startswith("event:"):
            self.event = line[6:].strip()
        elif line.startswith("data:"):
            self.data += line[5:]
        return out

    def finish(self) -> list[tuple[str, dict]]:
        """流结束时冲刷残留帧；未收到 turn_completion 则补 502 错误。"""
        # 1. 先派发可能缺少尾随空行的最后一帧。
        out: list[tuple[str, dict]] = []
        if self.done_sent:
            return out
        self._dispatch(out)
        # 2. 仍未终止说明上游提前断开或协议不完整。
        if not self.done_sent:
            self.done_sent = True
            out.append(("error", {
                "code": 502,
                "message": "Trae agent v3 stream ended before turn_completion",
            }))
        return out

    def _dispatch(self, out: list[tuple[str, dict]]) -> None:
        """按事件类型把一帧 v3 事件翻译为网关事件。"""
        # 1. 取出并清空当前帧；空帧或已终止直接忽略。
        event = self.event
        data = self.data.strip()
        self.event, self.data = "", ""
        if not data or self.done_sent:
            return
        # 2. [DONE] 与 JSON 解析兜底。
        if data == "[DONE]":
            self.done_sent = True
            out.append(("done", {"finish_reason": "stop"}))
            return
        try:
            value = json.loads(data)
        except ValueError:
            return
        if not isinstance(value, dict):
            return
        # 3. 按事件类型分派：错误/用量/工具调用/完成/文本输出。
        typ = event.lower()
        if typ == "error":
            parsed = _error_of(value, data) or (0, data)
            self.done_sent = True
            out.append(("error", {"code": parsed[0], "message": parsed[1]}))
        elif typ in ("token_usage", "usage"):
            usage = normalize_usage(value)
            if usage is not None:
                out.append(("token_usage", usage))
        elif typ in ("tool_call", "tool_calls"):
            self._collect_call(value)
        elif typ in ("turn_completion", "done", "chat_done"):
            # 4. 正常完成：先一次性吐出工具调用，再吐 done。
            out.extend(self._flush_tool_calls())
            reason = normalize_finish(value)
            self.done_sent = True
            out.append(("done", {"finish_reason": reason}))
        elif (not typ and "thought" not in value and "response" not in value
              and "content" not in value and ("code" in value or "error" in value)):
            # 5. 无名帧且含 code/error，按错误处理。
            parsed = _error_of(value, data) or (0, data)
            self.done_sent = True
            out.append(("error", {"code": parsed[0], "message": parsed[1]}))
        elif typ in ("", "thought", "output", "message", "content", "delta"):
            # 6. 文本/思考增量：按事件名选择字段优先级。
            if typ == "thought":
                text = ""
                for key in ("thought", "response", "content"):
                    if isinstance(value.get(key), str):
                        text = value[key]
                        break
            else:
                text = ""
                for key in ("response", "content", "delta", "thought"):
                    if isinstance(value.get(key), str):
                        text = value[key]
                        break
            reasoning = value.get("reasoning_content") if isinstance(value.get("reasoning_content"), str) else ""
            if text or reasoning:
                payload: dict = {}
                if text:
                    payload["response"] = text
                if reasoning:
                    payload["reasoning_content"] = reasoning
                out.append(("output", payload))

    def _collect_call(self, data: dict) -> None:
        """累积一帧工具调用分片，按 id/name 归并到同一个调用。"""
        # 1. 提取 id、名字与参数分片。
        call_id = _str_of(data, ("toolcall_id", "tool_call_id", "toolCallId", "id")) or ""
        name = _str_of(data, ("tool_name", "name")) or ""
        if "arguments" in data and data.get("arguments") is not None:
            args = data.get("arguments")
        else:
            args = data.get("args")
        # 2. 有 id 按 id 归并；无 id 时先匹配同名的无 id 占位，再按 name 归并。
        if call_id:
            key = f"id:{call_id}"
            if key in self.call_index:
                index = self.call_index[key]
            else:
                index = next((i for i, call in enumerate(self.calls)
                              if not call.id and (call.name == name or not name)), None)
                if index is not None:
                    self.calls[index].id = call_id
                    if not self.calls[index].name and name:
                        self.calls[index].name = name
                    self.call_index[key] = index
                else:
                    self.calls.append(_V3Call(id=call_id, name=name))
                    index = len(self.calls) - 1
                    self.call_index[key] = index
        else:
            key = f"name:{name}"
            if key in self.call_index:
                index = self.call_index[key]
            else:
                self.calls.append(_V3Call(id="", name=name))
                index = len(self.calls) - 1
                self.call_index[key] = index
        # 3. 补齐名字并追加参数分片。
        call = self.calls[index]
        if not call.name and name:
            call.name = name
        if args is not None:
            call.pieces.append(args)

    def _flush_tool_calls(self) -> list[tuple[str, dict]]:
        """把累积的工具调用渲染成一帧完整 ``tool_calls`` 输出。"""
        # 1. 取出并清空累积状态，渲染每个调用。
        if not self.calls:
            return []
        calls, self.calls = self.calls, []
        self.call_index.clear()
        rendered = []
        for call in calls:
            one = self._render_call(call)
            if one is not None:
                rendered.append(one)
        # 2. 至少有一个有效调用才输出。
        return [("output", {"tool_calls": rendered})] if rendered else []

    def _render_call(self, call: _V3Call) -> dict | None:
        """合并参数、解包 run_mcp/client_ 前缀并对齐声明名。"""
        # 1. 拼接分片并尝试整体解析为 JSON 对象。
        whole = "".join(piece if isinstance(piece, str) else compact_json(piece) for piece in call.pieces)
        whole_trimmed = whole.strip()
        parsed = None
        if whole_trimmed:
            try:
                candidate = json.loads(whole_trimmed)
                if isinstance(candidate, dict):
                    parsed = candidate
            except ValueError:
                parsed = None
        # 2. 整体 JSON 失败时尝试逐 key 分片合并；仍非 JSON 则按自由文本透传。
        if parsed is not None:
            name, args = unwrap_call(call.name, parsed, self.declared)
        elif _is_key_by_key_pieces(call.pieces):
            merged = merge_args(call.pieces)
            name, args = unwrap_call(call.name, merged, self.declared)
        else:
            if not call.name.strip():
                return None
            name = call.name.strip()
            args = {"arguments": whole_trimmed}
        # 3. 对齐工具名、过滤占位名，并补齐调用 ID。
        name = _declared_name(name, self.declared)
        if not name.strip() or name.startswith(AGENT_V3_TOOL_SLOT_PREFIX):
            return None
        if not call.id.strip():
            self.tool_id_seq += 1
            call_id = f"call_v3_{self.tool_id_seq}"
        else:
            call_id = call.id
        arguments = compact_json(args)
        return {
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": arguments},
        }


async def iter_v3_events(response, declared: set[str] | None = None):
    """把流式 v3 HTTP 响应逐行喂入解析器并产出网关事件。"""
    # 1. 逐行累积帧；一旦解析器已输出终止帧立即停止读取，避免消费迟到内容。
    parser = V3Parser(declared)
    async for line in response.aiter_lines():
        for event in parser.feed_line(line):
            yield event
        if parser.done_sent:
            break
    # 2. 流结束时冲刷残留帧，缺少 turn_completion 时补 502 错误。
    for event in parser.finish():
        yield event
