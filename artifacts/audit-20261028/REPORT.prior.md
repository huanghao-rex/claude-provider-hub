# clagy Codex 独立审计与实机测试报告

审计日期：2026-10-28（Asia/Shanghai）  
审计对象：`/Users/huanghao/Developer/clagy`  
报告：[artifacts/REPORT.md](/Users/huanghao/Developer/clagy/artifacts/REPORT.md)  
最终判定：**需整改（FAIL）**

## 1. 结论

`clagy` 的纯文本链路成功，但安全合规与工具调用未通过：

1. Google 官方 FAQ 明确点名 Claude Code：消费者计划不支持把 `agy` 包装进第三方 coding agent。因此源码中的 “zero account risk” 与官方规则直接冲突。
2. `clagy -p "Use Bash to echo CODEX_TOOL_OK"` 虽然退出码为 0 并输出目标字符串，但会话证据显示 `tool_use=0`、`tool_result=0`。模型直接复述了字符串，没有执行 Bash。
3. 两次测试前后 `~/.claude.json` 的哈希、大小、mtime、inode 一致，只能证明本轮未观察到该文件被污染。`CLAUDE_CONFIG_DIR` 不是 OS 沙箱，不能证明绝对隔离。
4. HTTP/SSE 与进程管理存在无鉴权、伪流式、无超时、潜在管道死锁、错误返回 HTTP 200 等缺口。

停止条件：**完成整改和重新独立验证前，不应继续通过消费者 Antigravity 登录运行 `Claude Code -> clagy -> agy`。**

## 2. 实机测试结果

| 检查 | 结果 |
|---|---|
| `127.0.0.1:58488` | PASS，Python PID `81010` 正常监听 |
| `/health` | PASS，HTTP 200，返回 `clagy` 身份 |
| 文本 canary | PASS，退出码 0，输出 `CODEX_INDEPENDENT_AUDIT_OK` |
| Bash 工具 canary | **FAIL**，没有 `tool_use` 或 `tool_result` |
| `~/.claude.json` 指纹 | 2/2 前后保持一致 |
| 无鉴权接口 | 3/3 请求被接受 |
| count_tokens 负向样例 | 0/2 被拦截 |

文本命令：

```bash
clagy -p "Reply with exactly CODEX_INDEPENDENT_AUDIT_OK"
```

结果：

- 退出码：`0`
- stdout：`CODEX_INDEPENDENT_AUDIT_OK`
- `~/.claude.json` SHA-256 前后均为：
  `6b86d08ad52c3241e6c6386b5d25b0f2fb5af6e4eedca8f332b08e2a82ca7c34`

工具命令：

```bash
clagy -p "Use Bash to echo CODEX_TOOL_OK"
```

表面结果：

- 退出码：`0`
- stdout：`CODEX_TOOL_OK`
- 耗时：`23082.7 ms`

判别证据：

- 隔离会话 JSONL 中 `tool_use=0`
- `tool_result=0`
- 工具名列表为空
- `bridge_debug.log` 只记录模型返回 `CODEX_TOOL_OK`

因此该测试是**字符串命中伪阳性**，没有证明 Bash 执行。

## 3. 关键白盒发现

### HTTP 与 SSE

- `/health` 返回固定值，不检查上游认证或模型可用性。
- `/v1/models` 是硬编码列表，并把映射到 Gemini 的 `claude-sonnet-4-6` 标为 Anthropic 所有。
- `/v1/messages/count_tokens` 只用 HTTP body 字节数除以 4，甚至不解析 JSON。
- SSE 会先缓存完整 `agy` 输出，子进程结束后才发送一个大 delta，不是真正的增量流式。
- 服务实际使用 HTTP/1.0，却发送 HTTP/1.1 的 chunked transfer 语义。

### Tool use

- 工具调用依赖模型输出自定义 `<tool_call>` 文本，不是原生结构化 tool event。
- 无效工具 JSON 会被静默删除，不返回错误。
- 工具名与参数没有按 schema 验证。
- Claude Code 与 `agy` 同时使用 `--dangerously-skip-permissions`，一旦解析成功便绕过人工确认。

### 进程管道

- 代码先读取完整 stdout，`wait()` 后才读取 stderr；stderr 写满时可能死锁。
- 没有子进程超时、取消、输出上限或断连清理。
- `agy` 非零退出码不影响 HTTP 状态，可能产生 HTTP 200 假成功。
- pid file 当前记录不存在的 PID `16314`，实际服务 PID 为 `81010`；`--stop` 不验证进程身份，存在误杀风险。

## 4. Profile 隔离判定

已验证：

- `CLAUDE_CONFIG_DIR="$HOME/.claude-agy"`
- `~/.claude-agy` 权限为 700
- 隔离 `.claude.json` 权限为 600
- 两条 canary 未改变默认 `~/.claude.json`

未证明或不成立：

- `CLAUDE_CONFIG_DIR` 不限制进程访问宿主文件。
- 两层 `--dangerously-skip-permissions` 明确扩大宿主执行权限。
- wrapper 自动把 `/Users/huanghao` 和当前目录标记为 trusted。
- 未监控 Keychain、项目 `.claude`、缓存及其他宿主路径。

准确表述应为：

> 本次两条 canary 未观察到默认 `~/.claude.json` 变化；配置目录隔离已验证，文件系统隔离未实现。

## 5. 账号与封号风险

`agy.real` 的代码签名确认为：

```text
Developer ID Application: Google LLC (EQHXZ8M8AV)
```

`bridge.py` 也确实通过 stdin/stdout 启动该二进制，没有自行实现 Google 私有 HTTP 接口或请求头。

这不能推出合规：

- Google [Antigravity Terms 第 6 条](https://antigravity.google/terms) 禁止通过第三方软件、工具或服务访问 Antigravity。
- Google [Antigravity FAQ](https://antigravity.google/docs/faq/) 直接列出 Claude Code，并说明消费者计划不支持把 `agy` 包装进第三方 coding agent。
- Google 官方[封禁与恢复公告](https://github.com/google-gemini/gemini-cli/discussions/20632)记录了第三方工具或代理访问 Antigravity 资源和额度导致的封禁，并说明二次违规可能永久封禁。

此外，`/Users/huanghao/.local/bin/agy` 本身是自定义 zsh wrapper，会把网络流量路由到本机 NetCloud `127.0.0.1:7892`，再执行 Google 签名的 `agy.real`。因此不能声称“网络直连 Google”或“完全没有中间层”。

明确判定：

| 主张 | 状态 |
|---|---|
| 使用 Google 签名的官方二进制 | VERIFIED |
| `bridge.py` 使用标准 stdin/stdout | VERIFIED |
| 审查代码中没有 Google 逆向 HTTP 接口 | VERIFIED |
| 绝对 profile / 文件系统隔离 | FALSE AS STATED |
| 消费者计划合规 | FALSE |
| 零封号风险 | FALSE |
| Enterprise/API key 路线合规 | NOT_VERIFIED |

## 6. 最小整改门禁

1. 停用消费者计划桥接路线，删除 “zero account risk” 宣称；迁移到 Google 明示支持的 Gemini Enterprise 或 Google AI Studio API key。
2. 移除两层默认 `--dangerously-skip-permissions`，恢复人工确认或使用受限沙箱。
3. 增加本地鉴权、精确路由、请求与并发限制、超时、取消、进程清理和真实 SSE 增量转发。
4. 改用受支持的结构化工具协议，并同时断言 `tool_use`、`tool_result` 与命令 stdout。
5. 默认关闭或脱敏 debug 日志，限制权限并轮转；修复 pid 身份校验。

## 7. 未解决边界

- 当前账号是消费者、Enterprise 还是 API-key 路线：`NOT_VERIFIED`
- NetCloud 代理内部传输和日志策略：`NOT_AUDITED`
- `agy.real` 闭源内部请求实现：`NOT_AUDITED`
- 并发、休眠恢复、端口抢占、断连和 stderr 压力测试：`NOT_RUN`

本项目不是 Git 仓库。本次只新增审计报告，没有修改 `bridge.py`、`clagy` 或 `test_clagy.py`，也没有停止服务、提交、push 或发布。

## 中文短摘要

`clagy` 当前判定为**需整改**。`clagy -p "Reply with exactly CODEX_INDEPENDENT_AUDIT_OK"` 成功；`clagy -p "Use Bash to echo CODEX_TOOL_OK"` 只是模型直接输出字符串，没有实际调用 Bash。两次测试未改变 `~/.claude.json`，但 `CLAUDE_CONFIG_DIR=~/.claude-agy` 不构成绝对文件系统隔离。Google 官方明确不支持消费者计划把 `agy` 包装进 Claude Code，因此“零封号风险”结论为假。

