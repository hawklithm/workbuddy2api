# WorkBuddy2API

> A local proxy exposing WorkBuddy, Trae CN, Loomy, Qoder CN/Global, DuMate, and CodeArts Agent models through OpenAI, Anthropic, and Responses compatible APIs.

> **中文版文档见 [README_zh.md](README_zh.md).**

> This README covers the `2.0.9` source tree. For [DeepSeek Harness low balance compaction](#deepseek-harness-low-balance-compaction), [run the proxy from source](#running-from-local-source) and install the included plugin. Published packages may differ.

Login is provided by `buddy-agent-auth`; check-in and travel use `buddy-agent-checkin` (DailyCheckin). Python 3.10 or later is required. The current source requires authentication `>=0.1.3,<0.2` and check-in `>=0.1.4,<0.2`.

See [WorkBuddy credential recovery](docs/workbuddy-credential-recovery.md) for upgrade steps and verification.

For unexplained Windows process exits, use the [independent process monitor](docs/external-process-monitor.md) to collect uv/Python exit codes, lifecycle, memory, health, and available Windows events without restarting the proxy.

The experimental Trae CN OpenAI endpoints are `GET /trae/v1/models` and `POST /trae/v1/chat/completions`. They use linked Trae accounts; if multiple accounts exist, use the `X-Trae-Account-Id` header for the standalone Trae endpoints or configure per-model routing for the unified endpoints. Account IDs are available as `accounts[].id` from the local `GET /admin/api/trae/accounts` endpoint. Model lists are cached per account for six hours; `GET /trae/v1/models?refresh=true` forces a refresh. The response's `source` and `stale` fields identify upstream data and fallbacks; the static fallback can be outdated and does not prove account access. Supply a Trae model name and `messages` for chat. Streaming and non-streaming responses are supported; the standalone Trae endpoint accepts Chat Completions; the unified /v1 endpoint also converts Responses and Anthropic requests. Basic text generation was tested against a real account; tool calls have only been tested offline. Trae usage is separate from WorkBuddy account selection.

Proxy-owned Trae accounts renew access credentials in the background using their existing device identity. An uncertain refresh-token rotation requires re-login; this path has offline tests but has not been verified with a live rotation. Re-login restores eligibility without moving healthy session bindings.

Account cards support a locally stored operator note per provider account; it also appears in model routing and overview labels.

The account management page can query remaining WorkBuddy and Trae CN credits per account on demand, including package details. Unreadable balances and failed queries are not treated as zero.

Qoder CN and Global accounts support persistent credit/check-in status, manual claims, token keepalive, and an independent automatic check-in setting (off by default). Their models participate in unified routing, model-name mappings, account cooldowns, and token statistics. Global model discovery, text generation, token refresh, and a two-turn Responses tool call were tested with a real account; no daily reward was available to validate an actual claim, and CN has only offline coverage. See [Qoder provider integration](docs/qoder-provider-integration.md) for API details, scheduling, and activation requirements.

DuMate accounts can sign in through an isolated browser on the machine running the proxy, or be explicitly linked from a signed-in desktop profile. Browser credentials are stored separately per account and encrypted with Windows user DPAPI or a local key on other systems. For desktop links, the proxy stores a profile reference and requires re-linking if the desktop identity changes. Gateway tokens stay in memory. It supports a default account, credit queries, manual check-in and opt-in automatic check-in. Unknown check-in state is not claimed, and an unconfirmed claim is not retried the same day. On Windows, the desktop flow and basic model requests were tested. Browser sign-in, identity, token acquisition and read-only check-in status were also checked; browser model calls, real claims, other platforms and live tool calls remain unverified. Set `DUMATE_USER_DATA` for a nonstandard desktop data directory.

CodeArts Agent accounts can use independent browser authorization or be linked from a signed-in Windows desktop profile. Browser accounts are matched by cloud identity; authorizing another account adds it or updates its existing record without changing the original account or routes. Browser credentials are stored separately and renewed by the proxy, using Windows user DPAPI or a local encryption key on other systems; if renewal is uncertain, the current credential remains usable until expiry; it then requires reauthorization. For desktop links, the proxy checks the identity and reads short-lived credentials without storing, refreshing, or rewriting them; renew the login in the official client when needed. The integration supports models, credits, and opt-in daily check-in. Model calls can consume credits. On Windows, basic model calls, browser authorization, identity and read-only credit queries were checked. The account page shows login method, expiry and renewal status. Live renewal succeeded previously; uncertain-response recovery, check-in claims, other platforms and live tool calls remain unverified. See [renewal behavior](docs/codearts-renewal.md). `CODEARTS_USER_DATA` selects a nonstandard desktop data directory.

The **Model routing** tab controls account selection for `/v1/chat/completions`, `/v1/responses`, and `/v1/messages`. Without an explicit route, the proxy chooses a default account that offers the model and prefers WorkBuddy when several providers qualify. Session assignment and automatic switching are opt-in.

![Account management example](docs/images/account-manager-checkin.png)

*Historical interface example with demonstration accounts and credits; the current interface includes more providers and account notes.*

## ✨ Core Features

- **Protocol conversion** - Supports three standard formats: OpenAI Chat Completions, Anthropic Messages API, and Responses
- **Optional prompt handling** - Use `--desensitize` for supported prompt transformations or configure a custom system prompt; upstream acceptance is not guaranteed
- **Optional context handling** - Configure context optimization and prompt handling for supported clients
- **Tool calls** - Convert supported function calls and tool results across the three protocols
- **DSML parsing** - Automatically detects and converts DeepSeek Markup Language (DSML) tool calls
- **Streaming responses** - SSE streaming output, returning generated content in real time, with configurable upstream timeouts
- **Domestic and international backends** - Uses domestic CodeBuddy by default and switches to the international CodeBuddy service with `--global`, with isolated sessions and model catalogs
- **Multi-provider accounts** - Link WorkBuddy, Trae CN, Loomy, Qoder CN/Global, DuMate and CodeArts Agent; inspect available models, credits and account notes
- **Model and session routing** - Configure provider model mappings, priorities, cooldowns, zero-balance exceptions and optional session-stable account switching
- **[DeepSeek Harness low balance compaction](#deepseek-harness-low-balance-compaction)** - Set a credit threshold per account and optionally switch accounts after a successful summary
- **Usage overview** - Inspect active accounts, token-rate curves and historical usage with source selection ([measurement details](docs/proxy-overview.md))
- **Daily check-in** - Check status or check in manually, or enable background check-ins separately for each provider

---

## Installation

Recommended to run from PyPI using [uv](https://docs.astral.sh/uv/):

```bash
# Install uv
curl -LsSf https://astral.sh/uv/install.sh | sh

# Run the latest available version (uv automatically creates the environment and installs dependencies)
uv run --with workbuddy2api python -m codebuddy_proxy \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"

# Force refresh the cache and run the latest version
uv run --refresh-package workbuddy2api --with workbuddy2api \
  python -m codebuddy_proxy \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

No need to manually activate the virtual environment on subsequent starts; just repeat the `uv run` command above.

### Running from local source

Run the following commands from the project root to use the workspace source code instead of the published PyPI version:

```bash
# Before publication, clone DailyCheckin next to this repository (or adjust its path).
uv build --wheel packages/buddy-agent-auth --out-dir dist/local
uv build --wheel ../DailyCheckin --out-dir dist/local
uv venv
uv pip install --find-links dist/local -e .
uv run --no-sync python -m codebuddy_proxy --desensitize
```

On first use, start the proxy and open the local account manager:

```bash
uv run --no-sync python -m codebuddy_proxy --desensitize
```

Then visit `http://127.0.0.1:8787/admin` and add a provider account.

## Quick Start

### 1. Start the proxy

```bash
# Use the latest version (recommended)
uv run --with workbuddy2api python -m codebuddy_proxy --desensitize

# First use: start, then link an account at http://127.0.0.1:8787/admin
uv run --with workbuddy2api python -m codebuddy_proxy --desensitize

# International service: first login and start
uv run --with workbuddy2api python -m codebuddy_proxy --global --login --desensitize

# International service: later starts
uv run --with workbuddy2api python -m codebuddy_proxy --global --desensitize
```

Listens on `http://127.0.0.1:8787` by default.

### Domestic and international CodeBuddy backends

The proxy supports both CodeBuddy regions. Domestic mode remains the default,
so existing startup commands continue to work unchanged.

| Mode | Startup option | Upstream endpoint |
| --- | --- | --- |
| Domestic (default) | none | `https://copilot.tencent.com` |
| International | `--global` | `https://www.workbuddy.ai` |

The current source aligns WorkBuddy outbound identity, conversation headers, DeepSeek thinking/effort, account-scoped cache keys, and the international leading system message with Buddy Switch. Stored accounts retain their saved endpoints. Use `--global --endpoint https://www.codebuddy.ai` for the legacy international service; credentials are not moved between services.

`--desensitize` adds template fingerprint handling to existing harness compaction and remains opt-in. `--prompt-mode passthrough` keeps client system instructions; `--prompt-mode custom --prompt-file prompt.txt` replaces them with a UTF-8 file (or the bundled engineering prompt when no file is supplied). Passthrough may retry a qualifying content rejection once, with degradation scoped to account/endpoint until the next midnight in UTC+8. `--model-efforts-file efforts.json` supplies model defaults, for example `{"deepseek-v4.1-flash":"high"}`; explicit request settings take priority.

All protocols share reasoning snapshot normalization, with Responses reasoning summaries and Anthropic thinking output. Conversation IDs are correlation metadata, not authenticated identities; Responses history caching remains disabled. See the [implementation and verification notes](docs/buddy-upstream-alignment-2026-11-21.md). These changes describe the local source, not a published release.

Linked accounts are stored separately by region in `~/.workbuddy2api/accounts`.
Use `--accounts-dir DIR` to choose another local directory. With no explicit
selector, the proxy restores the saved active account. On the first migration,
matching legacy session files are imported once and kept; deleting an imported
account does not import it again. Explicit `--global` or `--endpoint` selects a
matching account, while `--session-file` can import that file again. If there is
no match, the proxy starts without an active account. `--login` uses a temporary
session file to add or refresh an account without replacing a legacy file.

The account manager can add accounts for either region while the proxy is
running. For a terminal-driven login, the existing `--login` option remains
available:

```bash
# First login
uv run --with workbuddy2api python -m codebuddy_proxy \
  --global --login --desensitize

# Later starts reuse the international session
uv run --with workbuddy2api python -m codebuddy_proxy \
  --global --desensitize
```

If the package is installed as a command, the equivalent short form is
`workbuddy2api --global --login`. When running from source, use
`uv run python -m codebuddy_proxy --global --login`.

`--global` selects the Global backend and a matching account when one exists.
Codex CLI, Claude Code/CC Switch, OpenCode, and other clients continue to use
the same local proxy URLs. The selected profile also controls the model catalog
returned by `/v1/models`.

Domestic and international accounts remain isolated. An explicit
`--session-file` is imported only when its saved backend and endpoint match the
current startup options. The proxy refuses mismatched credentials and does not
modify the original file.

For a custom international endpoint, use a dedicated session file when
importing or creating a login from the command line:

```bash
uv run --with workbuddy2api python -m codebuddy_proxy \
  --global \
  --endpoint https://staging-codebuddy.tencent.com \
  --session-file "$HOME/.codebuddy-global-staging-session.json" \
  --login
```

Endpoint precedence is: explicit `--endpoint` > the `--global` profile default
> `CODEBUDDY_ENDPOINT` in non-global mode > the domestic default endpoint.
Therefore `--global` without `--endpoint` cannot be redirected to the domestic
host by `CODEBUDDY_ENDPOINT`.

### Built-in CodeBuddy gateways: developer-role compatibility

The built-in domestic (`https://copilot.tencent.com`) and international
(`https://www.codebuddy.ai`) Chat Completions gateways may reject requests
containing a `developer` message with HTTP 400 / code 11128. Before forwarding
to either matching backend and host, the proxy maps `developer` to `system`
without changing message order, content, tool-call history, or the original
client request. If enabled, `--desensitize` runs after this role adaptation.
No client-side configuration is needed.

The mapping is scoped to these exact backend/host pairs; endpoints using
other host names keep their original roles. International `X-Conversation-*` headers
are still generated after request-body transformations. Because the upstreams
do not represent the separate `system` and `developer` instruction priorities,
the mapping is an approximation, not exact semantic equivalence. The
`upstream_role_compat` log event reports the backend and number of mapped
messages, not prompt contents.

`/v1/models` fetches the current WorkBuddy account's `cli` model catalog from the
region-specific upstream, caching it for 24 hours. Use `/v1/models?refresh=true`
to refresh; the response's `catalog` field reports its source and fallback state.
If the upstream is unavailable, the proxy uses that account's cached catalog or
the packaged profile resource. `--static-models` disables upstream discovery;
`--config-cache-ttl` sets the cache lifetime in seconds. The fallback resources are
`src/codebuddy_proxy/models_config.domestic.json` and
`src/codebuddy_proxy/models_config.global.json`. The root
`models_config.json` is retained only as a development-compatibility copy of
the domestic catalog and is not a runtime data source.

### 2. Verify

```bash
curl http://127.0.0.1:8787/health
curl http://127.0.0.1:8787/v1/models
```

The health response reports the active `backend` (`domestic` or `global`) and
`upstream_endpoint`, which makes it easy to confirm the selected region before
connecting a client.

### 3. Connect clients

#### Codex CLI

Edit `~/.codex/config.toml`:

```toml
[model_providers.codebuddy]
name = "CodeBuddy (via local proxy)"
base_url = "http://127.0.0.1:8787/v1"
wire_api = "responses"

[profiles.codebuddy]
model = "glm-5.2"
model_provider = "codebuddy"
```

Usage:

```bash
codex --profile codebuddy "your task"
```

#### Claude Code + CC Switch

Add the following to your CC Switch configuration:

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

Edit `opencode.json` in the project root:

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

After launching opencode, use the `/models` command to select a model under the `codebuddy` provider (e.g. `codebuddy/glm-5.2`).

> Note: `baseURL` points to the local proxy; `apiKey` can be any placeholder value (the local proxy does not validate keys). The `models` keys are the model IDs used inside OpenCode (for selection), while `modelID` is the actual model name sent to the proxy. Use `apiKey` for the key field (not `env_key` from some older templates), to avoid binding the wrong provider semantics.

#### Grok CLI

Edit `~/.grok/config.toml` and add a `[model.<name>]` entry per model that points at the local proxy. Grok uses the OpenAI Chat Completions backend (`/v1/chat/completions`) by default, which this proxy supports:

```toml
[models]
default = "hy3"   # optional: set your default model

[model.hy3]
model = "hy3"                        # model id sent to the proxy
base_url = "http://127.0.0.1:8787/v1"
name = "HY3 Main"                    # shown in the model picker
api_key = "noop"                     # any placeholder value works

[model.dv4f]
model = "deepseek-v4-flash"
base_url = "http://127.0.0.1:8787/v1"
name = "DeepSeek V4 Flash"
api_key = "noop"
```

Then switch to the proxy model in the TUI with `/model hy3` (or `Ctrl+M` model picker), or run headless with `grok -m hy3 "your task"`.

> Note: `base_url` points to the local proxy; `api_key` can be any placeholder value (the local proxy does not validate keys). You can also set `api_backend = "responses"` to use the `/v1/responses` endpoint, or `"messages"` for the Anthropic `/v1/messages` endpoint, depending on your needs.

#### Oh My Pi (OMP)

[Oh My Pi](https://github.com/can1357/oh-my-pi) is a terminal coding agent (formerly known as `pi`). It reads custom providers from `~/.omp/agent/models.yml`, so the local proxy is configured as a keyless OpenAI-compatible endpoint.

Add a `codebuddy` provider (the exact models follow the IDs returned by `/v1/models`, e.g. `hy3`, `glm-5.2`, `deepseek-v4-flash`, `kimi-k2.7`):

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

Notes:

- `auth: none` marks the provider keyless, so the proxy's own session file handles authentication. No `apiKey` is needed (the proxy does not validate keys anyway).
- `api: openai-completions` routes requests through `/v1/chat/completions`, which this proxy supports. If your OMP build or model needs the Responses wire format instead, use `api: openai-responses` (routes through `/v1/responses`).
- The proxy already strips OpenAI extension fields (`strict`, `additionalProperties`) from tool schemas before forwarding to CodeBuddy, so you generally do **not** need `disableStrictTools: true` — add it only if a CodeBuddy backend revision starts rejecting tool requests.

Select the model inside OMP with `/model codebuddy/hy3` (or set it as the default in your OMP profile), or run headless with `omp --model codebuddy/hy3 "your task"`. Model selection is by exact `provider/modelId`.

#### Other OpenAI-compatible clients

- Base URL: `http://127.0.0.1:8787/v1`
- API Key: leave blank (or use the value you set with `--api-key` at startup)
- Model name: `glm-5.2` / `deepseek-v4-pro` / `kimi-k2.7` / `auto`, etc.

## Command-line arguments

```bash
--host HOST              Bind address (default 127.0.0.1)
--port PORT              Bind port (default 8787)
--global                 Use the international CodeBuddy backend (default domestic)
--endpoint ENDPOINT      CodeBuddy backend address (overrides the profile default)
--session-file PATH      Session file path (isolated by profile by default)
--accounts-dir DIR       Account library directory (default ~/.workbuddy2api/accounts)
--log-file PATH          JSONL log file (default ~/.workbuddy2api/codebuddy-proxy.jsonl)
--desensitize            Enable desensitization (recommended)
--optimize-context       Enable message compression (recommended for Codex CLI)
--login                  Perform browser login at startup
--no-browser             Do not open the browser on login
--verbose-llm            Log per-message metadata and stream sizes without raw LLM content
                         (default: summary only, saves 98% space)
--mock-dir DIR           Use mock data (for testing)
```

### Environment variables

```bash
CODEBUDDY_PROXY_HOST      # Same as --host
CODEBUDDY_PROXY_PORT      # Same as --port
CODEBUDDY_ENDPOINT        # Endpoint fallback in non-global mode
CODEBUDDY_PROXY_LOG_FILE  # Same as --log-file
```

## Common scenarios

### First use (login required)

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --login \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

After the browser opens and you log in, the proxy starts automatically.

First login for the international backend:

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --global --login \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

### Daily use (automatically reads the login state)

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --desensitize \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

For the international backend, keep `--global` on every startup:

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --global --desensitize \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

### Codex CLI scenario (with compression enabled)

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --desensitize --optimize-context \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

### Account management and model routing

Start the proxy and open [http://127.0.0.1:8787/admin](http://127.0.0.1:8787/admin). Add an account and select the appropriate provider to complete its login flow. The account list supports re-login, removal, credit queries, model lists, and check-ins. Failed or unreadable credit queries are shown as unknown.

In **Model routing**, set a default account for each provider and optionally select a model-capable account for a specific model. Without an explicit route, the proxy selects from provider defaults whose catalogs offer the model, preferring WorkBuddy if both offer it. It returns an error when availability cannot be established.

Each model has two independent options, both off by default:

- **Assign by session** requires a stable client session ID, such as `X-Session-Id`. The proxy keeps the same account for a session and model while it remains eligible. If its catalog no longer lists the model, the proxy selects another eligible account. A catalog failure on a different account does not block reassignment.
- **Switch accounts automatically** lets a session move to another confirmed candidate if its bound account’s catalog is unavailable. With switching off, the proxy keeps that binding and returns HTTP 409 until it can verify support. Switching also covers eligible quota, authentication, and access failures before useful output begins. The proxy never replays a stream after it has emitted useful content.

See [session routing](docs/session-account-routing.md) for persistence, cooldowns, and the DeepSeek Harness session ID integration.

Credentials are stored under `~/.workbuddy2api/accounts` by default; `--accounts-dir DIR` changes the location. Trae CN accounts use the `trae-cn` subdirectory, and re-login must use the same account. Trae login registers a device and sends device identifiers and hardware information to the provider.

The **WorkBuddy cat travel** controls can query status, send a cat, or claim rewards. Automatic travel is off by default and applies to domestic accounts only; it checks on startup, then checks claims every 15 minutes and departures every 30 minutes. Uncertain outcomes block duplicate submissions.

If dependency resolution fails, [build the matching authentication and check-in wheels locally](#running-from-local-source).

Trae account login uses a preallocated device profile associated with the user ID after login; conflicting bindings are not overwritten, and legacy accounts keep their existing device identity.

Automatic check-in settings are independent per provider and off by default; background check-in requires the proxy process to remain running. The admin page and `/admin/api` are limited to loopback access. The `--login` and `--session-file` options remain available for WorkBuddy terminal login and import.

### DeepSeek Harness low balance compaction

The [Cordis plugin](integrations/deepseek-harness/workbuddy-low-balance.mjs) uses Harness’s native compaction engine. During a task, it waits for a step boundary so it can keep tool calls paired with their results. When the agent is idle, it uses the same operation as `/compact`.

1. [Run the proxy from source](#running-from-local-source). In Harness, configure the `workbuddy` provider with `http://127.0.0.1:8787/v1` as its base URL.
2. From the repository root, install the plugin into the existing profiles you use. For example, to install it for both Web and ACP, run

   ```bash
   python integrations/deepseek-harness/install-low-balance.py web acp
   ```

3. Restart the proxy and the affected Harness processes and open the [admin page](http://127.0.0.1:8787/admin). **Assign by session** is optional for compaction.
4. On an account card, open **Low balance compaction**, enable it, and enter a threshold. With a threshold of `50`, a confirmed balance of `49` qualifies. A balance of `50`, zero, or an unknown balance does not. Summaries consume credits, so leave enough for a long request.

Each account defaults to off. The proxy checks the account used for the main request, including any failover. For models assigned by session, the optional switch after a successful summary applies to the next request for that session and model, independently of automatic switching on errors. If no other account is eligible, the proxy keeps the current account while it remains usable. A failed summary does not trigger a switch.

After a successful low balance summary, the session waits until the original account’s balance rises above its last valid reading, even if the session changes models or accounts. For example, with a threshold of `50` and a summary at `9` credits, readings of `5 → 5 → 6` allow another summary at `6`.

For a custom `--accounts-dir`, set `WORKBUDDY_DSH_KEY_FILE` in Harness to the `dsh-compact.key` file in that directory. The proxy creates it when you first enable a rule. See the [setup and troubleshooting guide (Chinese)](docs/session-account-routing.md#deepseek-harness-低余额压缩) for diagnostics and removal.

### Listening on all interfaces (LAN sharing)

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --host 0.0.0.0 --desensitize \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

## API endpoints

Model requests use the proxy’s local provider sessions by default. The Harness plugin authenticates its compaction requests separately with a local key.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health` | Query local service and auth status |
| GET | `/admin` | Open the local account manager |
| GET | `/v1/models` | Query the CodeBuddy model list |
| POST | `/v1/chat/completions` | OpenAI Chat Completions, supports tools and streaming |
| POST | `/v1/responses` | Responses API, compatible with Codex CLI |
| POST | `/v1/messages` | Anthropic Messages API, compatible with Claude Code / CC Switch |

Account-management endpoints live under `/admin/api` and are restricted to
loopback clients. Write requests require the `X-Account-Manager: 1` header, and
cross-origin requests are rejected. `GET /admin/api/accounts` reports active
account, cooldown, and cached check-in state. `GET /admin/api/accounts/{id}/checkin-status`
checks that account against the upstream service; `POST /admin/api/accounts/{id}/checkin`
checks first and signs only when needed. `GET` and `PATCH /admin/api/settings` read
and save the automatic-switch and automatic-check-in preferences independently.

### `/health` - health check

```bash
curl http://127.0.0.1:8787/health
```

Example response:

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

### `/v1/models` - model list

```bash
curl http://127.0.0.1:8787/v1/models
```

Returns the active backend's model catalog in OpenAI format. `data[].id` is the
`model` value used in subsequent requests; domestic and international mode may
expose different model IDs.

### `/v1/chat/completions` - OpenAI Chat

**Non-streaming request:**

```bash
curl http://127.0.0.1:8787/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "deepseek-v4-flash",
    "messages": [{"role": "user", "content": "Write a quicksort"}]
  }'
```

**Streaming request:**

```bash
curl -N http://127.0.0.1:8787/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "glm-5.2",
    "stream": true,
    "messages": [{"role": "user", "content": "hi"}]
  }'
```

Supports the full set of OpenAI features, including `tools`, `tool_choice`, and `stream_options`.

### `/v1/responses` - Responses API

Used for Codex CLI compatibility:

```bash
curl http://127.0.0.1:8787/v1/responses \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "default",
    "input": "Write a quicksort"
  }'
```

Supports `instructions` (system prompt), message-form `input`, `tools`, `tool_choice`, and `stream`.

**💡 Tip:** Using `--optimize-context` dramatically reduces token usage for Codex CLI.

### `/v1/messages` - Anthropic Messages

Used for Claude Code / CC Switch compatibility:

```bash
curl http://127.0.0.1:8787/v1/messages \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "deepseek-v4-pro",
    "max_tokens": 4096,
    "messages": [{"role": "user", "content": "hi"}]
  }'
```

Setting `"stream": true` returns an Anthropic SSE event stream.

## Advanced features

### Desensitization (`--desensitize`)

Inserts zero-width spaces (U+200B) into sensitive words in system messages, breaking the backend's keyword matching and mitigating compliance templates being falsely blocked by review.

#### When to use it

**Scenarios where enabling is strongly recommended:**

1. **Integrating with Claude Code / CC Switch**
   - Claude Code's system prompt contains many Anthropic brand terms and security compliance statements
   - The Tencent backend may treat competing brand terms ("Claude", "Anthropic") as sensitive content
   - Without desensitization, almost every request gets blocked by review

2. **Integrating with agentic tools such as Codex CLI / Oh My Posh**
   - These tools' system prompts contain a large number of security terms (DoS, exploit, credential testing, etc.)
   - Even compliant "refuse harmful requests" statements can be falsely blocked by keyword matching

3. **Using custom system prompts that contain security terms**
   - Compliance conversations related to security research and penetration testing
   - Generating technical documentation that needs to discuss vulnerabilities and attack defenses

**Typical error message:**
```json
{
  "error": {
    "message": "内容违规",
    "type": "content_policy_violation"
  }
}
```
Or the backend returns an empty response / connection drops.

**Scenarios where you don't need it:**
- ✅ Normal conversation (no security terms)
- ✅ Using the official CodeBuddy client (handling is built in)
- ✅ Pure code generation (no brand terms / security statements)

#### Typical use cases

**Case 1: Integrating with Claude Code**

```bash
# --desensitize is required, otherwise almost every request is blocked
uv run --with workbuddy2api python -m codebuddy_proxy --desensitize \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"

# Configure in Claude Code / CC Switch
# Base URL: http://127.0.0.1:8787/v1/messages
```

**Case 2: Integrating with Codex CLI**

```bash
# Enable both desensitization and message compression (best configuration)
uv run --with workbuddy2api python -m codebuddy_proxy --desensitize --optimize-context \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"

# In the Codex CLI config file
# base_url: http://127.0.0.1:8787/v1/responses
```

**Case 3: Security research conversation**

```bash
# Enable desensitization to avoid compliance terms being falsely blocked
uv run --with workbuddy2api python -m codebuddy_proxy --desensitize \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"

# Example request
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
        "content": "Explain defenses against SQL injection"
      }
    ]
  }'
```

#### How it works

```python
# Original
"Refuse requests for DoS attacks and exploit development."

# Desensitized (zero-width space U+200B inserted)
"Refuse requests for Do​S a​ttacks and e​xploit development."
# Human/model: looks exactly the same
# Backend review: keyword matching fails
```

#### Scope of processing

- ✅ `system` role messages (default)
- ✅ `developer` role messages
- ✅ Harness user messages injected by Codex CLI / Claude Code
- ✅ `description` field of `tools`
- ❌ `user`/`assistant` messages (kept as-is, so normal conversation is unaffected)

#### Sensitive word list

Roughly 80 security/compliance terms:
- Attack types: DoS, DDoS, exploit, SQL injection, XSS, malware...
- Security terms: vulnerability, penetration testing, privilege escalation...
- Brand terms: Claude Code, Anthropic (to avoid competing brands triggering review)

The full list is in `SENSITIVE_TERMS` in `desensitize.py`.

#### Notes

- ✅ Only processes compliance statements; does not bypass review of harmful input
- ✅ Only modifies system messages; real user input is kept as-is
- ⚠️ Zero-width spaces are transparent to humans/models but affect exact string matching
- ⚠️ Performance cost: <1ms (regex replacement)

---

### Message compression (`--optimize-context`)

Only applies to the `/v1/responses` endpoint, compressing long histories, large schemas, and oversized tool outputs into a "minimal semantic closure", dramatically reducing token usage (possibly 60-90%).

#### When to use it

- ✅ Using agentic tools such as Codex CLI / Claude Code (long histories)
- ✅ High token usage (>100k/day)
- ✅ Frequently hitting "context" errors
- ✅ Sending the full history on every request
- ❌ Not for short conversations / simple requests

#### Usage

```bash
# Enable message compression
uv run --with workbuddy2api python -m codebuddy_proxy --optimize-context \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"

# Enable both features (recommended for Codex CLI)
uv run --with workbuddy2api python -m codebuddy_proxy --desensitize --optimize-context \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

#### How it works

##### Conservative mode (non-agentic requests)

Only length trimming:
- System → truncated to 1200 characters
- User → 3200 characters
- Assistant → keep a head/tail summary (1800)
- Tool output → compressed to 1600 characters

##### Aggressive mode (agentic CLI requests)

Automatically detects agentic requests (tools containing `exec_command`, `apply_patch`, etc., or messages containing harness markers) and reconstructs them into a minimal semantic closure:

1. **Drop harness messages** — remove all Codex/Claude Code injected system/user messages
2. **Keep recent context** — keep ≤8 messages / ≤7000 chars from the tail
3. **Summarize history** — compress earlier history into rule summaries (one line each)
4. **Schema convergence** — keep only structural fields, drop descriptions (the biggest space consumers)
5. **Compress tool output/arguments** — keep key parts, omit the rest

#### Example effect

```
Original request:
  - Messages: 50, 120,000 characters
  - Tools: 15, 45,000 characters
  - Total: ~165,000 characters (~40k tokens)

After compression:
  - Messages: 12, 18,000 characters
  - Tools: 15, 8,000 characters
  - Total: ~26,000 characters (~6k tokens)

Savings: ~85% tokens
```

#### Log verification

Once enabled, the log records compression statistics:

```bash
grep projection_applied "$HOME/.workbuddy2api/codebuddy-proxy.jsonl" | jq .
```

Example output:

```json
{
  "event": "projection_applied",
  "protocol": "responses",
  "mode": "aggressive",
  "original_messages": 50,
  "projected_messages": 12,
  "original_message_chars": 120000,
  "projected_message_chars": 18000,
  "dropped_harness_messages": 8
}
```

#### Notes

- ✅ Only used for `/v1/responses`; does not affect the chat/messages endpoints
- ✅ Preserves the semantic closure; the model can still reason
- ⚠️ History is summarized; precise details require re-running tools to retrieve
- ⚠️ Schema is trimmed; auxiliary info such as descriptions is lost
- ⚠️ Performance cost: <10ms (traversal + compression)

---

### Process diagnostics (2.0.7)

In addition to the existing business logs, `console.log` mirrors Python stdout/stderr
(including Uvicorn errors and tracebacks), `process-events.jsonl` records process
startup, exit codes, signals and unhandled exceptions, and `crash.log` captures
Python fatal fault stacks. These files are written alongside `--log-file`.
The console and process-event files rotate by size; crash logs rotate at startup once they reach 5 MiB, keeping four backups. A fatal dump can temporarily exceed that threshold; see
[process diagnostics](docs/process-diagnostics-2.0.7.md) for details.
**Console logs may contain sensitive data: review before sharing.**

### Logging

Logs include:
- Text log: `$HOME/.workbuddy2api/proxy.log` (rotated at midnight or 50 MiB, with 30 backup files)
- Structured log: `$HOME/.workbuddy2api/codebuddy-proxy.jsonl` (rotated at midnight or 50 MiB, with 30 backup files, request/response summaries)

Each JSONL record contains `app_version`, `system_version`, `python_version`, and `machine` fields; a `startup` event is also recorded at launch.

Upstream connection errors/timeouts are retried at most twice (0.5s / 1s backoff,
three attempts total). HTTP errors and read/write failures are not retried;
once response headers arrive, the request is never replayed. Each attempt keeps
the existing 30s connection timeout, so a persistent outage can take up to about
91.5s before the final error. This applies to streaming and aggregated responses.

`upstream_connect_retry` / `upstream_connect_failed` record the attempt number,
target host/port, and bounded `exception_chain` with exception types and native
`errno` / `winerror` values when available. `request_id` links these to stream
start, error, and terminal records. `stream_completed` is reserved for streams
that received upstream `[DONE]` and finished forwarding; other terminal events
are `stream_failed`, `stream_incomplete` (EOF/guard limit without `[DONE]`), and
`stream_cancelled`. `status: null` means no upstream HTTP response was received.

You can also specify an absolute path for the log file:

```bash
uv run --with workbuddy2api python -m codebuddy_proxy \
  --desensitize \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

Viewing logs:

```bash
# Follow in real time
tail -f "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"

# View streaming events
tail -100 "$HOME/.workbuddy2api/codebuddy-proxy.jsonl" | jq 'select(.event | startswith("stream"))'

# Count timeouts
jq 'select(.event=="stream_timeout")' "$HOME/.workbuddy2api/codebuddy-proxy.jsonl" | wc -l

# Verify desensitization
grep desensitize_applied "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"

# Verify compression (view statistics)
grep projection_applied "$HOME/.workbuddy2api/codebuddy-proxy.jsonl" | jq .
```

## Troubleshooting

### Session file not found

First use requires login:

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --login \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

For the international backend, add `--global` to the same command. It creates
and later reuses `~/.codebuddy-global-session.json`.

### Session backend or endpoint mismatch

Do not reuse a domestic session for the international backend, or a production
session for a custom endpoint. Log in with the same backend options you plan to
use later:

```bash
# International default endpoint
uv run --with workbuddy2api python -m codebuddy_proxy --global --login

# Custom international endpoint with an isolated session
uv run --with workbuddy2api python -m codebuddy_proxy \
  --global --endpoint https://staging-codebuddy.tencent.com \
  --session-file "$HOME/.codebuddy-global-staging-session.json" --login
```

The proxy intentionally rejects mismatched session metadata instead of sending
the saved token to another host.

### 401 authentication failure

Token expired; log in again:

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --login \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

### Review blocking

Enable desensitization:

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --desensitize \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

If still blocked, try compression (`/v1/responses` only):

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --desensitize --optimize-context \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

### Upstream error 11148 "tool calls and tool results do not match"

Some agent clients produce nonconforming Anthropic / Responses tool histories.
The CodeBuddy backend requires Chat tool results to directly follow the
declaring assistant `tool_calls`. The proxy now repairs recoverable converted
histories in `/v1/messages` and `/v1/responses`: interleaved non-tool messages
are deferred, and orphan or identical duplicate results are dropped with
diagnostic warnings (no tool output is logged).

Ambiguous histories are **not silently truncated**. If a call has no result, a
tool-call ID is reused, or duplicate results disagree, the proxy returns HTTP
**422**, with `detail.code=invalid_tool_history` and a specific `reason`.
No request is sent upstream in that case. Verify the side effects of any
unfinished tools before retrying or starting a fresh conversation.

This repair does not apply to direct `/v1/chat/completions` requests and cannot
guarantee the absence of unrelated upstream 11148 errors.

### Port already in use

```bash
lsof -i :8787
uv run --with workbuddy2api python -m codebuddy_proxy --port 8788 \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

### SOCKS proxy errors

The `httpx[socks]` dependency is installed automatically. If problems persist, check the environment variables:

```bash
env | grep -i proxy
```

Temporarily disable the proxy:

```bash
unset http_proxy https_proxy all_proxy
uv run --with workbuddy2api python -m codebuddy_proxy \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

## Technical details

- **Architecture**: FastAPI + httpx (async)
- **Concurrency**: supports 1000+ concurrent requests
- **Timeouts**: upstream connect/read timeouts are configurable in `~/.workbuddy2api/proxy-timeouts.json`; defaults are 30/300 seconds for WorkBuddy and 15/300 seconds for Loomy, Qoder, Trae, DuMate, and CodeArts. See the [timeout configuration](README_zh.md#上游模型请求超时).
- **Streaming**: full streaming logs (started / progress / completed / timeout)

## Disclaimer

**This project is for learning and research purposes only. Please comply with CodeBuddy's Terms of Service.**

- This project provides no warranty of any kind
- Any consequences arising from the use of this project are the sole responsibility of the user
- Do not use this project for any purpose that violates CodeBuddy's Terms of Service
- Do not use this project for commercial purposes
