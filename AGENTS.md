# clagy - Local Workspace Rules

## 根本宪法
遵照 `/Users/huanghao/governance/constitutions/REX-PRODUCER-001.md` 与 `/Users/huanghao/governance/policies/GOV-AI-001-independent-verification.md`。

## 项目定位
`clagy` 是一个本地轻量级桥接守护进程与包装器，负责将 Anthropic Claude Code CLI (`claude`) 请求转换为调用本机 Google Antigravity (`agy`) CLI 二进制进程。

## 架构边界
- 守护进程脚本：`bridge.py`（监听 `127.0.0.1:58488`）。
- 启动包装脚本：`clagy`（配置隔离至 `~/.claude-agy`，不碰宿主 `~/.claude.json`）。
- 任何改动严禁读取或保存 Google / Claude 账号私有 token 或密钥。
- 遵循进程隔离与官方 binary 验证规范。

## 验收命令
- 本地接口测试：`python3 test_clagy.py`
- 端到端 CLI 测试：`clagy -p "Reply with CLAGY_OK"`
