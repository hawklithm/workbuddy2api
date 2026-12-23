# WorkBuddy2API

> 认证由 `buddy-agent-auth` 提供，签到和旅行逻辑由 `buddy-agent-checkin`（DailyCheckin）提供。

> 一个本地 API 代理，将 WorkBuddy、Trae CN、Loomy、Qoder CN / Global、DuMate 和 CodeArts Agent 模型接入 OpenAI、Anthropic 和 Responses 兼容接口。

> **English version: see [README.md](README.md).**

> 本文对应仓库源码 `2.0.9`。如需使用 [DeepSeek Harness 低余额压缩](#deepseek-harness-低余额压缩)，请按[本地源码启动](#本地源码启动)运行代理，并安装仓库附带的插件。已发布版本的功能可能不同。

Windows 代理无异常记录却自动退出时，使用[独立进程监控](docs/external-process-monitor.md)，在不重启代理的情况下采集 uv/Python 生命周期、退出码、内存、探活和可读取的系统事件。

Loomy 实验性短信登录与独立模型接口见 [Loomy 接入说明](docs/loomy-integration.md)；每日积分刷新机制尚待真实账号验证。

Trae CN 的实验性 OpenAI 入口包括 `GET /trae/v1/models` 和 `POST /trae/v1/chat/completions`，使用账号管理页已关联的 Trae 账号。只有一个账号时自动选中；有多个时，独立 Trae 接口可通过 `X-Trae-Account-Id` 请求头指定账号 ID；统一入口可在管理页按模型配置路由，账号 ID 可从本机 `GET /admin/api/trae/accounts` 的 `accounts[].id` 获取。模型列表按账号缓存 6 小时，可用 `GET /trae/v1/models?refresh=true` 强制刷新；响应中的 `source` 与 `stale` 标明来源和是否回退到客户端缓存、过期缓存或内置清单。内置清单可能过时，不保证该账号可用。聊天请求需提供模型名和 `messages`，支持流式与非流式响应；独立 Trae 入口使用 Chat Completions；统一 /v1 入口也支持 Responses 和 Anthropic 格式转换。基本文本调用已用真实账号验证，工具调用仅经离线验证。此入口使用 Trae 服务额度，并且与 WorkBuddy 账号切换独立。

代理独立关联的 Trae 账号会使用已有设备身份在后台续期；刷新令牌轮换结果未确认时需要重新登录。该续期链路已做离线测试，尚未完成真实轮换验证。重新登录后账号恢复候选资格，不会迁移仍健康的会话绑定。

账号卡片支持按供应商账号设置本地备注，模型路由和总览中也会展示，便于识别。

账号管理页可按账号手动查询 WorkBuddy 和 Trae CN 剩余积分及积分包；查询失败或上游未提供可解析额度时显示未知，不当作零积分。

账号管理页也支持通过设备授权关联 Qoder CN 和 Qoder Global 账号，并手动查询及领取每日活动，两区账号独立保存。国际版签到会尝试读取本机官方客户端的机器身份；组件不可用时，活动可能被上游过滤。支持积分查询、手动签到、令牌保活、默认关闭的自动签到以及模型代理；活动未开放或上游未确认领取时会明确显示状态。国际版已验证模型和额度查询，真实领取及国内版调用尚未验收。详见 [Qoder 接入说明](docs/qoder-provider-integration.md)。

DuMate 支持在账号管理页打开代理所在电脑的隔离浏览器登录，也可显式关联已登录的桌面账号档案；验证后可在模型路由中使用。浏览器登录凭据按账号加密保存，与官方桌面账号隔离；Windows 使用当前用户 DPAPI，其他系统使用本地密钥。对于桌面关联方式，代理只保存档案引用及身份校验信息，Cookie 留在桌面客户端；短期网关令牌仅缓存在内存。桌面退出登录、删除档案或更换账号后需重新关联。支持统一入口下的模型目录、流式/非流式调用、多账号默认选择、积分查询、手动签到与自动签到。自动签到默认关闭，按北京时间检查；状态未知时不领取，写请求结果未确认时当天不重复发送。积分包状态不明或数据不完整时标为部分或未知，不按零余额处理。Windows 已使用一个真实桌面账号验证目录、简单文本请求及积分和签到状态的只读查询；浏览器登录、身份、令牌获取和签到状态只读查询也已验证；浏览器模型调用、真实签到领取、其他系统及真实工具调用尚未验收。`DUMATE_USER_DATA` 可指定非默认桌面数据目录。

CodeArts Agent 可在账号管理页通过浏览器独立授权，或关联 Windows 本机已登录的官方桌面账号。独立授权按华为云身份保存账号；重新登录时若授权了其他账号，会新增账号或更新其已有记录，原账号和路由保持不变。凭据由代理单独保存并续期，Windows 使用当前用户的 DPAPI，其他系统使用本地密钥加密；续期结果不确定时，当前凭据在到期前仍可使用；到期后需要重新授权。桌面关联仅读取并校验当前桌面凭据，不刷新或回写其令牌，凭据到期或桌面切换账号后需在官方客户端刷新或重新关联。支持模型目录、统一路由、积分查询与每日签到；自动签到默认关闭，仅在上游确认唯一每日登录活动可领取时执行，并按账号、活动和北京时间日期去重。模型请求可能消耗积分。Windows 真实账号已验证只读模型、余额与基础流式/非流式模型调用；账号页显示登录方式、凭据有效期和续期状态；独立授权在后台提前续期，连接失败会安全重试，续期结果未确认时不会重放刷新令牌，凭据到期后须重新授权。独立浏览器授权、身份和余额只读查询已验证；真实凭据续期此前已成功；续期响应丢失后的恢复行为、签到领取、其他系统和真实工具调用尚未完整验收。详见 [CodeArts 续期说明](docs/codearts-renewal.md)。`CODEARTS_USER_DATA` 可指定非默认桌面目录，自动读取当前只支持 Windows。

账号管理页的“模型路由”控制 `/v1/chat/completions`、`/v1/responses` 和 `/v1/messages` 的账号选择。未指定路由时，代理从提供该模型的供应商默认账号中选择，多个供应商符合条件时优先 WorkBuddy。按会话自动分配和自动切换账号默认关闭。

“总览”包含实时与历史两个视图。实时视图每秒刷新请求中的账号与模型，优先采用聊天响应中的 `usage`，缺失或非法字段才用随包提供的 `cl100k_base` 词表估算；显示最近两分钟的上行、下行 token/s 曲线及 Harness 同口径的平均输出 TPS。实时曲线重启清零；已结束请求的用量持久化保存。历史视图按日查询 WorkBuddy CN/Global、CodeBuddy 客户端日志、BuddySwitch 网关账本及本代理记录，支持日期、供应商和来源筛选。可选择单一来源或全部来源合并；多来源可能包含重复记录，Trae 加密库及有限日志会明确显示覆盖限制，详见 [总览统计口径](docs/proxy-overview.md)。

![账号管理页面示例](docs/images/account-manager-checkin.png)

*历史界面示例，使用模拟账号和积分；当前界面已增加供应商和账号备注。*

## ✨ 核心特性

- **协议转换** - 支持 OpenAI Chat Completions、Anthropic Messages API 和 Responses 三种标准格式
- **可选提示词处理** - 使用 `--desensitize` 调整部分提示词特征，也可使用自定义系统提示词；不能保证上游接受所有请求
- **可选上下文处理** - 按需为支持的客户端配置上下文优化和提示词处理
- **工具调用支持** - 在三种协议间转换支持的函数调用和工具结果
- **DSML 解析** - 自动识别和转换 DeepSeek 标记语言（DSML）格式的工具调用
- **流式响应** - 支持 SSE 流式输出，实时返回生成内容，内置可配置的上游超时保护
- **国内版与国际版后端** - 默认连接国内版 CodeBuddy，通过 `--global` 切换国际版，并隔离登录态和模型列表
- **多供应商账号管理** - 关联 WorkBuddy、Trae CN、Loomy、Qoder、DuMate 和 CodeArts 账号，查看模型列表及可用积分
- **模型路由与会话分配** - 配置模型映射、账号优先级、冷却及零余额例外，可选启用稳定的会话绑定和自动切换
- **[DeepSeek Harness 低余额压缩](#deepseek-harness-低余额压缩)** - 按账号设置积分阈值，可选择在压缩成功后切换账号
- **用量总览** - 查看活跃账号、token 速率曲线及按来源筛选的历史用量（[统计口径](docs/proxy-overview.md)）
- **每日签到** - 手动检查和签到，或分别启用供应商的后台自动签到
---

## 安装

推荐使用 [uv](https://docs.astral.sh/uv/) 从 PyPI 运行：

```bash
# 安装 uv
curl -LsSf https://astral.sh/uv/install.sh | sh

# 运行最新可用版本（uv 会自动创建环境并安装依赖）
uv run --with workbuddy2api python -m codebuddy_proxy \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"

# 强制刷新缓存后运行最新版本
uv run --refresh-package workbuddy2api --with workbuddy2api \
  python -m codebuddy_proxy \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

后续启动无需手动激活虚拟环境，重复执行上述 `uv run` 命令即可。

### 本地源码启动

在项目根目录执行以下命令，使用当前工作区源码而不是 PyPI 中的已发布版本：

```bash
# 发布前，将 DailyCheckin 克隆到本项目的同级目录（或调整路径）。
uv build --wheel packages/buddy-agent-auth --out-dir dist/local
uv build --wheel ../DailyCheckin --out-dir dist/local
uv venv
uv pip install --find-links dist/local -e .
uv run --no-sync python -m codebuddy_proxy --desensitize
```

首次使用时，启动代理并打开本机账号管理页：

```bash
uv run --no-sync python -m codebuddy_proxy --desensitize
```

然后访问 `http://127.0.0.1:8787/admin`，添加需要使用的供应商账号。

## 快速开始

### 1. 启动 proxy

```bash
# 使用最新版本（推荐）
uv run --with workbuddy2api python -m codebuddy_proxy --desensitize

# 首次使用：启动后访问 http://127.0.0.1:8787/admin 关联账号
uv run --with workbuddy2api python -m codebuddy_proxy --desensitize

# 国际版：首次登录并启动
uv run --with workbuddy2api python -m codebuddy_proxy --global --login --desensitize

# 国际版：后续启动
uv run --with workbuddy2api python -m codebuddy_proxy --global --desensitize
```

默认监听 `http://127.0.0.1:8787`

### 国内版与国际版 CodeBuddy 后端

代理同时支持国内版和国际版 CodeBuddy。国内版仍是默认模式，因此已有启动命令
无需修改。

| 模式 | 启动参数 | 上游 endpoint |
| --- | --- | --- |
| 国内版（默认） | 无 | `https://copilot.tencent.com` |
| 国际版 | `--global` | `https://www.workbuddy.ai` |

当前源码已对齐 Buddy Switch 的 WorkBuddy 出站协议：WorkBuddy 身份头、会话关联头、DeepSeek thinking/档位适配、账号缓存键和国际版首条 system。已有账号继续使用其保存的 endpoint；旧国际站可显式指定 `--global --endpoint https://www.codebuddy.ai`，凭据不会自动跨站迁移。

`--desensitize` 在原有 harness 压缩上加入模板指纹处理，默认仍关闭。`--prompt-mode passthrough` 保留客户端 system；`--prompt-mode custom --prompt-file prompt.txt` 替换为 UTF-8 文件中的 system，不传文件时使用内置工程提示词。passthrough 遇特定内容拦截时最多降级重试一次，降级按账号和 endpoint 隔离，到次日北京时间零点结束。`--model-efforts-file efforts.json` 可指定模型默认档位，例如 `{"deepseek-v4.1-flash":"high"}`；显式请求参数优先。

三种协议共用 reasoning 快照差分，支持 Responses reasoning summary 和 Anthropic thinking 输出。会话 ID 只用于上游关联，不是用户身份认证；Responses 历史缓存仍未启用。实现与验收见 [出站对齐记录](docs/buddy-upstream-alignment-2026-11-21.md)。这些是当前源码能力，不代表已发布版本。

关联账号按区域分别保存在 `~/.workbuddy2api/accounts`。可以通过
`--accounts-dir DIR` 指定其他本机目录。未指定账号选择参数时，代理恢复上次选择的当前账号。
首次迁移时会导入匹配的旧 session 文件，
并保留源文件；之后删除已导入账号不会再次自动导入。显式 `--global` 或 `--endpoint`
会选择相符账号，显式 `--session-file` 可再次导入该文件。找不到匹配账号时，代理会在无当前账号的状态下启动。
`--login` 使用临时 session 文件关联或更新账号，不会覆盖旧 session 文件。

代理运行期间可直接通过管理页关联任一区域的账号。也可以继续使用命令行
`--login` 执行终端登录：

```bash
# 首次登录
uv run --with workbuddy2api python -m codebuddy_proxy \
  --global --login --desensitize

# 后续启动会复用国际版 session
uv run --with workbuddy2api python -m codebuddy_proxy \
  --global --desensitize
```

如果已将包安装为命令，可使用简写 `workbuddy2api --global --login`。从本地源码
运行时，可使用 `uv run python -m codebuddy_proxy --global --login`。

`--global` 选择 Global 后端及匹配的账号。Codex CLI、Claude Code/CC Switch、OpenCode
等客户端仍然连接相同的本地代理地址；`/v1/models` 返回的模型列表会随 profile 切换。

国内版和国际版账号保持隔离。显式 `--session-file` 仅在其中保存的 backend 和
endpoint 与当前启动参数匹配时导入。代理会拒绝不匹配的凭据，并保留原 session 文件。

从命令行导入或创建自定义国际版 endpoint 的登录态时，应使用独立的 session 文件：

```bash
uv run --with workbuddy2api python -m codebuddy_proxy \
  --global \
  --endpoint https://staging-codebuddy.tencent.com \
  --session-file "$HOME/.codebuddy-global-staging-session.json" \
  --login
```

endpoint 解析优先级为：显式 `--endpoint` > `--global` 对应的 profile 默认值
> 非 global 模式下的 `CODEBUDDY_ENDPOINT` > 国内默认 endpoint。也就是说，
`--global` 未同时指定 `--endpoint` 时不会被 `CODEBUDDY_ENDPOINT` 覆盖回国内域名。

`/v1/models` 按当前 WorkBuddy 账号和区域从上游获取 `cli` 模型列表，缓存 24 小时；
`/v1/models?refresh=true` 可强制刷新。响应的 `catalog` 字段标注来源和回退状态；
上游不可用时使用同账号缓存，未有缓存时使用包内 profile 资源。`--static-models` 只使用本地资源，
`--config-cache-ttl` 可调整缓存秒数。包内回退资源为：
`src/codebuddy_proxy/models_config.domestic.json` 和
`src/codebuddy_proxy/models_config.global.json`。根目录的
`models_config.json` 仅作为开发兼容用的国内版配置副本保留，不是运行时数据源。

### 内置 CodeBuddy 网关的 developer 消息兼容

内置国内站（`https://copilot.tencent.com`）和国际站
（`https://www.codebuddy.ai`）的 Chat Completions 接口可能对包含 `developer`
角色的请求返回 HTTP 400 / code 11128。本代理在**转发到匹配的内置网关之前**将
`developer` 映射为 `system`，保留消息顺序、内容和工具调用记录，不修改客户端传来的
原始消息；映射后再执行已启用的 `--desensitize` 处理。无需更改客户端配置。

此映射同时校验后端和精确主机名；使用其他主机名的 endpoint 保留原始角色。国际站的
`X-Conversation-*` 请求头仍在请求体转换后生成。由于上游不区分 `developer` 和
`system` 的指令优先级，此映射是兼容性近似处理，不能保证与原生支持 `developer` 的模型
完全一致。日志中的 `upstream_role_compat` 事件记录后端和转换数量，不记录提示词内容。

### 2. 验证

```bash
curl http://127.0.0.1:8787/health
curl http://127.0.0.1:8787/v1/models
```

健康检查响应中的 `backend`（`domestic` 或 `global`）和 `upstream_endpoint`
可以用来确认当前选择的区域，再连接客户端。

### Windows 出现 `[WinError 64]` / `Accept failed on a socket`

Windows 下 Uvicorn 的默认 Proactor 事件循环在接收连接时，可能因客户端断开或
网络状态变化报告 `Task exception was never retrieved`、`WinError 64`。
这是本地 HTTP 服务接受连接时的异常，不代表 CodeBuddy 登录或上游模型报错。

通过本项目 CLI 启动时，Windows 默认改用 Selector 事件循环，避免上述 Proactor
accept 异常；新版 Uvicorn 使用显式 loop factory，旧版则通过事件循环策略切换。
原启动命令不需要修改，重启使用更新后的本地源码即可：

```powershell
uv run python -m codebuddy_proxy --desensitize --host 0.0.0.0 --global
```

如确实需要 Proactor 的异步子进程能力或较高的 Windows socket 并发，可用
`--windows-loop proactor` 保留原先行为，但可能重新遇到这类接入异常。
`--windows-loop` 仅在 Windows 生效。若只有本机使用，建议省略 `--host 0.0.0.0`
并连接 `http://127.0.0.1:8787`；`0.0.0.0` 会监听所有 IPv4 网卡，
而该代理默认没有入站 API Key 校验，不宜直接暴露到不可信网络。
若换用 Selector 后健康检查仍失败，请检查实际客户端连接地址、防火墙及端口占用。

### 3. 接入客户端

#### Codex CLI

编辑 `~/.codex/config.toml`：

```toml
[model_providers.codebuddy]
name = "CodeBuddy (via local proxy)"
base_url = "http://127.0.0.1:8787/v1"
wire_api = "responses"

[profiles.codebuddy]
model = "glm-5.2"
model_provider = "codebuddy"
```

使用：

```bash
codex --profile codebuddy "你的任务"
```

#### Claude Code + CC Switch

在 CC Switch 配置中添加：

```json
{
  "DeepSeek-V4": {
    "base_url": "http://127.0.0.1:8787/v1/messages",
    "api_key": "",
    "model": "deepseek-v4-pro"
  }
}
```

#### OpenCode

编辑项目根目录的 `opencode.json`：

```json
{
  "$schema": "https://opencode.ai/config.json",
  "model": "codebuddy/glm-5.2",
  "providers": {
    "codebuddy": {
      "name": "CodeBuddy (via local proxy)",
      "package": "@opencode-ai/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "http://127.0.0.1:8787/v1",
        "apiKey": "noop"
      },
      "models": {
        "glm-5.2": { "modelID": "glm-5.2", "name": "GLM-5.2" },
        "deepseek-v4-pro": { "modelID": "deepseek-v4-pro", "name": "DeepSeek V4 Pro" },
        "kimi-k2.7": { "modelID": "kimi-k2.7", "name": "Kimi K2.7" }
      }
    }
  }
}
```

启动 opencode 后，用 `/models` 命令在 `codebuddy` provider 下选择模型（如 `codebuddy/glm-5.2`）。

> 说明：`baseURL` 指向本地代理；`apiKey` 填任意占位值即可（本地代理不校验密钥）。`models` 的 key 是 OpenCode 内的模型 ID（供选择），`modelID` 是发给代理的实际模型名。密钥字段请用 `apiKey`（而非某些旧模板里的 `env_key`），避免绑定错误的 provider 语义。

#### Grok CLI

编辑 `~/.grok/config.toml`，为每个模型添加一个指向本地代理的 `[model.<name>]` 配置。grok 默认使用 OpenAI Chat Completions 后端（`/v1/chat/completions`），本代理原生支持：

```toml
[models]
default = "hy3"   # 可选：设置默认模型

[model.hy3]
model = "hy3"                        # 发给代理的模型 ID
base_url = "http://127.0.0.1:8787/v1"
name = "HY3 Main"                    # 模型选择器里显示的名称
api_key = "noop"                     # 任意占位值即可

[model.dv4f]
model = "deepseek-v4-flash"
base_url = "http://127.0.0.1:8787/v1"
name = "DeepSeek V4 Flash"
api_key = "noop"
```

之后在 TUI 中用 `/model hy3` 切换（或 `Ctrl+M` 打开模型选择器），或命令行模式 `grok -m hy3 "你的任务"`。

> 说明：`base_url` 指向本地代理；`api_key` 填任意占位值即可（本地代理不校验密钥）。如需改用其他协议，可设置 `api_backend = "responses"` 走 `/v1/responses` 端点，或 `"messages"` 走 Anthropic 的 `/v1/messages` 端点。

#### Oh My Pi (OMP)

[Oh My Pi](https://github.com/can1357/oh-my-pi) 是一个终端编码代理（即原来的 `pi`）。它从 `~/.omp/agent/models.yml` 读取自定义 provider，因此把本地代理配置为一个免密钥的 OpenAI 兼容端点即可。

在 `models.yml` 中添加 `codebuddy` provider（模型 ID 以 `/v1/models` 返回为准，如 `hy3`、`glm-5.2`、`deepseek-v4-flash`、`kimi-k2.7`）：

```yaml
# ~/.omp/agent/models.yml
providers:
  codebuddy:
    baseUrl: http://127.0.0.1:8787/v1
    api: openai-completions
    auth: none
    models:
      - id: hy3
        name: Hy3 (CodeBuddy)
        reasoning: true
        contextWindow: 192000
        maxTokens: 64000
      - id: glm-5.2
        name: GLM-5.2 (CodeBuddy)
        reasoning: true
        contextWindow: 1000000
        maxTokens: 48000
      - id: deepseek-v4-flash
        name: DeepSeek V4 Flash (CodeBuddy)
        reasoning: true
        contextWindow: 1000000
        maxTokens: 50000
      - id: kimi-k2.7
        name: Kimi K2.7 (CodeBuddy)
        reasoning: true
        contextWindow: 256000
        maxTokens: 32000
```

说明：

- `auth: none` 将该 provider 标记为免密钥，鉴权完全由代理自身的会话文件负责，无需 `apiKey`（代理本来也不校验密钥）。
- `api: openai-completions` 走 `/v1/chat/completions`，本代理原生支持。若你的 OMP 版本或模型需要 Responses 协议，可改用 `api: openai-responses`（走 `/v1/responses`）。
- 代理在转发前已剔除工具 schema 中的 OpenAI 扩展字段（`strict`、`additionalProperties`），一般**无需**设置 `disableStrictTools: true`——仅当 CodeBuddy 后端后续开始拒绝工具请求时才需要加上。

在 OMP 内用 `/model codebuddy/hy3` 选择模型（或设为 OMP profile 的默认模型），命令行模式可 `omp --model codebuddy/hy3 "你的任务"`。模型选择使用精确的 `provider/modelId`。

#### 其他 OpenAI 兼容客户端

- Base URL: `http://127.0.0.1:8787/v1`
- API Key: 客户端要求时可填占位值；代理当前不校验入站 API Key，请勿直接暴露到公网
- 模型名: `glm-5.2` / `deepseek-v4-pro` / `kimi-k2.7` / `auto` 等

## 命令行参数

```bash
--host HOST              监听地址（默认 127.0.0.1）
--port PORT              监听端口（默认 8787）
--windows-loop MODE      Windows 事件循环：selector（默认）/ proactor
--global                 使用国际版 CodeBuddy（默认国内版）
--endpoint ENDPOINT      CodeBuddy 后端地址（覆盖 profile 默认值）
--session-file PATH      会话文件路径（默认按 profile 隔离）
--accounts-dir DIR       账号库目录（默认 ~/.workbuddy2api/accounts）
--log-file PATH          JSONL 日志文件（默认 ~/.workbuddy2api/codebuddy-proxy.jsonl）
--desensitize            启用脱敏处理（推荐）
--optimize-context       启用消息压缩优化（Codex CLI 推荐）
--login                  启动时执行浏览器登录
--no-browser             登录时不打开浏览器
--verbose-llm            log full LLM request/response content 
                        (default: summary only, saves 98% space)
--mock-dir DIR           使用 mock 数据（测试用）
```

### 环境变量

```bash
CODEBUDDY_PROXY_HOST      # 等同 --host
CODEBUDDY_PROXY_PORT      # 等同 --port
CODEBUDDY_ENDPOINT        # 非 --global 模式下作为 endpoint 候选
CODEBUDDY_PROXY_LOG_FILE  # 等同 --log-file
```

## 常见场景

### 首次使用（需要登录）

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --login \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

浏览器打开后登录，成功后 proxy 自动启动。

国际版首次登录：

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --global --login \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

### 日常使用（自动读取登录态）

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --desensitize \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

国际版每次启动都需要保留 `--global`：

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --global --desensitize \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

### Codex CLI 场景（启用压缩优化）

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --desensitize --optimize-context \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

### 账号管理与模型路由

启动后访问 [http://127.0.0.1:8787/admin](http://127.0.0.1:8787/admin)。在账号列表点击添加账号，选择对应供应商，完成相应的登录授权。页面支持重新登录、删除、积分查询、模型列表和签到；积分查询失败或无法解析时显示未知。

在“模型路由”中设置各供应商的默认账号，也可为模型指定提供该模型的账号。没有显式路由时，从供应商默认账号的模型清单中选择；多个供应商都提供时优先 WorkBuddy。无法确认模型可用性时返回错误。

每个模型可分别开启以下选项，默认关闭：

- **按会话自动分配**需要客户端提供稳定的会话 ID，例如 `X-Session-Id`。代理为同一会话和模型保留可用的账号绑定。如果原账号的目录已确认不再提供该模型，代理会重新分配。其他账号的目录读取失败不会阻止换号。
- **自动切换账号**开启后，若原绑定账号自身的模型目录暂时无法读取，代理可切换到已确认支持该模型的其他可用账号。关闭时会保留原绑定并返回 HTTP 409，直到能确认模型支持情况。遇到额度耗尽、认证失效或访问受限时，代理也可在输出有效内容前按策略尝试其他账号。流式响应已有有效输出后不会重放。

会话绑定、冷却及 DeepSeek Harness 的 session ID 配置见[会话账号分配说明](docs/session-account-routing.md)。

账号管理页的“WorkBuddy 猫猫旅行”可查询、派出或领取奖励；自动开关默认关闭。开启后只处理国内账号，启动时检查，之后每 15 分钟检查领奖、每 30 分钟检查派出。旅行请求结果未知时会保守阻止重复提交。

如果安装时无法解析依赖，请按[本地源码启动](#本地源码启动)的步骤构建匹配的认证和签到组件。

账号凭据默认保存在 `~/.workbuddy2api/accounts`；可用 `--accounts-dir DIR` 指定目录。Trae CN 账号保存在 `trae-cn` 子目录，重新登录必须使用原账号。登录需要设备注册，并向服务商发送设备标识及设备信息。

Trae 新关联账号使用预分配设备档案，登录后关联用户 ID；已有不同绑定时不会覆盖，旧账号继续使用原设备身份。

各供应商的自动签到设置相互独立，默认关闭；后台签到需要代理进程持续运行。管理页面及 `/admin/api` 仅允许本机回环访问。命令行 `--login` 和 `--session-file` 仍可用于 WorkBuddy 终端登录和导入。

### DeepSeek Harness 低余额压缩

[Cordis 插件](integrations/deepseek-harness/workbuddy-low-balance.mjs)使用 Harness 原生压缩功能。Agent 正在执行任务时，插件在两次推理之间压缩，保留最近的工具调用及其结果。Agent 空闲时，插件调用与 `/compact` 相同的压缩操作。

1. 按[本地源码启动](#本地源码启动)运行代理。在 Harness 中配置名为 `workbuddy` 的供应商，将 Base URL 设为 `http://127.0.0.1:8787/v1`。
2. 在仓库根目录运行安装脚本，只填写已有且需要使用的 Profile。例如，同时安装到 Web 和 ACP 可运行以下命令。

   ```bash
   python integrations/deepseek-harness/install-low-balance.py web acp
   ```

3. 重启代理和相应的 Harness 进程，打开[账号管理页](http://127.0.0.1:8787/admin)。低余额压缩无需开启**按会话自动分配**。
4. 在账号卡片中打开**低余额压缩**，启用并填写积分阈值。例如，阈值设为 `50` 时，确认剩余 `49` 积分会触发压缩，剩余 `50`、零余额或余额未知时均不触发。生成摘要也会消耗积分，请为长上下文预留足够额度。

每个账号默认关闭此功能。代理按主请求实际使用的账号检查余额，故障换号后检查新账号。启用了按会话自动分配的模型还可单独勾选压缩成功后换号，适用于该会话和模型的下一次请求，独立于模型的异常自动切换。没有其他可用账号时，代理会保留仍可用的原账号。压缩失败不会触发主动换号。

低余额压缩成功后，同一会话即使更换模型或账号，也要等触发压缩的原账号余额高于上一次有效查询值，才会再次检查压缩条件。例如阈值为 `50`，在 `9` 分时压缩成功，之后查到 `5 → 5 → 6`，前两次不重复压缩，回升到 `6` 时即可再次触发。

如果使用自定义 `--accounts-dir`，请把 Harness 环境变量 `WORKBUDDY_DSH_KEY_FILE` 指向该目录下的 `dsh-compact.key`。代理会在首次启用规则时生成此文件。日志排查和卸载方法见[会话账号分配说明](docs/session-account-routing.md#deepseek-harness-低余额压缩)。

### 监听所有网卡（局域网共享）

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --host 0.0.0.0 --desensitize \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

## API 接口

模型请求默认使用代理的本地供应商会话完成认证。Harness 插件使用独立的本地密钥验证压缩请求。

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/health` | 查询本地服务和认证状态 |
| GET | `/admin` | 打开本机账号管理页 |
| GET | `/v1/models` | 查询 CodeBuddy 模型列表 |
| POST | `/v1/chat/completions` | OpenAI Chat Completions，支持 tools 和流式响应 |
| POST | `/v1/responses` | Responses API，兼容 Codex CLI |
| POST | `/v1/messages` | Anthropic Messages API，兼容 Claude Code / CC Switch |

账号管理接口位于 `/admin/api`，只允许本机回环地址访问。写请求必须携带
`X-Account-Manager: 1`，跨源请求会被拒绝。

### `/health` - 健康检查

```bash
curl http://127.0.0.1:8787/health
```

返回示例：

```json
{
  "status": "ok",
  "uptime_seconds": 123,
  "authenticated": true,
  "token_valid": true,
  "backend": "global",
  "upstream_endpoint": "https://www.codebuddy.ai"
}
```

### `/v1/models` - 模型列表

```bash
curl http://127.0.0.1:8787/v1/models
```

返回当前 backend 对应的 OpenAI 格式模型列表，`data[].id` 即后续请求中的
`model` 值；国内版和国际版可能提供不同的模型 ID。

### `/v1/chat/completions` - OpenAI Chat

**非流式请求：**

```bash
curl http://127.0.0.1:8787/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "deepseek-v4-flash",
    "messages": [{"role": "user", "content": "写一个快排"}]
  }'
```

**流式请求：**

```bash
curl -N http://127.0.0.1:8787/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "glm-5.2",
    "stream": true,
    "messages": [{"role": "user", "content": "hi"}]
  }'
```

支持 `tools`、`tool_choice`、`stream_options` 等完整 OpenAI 特性。

### `/v1/responses` - Responses API

用于兼容 Codex CLI：

```bash
curl http://127.0.0.1:8787/v1/responses \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "default",
    "input": "写一个快排"
  }'
```

支持 `instructions` (system prompt)、消息形式的 `input`、`tools`、`tool_choice` 和 `stream`。

**💡 提示：** 使用 `--optimize-context` 可大幅减少 Codex CLI 的 token 使用。

### `/v1/messages` - Anthropic Messages

用于兼容 Claude Code / CC Switch：

```bash
curl http://127.0.0.1:8787/v1/messages \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "deepseek-v4-pro",
    "max_tokens": 4096,
    "messages": [{"role": "user", "content": "hi"}]
  }'
```

设置 `"stream": true` 时返回 Anthropic SSE 事件流。

## 高级功能

### 脱敏处理 (`--desensitize`)

对 system 消息中的敏感词插入零宽空格（U+200B），打断后端关键词匹配，缓解合规模板被审核误拦。

#### 何时需要使用

**强烈推荐启用的场景：**

1. **对接 Claude Code / CC Switch**
   - Claude Code 的 system prompt 包含大量 Anthropic 品牌词和安全合规声明
   - 腾讯后端可能将竞争品牌词（"Claude"、"Anthropic"）视为敏感内容
   - 不启用脱敏时，几乎每次请求都会被审核拦截

2. **对接 Codex CLI / Oh My Posh 等 agentic 工具**
   - 这些工具的 system prompt 含有大量安全术语（DoS、exploit、credential testing 等）
   - 即使是合规的"拒绝有害请求"声明，也可能被关键词匹配误拦

3. **使用包含安全术语的自定义 system prompt**
   - 安全研究、渗透测试相关的合规对话
   - 需要讨论漏洞、攻击防御的技术文档生成

**典型错误信息：**
```json
{
  "error": {
    "message": "内容违规",
    "type": "content_policy_violation"
  }
}
```
或后端返回空响应、连接中断。

**不需要启用的场景：**
- ✅ 普通对话（无安全术语）
- ✅ 使用官方 CodeBuddy 客户端（已内置处理）
- ✅ 纯粹的代码生成（无品牌词/安全声明）

#### 典型使用案例


## 🔧 技术细节

### 工具调用兼容性

代理自动过滤不兼容的工具定义，确保上游 API 接受：

**过滤规则**：
- ❌ 非 `type: "function"` 的工具（如 `web_search`）
- ❌ `parameters` 为空对象 `{}` 的工具
- ❌ `parameters` 缺少 `type` 字段的工具
- ✅ 清理 `additionalProperties` 和 `strict` 字段（CodeBuddy 后端不支持）

**日志事件**：`tools_filtered` 记录过滤详情

### 上游模型请求超时

代理启动时读取 `~/.workbuddy2api/proxy-timeouts.json`，文件不存在时使用默认值。也可以通过环境变量 `CODEBUDDY_TIMEOUT_CONFIG` 指定文件路径。修改后需要重启代理。

```json
{
  "workbuddy": {"connect": 30, "read": 300},
  "loomy": {"connect": 15, "read": 300},
  "qoder": {"connect": 15, "read": 300},
  "trae": {"connect": 15, "read": 300},
  "dumate": {"connect": 15, "read": 300},
  "codearts": {"connect": 15, "read": 300}
}
```

数值单位为秒，须为正的有限数字；可只写需要覆盖的供应商和字段，未填写的值使用上面的默认值。Qoder 国内和国际账号共用 `qoder` 设置。JSON 无效、字段未知或数值无效时代理启动失败并指出配置文件，避免误以为配置已生效。

`connect` 限制单次连接建立等待；`read` 限制上游两次网络读取之间的等待，并非整个生成过程的时间上限。客户端本身、上游或中间网络也可能有更短的超时。连接重试可能使总耗时超过单次连接超时。

WorkBuddy 流式转发还有空闲和总时长保护：默认空闲时限等于其 `read` 配置，默认总时长为 1800 秒；请求的 `max_idle_duration`（10–300 秒）和 `max_stream_duration`（60–7200 秒）可覆盖相应限制。等待下一行时，代理主动执行这两个限制；超时事件会记入日志并返回对应协议的流错误。其他供应商使用各自的 HTTP 读取超时，不使用此 WorkBuddy 流处理限制。非流式聚合也使用对应供应商的 HTTP 读取超时。


### DSML 解析

自动识别三种工具调用标记格式：

1. **DeepSeek DSML**：`<||DSML||tool_calls>` / `<||DSML||invoke name="...">`
2. **Claude 风格**：`<tool_call><invoke name="exec_command"><cmd>...</cmd></invoke></tool_call>`
3. **简化格式**：`<tool_call><toolName>bash</toolName>...</tool_call>`

解析后转换为标准 OpenAI `tool_calls` 格式，并从响应内容中清理标记。

### 协议适配

| 源协议 | 目标协议 | 转换器 | 说明 |
|--------|----------|--------|------|
| CodeBuddy Chat | OpenAI Chat | 直接透传 | 添加 DSML 解析 |
| CodeBuddy Chat | Responses API | `ResponsesStreamConverter` | 事件序列转换 |
| CodeBuddy Chat | Anthropic Messages | `AnthropicStreamConverter` | 流式事件映射 |

**流式事件映射**（Responses API）：
```
upstream chunk → response.output_text.delta
工具调用 → response.output_item.added (function_call)
完成 → response.completed
```

**案例 1: 对接 Claude Code**

```bash
# 必须启用 --desensitize，否则几乎每次都被拦截
uv run --with workbuddy2api python -m codebuddy_proxy --desensitize \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"

# 在 Claude Code / CC Switch 中配置
# Base URL: http://127.0.0.1:8787/v1/messages
```

**案例 2: 对接 Codex CLI**

```bash
# 同时启用脱敏和消息压缩（最佳配置）
uv run --with workbuddy2api python -m codebuddy_proxy --desensitize --optimize-context \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"

# 在 Codex CLI 配置文件中
# base_url: http://127.0.0.1:8787/v1/responses
```

**案例 3: 安全研究对话**

```bash
# 启用脱敏以避免合规术语被误拦
uv run --with workbuddy2api python -m codebuddy_proxy --desensitize \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"

# 示例请求
curl http://127.0.0.1:8787/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "deepseek-v4-pro",
    "messages": [
      {
        "role": "system",
        "content": "You are a security expert. Refuse requests for exploit development."
      },
      {
        "role": "user",
        "content": "解释 SQL injection 的防御措施"
      }
    ]
  }'
```

#### 工作原理

```python
# 原文
"Refuse requests for DoS attacks and exploit development."

# 脱敏后（插入零宽空格 U+200B）
"Refuse requests for Do​S a​ttacks and e​xploit development."
# 人眼/模型：看起来完全一样
# 后端审核：关键词匹配失效
```

#### 处理范围

- ✅ system 角色消息（默认）
- ✅ developer 角色消息
- ✅ Codex CLI / Claude Code 注入的 harness user 消息
- ✅ tools 的 description 字段
- ❌ user/assistant 消息（保持原样，不影响正常对话）

#### 敏感词表

约 80 个安全/合规术语：
- 攻击类型：DoS, DDoS, exploit, SQL injection, XSS, malware...
- 安全术语：vulnerability, penetration testing, privilege escalation...
- 品牌词：Claude Code, Anthropic（避免竞争品牌触发审核）

完整列表见 `desensitize.py` 中的 `SENSITIVE_TERMS`。

#### 注意事项

- ✅ 只处理合规声明，不绕过对有害输入的审核
- ✅ 只改 system 消息，真实用户输入保持原样
- ⚠️ 零宽空格对人眼/模型透明，但会影响精确字符串匹配
- ⚠️ 性能开销：<1ms（正则替换）

---

### 消息压缩优化 (`--optimize-context`)

仅对 `/v1/responses` 端点生效，将长历史、大 schema、超长工具输出压缩成"最小语义闭包"，大幅减少 token 使用（可能减少 60-90%）。

#### 适用场景

- ✅ 使用 Codex CLI / Claude Code 等 agentic 工具（长历史）
- ✅ Token 使用量很大（>100k/天）
- ✅ 经常触发 "context " 错误
- ✅ 每次请求都发送完整历史记录
- ❌ 不用于短对话/简单请求

#### 使用方法

```bash
# 启用消息压缩
uv run --with workbuddy2api python -m codebuddy_proxy --optimize-context \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"

# 同时启用两个功能（推荐用于 Codex CLI）
uv run --with workbuddy2api python -m codebuddy_proxy --desensitize --optimize-context \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

#### 工作原理

##### Conservative 模式（非 agentic 请求）

只做长度裁剪：
- System → 截断至 1200 字符
- User → 3200 字符
- Assistant → 首尾保留摘要（1800）
- Tool 输出 → 压缩至 1600 字符

##### Aggressive 模式（agentic CLI 请求）

自动检测 agentic 请求（tools 包含 `exec_command`、`apply_patch` 等，或消息含 harness 标记），重构成最小语义闭包：

1. **丢弃 harness 消息** — 删除所有 Codex/Claude Code 注入的 system/user 消息
2. **保留最近上下文** — 从后往前保留 ≤8 条消息 / ≤7000 字符
3. **历史摘要化** — 更早的历史压缩为规则摘要（每条一行）
4. **Schema 收敛** — 只保留结构字段，删除 description（最占空间）
5. **Tool 输出/参数压缩** — 保留关键部分，其余省略

#### 效果示例

```
原始请求：
  - Messages: 50 条，120,000 字符
  - Tools: 15 个，45,000 字符
  - 总计：~165,000 字符（~40k tokens）

压缩后：
  - Messages: 12 条，18,000 字符
  - Tools: 15 个，8,000 字符
  - 总计：~26,000 字符（~6k tokens）

节省：~85% token
```

#### 日志验证

启用功能后，日志会记录压缩统计：

```bash
grep projection_applied "$HOME/.workbuddy2api/codebuddy-proxy.jsonl" | jq .
```

示例输出：

```json
{
  "event": "projection_applied",
  "protocol": "responses",
  "mode""aggressive",
  "original_messages": 50,
  "projected_messages": 12,
  "original_message_chars": 120000,
  "projected_message_chars": 18000,
  "dropped_harness_messages": 8
}
```

#### 注意事项

- ✅ 只用于 `/v1/responses`，不影响 chat/messages 端点
- ✅ 保留语义闭包，模型仍可推理
- ⚠️ 历史被摘要化，精确细节需重新运行工具获取
- ⚠️ Schema 被裁剪，description 等辅助信息丢失
- ⚠️ 性能开销：<10ms（遍历+压缩）

---

### 进程诊断（2.0.7）

除原有业务日志外，`console.log` 留存 Python stdout/stderr（包括 Uvicorn 异常和
traceback），`process-events.jsonl` 记录进程启动、退出码、信号及未处理异常，
`crash.log` 用于 Python 底层致命错误堆栈。文件均存放在 `--log-file` 所在目录。
控制台和进程事件日志按大小轮转；崩溃日志在启动时达到 5 MiB 则轮转，保留 4 个备份。单次致命堆栈可能临时超过阈值。详细说明见
[进程诊断指南](docs/process-diagnostics-2.0.7.md)。
**控制台日志可能包含敏感信息，公开前请先脱敏。**

### 日志

日志包含：
- 文本日志：`$HOME/.workbuddy2api/proxy.log`（每日零点或达到 50 MiB 时滚动，保留 30 个备份文件）
- 结构化日志：`$HOME/.workbuddy2api/codebuddy-proxy.jsonl`（每日零点或达到 50 MiB 时滚动，保留 30 个备份文件，完整请求/响应）

JSONL 每条记录包含 `app_version`、`system_version`、`python_version` 和 `machine` 字段；启动时还会记录 `startup` 事件。

上游连接错误或连接超时最多重试 2 次（分别等待 0.5 秒、1 秒，共 3 次尝试）。
HTTP 错误及读写失败不重试；收到响应头后不再重放请求。每次尝试保留原有 30 秒
连接超时，因此持续不可连接时，最终报错可能需要约 91.5 秒。流式和非流式聚合请求均适用。

`upstream_connect_retry` / `upstream_connect_failed` 记录尝试次数、目标主机与端口，
以及有长度上限的 `exception_chain`，包含异常类型和可用的 `errno` / `winerror`。
通过 `request_id` 可关联重试、流开始、错误和结束日志。只有收到上游 `[DONE]` 且完成转发
才记录 `stream_completed`；其余分别记录 `stream_failed`、`stream_incomplete`
（未收到 `[DONE]` 就 EOF 或触发时长保护）和 `stream_cancelled`。
`status: null` 表示尚未收到上游 HTTP 响应。

也可以指定日志文件的绝对路径：

```bash
uv run --with workbuddy2api python -m codebuddy_proxy \
  --desensitize \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

查看日志：

```bash
# 实时查看
tail -f "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"

# 查看流式事件
tail -100 "$HOME/.workbuddy2api/codebuddy-proxy.jsonl" | jq 'select(.event | startswith("stream"))'

# 统计超时
jq 'select(.event=="stream_timeout")' "$HOME/.workbuddy2api/codebuddy-proxy.jsonl" | wc -l

# 验证脱敏
grep desensitize_applied "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"

# 验证压缩（查看统计数据）
grep projection_applied "$HOME/.workbuddy2api/codebuddy-proxy.jsonl" | jq .
```

## 故障排查

### 找不到 session 文件

首次使用需要登录：

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --login \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

国际版请在同一命令中加入 `--global`，代理会创建并在后续启动中复用
`~/.codebuddy-global-session.json`。

### Session backend 或 endpoint 不匹配

不要让国内版和国际版共用 session，也不要让生产环境和自定义 endpoint 共用
session。应使用与后续启动完全相同的 backend 参数重新登录：

```bash
# 国际版默认 endpoint
uv run --with workbuddy2api python -m codebuddy_proxy --global --login

# 自定义国际版 endpoint，并使用独立 session
uv run --with workbuddy2api python -m codebuddy_proxy \
  --global --endpoint https://staging-codebuddy.tencent.com \
  --session-file "$HOME/.codebuddy-global-staging-session.json" --login
```

代理会主动拒绝 session 元数据不匹配的凭据，避免把已保存的 token 发送到其他域名。

### 401 认证失败

Token 过期，重新登录：

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --login \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

### 审核拦截

启用脱敏：

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --desensitize \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

如果仍然被拦截，尝试压缩优化（仅 `/v1/responses`）：

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --desensitize --optimize-context \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

### 上游错误 11148 "tool calls and tool results do not match"

部分 Agent 客户端会生成不符合标准格式的 Anthropic / Responses 工具调用历史。
CodeBuddy 后端要求 Chat `tool` 结果必须紧跟声明对应 `tool_calls` 的 assistant。
代理在 `/v1/messages` 与 `/v1/responses` 转换后修复能够安全恢复的历史：
延后夹杂的非工具消息；对孤儿结果及内容相同的重复结果进行丢弃并记录诊断日志
（不会记录工具输出正文）。

**不再静默删除无法配对的工具调用。** 如果调用缺少结果、工具调用 ID 重用、
或重复结果内容冲突，代理返回 HTTP **422**，错误详情包含
`detail.code=invalid_tool_history` 和对应的 `reason`，不会向上游发起请求。
再次尝试或新建会话前，应先核查未完成工具是否已经产生副作用，避免重复执行。

此修复不适用于直接访问 `/v1/chat/completions` 的请求，也不能保证完全消除其他
原因产生的上游 11148 错误。

### 端口被占用

```bash
lsof -i :8787
uv run --with workbuddy2api python -m codebuddy_proxy --port 8788 \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

### SOCKS proxy 错误

依赖已自动安装 `httpx[socks]`。如果仍有问题，检查环境变量：

```bash
env | grep -i proxy
```

临时禁用代理：

```bash
unset http_proxy https_proxy all_proxy
uv run --with workbuddy2api python -m codebuddy_proxy \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

## 技术细节

- **架构**: FastAPI + httpx（异步）
- **并发**: 支持 1000+ 并发请求
- **超时**: 连接 10 秒，读取 30 秒
- **流式**: 完整的流式日志（started / progress / completed / timeout）

## 免责声明

**本项目仅供学习和研究使用。请遵守 CodeBuddy 的服务条款。**

- 本项目不提供任何形式的担保
- 使用本项目产生的任何后果由使用者自行承担
- 请勿将本项目用于任何违反 CodeBuddy 服务条款的用途
- 请勿将本项目用于商业用途
