"""Trae 国际账号授权与模型发现。"""
import json
import os
import sys
from pathlib import Path
from functools import cached_property

from buddy_agent_auth.providers.trae.accounts import TraeAccountAuth
from buddy_agent_auth.providers.trae.client_metadata import read_product
from buddy_agent_auth.providers.trae.login import TraeLoginFlow
from codebuddy_proxy.trae_accounts import _Selection, selected_record

ACCOUNT = "https://grow-normal.trae.ai"
CONSOLE = "https://www.trae.ai"
AGENT = "https://core-normal.trae.ai/api/agent/v3/llm_utils_chat"


def product():
    """从国际版安装目录读取版本，支持迁移过的 Windows 用户目录。"""
    # 1. 只接受国际版产品信息。
    paths = []
    if os.getenv("TRAE_GLOBAL_PRODUCT_JSON"):
        paths.append(Path(os.environ["TRAE_GLOBAL_PRODUCT_JSON"]))
    if os.getenv("LOCALAPPDATA"):
        paths.append(Path(os.environ["LOCALAPPDATA"]) / "Programs/Trae/resources/app/product.json")
    if sys.platform == "win32":
        import winreg
        key = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\{1082AAEF-E2C3-4ABD-8789-9861082B709F}_is1"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as entry:
                paths.append(Path(winreg.QueryValueEx(entry, "InstallLocation")[0]) / "resources/app/product.json")
        except OSError:
            pass
    client = read_product(paths)
    if not client or client.name != "Trae":
        raise ValueError("international client unavailable")
    return client


def storage():
    # 1. 不使用当前目录或 CN 目录兜底。
    return Path(os.environ["APPDATA"]) / "Trae" / "User" / "globalStorage"


class GlobalLogin(TraeLoginFlow):
    """复用 PKCE、回调、令牌交换及原子保存，独立创建代理密钥。"""
    default_region = "Global"

    def prepare_device(self):
        # 1. 重新授权保留原身份，不调用 CN 注册服务。
        if self.identity.device_id:
            if self.identity.region != self.default_region:
                raise ValueError("unexpected login region")
            return
        # 2. 只使用设备标识，不导入客户端令牌或密钥。
        data = json.loads((storage() / "storage.json").read_text(encoding="utf-8-sig"))
        ids = [k.split(":")[-1] for k in data if k.startswith("iCubeAuthInfo://icube-dc:")]
        machine = data.get("telemetry.machineId")
        if len(ids) != 1 or not ids[0].isdecimal() or not isinstance(machine, str) or not machine:
            raise ValueError("missing international client device")
        self.identity.device_id = self.device_id = ids[0]
        self.identity.machine_id = self.machine_id = machine
        self.identity.region = self.default_region
        with self.identity_store.locked():
            self.identity_store.save(self.identity)

    def fetch_user_info(self, token):
        # 1. 服务端明确返回国内区域时禁止落盘。
        profile = super().fetch_user_info(token)
        if str(profile.get("AIRegion") or profile.get("Region")).upper() == "CN":
            raise ValueError("unexpected account region")
        return profile


class GlobalAccounts(_Selection, TraeAccountAuth):
    """独立账号库，不启动国内签到任务。"""
    directory = "trae-global"
    account_host = ACCOUNT

    def __init__(self, root):
        self._init_trae_auth(root)

    @cached_property
    def client(self):
        # 1. 按进程缓存公开元数据，不缓存令牌。
        return product()

    def _new_login(self, credentials):
        # 1. 固定授权域名，回调参数不能覆盖令牌接收方。
        return GlobalLogin(console_host=CONSOLE, api_host=ACCOUNT, creds_file=credentials, product=self.client)

    def snapshot(self):
        with self.lock:
            records = self._records()
            return {"accounts": records, "active_account_id": self._active_id_locked(records)}

    def models(self, account_id=None):
        """按 UID 读取国际版 chat_v3 缓存，空缓存仍可显式指定模型。"""
        from codebuddy_proxy.trae_models import client_cache
        # 1. 查找账号后释放锁再查询 SQLite。
        with self.lock:
            if not account_id and not self._active_id_locked():
                return ()
            uid = selected_record(self, account_id)["uid"]
        if not os.environ.get("APPDATA"):
            return ()
        return tuple(m["id"] for m in client_cache(uid, storage() / "state.vscdb"))

    async def delete(self, account_id):
        with self.lock:
            self._delete_record(account_id)
            self._clear_active(account_id)

    async def close(self):
        self._stop_logins()
