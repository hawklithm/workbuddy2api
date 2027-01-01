#!/usr/bin/env python3
"""Minimal CodeBuddy external-link-v2 client demo.

The protocol is extracted from Tencent Cloud CodeBuddy's VSIX.  This demo
uses only the Python standard library and stores the session locally with
0600 permissions.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import logging
import json
import os
import pathlib
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from typing import Any

from buddy_agent_auth.locking import directory_lock
from .session_security import secure_session_file
from .backend_profile import (
    BackendProfile,
    ResolvedBackend,
    normalize_endpoint,
    resolve_backend,
)


class CodeBuddyError(RuntimeError):
    pass


class LoginRequired(CodeBuddyError):
    """当前刷新凭据已经失效或轮换结果无法确认。"""


def revoked_grant(error):
    """只认明确的授权撤销证据，普通 HTTP 401 不等于刷新凭据作废。"""
    # 1. 服务端可能通过 HTTP 错误或成功响应里的业务码报告撤销。
    if isinstance(error, dict):
        if str(error.get("code")) == "12153":
            return True
        error = " ".join(str(error.get(k, "")) for k in ("error", "message", "msg", "error_description"))
    reason = str(error).lower()
    return ("invalid_grant" in reason or "refresh token revoked" in reason
            or bool(re.search(r'"code"\s*:\s*"?12153\b', reason)))


def _grant_id(auth):
    # 1. 只持久化高熵凭据摘要，日志中不输出摘要或明文。
    return hashlib.sha256((auth.get("refreshToken") or "").encode()).hexdigest()



def _load_json_bytes(raw: bytes) -> Any:
    """按 utf-8 → gbk → cp936 → latin-1 依次解码并解析 JSON。

    兼容上游偶发返回非 UTF-8 字节（如 GBK）的情况，避免 `raw.decode("utf-8")`
    抛 `UnicodeDecodeError`。若所有编码都无法解析为合法 JSON，最终以
    latin-1 解码后抛 `json.JSONDecodeError`，交由调用方统一处理。
    """
    for encoding in ("utf-8", "gbk", "cp936", "latin-1"):
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            continue
    # latin-1 能解码任意字节，故 decode 不会失败；走到这里仅当 JSON 结构非法。
    return json.loads(raw.decode("latin-1"))


def _expiry_ms(auth: dict[str, Any]) -> int:
    """Return milliseconds for scheduling only. JWT claims never authorize requests."""
    # 1. Prefer explicit timestamps. Malformed timestamps fail closed.
    try:
        explicit = int(auth.get("expiresAt") or 0)
    except (ValueError, TypeError, OverflowError):
        return 1
    if explicit:
        return explicit
    # 2. Bound untrusted claim data for tokens without a timestamp.
    try:
        part = auth["accessToken"].split(".", 2)[1]
        if len(part) <= 32768:
            claims = json.loads(base64.urlsafe_b64decode(part + "==="))
            return int(claims["exp"]) * 1000
    except (KeyError, IndexError, ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        pass
    return explicit


def _with_expiry(token: dict[str, Any]) -> dict[str, Any]:
    """Convert relative seconds exactly once, when a login or refresh succeeds."""
    lifetime = str(token.get("expiresIn", ""))
    if not _expiry_ms(token) and lifetime.isascii() and lifetime.isdecimal() and len(lifetime) <= 10:
        return dict(token, expiresAt=int(time.time() * 1000) + int(lifetime) * 1000)
    return token


class CodeBuddyClient:
    def __init__(
        self,
        endpoint: str | None = None,
        platform: str = "VSCode",
        session_file: pathlib.Path | str | None = None,
        *,
        backend: ResolvedBackend | BackendProfile | None = None,
        profile: BackendProfile | None = None,
    ) -> None:
        if backend is not None and profile is not None:
            raise ValueError("CodeBuddyClient 不能同时指定 backend 和 profile")
        if profile is not None:
            backend = profile
        if isinstance(backend, ResolvedBackend):
            if endpoint is None and session_file is None:
                resolved_backend = backend
            else:
                resolved_backend = resolve_backend(
                    profile=backend.profile,
                    endpoint=endpoint or backend.endpoint,
                    session_file=session_file or backend.session_file,
                    environment={},
                )
        elif isinstance(backend, BackendProfile):
            resolved_backend = resolve_backend(
                profile=backend,
                endpoint=endpoint,
                session_file=session_file,
                environment={},
            )
        else:
            # Direct library callers historically defaulted to the domestic
            # endpoint; environment precedence belongs to the CLI resolver.
            resolved_backend = resolve_backend(
                endpoint=endpoint,
                session_file=session_file,
                environment={},
            )

        self.backend = resolved_backend
        self.profile = resolved_backend.profile
        self.endpoint = resolved_backend.endpoint
        self.platform = platform
        self.prefix = self.profile.auth_prefix
        self.session_file = resolved_backend.session_file
        self._shared_lock = directory_lock(self.session_file.parent)
        self._refresh_lock = directory_lock(self.session_file.parent / ".workbuddy-refresh" / self.session_file.name)
        self._session_lock = threading.RLock()
        self._auth_lock = threading.RLock()
        self._rotation_file = self._refresh_lock.path.parent / "rotation.json"
        self._session_generation = 0
        self._persistence_enabled = True
        self.session: dict[str, Any] = self._load_session()

    def _load_session(self) -> dict[str, Any]:
        try:
            session = json.loads(self.session_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as exc:
            raise CodeBuddyError(f"无法读取 session 文件: {self.session_file}: {exc}") from exc

        if not isinstance(session, dict):
            raise CodeBuddyError(f"session 文件格式无效（应为 JSON object）: {self.session_file}")
        self._validate_session_metadata(session)
        return session

    def _validate_session_metadata(self, session: dict[str, Any]) -> None:
        """Reject credentials saved for a different backend or endpoint."""

        stored_backend = session.get("backend")
        stored_endpoint = session.get("endpoint")

        # Sessions written before profile metadata was introduced are
        # intentionally usable only by the domestic profile's default endpoint.
        # This preserves the old default while preventing an old token from
        # being sent to a custom or global endpoint.
        if not stored_backend:
            if self.profile.key != "domestic":
                raise CodeBuddyError(
                    f"session 文件 {self.session_file} 没有 backend 元数据，"
                    "只能由 domestic profile 读取；请使用匹配的 --session-file。"
                )
            if self.endpoint != self.profile.default_endpoint:
                raise CodeBuddyError(
                    f"session 文件 {self.session_file} 没有 backend/endpoint 元数据，"
                    "只能在 domestic profile 的默认 endpoint 下读取；"
                    "请使用匹配的 --session-file。"
                )
            if stored_endpoint:
                try:
                    stored_endpoint = normalize_endpoint(str(stored_endpoint))
                except ValueError:
                    stored_endpoint = ""
                if stored_endpoint != self.endpoint:
                    raise CodeBuddyError(
                        f"session 文件 {self.session_file} 的 endpoint 与当前 backend 不匹配；"
                        "原文件未修改，请使用匹配的 --session-file。"
                    )
            return

        if stored_backend != self.profile.key:
            raise CodeBuddyError(
                f"session 文件 {self.session_file} 属于 backend={stored_backend!r}，"
                f"当前 backend={self.profile.key!r}，backend 不匹配；原文件未修改。"
            )

        if not stored_endpoint:
            raise CodeBuddyError(
                f"session 文件 {self.session_file} 缺少 endpoint 元数据；原文件未修改。"
            )

        try:
            normalized_stored_endpoint = normalize_endpoint(str(stored_endpoint))
        except ValueError:
            normalized_stored_endpoint = ""
        if normalized_stored_endpoint != self.endpoint:
            raise CodeBuddyError(
                f"session 文件 {self.session_file} 的 endpoint 与当前 backend 不匹配；"
                "原文件未修改，请使用匹配的 --session-file。"
            )

    def _snapshot_session(self) -> tuple[dict[str, Any], int]:
        with self._session_lock:
            return copy.deepcopy(self.session), self._session_generation

    def _save_session(
        self,
        session: dict[str, Any],
        *,
        expected_generation: int | None = None,
    ) -> bool:
        with self._shared_lock:
            if expected_generation is not None:
                with self._session_lock:
                    if self.session_file.exists():
                        current = self._load_session()
                        if current != self.session:
                            self.session = current
                            self._session_generation += 1
                            return False
                    elif self.session_file.name.startswith("account-acct_") and self.session:
                        return False
            return self._save_session_under_lock(session, expected_generation=expected_generation)

    def _save_session_under_lock(self, session: dict[str, Any], *, expected_generation: int | None = None) -> bool:
        persisted_session = dict(session)
        persisted_session["backend"] = self.profile.key
        persisted_session["endpoint"] = self.endpoint
        with self._session_lock:
            if not self._persistence_enabled:
                return False
            if (
                expected_generation is not None
                and self._session_generation != expected_generation
            ):
                return False
            self.session_file.parent.mkdir(parents=True, exist_ok=True)
            temp_name: str | None = None
            try:
                fd, temp_name = tempfile.mkstemp(
                    prefix=f".{self.session_file.name}.",
                    suffix=".tmp",
                    dir=self.session_file.parent,
                )
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    secure_session_file(pathlib.Path(temp_name))
                    json.dump(persisted_session, stream, ensure_ascii=False, indent=2)
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp_name, self.session_file)
                temp_name = None
                try:
                    os.chmod(self.session_file, 0o600)
                except OSError:
                    pass
            except OSError as exc:
                raise CodeBuddyError(
                    f"无法原子写入 session 文件: {self.session_file}"
                ) from exc
            finally:
                if temp_name is not None:
                    try:
                        os.unlink(temp_name)
                    except OSError:
                        pass
            self.session = persisted_session
            self._session_generation += 1
            return True

    def _invalidate_persistence(self) -> None:
        """Prevent an old client reference from recreating a removed session."""
        with self._session_lock:
            self._session_generation += 1
            self._persistence_enabled = False

    def _enable_persistence(self) -> None:
        """Restore writes if a store deletion transaction was rolled back."""
        with self._session_lock:
            self._session_generation += 1
            self._persistence_enabled = True

    def _restore_session_snapshot(self, session: dict[str, Any]) -> None:
        """Restore in-memory state after an account-store transaction fails."""
        with self._session_lock:
            self.session = copy.deepcopy(session)
            self._session_generation += 1

    def build_url(self, path: str) -> str:
        """Build a URL from the resolved endpoint and a relative path."""

        return f"{self.endpoint}/{path.lstrip('/')}"

    def enterprise_models_path(self, enterprise_id: str) -> str:
        """Return the profile-defined enterprise model-config path."""

        return self.profile.enterprise_models_path.format(
            enterpriseId=urllib.parse.quote(str(enterprise_id), safe="")
        )

    def _auth_path(self, suffix: str) -> str:
        return f"/v2{self.profile.auth_prefix}{suffix}"

    @staticmethod
    def _unwrap(payload: Any) -> Any:
        # CodeBuddy responses observed in the extension use {data: {data: ...}}.
        if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
            nested = payload["data"]
            if "data" in nested:
                return nested["data"]
        if isinstance(payload, dict) and "data" in payload:
            return payload["data"]
        return payload

    def _request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: Any = None,
        timeout: float = 30,
    ) -> Any:
        # 🔥 所有请求都必须包含这两个基础标识（匹配插件行为）
        request_headers = {
            "User-Agent": "Mozilla/5.0 (compatible; Genie-IDE/1.0)",
            "X-Product-Code": "codebuddy",
        }
        # 关键修复：合并调用者传入的 headers
        if headers:
            request_headers.update(headers)

        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        request = urllib.request.Request(
            self.build_url(path),
            data=data,
            headers=request_headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
                content_type = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            # 1. 刷新响应可能回显凭据，仅保留撤销分类和 HTTP 状态。
            if path.endswith("/auth/token/refresh"):
                detail = "invalid_grant" if revoked_grant(detail) else "refresh rejected"
            raise CodeBuddyError(f"HTTP {exc.code} {path}: {detail[:1000]}") from exc
        except urllib.error.URLError as exc:
            if path.endswith("/auth/token/refresh"):
                raise CodeBuddyError("刷新连接失败") from exc
            raise CodeBuddyError(f"请求失败 {path}: {exc.reason}") from exc
        if "json" not in content_type and not raw:
            return None
        try:
            return _load_json_bytes(raw)
        except json.JSONDecodeError as exc:
            if path.endswith("/auth/token/refresh"):
                raise CodeBuddyError("刷新响应不是 JSON") from None
            raise CodeBuddyError(f"{path} 返回的不是 JSON: {raw[:300]!r}") from exc

    def auth_headers(self, *, access: bool = True, refresh: bool = False) -> dict[str, str]:
        """构造认证 headers，模拟插件行为"""
        self._get_machine_id()
        session, _ = self._snapshot_session()
        return self._auth_headers_for_session(session, access=access, refresh=refresh)

    def _auth_headers_for_session(
        self,
        session: dict[str, Any],
        *,
        access: bool = True,
        refresh: bool = False,
    ) -> dict[str, str]:
        account = session.get("account") or {}
        auth = session.get("auth") or {}
        headers: dict[str, str] = {
            "X-Product-Code": "codebuddy",
            "X-IDE-Type": "vscode",
            "X-IDE-Name": "Visual Studio Code",
            "X-IDE-Version": "1.70.2",
            "X-Product-Version": "4.10.33259736",
            "X-Machine-Id": str(session.get("machineId") or ""),
        }
        if account.get("uid"):
            headers["X-User-Id"] = str(account["uid"])
        if access and auth.get("accessToken"):
            headers["Authorization"] = f"Bearer {auth['accessToken']}"
        if refresh and auth.get("refreshToken"):
            headers["X-Refresh-Token"] = str(auth["refreshToken"])
        if account.get("enterpriseId"):
            headers["X-Enterprise-Id"] = str(account["enterpriseId"])
            headers["X-Tenant-Id"] = str(account["enterpriseId"])
        if account.get("departmentInfo"):
            headers["X-Department-Info"] = str(account["departmentInfo"])
        domain = self._domain_for_token(auth)
        if domain:
            headers["X-Domain"] = domain
        return headers

    def _enterprise_headers(self, token: dict[str, Any] | None = None) -> dict[str, str]:
        """构造企业认证 headers（模拟 VSIX enterpriseHeaders）"""
        domain = self._domain_for_token(token)
        return {"X-Domain": domain} if domain else {}

    def _domain_for_token(self, token: dict[str, Any] | None = None) -> str:
        """Use token.domain first, then the resolved endpoint authority."""

        if token and token.get("domain"):
            return str(token["domain"])
        try:
            return urllib.parse.urlsplit(self.endpoint).netloc
        except ValueError:
            return ""

    def _get_machine_id(self) -> str:
        """获取或生成机器ID（模拟VSCode的machineId）"""
        import platform
        import uuid
        with self._shared_lock, self._session_lock:
            self._sync_session_from_disk()
            saved_machine_id = self.session.get("machineId")
            if saved_machine_id:
                return str(saved_machine_id)
            try:
                hostname = platform.node()
                username = os.environ.get("USER") or os.environ.get("USERNAME") or "unknown"
                seed = f"{hostname}-{username}"
                machine_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, seed))
            except Exception:
                machine_id = str(uuid.uuid4())
            self._save_session({**self.session, "machineId": machine_id})
            return machine_id

    def begin_login(self) -> dict[str, str]:
        """Request an authorization URL and state without opening a browser."""
        no_auth = {
            "X-No-Authorization": "true",
            "X-No-User-Id": "true",
            "X-No-Enterprise-Id": "true",
            "X-No-Department-Info": "true",
        }
        state_payload = self._unwrap(
            self._request(
                "POST",
                f"{self._auth_path('/auth/state')}?platform={urllib.parse.quote(self.platform)}",
                headers={**self._enterprise_headers(), **no_auth},
                body={},
            )
        )
        if not isinstance(state_payload, dict) or not state_payload.get("authUrl"):
            raise CodeBuddyError(f"登录状态响应缺少 authUrl: {state_payload!r}")
        auth_url = str(state_payload["authUrl"])
        state = state_payload.get("state")
        if not state:
            raise CodeBuddyError("登录状态响应缺少 state")
        return {"auth_url": auth_url, "state": str(state)}

    @staticmethod
    def _check_login_cancelled(cancel_event: Any | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise CodeBuddyError("登录已取消")

    @classmethod
    def _wait_for_login_poll(cls, deadline: float, cancel_event: Any | None) -> None:
        cls._check_login_cancelled(cancel_event)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        pause = min(1.0, remaining)
        if cancel_event is not None and hasattr(cancel_event, "wait"):
            if cancel_event.wait(pause):
                raise CodeBuddyError("登录已取消")
        else:
            time.sleep(pause)
        cls._check_login_cancelled(cancel_event)

    @staticmethod
    def _account_has_uid(account: Any) -> bool:
        return (
            isinstance(account, dict)
            and account.get("uid") is not None
            and bool(str(account.get("uid")).strip())
        )

    def complete_login(
        self,
        challenge: dict[str, Any],
        timeout: float = 300,
        cancel_event: Any | None = None,
    ) -> None:
        """Poll the challenge until a token and uid-bearing account are ready.

        One deadline covers both polling stages. No session state is saved
        unless a token and an account with a uid have both been returned.
        """
        if not isinstance(challenge, dict) or not challenge.get("state"):
            raise CodeBuddyError("登录 challenge 缺少 state")
        try:
            timeout_value = float(timeout)
        except (TypeError, ValueError) as exc:
            raise CodeBuddyError("登录超时时间无效") from exc
        if timeout_value <= 0:
            raise CodeBuddyError("登录超时时间必须大于 0")
        state = str(challenge["state"])
        state_query = urllib.parse.quote(state, safe="")
        deadline = time.monotonic() + timeout_value
        _, initial_generation = self._snapshot_session()
        no_auth = {
            "X-No-Authorization": "true",
            "X-No-User-Id": "true",
            "X-No-Enterprise-Id": "true",
            "X-No-Department-Info": "true",
        }
        while time.monotonic() < deadline:
            self._check_login_cancelled(cancel_event)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                token = self._unwrap(
                    self._request(
                        "GET",
                        f"{self._auth_path('/auth/token')}?state={state_query}",
                        headers={**self._enterprise_headers(), **no_auth},
                        timeout=min(30.0, remaining),
                    )
                )
            except CodeBuddyError:
                token = None
            if isinstance(token, dict) and token.get("accessToken"):
                account = None
                while time.monotonic() < deadline:
                    self._check_login_cancelled(cancel_event)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        account = self._unwrap(
                            self._request(
                                "GET",
                                f"{self._auth_path('/login/account')}?state={state_query}",
                                headers={
                                    # 关键修复：必须包含完整的 enterprise headers（包括 X-Domain）
                                    **self._enterprise_headers(token),
                                    "Authorization": f"Bearer {token['accessToken']}",
                                    "X-No-User-Id": "true",
                                    "X-No-Enterprise-Id": "true",
                                    "X-No-Department-Info": "true",
                                },
                                timeout=min(30.0, remaining),
                            )
                        )
                        self._check_login_cancelled(cancel_event)
                        if time.monotonic() >= deadline:
                            account = None
                            break
                        if self._account_has_uid(account):
                            break
                        account = None
                    except CodeBuddyError:
                        account = None
                    if account is not None:
                        break
                    self._wait_for_login_poll(deadline, cancel_event)

                if self._account_has_uid(account):
                    self._check_login_cancelled(cancel_event)
                    if time.monotonic() >= deadline:
                        raise CodeBuddyError("登录超时：未能获取包含 uid 的账户信息")
                    session, _ = self._snapshot_session()
                    if not self._save_session(
                        {**session, "auth": _with_expiry(token), "account": account},
                        expected_generation=initial_generation,
                    ):
                        raise CodeBuddyError("登录期间账号凭据已变化，请重新登录")
                    return
                raise CodeBuddyError("登录超时：未能获取包含 uid 的账户信息")

            self._wait_for_login_poll(deadline, cancel_event)

        self._check_login_cancelled(cancel_event)
        raise CodeBuddyError("登录超时：未能获取访问令牌")

    def login(self, *, open_browser: bool = True, timeout: int = 300) -> None:
        challenge = self.begin_login()
        auth_url = challenge["auth_url"]
        print(f"请在浏览器中完成登录：\n{auth_url}")
        if open_browser:
            webbrowser.open(auth_url)
        self.complete_login(challenge, timeout=timeout)
        account = self.session.get("account") or {}
        print(f"登录成功，用户: {account.get('nickname') or account.get('uid', '<unknown>')}")

    @staticmethod
    def _token_headers(token: dict[str, Any]) -> dict[str, str]:
        headers: dict[str, str] = {}
        if token.get("accessToken"):
            headers["Authorization"] = f"Bearer {token['accessToken']}"
        if token.get("domain"):
            headers["X-Domain"] = str(token["domain"])
        return headers

    def _sync_session_from_disk(self) -> bool:
        """Reload under the shared directory lock before using credentials."""
        with self._shared_lock:
            if not self.session_file.exists():
                if self.session_file.name.startswith("account-acct_"):
                    raise CodeBuddyError("账号 session 已被删除，请重新关联账号")
                return False
            disk = self._load_session()
            with self._session_lock:
                if disk == self.session:
                    return False
                self.session = disk
                self._session_generation += 1
                return True

    def authorization_status(self, authorization):
        """Return diagnostic facts only, never the token being compared."""
        with self._shared_lock:
            auth = self._load_session().get("auth") or {}
        token = auth.get("accessToken")
        return dict(matches_disk=bool(token and authorization == f"Bearer {token}"),
                    expires_at_ms=_expiry_ms(auth) or None)

    def _rotation_state(self, auth):
        """调用者持有账号刷新锁，旧代记录对重新登录的新凭据无效。"""
        # 1. 原子文件与凭据按账号隔离，多个进程共享退避结果。
        try:
            state = json.loads(self._rotation_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except ValueError:
            raise CodeBuddyError("刷新状态文件格式无效") from None
        if not isinstance(state, dict):
            raise CodeBuddyError("刷新状态文件格式无效")
        if state.get("grant") != _grant_id(auth):
            return {}
        if state.get("status") not in ("pending", "revoked", "failed", "success"):
            raise CodeBuddyError("刷新状态无效")
        if state["status"] in ("failed", "success") and not isinstance(state.get("retry_at"), (int, float)):
            raise CodeBuddyError("刷新退避时间无效")
        if state["status"] == "success" and not isinstance(state.get("refreshed_at"), (int, float)):
            raise CodeBuddyError("刷新时间无效")
        return state

    def _rotate_once(self, auth, *, rejected=False):
        """同一刷新令牌只允许一个在途请求，结果不明时禁止盲目重放。"""
        from .account_store import _atomic_json
        # 1. 重读同一代的状态。明确吊销后必须重新授权，时间流逝不能恢复权限。
        if not auth.get("refreshToken"):
            return False
        state = self._rotation_state(auth)
        now = time.time()
        if state.get("status") in ("revoked", "pending"):
            if rejected:
                return False
            raise LoginRequired("刷新凭据已失效或上次刷新未确认，请重新登录")
        if now < state.get("retry_at", 0) and (rejected or state.get("status") != "success"):
            return False

        # 2. 请求前记录在途代次。即使进程在令牌轮换后退出，也不会重用旧令牌。
        marker = {"grant": _grant_id(auth), "status": "pending"}
        _atomic_json(self._rotation_file, marker)
        try:
            saved = self._refresh_locked(auth, marker)
        except (CodeBuddyError, OSError) as exc:
            status = getattr(exc.__cause__, "code", None)
            if revoked_grant(exc):
                marker["status"] = "revoked"
            elif status:
                marker.update(status="failed", retry_at=now + (21600 if status in (401, 403) else 300))
            elif isinstance(exc.__cause__, urllib.error.URLError):
                # DNS 和连接拒绝发生在请求送达前，允许短暂退避后重试。
                import socket
                if isinstance(exc.__cause__.reason, (ConnectionRefusedError, socket.gaierror)):
                    marker.update(status="failed", retry_at=now + 60)
            _atomic_json(self._rotation_file, marker)
            logging.getLogger(__name__).warning("WorkBuddy refresh result=%s http=%s", marker["status"], status)
            if marker["status"] in ("pending", "revoked"):
                raise LoginRequired("刷新凭据已失效或上次刷新未确认，请重新登录") from exc
            raise
        # 3. 仅为本次成功保存的凭据设置短期拒绝退避。
        if saved:
            marker.update(status="success", retry_at=now + 300, refreshed_at=now)
        else:
            marker.update(status="failed", retry_at=now + 300)
        _atomic_json(self._rotation_file, marker)
        return saved

    def refresh_rejected(self, authorization):
        """仅当被拒绝的访问令牌仍在使用时刷新，其他请求复用已更新的令牌。"""
        # 1. 比较和刷新都在跨进程账号锁内完成。
        with self._auth_lock, self._refresh_lock:
            self._sync_session_from_disk()
            auth = self._snapshot_session()[0].get("auth") or {}
            if not authorization or not auth.get("accessToken"):
                return False
            if authorization != "Bearer " + auth["accessToken"]:
                return True
            if not self._rotate_once(auth, rejected=True):
                return False
            updated = self._snapshot_session()[0]["auth"].get("accessToken")
            return bool(updated and authorization != "Bearer " + updated)

    def refresh(self) -> bool:
        """显式刷新和到期续期共用账号锁与轮换记录。"""
        # 1. 等锁期间若另一进程已完成刷新，直接复用。
        with self._auth_lock, self._refresh_lock:
            old_auth = self._snapshot_session()[0].get("auth") or {}
            self._sync_session_from_disk()
            current = self._snapshot_session()[0].get("auth") or {}
            expiry = _expiry_ms(current)
            if (current.get("accessToken") and current.get("accessToken") != old_auth.get("accessToken")
                    and (not expiry or expiry > int(time.time() * 1000) + 60_000)):
                return True
            # 2. 无明确拒绝且令牌尚未临期时，抑制启动、保活任务重复轮换。
            if (current.get("accessToken") and (not expiry or expiry > int(time.time() * 1000) + 60_000)):
                state = self._rotation_state(current)
                if state.get("status") == "success" and time.time() - state["refreshed_at"] < 20 * 3600:
                    return True
            return self._rotate_once(current)

    def _refresh_locked(self, expected_auth, marker) -> bool:
        """固定请求使用的凭据代次，网络等待期间不占用账号库写锁。"""
        # 1. 机器信息初始化会重读磁盘，必须再次检查登录是否已替换。
        self._get_machine_id()
        session, generation = self._snapshot_session()
        auth = session.get("auth") or {}
        if auth != expected_auth:
            return bool(auth.get("accessToken"))
        refresh_token = auth["refreshToken"]
        raw = self._request(
            "POST",
            self._auth_path("/auth/token/refresh"),
            headers={
                **self._auth_headers_for_session(session, access=False, refresh=True),
                "X-Auth-Refresh-Source": "plugin",
            },
            body={},
        )
        payload = self._unwrap(raw)
        if revoked_grant(raw) or revoked_grant(payload):
            raise CodeBuddyError("invalid_grant")
        if not isinstance(payload, dict) or not isinstance(payload.get("accessToken"), str) or not payload["accessToken"]:
            # 2. 无法确认成功响应是否已经消费旧令牌，不能按普通失败重放。
            raise CodeBuddyError("刷新响应缺少有效访问凭据")
        # Providers can omit the unchanged refresh token on rotation.
        if "refreshToken" not in payload:
            payload = dict(payload, refreshToken=refresh_token)
        elif not isinstance(payload["refreshToken"], str) or not payload["refreshToken"]:
            raise CodeBuddyError("刷新响应包含无效刷新凭据")
        # 3. 刷新响应可能省略账号归属域，保留它以免后续账单查询走错服务。
        if "domain" not in payload and auth.get("domain"):
            payload = dict(payload, domain=auth["domain"])
        saved = self._save_session(
            {**session, "auth": _with_expiry(payload)}, expected_generation=generation
        )
        if saved:
            marker["grant"] = _grant_id(payload)
            return True
        # A newer login or import completed while refresh was in flight.
        current_auth = self._snapshot_session()[0].get("auth") or {}
        current_expiry = _expiry_ms(current_auth)
        return bool(
            current_auth.get("accessToken")
            and (not current_expiry or current_expiry > int(time.time() * 1000))
        )

    def ensure_authenticated(
        self,
        *,
        open_browser: bool = True,
        allow_login: bool = True,
    ) -> None:
        with self._auth_lock:
            # 1. 跨进程读取刷新状态。等待刷新结束后重新读取磁盘，避免误判在途请求。
            with self._refresh_lock:
                self._sync_session_from_disk()
                auth = self._snapshot_session()[0].get("auth") or {}
                now_ms = int(time.time() * 1000)
                expires_at = _expiry_ms(auth)
                blocked = self._rotation_state(auth).get("status") in ("revoked", "pending")
                if not blocked and auth.get("accessToken") and (
                    not expires_at or expires_at > now_ms + 60_000
                ):
                    return
                try:
                    if self._rotate_once(auth):
                        return
                except LoginRequired as exc:
                    if not allow_login:
                        exc.authorization = self._auth_headers_for_session({"auth": auth}).get("Authorization")
                        raise
            if not allow_login:
                raise CodeBuddyError("当前账号需要重新登录；此请求禁止自动打开登录流程")
            self.login(open_browser=open_browser)
