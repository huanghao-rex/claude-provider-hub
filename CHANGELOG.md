# Changelog

All notable changes to `claude-provider-hub` (`clhub`) are documented in this file.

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
