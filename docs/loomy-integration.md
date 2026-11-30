# Loomy 接入（实验性）

Loomy 0.9.39 提供短信登录和 OpenAI 兼容模型入口。登录和模型请求协议来自客户端静态分析；模型目录可通过账号管理页查询，实际模型调用能力仍以上游结果为准。

## 配置与登录

Loomy 0.9.39 短信登录所需的应用签名配置已直接写入项目代码，安装依赖后直接启动即可，不需要原始配置文件。应用签名密钥包含在代码中，获取代码的人可以查看；上游更新配置后可能需要同步更新。

如需覆盖内置值，可设置 `LOOMY_ENV_PATH` 指向自己的 Loomy `resources/.env.prod`，或者设置 `LOOMY_XFYUN_ACCESS_KEY_ID`、`LOOMY_XFYUN_ACCESS_KEY_SECRET`、`LOOMY_XFYUN_APP_ID`。单项环境变量优先于外部文件，外部文件优先于内置配置。

```powershell
uv run workbuddy2api
```

打开本机 `/admin`，添加 Loomy，输入手机号、发送验证码并登录。登录成功后尝试官方 `first-login` 初始化；初始化失败不会删除已登录账号，页面会提示未确认。可在账号卡片重新登录或删除。账号 session 在代理的账号根目录 `loomy/accounts.json` 中保存，页面不返回 session；将该文件视为敏感凭据。

## 模型调用

- `GET /loomy/v1/models`
- `POST /loomy/v1/chat/completions`

独立入口只有一个 Loomy 账号时自动选择；多个账号时通过 `X-Loomy-Account-Id` 指定账号，ID 可从本机 `GET /admin/api/loomy/accounts` 获取。请求体使用 OpenAI Chat Completions 格式，支持上游的流式与非流式响应。模型是否可用、工具调用和额度以服务端返回为准。

Loomy 账号也可通过统一 `/v1` 模型路由参与账号分配与切换，支持统一入口已有的 Responses/Anthropic 格式转换。模型名称映射和配置示例见 [会话账号分配与可用性路由](session-account-routing.md)；独立 `/loomy/v1` 入口继续使用 Loomy 原始模型 ID。

管理页中每个 Loomy 账号提供“查看模型”和“刷新模型”，按该账号实时查询服务端返回的目录。列表可能包含图片等非聊天模型；展示目录不代表所有模型都能通过聊天接口调用。

统一路由为减少重复请求，在内存中短暂缓存每个账号成功获取的模型目录，最长 60 秒；重新登录或手动刷新会重新查询，代理重启后缓存也会清空。

```powershell
$body = @{ model = '实际模型ID'; messages = @(@{role='user'; content='你好'}); stream = $false } | ConvertTo-Json -Depth 8
Invoke-RestMethod -Method Post 'http://127.0.0.1:8787/loomy/v1/chat/completions' -ContentType 'application/json' -Body ([System.Text.Encoding]::UTF8.GetBytes($body))
```

模型服务请求使用账号额度；不要把 session 放进请求体或日志。部署时遵循现有代理的网络访问边界。

## 每日积分

账号卡片的“查询积分”展示服务端返回的可用总积分、长期积分和每日赠送积分。“签到”会手动调用客户端登录后的 `/api/v1/points/first-login` 初始化，并展示响应中的 `dailyCycleDate`；该接口同日真实账号验证返回周期和余额，但尚未证明它能在跨日时触发每日刷新，也没有单独的签到成功回执，所以状态仍显示未确认。查询或初始化失败不会被标记为签到成功；当前没有自动签到任务。需要真实账号跨日对比才能确认完整的每日刷新机制和业务日边界。
