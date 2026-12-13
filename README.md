# claude-provider-hub (`clhub`)

> **Universal AI Provider Hub & Gateway for Claude Code CLI**: Run [Anthropic Claude Code CLI](https://code.claude.com/) powered by all your existing subscriptions and API quotas — **Google Antigravity (AGY)**, **OpenAI Codex / ChatGPT**, **DeepSeek**, **xAI Grok**, **智谱 Zhipu GLM (z.ai)**, **阿里通义千问 Qwen**, **月之暗面 Kimi**, **小米大模型 MiMo**, **MiniMax**, and **本地 Ollama**.

[![Python 3.8+](https://img.shields.io/badge/python-3.8+-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

---

## 💡 Overview

`claude-provider-hub` (CLI: `clhub`) is a unified, zero-dependency, local-first provider hub and multi-model router for **Claude Code CLI (`claude`)**.

Instead of being restricted to Anthropic's credit card billing, `clhub` allows you to channel Claude Code requests through whatever AI engine or subscription you already own:
1. **Google Antigravity (`agy` / `clagy`)**: Bridges directly to the official local `agy` binary via standard process stdio (avoids reverse-engineered private endpoints and OAuth token extraction). *(See compliance notice below).*
2. **OpenAI Codex / ChatGPT (`clcd`)**: Reuses your ChatGPT Team/Pro subscription quota via independent local CLI bridge.
3. **Native Anthropic Providers (`clds`, `clza`, `clki`, `clmm`, `clol`)**: Routed through the local `clhub` kernel by default for circuit breaking, bounded pre-stream retry, `[1m]`/`[200k]` model suffix stripping, task/worktree ledger accounting, and USD budget guardrails (set `CLHUB_DIRECT_ANTHROPIC=1` or `--direct` to bypass).
4. **OpenAI Chat Protocol Adapter (`clqw`, `clgr`, `clmi`, `clge`)**: Local streaming adapter translating between Anthropic Messages, OpenAI `/v1/chat/completions`, and OpenAI `/v1/responses`.

### Architecture

```mermaid
flowchart TD
    Clients["Clients & Orchestrators\n(Claude Code, Codex CLI, OpenCode, Multica, Orca)"]

    Clients -->|"/v1/messages · /v1/chat/completions · /v1/responses\n(Local Kernel 127.0.0.1:58488)"| Bridge["Local clhub Bridge Kernel\n(Ingress + Ledger + Budget Guard + Breaker)"]
    Clients -->|"clcd\n(Subscription)"| Codex["Independent Codex / ChatGPT Subscription Bridge"]

    Bridge -->|"Process stdio\n(stream-json)"| AGY["Official agy Binary\n(`~/.local/bin/agy`)"]
    Bridge -->|"Anthropic Proxy\n(/v1/messages)"| AnthNative["Native Anthropic APIs\n(DeepSeek, Zhipu, Kimi, MiniMax, Ollama)"]
    Bridge -->|"SSE Translation\n(/chat/completions)"| OpenAIStyle["OpenAI-Compatible APIs\n(Qwen, Grok, Xiaomi MiMo, Gemini)"]
```

---

## 🚀 Supported Providers & Aliases

All providers support direct execution via dedicated command aliases or via `clhub <provider>`:

| Provider | ID | Alias | Protocol | Auth Type | Default Model | Key Env Variable | Key Config Command |
|---|---|---|---|---|---|---|---|
| **Google Antigravity** | `agy` | `clagy` | `local-process` | Google Subscription | `gemini-4-hydrogen-medium` | Built-in via local `agy` | Auto-detected |
| **Google Gemini API** | `gemini` | `clge` | `openai-chat` | API Key | `gemini-4-hydrogen` | `$GEMINI_API_KEY` | `clhub key set gemini` |
| **OpenAI Codex** | `codex` | `clcd` | `subscription` | OpenAI Subscription | `gpt-6.1-sol` | Built-in via `clcd` | Auto-detected |
| **DeepSeek** | `deepseek` | `clds` | `anthropic` | API Key | `deepseek-chat` | `$DEEPSEEK_API_KEY` | `clhub key set deepseek` |
| **xAI Grok** | `grok` | `clgr` | `openai-chat` | API Key | `grok-4.6` | `$XAI_API_KEY` | `clhub key set grok` |
| **智谱 GLM** | `zai` | `clza` | `anthropic` | API Key | `glm-5.3` | `$ZAI_API_KEY` | `clhub key set zai` |
| **通义千问 Qwen** | `qwen` | `clqw` | `openai-chat` | API Key | `qwen3-max` | `$DASHSCOPE_API_KEY` | `clhub key set qwen` |
| **月之暗面 Kimi** | `kimi` | `clki` | `anthropic` | API Key | `kimi-k3` | `$MOONSHOT_API_KEY` | `clhub key set kimi` |
| **小米 MiMo** | `mimo` | `clmi` | `anthropic` | API Key / Token Plan | `mimo-v2.6-pro` | `$MIMO_API_KEY` | `clhub key set mimo` |
| **MiniMax** | `minimax` | `clmm` | `anthropic` | API Key | `MiniMax-M3.1-Flash` | `$MINIMAX_API_KEY` | `clhub key set minimax` |
| **Local Ollama** | `ollama` | `clol` | `anthropic` | Local API | `qwen2.5-coder:32b` | Localhost (none) | Direct |

---

## ✨ Core Highlights

- **Profile Configuration Isolation**: Each provider gets its own isolated configuration directory (`~/.claude-<provider_id>/`), preventing modification or pollution of your main `~/.claude.json`.
- **Explicit Permission Control**: Standard interactive tool confirmations are preserved by default. Automated permission bypass (`--dangerously-skip-permissions`) is strictly an opt-in via `CLHUB_SKIP_PERMISSIONS=1`.
- **Session Authentication & Origin Validation**: Local bridge daemon requires local session token authentication (`~/.claude-agy/bridge_token`) and validates `Host` and `Origin` headers to prevent unauthorized local calls or DNS rebinding.
- **Hierarchical Key Resolution**:
  1. Standard environment variable (e.g. `$DEEPSEEK_API_KEY`, `$DASHSCOPE_API_KEY`, `$XAI_API_KEY`, etc.)
  2. Local secure key file in `~/.config/clhub/keys/<provider>` (enforced `chmod 0600`)
  3. Interactive prompt via `clhub key set <provider>`
- **Direct Native Anthropic Routing**: Zero-hop network connection for DeepSeek, Zhipu, Kimi, and MiniMax, preserving full tool-use specs and low round-trip latency.
- **Built-in Diagnostic Tools**: Inspect provider configuration status and probe live endpoint health (`clhub list`, `clhub check <provider>`).

---

## ⚠️ Service Terms & Compliance Notice

- **Google Antigravity Consumer Terms**: According to the official [Google Antigravity FAQ](https://antigravity.google/docs/faq/) and [Terms](https://antigravity.google/terms), Google's consumer subscription plans do not officially support packaging `agy` into third-party coding agents (such as Claude Code). While `clhub` interacts strictly via standard process stdio with the signed binary without credential theft, users on personal Google accounts should be aware that automated, high-frequency usage may carry service-restriction risks under Google's consumer Terms of Service. For commercial or enterprise workflows, Google recommends Gemini Enterprise or Google AI Studio API Keys.
- **Official API Key Providers**: Providers using direct API keys (DeepSeek, 阿里通义千问, 智谱 AI, 月之暗面 Kimi, xAI, 小米 MiMo) operate over officially documented and supported commercial API endpoints with no third-party wrapper ambiguities.

---

## 📦 Installation

Clone the repository and run the installer:

```bash
git clone git@github.com:huangzigen666/claude-provider-hub.git
cd claude-provider-hub
./install.sh
```

The installer:
- Symlinks `clhub` to `~/.local/bin/clhub`
- Symlinks `clagy` to `~/.local/bin/clagy`
- Creates dedicated provider aliases: `clds`, `clza`, `clki`, `clqw`, `clgr`, `clmi`, `clmm`, `clol`, `clge`
- Preserves independent Codex subscription bridge `clcd` if installed

---

## 🛠️ Usage Examples

### 1. Provider Management & Diagnostics

```bash
# View table of all providers and key statuses (or machine-readable JSON)
clhub list
clhub list --json

# Run unified read-only diagnostics or export a 0600 redacted diagnostic bundle
clhub doctor
clhub doctor --offline --json
clhub doctor --bundle ./clhub-diag.tar.gz

# Check connectivity or inspect configuration safely with --dry-run
clhub check deepseek
clhub check gemini --dry-run --json
clhub check agy
clhub check qwen

# Set or update API key for a provider
clhub key set qwen
clhub key set grok
```

### 2. Running Claude Code

```bash
# 1. Using Google Antigravity (AGY)
clagy -p "Summarize current directory"
# or
clhub agy -p "Summarize current directory"

# 2. Using DeepSeek via alias
clds
clds -p "Write a fast matrix multiplication function in Rust"

# 3. Using Alibaba Qwen via alias
clqw -p "Analyze this database schema"

# 4. Using xAI Grok
clgr -p "Review this smart contract"

# 5. Overriding the default model on the fly
CLHUB_MODEL="deepseek-reasoner" clds -p "Solve this mathematical puzzle"
```

### 3. Native AGY Multi-Account Management

Manage 2+ isolated Antigravity (`agy`) accounts for both `clagy` and native `agy` CLI:

```bash
# Add and sign in a new isolated AGY account (auto-syncs shared rules/skills/MCP/git/ssh/gh)
clhub agy-login account3

# Launch native agy CLI with an explicit account or auto-pick the healthiest account
# Automatically displays [AGY:<account> · 5h xx% wk xx%] in the bottom status bar
clhub agy-run auto
clhub agy-run account2
clhub agy-run account2 -- --model gemini-4-neon-high

# Switch default preferred account (shared by clagy, agy-run auto, and rex-quota)
clhub agy-use account2

# Annotate, disable, or re-enable an account in routing
clhub agy-note account2 "备用号"
clhub agy-note account2 --disable
clhub agy-note account2 --enable

# Inspect all accounts (auth, env sync, quota, cooldowns, disk bloat)
clhub agy-accounts
clhub agy-doctor

# Preview / reclaim bloated bridge conversations & old logs (dry-run by default)
clhub agy-clean account2 --older-than 3d --keep-recent 20 --logs-days 7
clhub agy-clean account2 --older-than 3d --keep-recent 20 --logs-days 7 --yes

# Unified usage snapshot (~/.claude-agy/usage-snapshot.json, mode 0600)
clhub agy-snapshot refresh
clhub agy-snapshot show --json

# Claudepot-style rotation rules, confirm/auto modes, circuit breaker & audit log
clhub agy-rotate init --mode confirm --threshold 15
clhub agy-rotate status
clhub agy-rotate eval --refresh
clhub agy-rotate apply
clhub agy-rotate mode auto
clhub agy-rotate audit
```

### 4. Compatibility Check & Safe Upgrades (`clhub` + Claude CLI)

`clhub` tracks verified Claude Code CLI versions in `compatibility.json` and pulls official `@anthropic-ai/claude-code` packages directly from npm (never redistributing Anthropic binaries). Remote manifest lookup checks `https://www.huanghao.ink/downloads/clhub/compatibility.json` first and automatically falls back to the GitHub raw manifest (`https://raw.githubusercontent.com/huangzigen666/claude-provider-hub/main/compatibility.json`), then to the local cache or bundled `compatibility.json`.

```bash
# Show local clhub and Claude Code CLI versions
clhub version

# Check compatibility against the manifest (add --refresh to force remote check)
clhub compat
clhub compat --json

# Preview or execute coordinated upgrade (clhub + verified Claude CLI)
clhub upgrade --dry-run
clhub upgrade
clhub upgrade --claude-only
clhub upgrade --clhub-only

# In-place upgrade for non-git / archive installations (optional SHA-256 verification)
clhub upgrade --from-archive ./clhub-v0.9.1.tar.gz --clhub-only --dry-run
clhub upgrade --from-archive ./clhub-v0.9.1.tar.gz --sha256 <64-hex-sha256> --clhub-only

# Download from a trusted HTTPS release URL and auto-verify against sibling SHA256SUMS
clhub upgrade --from-url <https-release-archive-url> --clhub-only --dry-run
clhub upgrade --from-url <https-release-archive-url> --sha256sums-url <https-sha256sums-url> --clhub-only

# Roll back Claude Code CLI to a prior verified version
clhub rollback 2.1.287
```

Optional environment variables:
- `CLHUB_DISABLE_UPDATE_CHECK=1`: Disable the non-blocking startup update notice.
- `CLHUB_OFFLINE=1`: Skip remote manifest fetches and use cached/local `compatibility.json`.
- `CLHUB_COMPAT_URL`: Override the compatibility manifest URL (HTTPS or localhost only).
- `CLHUB_NPM_REGISTRY`: Override the npm registry used by `clhub upgrade` / `clhub rollback` (e.g., `https://registry.npmmirror.com`; HTTPS or localhost only).
- `CLHUB_ALLOWED_DOWNLOAD_HOSTS`: Comma-separated extra trusted HTTPS hostnames allowed by `clhub upgrade --from-url`.

> **Claude CLI `2.1.337` note**: Upstream Claude CLI `2.1.337` moved the `--permission-mode auto` classifier server-side, so `--permission-mode auto` fails closed over third-party bridges. Use standard interactive prompts or explicit `CLHUB_SKIP_PERMISSIONS=1` for daily use, or run `clhub rollback 2.1.287` if you rely on the client-side auto-mode classifier.

#### Automated Daily Claude CLI Updates with Rollback (macOS `launchd`)

To track upstream `@anthropic-ai/claude-code` automatically without breaking `clhub`:

```bash
# Install and enable the daily LaunchAgent (default: 04:15 local time)
clhub auto-update install

# Customize schedule (e.g., 05:30 daily)
clhub auto-update install --hour 5 --minute 30

# Inspect schedule, last check result, and skipped failed versions
clhub auto-update status

# Run an immediate check (or dry-run)
clhub auto-update run --dry-run
clhub auto-update run

# Disable and remove the LaunchAgent
clhub auto-update uninstall
```

How it protects your environment:
- Creates a non-credential `pre-auto-update` configuration snapshot before making changes.
- Checks `compatibility.json` blocked list and active bridge requests before touching Claude CLI (defers if sessions are active).
- Upgrades via npm, then runs `clhub`'s offline core regression suite (`test_governance_boundaries`, `test_cli_transport`, `test_thinking_fallback`, `test_auto_mode`, `test_v03_p0`).
- If any check fails, automatically rolls back to the previous Claude CLI version, records the failed version so future runs skip it (until `--force` or a newer version releases), writes logs to `~/Library/Logs/clhub-auto-update.log`, and sends a macOS notification.

#### Configuration Snapshots & Rollback (Non-Credential)

`clhub` automatically snapshots non-credential config (`~/.config/clhub/` caches/state and isolated `~/.claude-<provider>/settings.json`, `preferred_account`, `rotation-rules.json`) before `clhub upgrade` and `clhub auto-update run`. It never touches host `~/.claude.json`, API keys, or OAuth/bridge tokens, enforces `0700`/`0600` permissions, and verifies SHA-256 checksums before restoring:

```bash
# Create a manual snapshot
clhub snapshot create --label before-model-change

# List or inspect snapshots
clhub snapshot list
clhub snapshot show latest

# Preview or restore a snapshot (automatically creates a pre-restore safety backup)
clhub snapshot restore latest --dry-run
clhub snapshot restore <snapshot_id>

# Delete an obsolete snapshot
clhub snapshot delete <snapshot_id>
```

### 5. Managing Background Bridge Daemon, Logs & Circuit Breakers

```bash
# Inspect live bridge health, warm pool hit rate, telemetry, upstream retries & circuit breakers
clhub bridge status
clhub bridge status --json

# Inspect, live-tail, or atomically rotate secret-redacted bridge logs (~/.claude-agy/bridge.log)
clhub bridge logs -n 50
clhub bridge logs --level warn --grep deepseek
clhub bridge logs -f
clhub bridge logs --rotate --keep-lines 2000 --dry-run

# Inspect or manually reset provider circuit breakers (after top-up / key fix / recovery)
clhub bridge breaker
clhub bridge breaker reset gemini
clhub bridge breaker reset --all

# Zero-token concurrent provider reachability & latency probe
clhub ping --configured-only
clhub ping deepseek --json

# Start, stop, or restart the local bridge daemon
clhub bridge start
clhub bridge stop
clhub bridge restart
```

Optional upstream retry environment variables (pre-stream only, never retries after SSE bytes start):
- `CLHUB_UPSTREAM_MAX_RETRIES`: Bounded retries for transient `429`/`408`/`500`/`502`/`503`/`504`/`529` or network errors on direct requests (default: `2`).
- `CLHUB_UPSTREAM_FALLBACK_RETRIES`: Retries inside cross-provider fallback hops (default: `0` for fast failover).
- `CLHUB_UPSTREAM_RETRY_BASE_SEC` / `CLHUB_UPSTREAM_RETRY_MAX_WAIT_SEC`: Exponential backoff base and cap in seconds (defaults: `0.5` / `5.0`; `Retry-After` headers longer than the cap fail fast and propagate to the circuit breaker).

### 6. Multi-Protocol Ingress & Zero-Modification Export (`clhub export`)

`clhub bridge` exposes three OpenAI/Anthropic ingress protocols on `127.0.0.1:58488` (`/v1/messages`, `/v1/chat/completions`, `/v1/responses`), with optional `/providers/<pid>/tasks/<tid>/wt/<worktree>` path attribution. Use `clhub export` to generate ready-to-paste configs for external orchestrators, coding CLIs, and OpenAI-compatible IDEs/SDKs without modifying them:

```bash
# Multica (Execution settings env vars; add --reveal-secrets when pasting live token)
clhub export agy --target multica --task-id DEMO-1
clhub export qwen --target multica --task-id DEMO-2 --reveal-secrets

# Orca (Custom CLI Agent or native Claude Code worktree env injection)
clhub export deepseek --target orca

# Codex CLI (/v1/responses one-liner + ~/.codex/config.toml profile, uses local bridge_token)
clhub export deepseek --target codex --task-id CODEX-1 --worktree clhub@main

# OpenCode (opencode.json with {env:CLHUB_BRIDGE_TOKEN} so secrets stay out of git)
clhub export agy --target opencode --task-id OC-1 --worktree clhub@main

# Aider (one-liner + .aider.conf.yml)
clhub export deepseek --target aider

# OpenAI-compatible IDEs & SDKs (Cursor, Cline, Continue, Python OpenAI SDK; bridge token redacted by default)
clhub export deepseek --target openai

# Shell env injection for any worktree
eval "$(clhub export agy --target env --reveal-secrets)" && claude
```

### 7. Task & Worktree Usage/Cost Ledger (`clhub ledger`)

Every request routed through `clhub bridge` is recorded to a local SQLite WAL ledger (`~/.claude-agy/ledger.sqlite3`, mode `0600`) with token breakdown, estimated USD spend & prompt cache savings (customizable via `clhub pricing`), task ID, and git worktree (`repo@branch` auto-detected by `clhub`):

```bash
clhub ledger summary
clhub ledger tasks
clhub ledger worktrees
clhub ledger models
clhub ledger protocols
clhub ledger reliability --since 7d
clhub ledger tail --limit 20
clhub ledger stats
clhub ledger export --format csv --since 7d -o ledger-7d.csv
clhub ledger export --format json --since 7d --model deepseek-chat
clhub ledger prune --older-than 30d --dry-run
clhub ledger prune --older-than 30d --vacuum
```

### 8. Active USD Budget Guardrails (`clhub budget`)

Set rolling 24h daily caps, default/per-task lifetime caps, default/per-worktree lifetime caps, per-provider rolling 24h caps, and configurable soft-threshold warnings (`--warn-pct`, default `80%`, `0` disables) in `~/.config/clhub/budgets.json` (`0600`). Evaluation follows 4-tier precedence (`task` → `worktree` → `provider 24h` → `global 24h`). Zero-cost providers (`agy`, `ollama`, `codex`) are permanently exempt; requests reaching `>= warn_pct` emit `WARN [BUDGET_SOFT]` logs and an `x-clhub-budget-warning` HTTP header, while paid API requests exceeding a cap automatically downgrade to `agy,ollama` (`--action downgrade`, default), fail closed with HTTP `402 Payment Required` (`--action block`), or log a warning (`--action warn`):

```bash
clhub budget status
clhub budget set --daily 5.0 --default-task 1.0 --default-worktree 3.0 --warn-pct 80 --action downgrade
clhub budget set --task DEMO-1 --limit 0.25 --action block
clhub budget set --worktree clhub@main --limit 1.50 --warn-pct 80
clhub budget set --provider deepseek --limit 2.00 --action block
clhub budget check deepseek --task DEMO-1 --worktree clhub@main
clhub budget clear --task DEMO-1 --worktree clhub@main --provider deepseek
```

### 9. Local Read-Only Telemetry Dashboard (`clhub ui`)

Inspect live bridge health, warm AGY pool hit rates, cache hit ratios, circuit breaker states, spend & request SVG trend charts, scoped budget guardrails (global, task, worktree, and 24h provider bars with `warn_pct` tick markers), read-only Smart Routing / Custom Pricing / Proactive Alerts summaries, on-demand Provider Connectivity & Latency probing (`GET /dashboard/api/ping`), and searchable recent requests in a zero-dependency bilingual (`中文` / `EN`) local web UI (`127.0.0.1:58488/dashboard`) with Warm Obsidian Studio and Xuan Paper Light themes:

```bash
clhub ui
clhub ui --no-open
```

---

## 🔒 Security & Independent Audit

In accordance with independent verification policy (`GOV-AI-001`), this project undergoes regular independent adversarial code audits and verification by **OpenAI Codex (`gpt-5.6-sol`)**:
- **Official Binary Integrity**: Verified `agy.real` is signed by Google LLC (`TeamIdentifier=EQHXZ8M8AV`).
- **Host Profile Protection**: Verified host `~/.claude.json` maintains identical SHA-256 hashes before and after test executions.
- **Fail-Closed Security**: Unauthenticated requests or mismatched provider routing are rejected with HTTP 401/400.
- **Key Protection**: Key files stored under `~/.config/clhub/keys/` are restricted to `0600` permissions and excluded from git.

See full audit documentation in [`artifacts/REPORT.md`](artifacts/REPORT.md).

---

## 🧪 Automated Test Suite

Run the end-to-end integration test suite:

```bash
python3 test_hub.py
```

Runs 7 automated verification tests:
1. `providers.json` registry schema and provider integrity
2. Local bridge `/health` endpoint and provider reporting
3. Local bridge `/v1/messages/count_tokens` token estimator
4. AGY `/v1/messages` live SSE streaming event delivery with text content verification
5. Fail-closed security & authentication checks
6. `clhub list` command output and provider table
7. Live Claude Code CLI round-trip execution

---

## 📄 License

MIT License. See [LICENSE](LICENSE) for details.
