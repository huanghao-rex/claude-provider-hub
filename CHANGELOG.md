# Changelog

All notable changes to `claude-provider-hub` (`clhub`) are documented in this file.

## [0.14.2] - 2026-12-27

### Fixed
- **AGY File Token Storage & Auth Status (`c5115e3`, `b952b8a`, `ce17c94`)**:
  - Always set `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` in `bridge.build_agy_env()` and `clhub_bridge.agy_usage.probe_account_usage()`, aligning stale assertion in `test_launcher.py`.
  - Surface `needs_auth` status and `"Authentication required"` error from OAuth login prompts in `agy_usage` and `agy_rotation`.
  - Restore executable bit (`100755`) on `sidecar_server.py`, reject `bool` values as `fetched_at` timestamps, and split top-level active `observed_at` from `agy.latest_live_observed_at` (with per-account `observed_at` fields).

### Changed
- **Model Sync Provenance (`b66d7e8`) & Faber Annotation (`e6442c8`)**:
  - Record `verification: "unverified"` and `selection_basis: "model-list-sync-only"` in `model_sync` cache and CLI output without polluting Claude Code picker options.
  - Annotate justified native `NSPanel` hosting view in `macos/Sources/ClhubDialApp.swift`.

## [0.14.1] - 2026-12-21

### Fixed
- **Launcher Isolation Guards (`clhub`)**:
  - Strip stale `x-target-provider`, `x-clhub-provider`, and `x-clagy-provider` routing headers from `ANTHROPIC_CUSTOM_HEADERS` before launching Claude Code, unsetting the variable if empty (`63c4c17`).
  - Warn and ignore cross-provider model overrides (`deepseek-*`, `glm-*`, `qwen*`, `kimi-*`, `moonshot-*`, `grok-*`, `minimax-*`, `mimo-*`, `ollama/*`) when launching `clagy` (`local-process`) (`63c4c17`).
- **Circuit Breaker Probe Fencing & `retry_after` (`clhub_bridge/breaker.py`, `bridge.py`)**:
  - Fence half-open probe leases with epoch tokens and tighten `retry_after` policy (`b8df631`), restoring executable bit on `bridge.py` (`a362a21`).

### Changed
- **Installer Auto-Sync (`install.sh`)**:
  - Automatically sync `dist/clhub.app` to `/Applications/clhub.app` and restart running `clhub-dial` on install (`6933f7c`).

### Added
- **WenQuPool Gateway & macOS AppIcon (`0ce3a27`, `170a388`, `c06a6c8`, `c34a4e6`)**:
  - Added WenQuPool (`wenyuan_pool`) gateway, icon, and `clhub://activate` protocol support.
  - Added macOS 26 layered `AppIcon.icon`, WCAG 4.5:1 button contrast, dark-glass secondary contrast, 28pt hit targets, and accessibility labels.

## [0.14.0] - 2026-12-09

### Added
- **Full-Module Health Checks & Atomic Bridge Log Rotation (`doctor.py`, `clhub_bridge/ops.py`)**:
  - Extended `clhub doctor` (under `sections["bridge"]`) with read-only JSON validity and `0600` permission checks for optional `pricing.json`, `router.json`, and `alerts.json`, plus a `bridge.log` size warning (`>= 20 MiB`) recommending `clhub bridge logs --rotate`.
  - Added `rotate_bridge_logs()` and CLI `clhub bridge logs --rotate [--keep-lines 2000] [--dry-run] [--json]` to atomically truncate `~/.claude-agy/bridge.log` while preserving tail lines and enforcing `0600` permissions.
  - Extended `redact_log_line()` to also mask `AIza*` API keys and Slack/Discord/Feishu/DingTalk webhook URLs.
- **Provider Reliability & P50 / P95 Latency Percentiles (`clhub_bridge/ledger.py`, `clhub_bridge/dashboard.py`)**:
  - Added `UsageLedger.provider_reliability()` and CLI `clhub ledger reliability [--since 7d] [--limit 25] [--json]` reporting per-provider requests, success rate, P50/P95/avg latency, retries, paid fallbacks, and HTTP error status distribution.
  - Exposed additive `reliability` in `collect_dashboard_payload()` and added a bilingual (`中文` / `EN`) read-only **Provider Reliability & Latency (P50 / P95) / 厂商可靠性与延迟分布** card in `/dashboard`.
- **One-Click Redacted Diagnostic Bundle (`clhub doctor --bundle`, `doctor.py`)**:
  - Added `create_diagnostic_bundle()` and CLI `clhub doctor --bundle [output.tar.gz]` generating a `0600`-permission `.tar.gz` containing strictly redacted `doctor.json`, `bridge-logs-tail.txt`, `ledger-stats.json`, and `alerts-status.json` (with raw `webhook_url` stripped; never includes API keys, `bridge_token`, prompts, or host `~/.claude.json`).
- **Regression Coverage & CLI Help Sync (`test_p6_doctor_reliability_bundle.py`, `clhub`)**:
  - Added offline regression suite `test_p6_doctor_reliability_bundle.py` covering config/log health checks, log rotation, P50/P95 reliability metrics, dashboard JS lexer balance validation, and byte-level secret zero-leakage scanning across all bundle members.

## [0.13.0] - 2026-12-09

### Added
- **Zero-Dependency Bilingual Dashboard (`中文` / `EN`) & On-Demand Connectivity Probe (`clhub_bridge/dashboard.py`, `bridge.py`)**:
  - Added a top-bar `中文` / `EN` language toggle (`#lang-btn`, persisted in `localStorage` under `clhub_dash_lang` with `navigator.language` auto-detection) translating all static copy, dynamic badges, trend tooltips, and table states in `/dashboard`.
  - Added read-only `GET /dashboard/api/ping` (`?configured_only=`, `?timeout=`, `DASHBOARD_SECURITY_HEADERS`) and a manual **Provider Connectivity & Latency / 厂商连通性与延迟** card in `/dashboard` (triggered only on user click, never during 5s polling).
  - Updated `/dashboard/api/overview` `bridge.version` to report the live `VERSION` via `read_bridge_version()` instead of a hardcoded string.
- **Secret-Redacted Bridge Log Viewer & Live Tailer (`clhub bridge logs`, `clhub_bridge/ops.py`)**:
  - Added `clhub bridge logs [-n/--lines] [--level all|warn|error] [--grep] [-f/--follow] [--json]` reading `~/.claude-agy/bridge.log` with automatic redaction of `Bearer`, `x-api-key`, `clhub_tok_*`, and `sk-*` tokens.
- **Aider & OpenAI-Compatible IDE/SDK Exporters (`clhub export`, `clhub_bridge/orchestrator.py`)**:
  - Added `clhub export <provider> --target aider` (one-liner + `.aider.conf.yml`) and `clhub export <provider> --target openai` (env vars for Cursor/Cline/Continue + Python OpenAI SDK snippet, bridge token redacted by default unless `--reveal-secrets` is passed).
- **Regression & CLI Help Sync (`test_p5_ops_ping_export.py`, `test_p4_ledger_ping_dashboard.py`, `clhub`)**:
  - Added offline regression suite `test_p5_ops_ping_export.py` covering log redaction/filtering, dashboard `<script>` JS lexer balance validation, `GET /dashboard/api/ping`, and `aider`/`openai` exporters, and synced `clhub list` usage text.

## [0.12.0] - 2026-12-09

### Added
- **Ledger Governance & Prompt Cache Savings (`clhub ledger stats|prune`, `clhub_bridge/ledger.py`)**:
  - Added `estimate_cache_savings_usd()` and additive `totals.cache_savings_usd` in `UsageLedger.summary()`, `format_summary()`, and `format_markdown_report()` to quantify USD saved via prompt caching vs. full input pricing.
  - Added `clhub ledger stats [--json]` showing SQLite DB + WAL disk usage, event count, distinct scope counts, and UTC retention span.
  - Enhanced `clhub ledger prune` with `--older-than <dur>`, `--dry-run`, `--vacuum` (WAL checkpoint + `VACUUM`), and `--json`.
- **Zero-Token Provider Connectivity & Latency Probe (`clhub ping`, `clhub_bridge/ping.py`)**:
  - Added concurrent (`ThreadPoolExecutor`) zero-token prober `clhub ping [provider|--all] [--configured-only] [--timeout 5.0] [--port 58488] [--json]` across local (`agy`, `ollama`, `codex`) and cloud (`openai-chat` / `anthropic`) providers without spending tokens or printing API keys.
- **Dashboard Read-Only Routing, Custom Pricing, Alerts & Cache Savings (`clhub_bridge/dashboard.py`)**:
  - Added additive `routing`, `pricing`, and `alerts` (masked `webhook_preview`, zero secrets) snapshots to `collect_dashboard_payload()`.
  - Added pure-DOM **Smart Routing & Custom Pricing** and **Proactive Alerts** read-only cards to `/dashboard`, plus `cache saved $...` in the Spend KPI card.
- **Governance & Regression Coverage (`package_release.py`, `test_governance_boundaries.py`, `AGENTS.md`, `test_p4_ledger_ping_dashboard.py`)**:
  - Added `clhub_bridge/ping.py` to release whitelists, static `~/.claude.json` isolation checks, and `AGENTS.md`, with offline unit test coverage in `test_p4_ledger_ping_dashboard.py`.

## [0.11.0] - 2026-12-09

### Added
- **Dashboard SVG Spend & Request Trend Chart (`clhub_bridge/ledger.py`, `clhub_bridge/dashboard.py`)**:
  - Added `UsageLedger.trend_series()` aggregating spend (USD) and request counts into 24 hourly buckets (`24h`) or daily buckets (`7d` / `30d` / `all`) with zero-filled gaps.
  - Added a zero-dependency pure-DOM SVG **Spend & Request Trend** card to `/dashboard` with a `Spend (USD)` / `Requests` toggle, hover tooltips, and dark/light theme support.
- **Custom Model Pricing CLI (`clhub pricing` / `clhub_bridge/pricing.py`)**:
  - Added `clhub pricing show|set|reset [--json]` with atomic `0600` persistence to `~/.config/clhub/pricing.json` (`CLHUB_PRICING_FILE`), layered over built-in `DEFAULT_PRICING_PER_1M` rates.
- **Smart Routing CLI & Dry-Run Preview (`clhub route` / `clhub_bridge/router.py`)**:
  - Added `clhub route show|set|clear|dry-run [--json]` with atomic `0600` persistence to `~/.claude-agy/router.json` (`CLHUB_ROUTER_CONFIG`) and read-only scenario routing simulation (multimodal, long-context hysteresis, background, webSearch, think, subagent).
- **Authenticated Local Budget Control Endpoint (`bridge.py`)**:
  - Added `POST /v1/control/budget/set` (token-authenticated) to set or clear per-provider rolling 24h USD budget caps from desktop HUD clients such as `rex-quota`.
- **Governance & Documentation Sync (`AGENTS.md`, `package_release.py`, `test_governance_boundaries.py`, `test_pricing_route_trend.py`)**:
  - Synced L1 directory topology in `AGENTS.md`, added `clhub_bridge/pricing.py` to release whitelists and static `~/.claude.json` isolation checks, and added regression tests covering trend aggregation, pricing overrides, and routing dry-runs.

## [0.10.0] - 2026-12-09

### Added
- **Dynamic Provider Catalog & 3-Tier `meter_kind` Schema v2.1 (`sidecar_server.py`, `bridge.py`)**:
  - `GET /v1/hud/snapshot` now dynamically emits all providers defined in `providers.json` (11 providers) with additive Schema v2.1 fields: `meter_kind` (`quota` / `budget` / `activity`), `budget_limit_usd`, `budget_spent_24h_usd`, `requests_24h`, `breaker_open`, and `configured`.
  - Bundled `providers.json` into the frozen read-only sidecar tarball (`package_release.py`) so standalone desktop HUDs (e.g. `rex-quota`) receive the full dynamic provider catalog even without the full `clhub` daemon running.
  - Added regression tests in `test_package_release.py` covering dynamic provider catalog emission and 3-tier `meter_kind` classification.

## [0.9.1] - 2026-12-09

### Fixed
- **AGY Preferred-Account Snapshot Consistency (`sidecar_server.py`)**:
  - Updated `_collect_agy_provider` to prioritize `CLHUB_AGY_PREFERRED_FILE` / `state_dir/preferred_account` when computing `is_active`, so `GET /v1/hud/snapshot` reflects `POST /v1/control/agy/prefer` immediately without waiting for the next probe cycle.
- **Refresh Probe Accounting & Timeout (`bridge.py`)**:
  - Updated `POST /v1/control/refresh` to count `refreshed_accounts` whenever `status == "ok"` or non-empty `buckets` are returned, and raised the per-account AGY usage probe timeout to `15.0s`.
  - Added regression tests in `test_package_release.py` covering preferred-account snapshot consistency and forced refresh counting.

## [0.9.0] - 2026-12-09

### Added
- **Schema v2 Unified HUD Snapshot & Kernel Discovery Contract**:
  - Added `GET /v1/hud/snapshot` and upgraded `GET /health` in `bridge.py` (`mode: "full_bridge"`, `schema_version: 2`, `capabilities: ["quota_probes", "burn_rate", "ledger_readonly", "control_mutations"]`), exposing live `providers`, `burn_rate`, `budget`, and `breakers` telemetry for desktop HUDs.
- **Frozen Read-Only Sidecar & Whitelisted Sidecar Packaging (`sidecar_server.py`)**:
  - Added `sidecar_server.py` (`mode: "readonly_sidecar"`, loopback-only, `--port 0 --parent-pid <pid>` stdout JSON handshake, HTTP `405` on all non-GET/HEAD requests).
  - Extended `package_release.py` to build and offline-verify `clhub-sidecar-v<VERSION>.tar.gz` (strictly excluding `bridge.py`, CLI wrappers, and mutation/credential modules).
- **Authenticated Local Control Mutations (`POST /v1/control/*`)**:
  - Added constant-time `bridge_token` authentication (`Authorization: Bearer` / `X-Clhub-Token`, `401` on unauthorized calls) for:
    - `POST /v1/control/agy/prefer` (regex-validated, `0600` atomic write of preferred AGY account).
    - `POST /v1/control/breaker/reset` (reset single provider or `"all"`).
    - `POST /v1/control/refresh` (optional forced AGY usage probe + fresh Schema v2 snapshot).
- **Local Budget & Circuit-Breaker Alerts (`clhub_bridge/alerts.py`)**:
  - Added local alert emission for budget warnings/downgrades/blocks and circuit-breaker openings, wired into `bridge.py`, ledger, and CLI.

## [0.8.0] - 2026-12-09

### Added
- **Zero-Dependency Local Read-Only Web Dashboard (`clhub ui` / `/dashboard`)**:
  - Added `/dashboard`, `/dashboard/data`, and `/dashboard/icon.png` endpoints on the local loopback bridge (`127.0.0.1:58488`) with strict read-only telemetry and bundled 128×128 `clhub_bridge/clhub-icon.png` brand mark.
  - Designed dual themes (**Warm Obsidian Studio** dark & **Xuan Paper Light**), editorial typography with `tabular-nums`, inline SVG radial gauges (Cache Hit %, Warm Pool Hit %), kernel mini-stats, and live recent-requests search filtering.
  - Added `clhub ui` CLI command (supports `--no-open`).
- **Per-Worktree & Per-Provider Budget Guardrails (`clhub budget`)**:
  - Extended `~/.config/clhub/budgets.json` (backward-compatible) with `default_worktree_usd`, `worktrees`, and `providers` scoped caps.
  - Upgraded `evaluate_budget(...)` to 4-tier evaluation precedence: **Per-Task lifetime → Per-Worktree lifetime → Per-Provider rolling 24h → Global rolling 24h**, with unified `warn_pct` soft-threshold detection (`X-Clhub-Budget-Warning`).
  - Added `--worktree`, `--default-worktree`, and `--provider` flags to `clhub budget set|clear|check|status`.
  - Updated `bridge.py` `do_POST()` to pass `/wt/<worktree>` path attribution into `evaluate_budget(...)`.
  - Synchronized `clhub_bridge/dashboard.py` Budget Guardrails card to display Worktree and 24h Provider progress bars, status badges, and `warn_pct` tick markers.
- **Regression Coverage**:
  - Added `test_worktree_and_provider_budget_guardrails` in `test_budget.py` covering CLI configuration, dry-run checks, and end-to-end HTTP 402 enforcement on worktree-attributed requests.

## [0.7.0] - 2026-12-09

### Added
- **Unified Diagnostics (`clhub doctor`)**: Read-only diagnostics covering multi-protocol ingress, SQLite WAL ledger, and budget guardrails.
- **Ledger Breakdowns & Multi-Format Export (`clhub ledger`)**:
  - Added `clhub ledger models` and `clhub ledger protocols` breakdown commands and summary tables.
  - Added `clhub ledger export --format csv|json|jsonl -o <file>` with `--model` / `--ingress` filters and `0600` file permissions.
- **Budget Soft-Threshold Warnings (`clhub budget`)**:
  - Added configurable `--warn-pct` (default `80%`, `0` disables), `WARN` status indicator, `WARN [BUDGET_SOFT]` logs, and `x-clhub-budget-warning` HTTP header on JSON/SSE responses.

## [0.6.0] - 2026-12-08

### Added
- **Universal Local AI Kernel**: All-traffic-through-kernel routing with multi-protocol ingress (`/v1/messages`, `/v1/chat/completions`, `/v1/responses`) and `[1m]`/`[200k]` model suffix normalization.
- **Task & Worktree SQLite Ledger (`clhub ledger`)**: Thread-safe SQLite WAL accounting for tokens, estimated USD cost, task IDs, and git worktrees.
- **Active USD Budget Guardrails (`clhub budget`)**: Automatic free-tier downgrade (`agy,ollama`) and fail-closed HTTP `402 Payment Required` enforcement.
- **Zero-Modification Config Exporter (`clhub export`)**: Ready-to-paste config generation for Multica, Orca, Codex CLI, OpenCode, and shell `env`.
