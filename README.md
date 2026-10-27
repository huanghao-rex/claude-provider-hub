# claude-provider-hub (`clhub`)

> **Universal AI Provider Hub & Gateway for Claude Code CLI**: Run [Anthropic Claude Code CLI](https://code.claude.com/) powered by all your existing subscriptions and API quotas — **Google Antigravity (AGY)**, **OpenAI Codex / ChatGPT**, **DeepSeek**, **xAI Grok**, **智谱 Zhipu GLM (z.ai)**, **阿里通义千问 Qwen**, **月之暗面 Kimi**, **小米大模型 MiMo**, **MiniMax**, and **本地 Ollama**.

[![Python 3.8+](https://img.shields.io/badge/python-3.8+-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

---

## 💡 Overview

`claude-provider-hub` (CLI: `clhub`) is a unified, zero-dependency, local-first provider hub and multi-model router for **Claude Code CLI (`claude`)**.

Instead of being restricted to Anthropic's credit card billing or risking account suspensions via unofficial reverse proxies, `clhub` allows you to seamlessly channel Claude Code requests through whatever AI engine or subscription you already own:
1. **Google Antigravity (`agy` / `clagy`)**: Bridges directly to the official local `agy` binary via standard process stdio (no reverse-engineered tokens, no OAuth extraction, no account ban risk).
2. **OpenAI Codex / ChatGPT (`clcd`)**: Reuses your ChatGPT Team/Pro subscription quota via local CLI bridge.
3. **Native Anthropic Providers (`clds`, `clza`, `clki`, `clmm`, `clol`)**: Direct zero-latency HTTPS routing to providers natively supporting Anthropic Messages format.
4. **OpenAI Chat Protocol Adapter (`clqw`, `clgr`, `clmi`)**: Local high-performance streaming adapter translating Anthropic SSE events to standard OpenAI `/chat/completions` chunks.

### Architecture

```mermaid
flowchart TD
    CC["Claude Code CLI\n(`claude`)"]

    CC -->|"clds / clza / clki / clmm / clol\n(Native Anthropic HTTPS)"| Direct["Direct Native Endpoints\n(DeepSeek, Zhipu, Kimi, MiniMax, Ollama)"]
    CC -->|"clcd\n(Subscription)"| Codex["Codex / ChatGPT Subscription Bridge"]
    CC -->|"clhub / clagy / clqw / clgr / clmi\n(Local Bridge 127.0.0.1:58488)"| Bridge["Local clhub Bridge Daemon\n(bridge.py)"]

    Bridge -->|"Process stdio\n(stream-json)"| AGY["Official agy Binary\n(`~/.local/bin/agy`)"]
    Bridge -->|"SSE Translation\n(/chat/completions)"| OpenAIStyle["OpenAI-Compatible APIs\n(Qwen, Grok, Xiaomi MiMo)"]
```

---

## 🚀 Supported Providers & Aliases

All providers support direct execution via dedicated command aliases or via `clhub <provider>`:

| Provider | ID | Alias | Protocol | Auth Type | Default Model | Key Env Variable | Key Config Command |
|---|---|---|---|---|---|---|---|
| **Google Antigravity** | `agy` | `clagy` | `local-process` | Google Subscription | `gemini-3.8-flash-high` | Built-in via local `agy` | Auto-detected |
| **OpenAI Codex** | `codex` | `clcd` | `subscription` | OpenAI Subscription | `gpt-6.1-sol` | Built-in via `clcd` | Auto-detected |
| **DeepSeek** | `deepseek` | `clds` | `anthropic` | API Key | `deepseek-chat` | `$DEEPSEEK_API_KEY` | `clhub key set deepseek` |
| **xAI Grok** | `grok` | `clgr` | `openai-chat` | API Key | `grok-4.6` | `$XAI_API_KEY` | `clhub key set grok` |
| **智谱 GLM** | `zai` | `clza` | `anthropic` | API Key | `glm-5.3` | `$ZAI_API_KEY` | `clhub key set zai` |
| **通义千问 Qwen** | `qwen` | `clqw` | `openai-chat` | API Key | `qwen3-max` | `$DASHSCOPE_API_KEY` | `clhub key set qwen` |
| **月之暗面 Kimi** | `kimi` | `clki` | `anthropic` | API Key | `kimi-k3` | `$MOONSHOT_API_KEY` | `clhub key set kimi` |
| **小米 MiMo** | `mimo` | `clmi` | `openai-chat` | API Key | `mimo-v1` | `$MIMO_API_KEY` | `clhub key set mimo` |
| **MiniMax** | `minimax` | `clmm` | `anthropic` | API Key | `MiniMax-M3.1-Flash` | `$MINIMAX_API_KEY` | `clhub key set minimax` |
| **Local Ollama** | `ollama` | `clol` | `anthropic` | Local API | `qwen2.5-coder:32b` | Localhost (none) | Direct |

---

## ✨ Core Highlights

- **Complete Profile Isolation**: Each provider gets its own isolated configuration directory (`~/.claude-<provider_id>/`), ensuring your original `~/.claude.json` is **never modified or polluted**.
- **Automated Trust Dialog Acceptance**: Eliminates annoying first-run workspace confirmation prompts on every session startup.
- **Hierarchical Key Resolution**:
  1. Standard environment variable (e.g. `$DEEPSEEK_API_KEY`, `$DASHSCOPE_API_KEY`, `$XAI_API_KEY`, etc.)
  2. Local secure key file in `~/.config/clhub/keys/<provider>` (enforced `chmod 0600`)
  3. Interactive prompt via `clhub key set <provider>`
- **Direct Native Anthropic Routing**: Zero-hop network connection for DeepSeek, Zhipu, Kimi, and MiniMax, preserving full tool-use specs and minimum round-trip latency.
- **Built-in Diagnostic & Doctor Tools**: One command to inspect provider configuration status and probe live endpoint health (`clhub list`, `clhub check <provider>`).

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
- Creates dedicated provider aliases: `clds`, `clza`, `clki`, `clqw`, `clgr`, `clmi`, `clmm`, `clol`
- Preserves existing Codex subscription bridge `clcd`

---

## 🛠️ Usage Examples

### 1. Provider Management & Diagnostics

```bash
# View table of all 10+ providers and key statuses
clhub list

# Check connectivity to a specific provider
clhub check deepseek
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

### 3. Managing Background Bridge Daemon

```bash
# Check status
python3 /path/to/claude-provider-hub/bridge.py --status

# Stop bridge
python3 /path/to/claude-provider-hub/bridge.py --stop
```

---

## 🔒 Security & Independent Audit

In accordance with independent verification policy (`GOV-AI-001`), this project underwent independent white-box review by **OpenAI Codex (`gpt-5.6-sol`)**:
- **Official Binary Integrity**: Verified `agy.real` is signed by Google LLC (`TeamIdentifier=EQHXZ8M8AV`) and invoked solely via standard stdio pipes.
- **Host Profile Protection**: Verified host `~/.claude.json` maintains identical SHA-256 hashes before and after test executions.
- **Zero Key Leakage**: Keys stored locally under `~/.config/clhub/keys/` are restricted to `0600` permissions and never printed or committed.

See full audit documentation in [`artifacts/REPORT.md`](artifacts/REPORT.md).

---

## 🧪 Automated Test Suite

Run the full end-to-end integration test suite:

```bash
python3 test_hub.py
```

Runs 7 automated verification tests:
1. `providers.json` registry schema and provider integrity
2. Local bridge `/health` endpoint and provider reporting
3. Local bridge `/v1/messages/count_tokens` token estimator
4. AGY `/v1/messages` live SSE streaming event delivery
5. `clhub list` command output and provider table
6. `clhub check` live connectivity diagnostics
7. Live Claude Code CLI round-trip execution

---

## 📄 License

MIT License. See [LICENSE](LICENSE) for details.
