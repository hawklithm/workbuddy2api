"""在 DailyCheckin 的调度和防重复签到机制上接入统一认证。"""
import asyncio
from types import SimpleNamespace

from daily_checkin.workbuddy import AccountCheckinService, STATUS_PATH, CHECKIN_PATH
from daily_checkin.workbuddy_billing import forward_billing
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from buddy_agent_auth.providers.codebuddy.client import LoginRequired
from codebuddy_proxy import workbuddy_auth


class BillingClient:
    """每次查询独享，保留首次请求的授权值用于比较。"""

    def __init__(self, client):
        self.client = client  # 当前请求绑定的账号客户端
        self.authorization = None  # 本次查询用的授权值，不记录到日志
        self.attempted = False  # 一次业务操作只恢复一次

    def build_url(self, path):
        # 1. 仅用固定路径访问账号所属区域的账单服务。
        return workbuddy_auth.billing_base(self.client) + path

    def auth_headers(self):
        # 1. 记录本次查询发出的凭据，便于拒绝后比较。
        headers = self.client.auth_headers()
        if self.authorization is None:
            self.authorization = headers.get("Authorization")
        return headers

    def refresh(self):
        # 1. DailyCheckin 已负责重试 HTTP 请求，这里只负责安全轮换。
        if self.attempted:
            return False
        self.attempted = True
        return workbuddy_auth.recover(self.client, self.authorization, "checkin")


async def _forward(state, method, path, diagnostic, *, normalize=False):
    """签到状态可回退旧查询接口，领取动作绝不使用旧接口重放。"""
    # 1. 保留独立客户端和非托管客户端原有的认证行为。
    if not callable(getattr(state.client, "refresh_rejected", None)):
        return await forward_billing(state, method, path, diagnostic)
    adapter = BillingClient(state.client)
    bound = SimpleNamespace(client=adapter, managed_auth=True, ensure_auth=state.ensure_auth,
                            account_runtime=getattr(state, "account_runtime", None))
    if path != STATUS_PATH:
        return await forward_billing(bound, method, path, diagnostic)

    async def query():
        # 1. 兼容接口与首次查询共享恢复次数，每个新查询绑定实际发送的凭据。
        adapter.authorization = None
        return await workbuddy_auth.billing_query(
            state.client, path, lambda: forward_billing(bound, method, path, diagnostic))

    response = await query()

    # 2. 仅在状态接口缺失时回退，认证错误、限流、活动关闭均不触发回退。
    if response.status_code in (404, 405):
        path = "/v2/billing/meter/checkin-status"
        response = await query()
    if response.status_code != 200:
        return response
    data = AccountCheckinService._response_json(response)
    if data and str(data.get("code")) in ("401", "12153") and not adapter.attempted:
        if await asyncio.to_thread(adapter.refresh):
            response = await query()
            if response.status_code != 200:
                return response
            data = AccountCheckinService._response_json(response)
    # 3. 兼容两种字段拼写，缺少显式布尔值时保留未知状态。
    if normalize and data and data.get("code") in (0, 200) and isinstance(data.get("data"), dict):
        values = dict(data["data"])
        if "today_checked_in" not in values and type(values.get("todayCheckedIn")) is bool:
            values["today_checked_in"] = values["todayCheckedIn"]
        return JSONResponse({"code": 0, "data": values})
    return response


class WorkBuddyCheckins(AccountCheckinService):
    """保留原有定时器、活动检查和按日持久化的领取保护。"""

    def login_completed(self, account_id):
        """清除旧会话的失败快照，保留已签到信息和防重复领取记录。"""
        # 1. 旧请求持有旧字典引用，完成时不能再覆盖新账号状态。
        with self._state_guard:
            previous = self._states.get(account_id)
            if previous and previous["status"] in ("checking", "error"):
                self._states.pop(account_id, None)

    async def _forward_request(self, client, method, path):
        # 1. 后台任务不能改变当前激活账号。
        state = SimpleNamespace(client=client, managed_auth=True, ensure_auth=lambda: workbuddy_auth.ensure(client))
        try:
            return await _forward(state, method, path, self._log, normalize=True)
        except LoginRequired:
            return JSONResponse({"error": "login_required"}, status_code=401)


def create_legacy_router(get_request_state, diagnostic):
    """旧版 HTTP 接口也使用同一个刷新入口，保留原始响应。"""
    # 1. 两条旧路由均复用同一转发入口。
    router = APIRouter()

    @router.api_route("/v1/checkin-status", methods=["GET", "POST"])
    async def status():
        return await _forward(get_request_state(), "POST", STATUS_PATH, diagnostic)

    @router.post("/v1/checkin")
    async def claim():
        return await _forward(get_request_state(), "POST", CHECKIN_PATH, diagnostic)

    return router
