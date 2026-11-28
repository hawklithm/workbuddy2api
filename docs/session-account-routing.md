# 会话账号分配与可用性路由

## 路由诊断日志

诊断事件写入已有 `codebuddy-proxy.jsonl`，不逐 token 记录。每次聊天生成独立的 `routing_request_id`，与已有 WorkBuddy 上游 `request_id` 区分；同一请求内跨账号重试共用路由 ID，用 `attempt` 区分。记录 `pid` 以区分进程及重启，客户端提供稳定会话 ID 时记录与会话分配相同算法的 `session_hash`，不记录原始会话 ID。

| 事件 | 用来回答的问题 |
| --- | --- |
| `model_route_config` | 当时指定哪个账号，自动切换、会话分配是否开启？ |
| `model_route_selected` | 实际选择哪个账号，是否沿用之前的备用账号？当前哪些账号仍在冷却？ |
| `model_route_attempt` | 本次第几次账号尝试，实际供应商、账号、公开模型和上游模型分别是什么？ |
| `loomy_upstream_response` / `loomy_upstream_error` | Loomy 原始 HTTP 状态、可解析错误码/原因、请求 ID、原始 `Retry-After` 是什么？是否连接失败或错误正文读取不完整？HTTP 200 后流内拒绝与 HTTP 层拒绝可据此区分。 |
| `model_route_response` | 回复成功、HTTP 拒绝、流内错误、流读取异常，还是取消？ |
| `model_route_retry_decision` | 代理把错误分类为什么，采用多少秒冷却，来自 `retry_after`、`reset_time`，还是默认值？ |
| `model_account_outcome` | 状态是否成功更新？失败计数、实际冷却时长与截止时间是什么？是否因并发请求已改变选择或模型映射已改变而忽略旧结果？ |
| `model_failover_changed` | 进程内该模型的备用账号是否改变？此变化影响后续账号尝试，不等于当前流被重放。 |
| `model_route_fallback` | 是否在同一个请求内立即尝试另一个账号，切到了哪个账号？ |
| `model_route_unavailable` / `model_route_failed` | 是否已无可用候选，或请求在配置、目录查询、认证等阶段失败？ |
| `model_routing_changed` | 管理接口何时修改了指定账号、自动切换或自动分配？前后值是什么，是否清除了故障切换状态或会话绑定？ |

排查时先按 `session_hash` / 公开模型与时间找到 `model_route_selected`，再按 `routing_request_id` 串起全部账号尝试。配置事件的 `source=admin_api` 仅表示修改入口，不证明操作者身份；直接手工改文件不会产生该事件。原有 `session_binding_changed` 等会话分配事件也带同一个路由 ID。

例如看到 `loomy_upstream_error.retry_after="2"`，而同一次尝试的 `model_route_retry_decision.cooldown_source="default_quota"`、`cooldown_seconds=3600`，就能明确发现原始等待时间没有传入决策。日志中的 `quota` 是现有路由分类，不能单凭该字段断定积分耗尽；诊断不额外查询余额，也不改变限流分类、切换阈值、错误响应或自动回切策略。

Loomy 错误正文最多读取 8 KiB、最多等待 2 秒，只提取有限字段，原因限制 300 字符，并遮盖账号凭据、常见 token/授权字段与 JWT；非 JSON 正文不直接保存。冷却列表最多展示 20 项，另记录总数和是否截断。新增日志不保存消息正文、完整请求头、完整错误响应或原始会话标识；日志写入失败不应改变聊天结果。需要重启代理后才会开始生成新事件，旧日志无法补回。

## 厂商模型名称映射

在管理页的“模型路由”标签中，点击“厂商模型名称映射”打开弹窗，查看已配置的映射，或选择厂商并填写其模型目录中的原始模型 ID 和统一名称，保存后即可按统一名称调用。映射按厂商和原始 ID 精确匹配，区分大小写；没有配置映射时，原始 ID 本身就是统一名称。同名模型自动进入同一个候选组，账号仍须在自己的模型目录中提供对应原始 ID，才能参与分配和切换。WorkBuddy 国内和国际账号分别配置。

例如，假设 Loomy 的 `DeepSeek-V4.1-Flash` 与其他厂商同名模型并非同一个模型，而 Loomy 的 `actual-model-id` 才是同一个模型，可以配置：

| 厂商 | 原始模型 ID | 统一名称 |
| --- | --- | --- |
| Loomy | `DeepSeek-V4.1-Flash` | `loomy-other-model` |
| Loomy | `actual-model-id` | `DeepSeek-V4.1-Flash` |

这里的 `actual-model-id` 是示例，实际值应以 Loomy 账号模型目录为准。这样调用 `DeepSeek-V4.1-Flash` 时，符合条件的其他厂商同名账号和 Loomy 的 `actual-model-id` 账号可参与同一组；调用 `loomy-other-model` 时则使用 Loomy 的原同名模型。真正发送上游请求时使用所选账号对应的原始 ID，返回给客户端的模型名称保持统一名称。单个账号的两个不同原始 ID 不能映射成同一名称；保存时若目录已显示冲突会拒绝，后续目录发生冲突也会报错。

`/v1/models` 和统一 `/v1` 请求使用统一名称，账号自己的模型目录及独立的 `/loomy/v1` 接口保留原始 ID。映射存放在账号根目录的 `model-mappings.json`；修改映射后，受影响账号在新旧名称下的会话绑定及冷却状态会清理，下一次请求重新选择，不影响已经发出的请求。自动分配、自动切换和可用账号排除仍需在对应统一名称上配置。

## 会话分配与切换

模型可分别开启会话自动分配与异常自动切换，均默认关闭。自动分配需要客户端提供稳定的 session ID；不使用基于消息内容推导的标识作为持久绑定。一个共享 API 凭据下的 session ID 必须由客户端保证唯一，不能将其视为安全隔离凭据。

DeepSeek Harness 的 OpenAI 兼容 `llm-pi-ai` 路由不一定发送 session ID。本项目的 `integrations/deepseek-harness/workbuddy-session-header.mjs` 可注册 `llm-pi-ai/request-headers` 监听器，仅为 `workbuddy` 路由到 `localhost:8787/v1` 或等价 loopback 地址时发送 `x-deepseek-harness-session-id`。可将文件复制到 web profile，并在 `cordis.patch.yml` 中通过 `- insert:` 配置该本地插件；更换路由名、地址或 profile 时必须相应调整并验证。现有显式会话头优先，插件不会将 session ID 发送到其他路由或远程地址。

第一层按 session 和模型持久绑定账号，首次从已证实提供模型的账号中按绑定数量分配；第二层维护账号与模型的可用性。启用异常切换时，明确的限流或账号认证拒绝立即进入冷却，并在尚未向客户端输出内容时，依次尝试其他允许使用且未冷却的模型候选，每个账号最多一次。流式响应在有效内容输出后不会重放，错误只影响后续请求。其他上游异常累计五次才进入短暂冷却，不在当前请求中盲目重试。冷却恢复后已切换会话不自动切回。模型目录不完整且无法确认当前绑定时保留绑定但拒绝本次请求；所有候选不可用时返回错误。

每个模型可排除部分已关联账号，未设置的账号默认允许参与，包括之后新关联的账号；只有同时确认提供该模型的账号才可实际分配。排除生效后，已绑定会话在下一次请求时重新选择；排除表与绑定选择在同一 SQLite 事务边界内检查，即使模型目录部分失败也不会恢复已排除的绑定。排除全部候选时返回无可用账号，不会回退到已排除账号。

会话自动分配的状态保存在账号目录内的 SQLite 数据库，通过事务串行化多进程分配与可用性更新；仅保存哈希会话标识，不存放请求内容或凭据。30 天不活跃的绑定会在下次分配时清理。限流优先使用上游 `Retry-After` 或带时区的重置时间，无法解析时冷却一小时；明确的账号认证拒绝冷却五分钟，连续异常冷却一分钟。手动路由的异常切换冷却只保存在当前进程。冷却结束只意味着可以再次尝试，不代表已确认恢复；已开始输出的失败请求需要客户端重新发起。
