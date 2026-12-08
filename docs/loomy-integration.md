# Loomy 接入（实验性）

当前接入适配 Loomy 2.0 的短信登录、模型入口、积分查询和每日签到；协议来自客户端与官方页面分析，实际能力仍以上游结果为准。

## 配置与登录

短信登录使用 Loomy 2.0 的网站验证流程：先完成官方人机验证，验证成功后自动发送短信，再输入短信验证码。

```powershell
uv run workbuddy2api
```

打开本机 `/admin`，添加 Loomy 并按提示登录。可在账号卡片重新登录或删除。账号文件中的手机号、session 和网站 cookie 会加密保存；Windows 使用当前系统用户的 DPAPI，其他平台使用本地密钥。升级后首次启动会迁移旧格式，旧版本无法直接读取迁移后的凭据，迁移前请保留受保护的备份。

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

账号卡片可以查询积分与签到状态，也可手动或启用自动签到。签到账户需要处于个人身份，返回明确成功回执后才标记成功；结果不确定时先查询状态，不自动重复提交。上游要求人机验证时，手动完成安全验证后继续签到。

“更新设备资料”打开 Loomy 官方授权页，经用户同意后由官方页面加载腾讯设备安全 SDK 并采集设备票据。票据与模型使用的设备 ID 是不同信息；单独的浏览器配置目录不能保证硬件指纹不同。若上游拒绝奖励或授权资料过期，页面会提示对应状态。
