# Codex 独立审计与测试任务说明

## 审计目标
对新搭建的 Claude Code -> Google Antigravity 本地桥接工具 `clagy`（位于 `/Users/huanghao/Developer/clagy`，入口命令软链在 `/Users/huanghao/.local/bin/clagy`）进行独立的白盒代码审查、安全合规性审计及实机端到端运行验证。

## 审计与测试内容

1. **白盒与架构审计**：
   - 审查 `/Users/huanghao/Developer/clagy/bridge.py`：检查 HTTP 服务器实现、Anthropic Messages API（`/v1/messages`、`/v1/messages/count_tokens`、`/health`、`/v1/models`）的映射、SSE 流式事件封装、Tool use 解析机制及进程管道处理。
   - 审查 `/Users/huanghao/Developer/clagy/clagy`：检查隔离 profile 配置目录（`~/.claude-agy`），核实是否对宿主默认 profile（`~/.claude.json`）实现了绝对隔离与零污染。
   - **账号安全与封号风险判定**：依据 Google 官方生态规范，核实本方案是否完全基于本机官方已认证 CLI 二进制（`/Users/huanghao/.local/bin/agy`）的标准标准输入输出进程交互，确认不包含任何第三方逆向接口或未授权请求头，确保零封号风险。

2. **独立实机黑盒测试**：
   - 检查端口与服务状态：确认 `127.0.0.1:58488` 监听正常。
   - 执行端到端文本推理验证：
     `clagy -p "Reply with exactly CODEX_INDEPENDENT_AUDIT_OK"`
     核实退出码是否为 0，输出中是否包含 `CODEX_INDEPENDENT_AUDIT_OK`。
   - 执行端到端工具调用验证：
     `clagy -p "Use Bash to echo CODEX_TOOL_OK"`
     核实 Claude Code 是否成功通过桥接调用 Bash 执行并返回结果。

3. **产出要求**：
   - 将独立审计报告与测试证据完整写入：`/Users/huanghao/Developer/clagy/artifacts/REPORT.md`。
   - 结论中给出明确的判定（通过 / 需整改），列出可观测证据与指标。
