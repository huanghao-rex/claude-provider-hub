# clagy auto mode 请求格式修复

日期：2026-11-12。状态：代码已修复，运行桥接已加载；两个原会话的恢复情况分别核验。

## 已验证事实

- 用户确认两个受影响窗口均运行 `clagy`，报错为 `Request timed out. · Retrying in 0s · attempt 5/9`。
- 进程 83190 与 26472 均使用 `~/.claude-agy` 及 `http://127.0.0.1:58488`；本任务未改动 `clcd`。
- 本机 Claude Code 的 auto mode classifier 请求省略 `stream`，并使用 `stop_sequences`。桥接原来将省略的 `stream` 默认为 `true`，实际返回 `text/event-stream`。
- `test_omitted_stream_returns_json` 在修改前失败，实际类型为 SSE，期望类型为 JSON。修复后通过。
- 将旧默认值仅在测试进程内恢复时，本机 Claude 的 auto mode 无法批准本应获准的合成工具请求；使用修复后的默认值可正常批准。该对照仅调用假 AGY。
- 原桥接日志还包含 300 秒执行超时、120 秒无输出超时及 Argon 429 配额耗尽；这些记录不能单独归因于本次协议缺陷。

## 改动

`bridge.py` 的 AGY 路径将 `req_data.get("stream", True)` 改为 `req_data.get("stream", False)`。主对话显式设置 `stream=true` 的行为保持不变；auto mode 的权限判断请求现在收到 JSON。未关闭 auto mode，未添加权限跳过规则，未更换模型。

新增 `test_auto_mode.py`，使用实际安装的 Claude Code、隔离临时配置和假 AGY，测试 JSON 默认响应、判定批准后执行，以及判定拒绝后不执行。

## 验证

1. `python3 -m unittest test_auto_mode -v`：3 项通过。
2. `python3 -m unittest test_api_failures test_cli_transport test_launcher test_repro_defects -v`：20 项通过。
3. `git diff --check`：通过。
4. 短合成真实 AGY 判定：11.79 秒，HTTP 200，`application/json`，`<block>no</block>`。
5. 使用本机 Claude 完整安全规则、移除身份元数据并替换为合成任务的真实 AGY 判定：22.79 秒，HTTP 200，`application/json`，`<block>no</block>`。两次真实探测均未发送项目材料，探测脚本未执行被描述的命令。

离线判定输出由假 AGY 提供，仅证明协议及 Claude 的批准/拒绝执行流程；不证明 Gemini 的安全判断质量。真实判定探测证明本次合成输入的响应，不保证所有长上下文请求的时延。

## 运行状态和边界

桥接在 127.0.0.1:58488 重启，新进程为 74725，运行 fingerprint 与修复源码 SHA-256 一致：`096df9330228e0d3a88d26afd63549d771e940c411ec47f70903b1bdd6bb83a9`。重启时终止了被替换桥接的 3 个上游请求；未关闭两个用户终端进程。

另对先前旧桥接遗留的孤儿请求 70673 核验父进程已为 1 且命令完全匹配后终止其进程组；再次读回 `/health`，运行 fingerprint 仍匹配修复源码。

13:27:37 PST 已在原会话 83190 的持久化记录中看到新的 assistant 回复。另一原会话尚无新 assistant 回复记录，等待用户终端读回；不能据此报告两个窗口均已恢复。

若窗口仍显示旧请求重试，先取消当前重试，再在原会话重发最后一条指令；无需删除历史或新建项目。若重发后仍超时，收集新的报错时间和对应请求日志，继续区分上游生成延迟与协议问题。不要用放宽权限或静默切换模型处置。

改动仅保存在本地仓库，未 push 或对外发布。
