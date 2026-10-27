# clagy

> **C**laude Code **L**ocal **A**nti**g**ravit**y** Bridge: Run [Anthropic Claude Code CLI](https://code.claude.com/) powered by your local [Google Antigravity](https://antigravity.google/) CLI subscription quota.

[![Python 3.8+](https://img.shields.io/badge/python-3.8+-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

---

## 💡 Overview

`clagy` is a zero-dependency, local-only daemon and launcher that bridges the **Anthropic Claude Code CLI (`claude`)** to the official **Google Antigravity (`agy`) CLI binary**.

Unlike third-party proxies that attempt to reverse-engineer Google Cloud APIs or extract OAuth refresh tokens, `clagy` interacts **strictly with the official local binary (`~/.local/bin/agy`) via standard process input/output (stdio)**.

### Architecture

```mermaid
flowchart LR
    A["Claude Code CLI\n(`claude`)"] -->|"Anthropic Messages API\n(HTTP / SSE Stream)"| B["Local clagy Daemon\n(127.0.0.1:58488)"]
    B -->|"Format prompt &\nspawn subprocess"| C["Official agy Binary\n(`~/.local/bin/agy`)"]
    C -->|"Google OAuth &\nCloud Authentication"| D["Google Antigravity\nCloud Backend"]
    C -->|"stream-json events\n(stdout)"| B
    B -->|"SSE message delta chunks\n(HTTP Chunked)"| A
```

---

## ✨ Features

- **Local Subprocess Architecture**: No token extraction, no reverse-engineered Google endpoints, no third-party cloud intermediaries.
- **Profile Isolation**: Uses `~/.claude-agy/` as its isolated configuration root (`CLAUDE_CONFIG_DIR`), ensuring zero pollution or modification to your main `~/.claude.json`.
- **Model Translation**: Maps Anthropic Claude model identifiers (`claude-sonnet-4-6`, `claude-3-5-sonnet`, `claude-opus-4-6-thinking`) to Google Antigravity models (`gemini-3.8-flash-high`, `gemini-4-argon-high`).
- **SSE Streaming Support**: Implements Anthropic's exact Server-Sent Events specification (`message_start`, `content_block_start`, `content_block_delta`, `content_block_stop`, `message_delta`, `message_stop`).
- **Prompt-level Tool Adapter**: Formats Claude Code's tool schemas into structured tool instructions and parses assistant `<tool_call>` blocks into Anthropic `tool_use` events.
- **Auto Daemon Lifecycle**: The `clagy` launcher automatically starts the background bridge on `127.0.0.1:58488` if not running.

---

## 📋 Prerequisites

1. **macOS** or **Linux**
2. **Python 3.8+**
3. **Anthropic Claude Code CLI** installed (`claude` in PATH)
4. **Google Antigravity CLI** installed and authenticated (`agy` in PATH)

---

## 🚀 Quick Start

### 1. Installation

Clone and install using the included installation script:

```bash
git clone git@github.com:huangzigen666/clagy.git
cd clagy
chmod +x install.sh
./install.sh
```

This creates a symlink from `/Users/huanghao/.local/bin/clagy` to `clagy`.

### 2. Usage

You can use `clagy` as a direct drop-in replacement for the `claude` command:

```bash
# Interactive mode
clagy

# Non-interactive / Print mode
clagy -p "List all Markdown files in the current directory"

# Specify a custom AGY model
CLAGY_MODEL="gemini-4-argon-high" clagy -p "Analyze this complex architecture"
```

### 3. Managing the Background Bridge Daemon

```bash
# Check server status
python3 /path/to/clagy/bridge.py --status

# Stop background bridge
python3 /path/to/clagy/bridge.py --stop
```

---

## ⚙️ Model Mapping

| Claude Code Requested Model | Mapped AGY Model | Backend |
|---|---|---|
| `claude-sonnet-4-6` (Default) | `gemini-3.8-flash-high` | Google Antigravity |
| `claude-3-5-sonnet-20241022` | `gemini-3.8-flash-high` | Google Antigravity |
| `claude-3-7-sonnet` | `gemini-3.8-flash-high` | Google Antigravity |
| `claude-opus-4-6-thinking` | `gemini-4-argon-high` | Google Antigravity |
| `claude-3-opus-20240229` | `gemini-4-argon-high` | Google Antigravity |
| Custom (`gemini-*`) | Passed directly | Google Antigravity |

---

## 🔒 Security & Independent Audit

In accordance with strict verification policies (`GOV-AI-001`), `clagy` was submitted to an independent white-box adversarial review and live verification executed by **OpenAI Codex (`gpt-5.6-sol`)**.

The complete independent audit report is available at [`artifacts/REPORT.md`](artifacts/REPORT.md).

### Summary of Audit Findings:
1. **Official Binary Verification (`VERIFIED`)**: Codex verified that `agy.real` is signed by Google LLC (`TeamIdentifier=EQHXZ8M8AV`) and `bridge.py` interacts strictly via standard process stdio.
2. **Profile Isolation (`VERIFIED`)**: Host configuration `~/.claude.json` demonstrated identical SHA-256 hashes before and after test runs.
3. **Terms of Service Disclosure**: Google's consumer Terms of Service and official FAQ explicitly state that packaging `agy` into third-party coding agents is unsupported under consumer plans. Users should be aware that while this tool avoids token theft and reverse-engineering, high-frequency automated usage carries service-restriction risks on personal Google accounts.

---

## 🧪 Testing

Run the included automated integration suite:

```bash
python3 test_clagy.py
```

Tests:
- `/health` endpoint status
- `/v1/messages/count_tokens` token estimator
- `/v1/messages` SSE streaming event delivery
- `clagy` CLI live round-trip execution

---

## 📄 License

MIT License. See [LICENSE](LICENSE) for details.
