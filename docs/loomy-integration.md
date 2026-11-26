# Loomy 接入（实验性）

Loomy 0.9.39 提供短信登录和独立的 OpenAI 兼容模型入口。登录和模型请求协议来自客户端静态分析；真实账号及线上模型还未验证。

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

只有一个 Loomy 账号时自动选择；多个账号时通过 `X-Loomy-Account-Id` 指定账号，ID 可从本机 `GET /admin/api/loomy/accounts` 获取。请求体使用 OpenAI Chat Completions 格式，支持上游的流式与非流式响应。模型是否可用、工具调用和额度以服务端返回为准；该入口目前独立于 `/v1` 的模型路由及 Responses/Anthropic 转换。

```powershell
$body = @{ model = '实际模型ID'; messages = @(@{role='user'; content='你好'}); stream = $false } | ConvertTo-Json -Depth 8
Invoke-RestMethod -Method Post 'http://127.0.0.1:8787/loomy/v1/chat/completions' -ContentType 'application/json' -Body ([System.Text.Encoding]::UTF8.GetBytes($body))
```

模型服务请求使用账号额度；不要把 session 放进请求体或日志。部署时遵循现有代理的网络访问边界。

## 每日积分

客户端文字称每日登录后每日赠送积分刷新为 5000。尚未证明触发刷新的服务端请求、业务日或确认凭据。管理页仅查询积分记录并显示“状态未知”；它不会把查询或首次登录初始化冒充为签到成功，也没有自动签到任务。需要真实账号跨日测试后再接入可确认的每日签到。
