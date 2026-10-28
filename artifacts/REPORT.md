# Independent Review: claude-provider-hub (clhub)

**Decision: FAIL。指定实机冒烟测试通过；安全、协议正确性、全新安装和“无封号风险”等整体声明未通过独立反例检查。Critic, Not Approver；Sound ≠ Permission to Ship。**

## 1. Verified baseline（已验证基线与环境事实）

### 审议身份、治理与独立性边界

本次为独立第二审议：没有参与本次实现，没有调用其他模型投票，没有读取前版报告的论证作为判定前提。收到的是待审文件、验收要求和实机环境。仓库原有 `artifacts/REPORT.md` 已原样保留为 [REPORT.prior.md](audit-20261028/REPORT.prior.md)，仅供追溯，不作为本次证明；README 引用的历史模型名称也不代表本次运行模型身份已获独立确认。

已完整读取 `/Users/huanghao/governance/constitutions/REX-PRODUCER-001.md` v1.0、`GOV-AI-001-independent-verification.md` v0.1 PILOT 和 `GOV-AI-002-skill-exec-contract.md`。加载标记：`REXPRODUCER-R1-21SEP2026`、`GOVAI001-R1-7F3C9A2D`；标记仅用于路由，不证明遵循效果。权威文件哈希见 [governance-baseline.json](audit-20261028/governance-baseline.json)。磁盘 `AGENTS.md` 仍使用 clagy 定位；本次以用户明确指定的六项 clhub 审计对象为范围。

**GOV-AI-001 流程缺口：未收到早于模型回答的人工预承诺，不能补造。** [precommitment.json](audit-20261028/precommitment.json) 是完成初步源码阅读后、实机请求前写下的 AI 审议工作假设，不是人工事前判断，也不是盲测。初判为 UNDETERMINED，最大不确定性为工具循环、鉴权/进程权限和条款边界；可证伪条件为反例检查推翻表面成功。本报告完成第二审议者的反驳与实测环节，不宣称整个 GOV-AI-001 人工预承诺及新会话最终裁决流程已闭环。

I0 = 同一对话自产解释；I1 = 对同一材料的独立分析；I2 = 原始文件、实际命令、外部权威文档和独立负向 fixture。下列判断优先使用 I2；模拟上游只证明转换器行为，不证明某家真实 API 的完整兼容性。没有用模型一致性做证据。

### 冻结对象与运行环境

项目根与初始 cwd：`/Users/huanghao/Developer/claude-provider-hub`，Git 仓库，初始工作树干净。HEAD：`71faeb23e03a9a841d1bfff478da5f9137b6f3a6`，提交时间 `2026-10-28T07:15:02+08:00`。macOS `26.6.2` / build `25G83`；`/usr/bin/python3` `3.9.6`；Claude Code `2.1.287`；`agy.real` `1.4.8`。

允许持久写入：`artifacts/`。用户指定实机调用会正常写入 provider Profile，并可能消耗已有服务额度，本次按明确授权执行；未读取/导出账号 token，未显示 API Key，未修改实现、注册表、README、真实安装链接，未 push/发布。边界检查使用临时 HOME、假 Claude/AGY 和本地内存上游；合成密钥统一为 `synthetic-audit-key`。

`clhub` 与 `clds` 均为指向本仓库 `clhub` 的真实符号链接；现有 `clcd` 是独立脚本，非本仓库交付物。`agy` 是本地 zsh 代理包装脚本，执行相邻 `agy.real`。`codesign -dv --verbose=4` 显示 Google LLC / `TeamIdentifier=EQHXZ8M8AV`，`codesign --verify --strict --verbose=2` exit 0。此结果证明当前 `agy.real` 磁盘签名检查通过，不证明包装进第三方 agent 获许可。原始输出见 [binary-integrity.json](audit-20261028/binary-integrity.json)。

实机开始前 `127.0.0.1:58488` 已有 Python 进程 PID `52660` 监听，启动于本地时间 `2026-10-28 07:14:20`，cwd 为本仓库；没有停掉或重启它。现有守护进程的内存代码版本没有源码哈希证明，因此实机结果限定为“当前已运行服务”。对磁盘源码的独立检查使用 fresh import 和独立临时实例，避免把旧 daemon 的 `/health version=2.0` 当成当前源码一致性证明。环境证据见 [environment-checks.json](audit-20261028/environment-checks.json)。

文件冻结 SHA-256：

| 文件 | SHA-256 |
|---|---|
| `clhub` | `be949633e7f8e09c762a8e7e55baef0ea6c26ba931e30e124ebbafa7e57d62a0` |
| `bridge.py` | `f2e51d1a0f5dee976bd793e73543f655efdcc9ba9218dd62a0fb60d5c6037f3f` |
| `providers.json` | `97b746df37345bd29584331c439f552c631bd10892794de92534db64134456bb` |
| `install.sh` | `628af2d5dbd846caea1ec996c357ee30ae86b7d4d8045cbeb971f6bdd53b6301` |
| `test_hub.py` | `ff45316df35f9f4de37bcccd2b6bde9ad5860863a87f9a9934c498f814baae89` |
| `README.md` | `68883e980166a9a8b1b6ffecdcc1315f7b4461fd1926e904966ae91ad82a86b5` |
| `.gitignore` | `6c4e0271b5510837d79db420f2a8e912480abeeac8fb58591309b48aa957a244` |
| `AGENTS.md` | `9e843f8d3c6ca67e762fa9a831091a3918708417d2c65021dc06978a961f687f` |

测试后八个文件内容哈希全部保持一致；没有修复被审实现。快照见 [baseline-before.json](audit-20261028/baseline-before.json) 与 [baseline-after.json](audit-20261028/baseline-after.json)。

### 强制命令与真实完整输出

以下六条命令均在项目根运行。命令、开始时间、超时、退出码和输出保存在 `required-1.json` 至 `required-6.json`；stdout/stderr 合并捕获，启用 `PYTHONUNBUFFERED=1`，没有改动业务参数。所有指定命令均完成，没有超时，没有因失败重试。原套件本身还执行一次 DeepSeek CLI 和 AGY SSE 请求，不能把它们算成另一批完整场景验证。

#### M1 `python3 test_hub.py`

开始 UTC：`2026-10-28T04:08:11.399685+00:00`；耗时 `20.559` 秒；exit `0`；timeout `False`。证据：[required-1.json](audit-20261028/required-1.json)。

```text
=== STARTING CLAUDE PROVIDER HUB INTEGRATION TEST SUITE ===

[1/7] Testing providers.json registry integrity...
  PASS: Registry contains all 10 required providers: ['agy', 'codex', 'deepseek', 'grok', 'zai', 'qwen', 'kimi', 'mimo', 'minimax', 'ollama']
[2/7] Testing local bridge /health endpoint...
  PASS: Health check OK {'status': 'clagy', 'version': '2.0', 'supported_providers': ['agy', 'codex', 'deepseek', 'grok', 'zai', 'qwen', 'kimi', 'mimo', 'minimax', 'ollama']}
[3/7] Testing local bridge /v1/messages/count_tokens...
  PASS: count_tokens OK {'input_tokens': 18}
[4/7] Testing AGY /v1/messages streaming...
  PASS: Streaming message events received: ['message_start', 'content_block_start', 'content_block_delta', 'content_block_stop', 'message_delta', 'message_stop']
[5/7] Testing 'clhub list' command...
  PASS: clhub list printed complete provider table successfully
[6/7] Testing 'clhub check' diagnostics...
  PASS: clhub check deepseek verified HTTP 200
[7/7] Testing live CLI round-trip with DeepSeek (clds)...
  PASS: Live Claude Code CLI execution with DeepSeek succeeded!

🎉 ALL 7/7 CLAUDE PROVIDER HUB INTEGRATION TESTS PASSED PERFECTLY!
```

#### M2 `clhub list`

开始 UTC：`2026-10-28T04:08:31.959424+00:00`；耗时 `0.07` 秒；exit `0`；timeout `False`。证据：[required-2.json](audit-20261028/required-2.json)。

```text

=== CLAUDE PROVIDER HUB (CLHUB) ===
ALIAS    ID         PROTOCOL       AUTH         DEFAULT MODEL            KEY STATUS
------------------------------------------------------------------------------------
clagy    agy        local-process  subscription gemini-3.8-flash-high    [SUBSCRIPTION/LOCAL]
clcd     codex      subscription   subscription gpt-6.1-sol              [SUBSCRIPTION/LOCAL]
clds     deepseek   anthropic      api          deepseek-chat            [ENV: $DEEPSEEK_API_KEY]
clgr     grok       openai-chat    api          grok-4.6                 [MISSING KEY]
clza     zai        anthropic      api          glm-5.3                  [MISSING KEY]
clqw     qwen       openai-chat    api          qwen3-max                [MISSING KEY]
clki     kimi       anthropic      api          kimi-k3                  [MISSING KEY]
clmi     mimo       openai-chat    api          mimo-v1                  [MISSING KEY]
clmm     minimax    anthropic      api          MiniMax-M3.1-Flash       [MISSING KEY]
clol     ollama     anthropic      local        qwen2.5-coder:32b        [SUBSCRIPTION/LOCAL]

Usage:
  clhub <provider> [claude args...]    # Run with specific provider
  <alias> [claude args...]             # Run directly via alias (e.g. clds, clcd, clqw, clagy)
  clhub key set <provider>             # Configure API key for provider
  clhub check <provider>               # Run connectivity probe on provider
```

#### M3 `clhub check agy`

开始 UTC：`2026-10-28T04:08:32.030306+00:00`；耗时 `0.113` 秒；exit `0`；timeout `False`。证据：[required-3.json](audit-20261028/required-3.json)。

```text
Checking provider 'agy'...
Provider: Google Antigravity (AGY) (agy)
Protocol: local-process, Auth: subscription, Default Model: gemini-3.8-flash-high
Testing local AGY bridge...
  [OK] Local bridge healthy: {'status': 'clagy', 'version': '2.0', 'supported_providers': ['agy', 'codex', 'deepseek', 'grok', 'zai', 'qwen', 'kimi', 'mimo', 'minimax', 'ollama']}
```

#### M4 `clhub check deepseek`

开始 UTC：`2026-10-28T04:08:32.143419+00:00`；耗时 `0.513` 秒；exit `0`；timeout `False`。证据：[required-4.json](audit-20261028/required-4.json)。

```text
Checking provider 'deepseek'...
Provider: DeepSeek (deepseek)
Protocol: anthropic, Auth: api, Default Model: deepseek-chat
Probing native Anthropic endpoint: https://api.deepseek.com/anthropic...
  [OK] HTTP Status: 200
```

#### M5 `clds -p 'Reply with CODEX_AUDIT_DEEPSEEK_OK'`

开始 UTC：`2026-10-28T04:08:32.657487+00:00`；耗时 `2.419` 秒；exit `0`；timeout `False`。证据：[required-5.json](audit-20261028/required-5.json)。

```text
[claude-code:unrecognized_model] {"model":"deepseek-chat","query_source":"sdk"}
CODEX_AUDIT_DEEPSEEK_OK
```

#### M6 `clhub agy -p 'Reply with CODEX_AUDIT_AGY_OK'`

开始 UTC：`2026-10-28T04:08:35.077376+00:00`；耗时 `15.809` 秒；exit `0`；timeout `False`。证据：[required-6.json](audit-20261028/required-6.json)。

```text
CODEX_AUDIT_AGY_OK
```

原套件的真实七项是：注册表、health、count_tokens、AGY SSE、list、check deepseek、DeepSeek CLI。其文件头的功能描述容易让人误以为还单独涵盖 AGY CLI；实际 AGY CLI 是本次 M6 额外完成。第 1 项只检查 required IDs 存在，没有完整 JSON schema、唯一性或字段类型验证。

### 宿主与 Profile 隔离证据

| 宿主 `~/.claude.json` | 测试前 | 测试后 |
|---|---|---|
| SHA-256 | `6b86d08ad52c3241e6c6386b5d25b0f2fb5af6e4eedca8f332b08e2a82ca7c34` | `6b86d08ad52c3241e6c6386b5d25b0f2fb5af6e4eedca8f332b08e2a82ca7c34` |
| 文件大小 bytes | `118709` | `118709` |
| mtime UTC | `2026-10-27T19:02:52.774993+00:00` | `2026-10-27T19:02:52.774993+00:00` |
| mtime_ns | `1793127772774993270` | `1793127772774993270` |
| mode | `0o600` | `0o600` |

**本次窗口内 hash、大小、mtime_ns 均相同。** 未查看宿主 JSON 字段内容，只计算文件指纹。此结果不能证明任何参数、用户配置、并发/崩溃情形下宿主文件永不变化。

| 实际目录 | 目录权限 | `.claude.json` 权限 | 安全白名单字段 / 覆盖 |
|---|---|---|---|
| `/Users/huanghao/.claude-agy` | `0o700` | `0o600` | onboarding=`True`；本审计 cwd trusted=`True`；已信任项目数 `3` |
| `/Users/huanghao/.claude-codex` | `0o700` | `0o600` | onboarding=`None`；本审计 cwd trusted=`None`；已信任项目数 `0` |
| `/Users/huanghao/.claude-deepseek` | `0o700` | `0o600` | onboarding=`True`；本审计 cwd trusted=`True`；已信任项目数 `3` |

真实 HOME 中 `~/.claude-grok`、`~/.claude-zai`、`~/.claude-qwen`、`~/.claude-kimi`、`~/.claude-mimo`、`~/.claude-minimax`、`~/.claude-ollama` 均不存在，未为了“全部通过”而创建。以上三项目录权限为 0700，配置为 0600；codex 仅做元数据检查，未实机调用。agy 与 deepseek 的独立配置发生正常写入；agy 的当前项目 Trust 从缺失变为 true。内部配置只提取 onboarding、Trust 布尔值与计数，不导出整个 Profile、历史会话或账号字段。没有检查所有 session/cache 子文件权限。

临时 HOME 的真实安装/启动 fixture 也验证了 `.claude-ollama` 0700 及自动 Trust 配置，但同时观察到静默权限绕过和不合理上下文参数，详见 O2/O13。配置目录分开不构成 OS 文件系统或 AGY 进程的沙箱。

### 密钥权限与忽略规则

真实 `~/.config/clhub/keys` 前后均为 **0700，空目录**。目录需要遍历权限，不能设成文件用的 0600。真实密钥文件权限结果为 **N/A（无文件）**，不是“所有现存 Key 都已通过”。DeepSeek 的 `list` 仅报告 `$DEEPSEEK_API_KEY` 存在，没有输出其值；启动器在进程内使用已配置凭证完成用户授权请求，审议者没有打开真实 Key 文件。

临时 HOME 中 `clhub key set deepseek` 的合成文件为 0600；旧目录迁移的合成 0644 文件仍保持 0644，证伪“所有 Key 文件都强制为 0600”的宽泛声明。详见 A13/A14。

`git check-ignore --no-index -v keys/fixture fixture.key .env .env.production` 的实际输出：

```text
.gitignore:37:keys/    keys/fixture
.gitignore:38:*.key   fixture.key
.gitignore:39:.env    .env
/Users/huanghao/.config/git/ignore:4:.env.*    .env.production
```

`git ls-files keys '*.key' .env '*.env'` 输出为空；只证明这些当前跟踪路径模式没有命中，未扫描全部 Git 历史，也不能证明任意文件中都没有秘密。禁用全局 ignore 后，`.env.production` 返回 exit 1、无输出；仓库规则本身缺少 `.env.*`。已有跟踪文件不会因 `.gitignore` 自动移除。

### 独立负向检查与复跑命令

```bash
python3 artifacts/audit-20261028/adversarial_checks.py
python3 artifacts/audit-20261028/supplemental_checks.py
```

以上脚本本次均实际运行。16 个主检查加 4 个补充检查全部完成；这是 **20 项检查，不是 20 个已证实漏洞**。A10 为安装成功的正向控制，A09 是估算器语义边界。结果见 [adversarial-results.json](audit-20261028/adversarial-results.json)、[supplemental-results.json](audit-20261028/supplemental-results.json)；脚本保留全部 fixture 输入。测试仅替换 AGY 可执行路径/上游应答和 HOME，未修改转换器或启动器的业务实现。临时守护进程、假进程和临时目录已清理；原有 PID 52660 保留。

关键观测：

| 检查 | 实际结果 |
|---|---|
| A01 | 无 Authorization/x-api-key，恶意 Host/Origin，text/plain JSON：HTTP 200，真实启动假 AGY，argv 含 --dangerously-skip-permissions，cwd 继承仓库。 |
| A02 | 假 AGY exit 42：下游仍 HTTP 200、空格文本、end_turn、message_stop。 |
| A03 | 假 AGY 先立即打印 FIRST 再 sleep 0.35s，首个文本 delta 到达 0.455s；文本在子进程退出后才被发送。 |
| A04 | /providers/deepseek/v1/messages 实际进入假 AGY；返回 FIXTURE_OK。 |
| A05 | assistant tool_use 被转换为空 content，tool_result 变普通 user 文本；max_tokens、temperature、stop_sequences、tool_choice 消失。 |
| A06 | 两个并行工具调用产生 start indices=[0,0]、stop indices=[0]；两份 arguments 混入 index 0。 |
| A07 | 上游 finish_reason=length 下游 stop_reason=end_turn。 |
| A08 | 仅在新 ~/.config/clhub/keys/grok 存合成 Key，bridge.get_provider_key 返回 None。 |
| A09 | 同一 messages 添加未识别的 400 字节 padding，input_tokens 从 13 变 118。 |
| A10 | 在临时 HOME 执行原 install.sh exit 0，建立全部预期链接；未覆盖真实安装。 |
| A11 | 假 claude 收到 --dangerously-skip-permissions；Ollama context=131072、compact=750000；cwd 和硬编码 /Users/huanghao 被信任。 |
| A12 | key set ../audit-outside-keys 在 keys 的父目录写入合成文件，exit 0。 |
| A13 | 新目录 Key 为 0600，但 check deepseek 报 Missing API key 且 exit 0。 |
| A14 | 旧 keys/qwen 的 0644 被迁移为新目录下的 0644。 |
| A15 | provider selector 中合成 Python 表达式在临时 HOME 创建 marker，exit 0。 |
| A16 | 全新 clcd 链接解析至 clhub；codex --version 3 秒内进入 3 次 shell、无输出，被审计超时终止。 |
| S01 | 将原 test_stream_message 指向 exit 42 假 AGY 的新 server，原测试仍输出 PASS。 |
| S02 | 裸 TCP listener 没有 bridge API，--status 仍 RUNNING/exit 0；--status 创建目录权限为 0755。 |
| S03 | 不同 --port 的两个真实 fixture daemon 共用 PID 文件；要求停止第一端口，实际杀掉第二实例（-15），第一仍运行。 |
| S04 | git -c core.excludesFile=/dev/null check-ignore --no-index -v .env.production：exit 1，无匹配。 |

### 当前官方条款与原生 API 路线

外部检索与打开日期：2026-10-28。仅采纳 Google、DeepSeek、阿里云与 Z.AI 原始页面；没有使用社区模型投票或搜索摘要替代权威条款。来源与判定边界如下：

| 来源 | 已核验内容与边界 |
|---|---|
| [Google Antigravity FAQ](https://antigravity.google/docs/faq/) | 明确点名 Claude Code 等第三方工具；FAQ 还直接说明 agy headless 用于直接脚本和 CI，消费方案不支持将 agy 包在第三方 coding agent/application 内。官方建议第三方 coding agent 使用 Gemini Enterprise 或 Google AI Studio API Key。 |
| [Google Antigravity Additional Terms](https://antigravity.google/terms) | 第 6 条将第三方软件访问服务列为违约，并列明 Antigravity / Gemini CLI 服务账号暂停或终止的后果；开头也明确列出符合条件的 Enterprise、Workspace/Cloud 合同例外，应依实际合同确认。没有“官方二进制 stdio 包装即豁免”的条款。 |
| [Google AI Developers Forum，2026-03-12 的 ToS Ban 更新帖](https://discuss.ai.google.dev/t/update-on-antigravity-tos-ban/131424) | 页面记录第三方工具相关限制及恢复/再违规处理说明，作为执行案例的补充。范围是相关服务访问，不能据此推导 Gmail、Drive 等整个 Google 账号一定被封，也不能算出本次请求被封概率。 |
| [DeepSeek Anthropic API](https://api-docs.deepseek.com/guides/anthropic_api/) 与 [Claude Code 接入指南](https://api-docs.deepseek.com/quick_start/agent_integrations/claude_code/) | 官方公开提供 Anthropic endpoint 和 Claude Code 的 API Key 接法。兼容文档对部分字段标注忽略或限制；文档当前推荐的模型名称也与本仓库默认 deepseek-chat 不同，本次旧名称仍实测成功，不能反向宣称旧名称必然失效。 |
| [阿里云 Claude Code](https://help.aliyun.com/zh/model-studio/claude-code)、[Coding Plan FAQ](https://help.aliyun.com/zh/model-studio/coding-plan-faq) 与 [Z.AI Claude Code](https://docs.z.ai/devpack/tool/claude) | 官方提供 Claude Code 配置；凭证、地域、按量 API/Coding Plan/Token Plan 的 endpoint 与用途条件需匹配。Coding Plan 的 Key 不是任意后台自动化许可。此次没有调用这些真实账号或证明其具体套餐权益。 |

事实：官方 API Key 是文档指定的接入渠道，AGY 的消费登录包装路线存在明确不同的合同约束。推断：优先使用供应商公开支持的 API 接法能避免这里已查明的消费登录包装冲突；**并不等于拿到 API Key 就自动满足全部法律、数据处理、地域、套餐用途或 Anthropic 客户端要求**。本次没有读取实际 Google 账号合同，不能认定用户必然属于消费方案或已有 Enterprise 豁免；也不作一般法律合法性背书。仅凭“没有提取 OAuth”不能推出“没有封号风险”。

### REX-PRODUCER-001 的适用核对

这是制作工具基础设施，P1 的行业排序、P2 的“学校教育 100% 跟不上 AI”按作者立场保留；源码/README 没有相关教育排序的反向事实主张。P2/P4 的具体支撑是让人用已有模型资源进行代码制作、执行与反馈，本次两次文本应答仅证明接入可达，不证明学习效应。P3：本对象不是书籍/课程，不签发学习四维颠覆结论；若用于教育产品需另交四维证据。P5：用户给出六个审计对象、明确 canary 和验收标准，本次独立 fixture 给出可修正反馈；自动 Trust/权限绕过削弱人的可见监督，不能因“制作效率”自行降格。未宣称学习效果或整体宪法遵循效果已获实证。

## 2. Claims under review（主张清单）

状态针对明确范围；“有反例”可裁决普遍性主张为 FALSE，“尚未全测”保留 UNPROVEN。每项均注明 Evidence、独立性与状态。

### 基础与实机（C1–C5）

| Claim | Evidence | Independence level | Status |
|---|---|---|---|
| C1 注册表列出 10 个指定 provider，列表入口能运行 | providers.json；M1 第 1/5 项、M2 | I2 | VERIFIED（条目存在与列表输出；不是 10 家全场景可用） |
| C2 原 7 项测试在本机通过 | M1 完整输出、exit 0 | I2 | VERIFIED（仅这 7 个断言） |
| C3 指定 DeepSeek 和 AGY CLI 能返回目标文本 | M5/M6，分别返回 CODEX_AUDIT_DEEPSEEK_OK / CODEX_AUDIT_AGY_OK，exit 0 | I2 | VERIFIED（文本冒烟；无完整工具循环、计费/模型身份鉴定） |
| C4 本次测试没有改变宿主 ~/.claude.json，已存在 Profile 权限正确 | 前后 hash/size/mtime_ns；三项目录 0700、配置 0600 | I2 | VERIFIED（限定本次窗口和已存在文件） |
| C5 当前 agy.real 的 Google 签名有效，网关用 stdio 启动进程 | codesign 两条实测；bridge.py:539–559；A01 子进程 argv | I2 | VERIFIED（磁盘二进制与进程方式；不是第三方使用授权） |

### 隔离、密钥与权限（C6–C10）

| Claim | Evidence | Independence level | Status |
|---|---|---|---|
| C6 README 的“宿主永不被改/Complete Profile Isolation”覆盖任意情形 | 本次指纹相同；A01 继承 cwd；缺少并发、崩溃、配置覆盖验证 | I2 观测 / I1 泛化分析 | UNPROVEN（配置分目录已证实，OS 隔离不成立） |
| C7 所有 Key 文件均强制 0600 且零泄漏/绝不提交 | 真实 keys 空；A13 新写 0600，A14 迁移保留 0644；历史/所有数据流未查完 | I2 | FALSE（全路径强制 0600）；UNPROVEN（零泄漏的绝对保证） |
| C8 新 keys 路径在 set/list/check/bridge 中一致 | A08/A13；clhub:130、bridge.py:73 仍取旧 clagy 路径 | I2 | FALSE |
| C9 Trust 自动放行仅消除确认框，不影响工具权限边界 | A11 实际 argv，clhub:321/332/344；A01 的 AGY argv | I2 | FALSE（实际还有强制 skip-permissions；这也是对当前安全边界的审议命题，并非 README 逐字承诺） |
| C10 loopback 和固定 local-auth 足以阻止未授权调用 | A01：无认证、不可信 Host/Origin 仍启动进程；原 M1 AGY SSE 也未发 auth | I2 | FALSE（本地攻击面；不宣称公网可达或浏览器完整攻击链已完成） |

### 协议与安装（C11–C15）

| Claim | Evidence | Independence level | Status |
|---|---|---|---|
| C11 OpenAI Chat 适配器可忠实承载 coding-agent 工具循环与控制参数 | A05 tool history/control 丢失；A06 索引冲突；A07 截断被当正常结束 | I2 | FALSE |
| C12 AGY 是逐文本增量流式，失败会如实传递 | A02 exit 42 被报 end_turn；A03 首文本等到退出 | I2 | FALSE（SSE 容器存在不等于实时文本流） |
| C13 安装后 codex 别名在全新机器可用 | A10 全新安装；A16 自递归；当前机器有另一个既存 clcd | I2 | FALSE（全新安装）；本机既存 clcd 完整行为 UNPROVEN |
| C14 daemon status/stop 识别目标实例 | S02 裸 TCP 即 RUNNING；S03 停错端口实例 | I2 | FALSE |
| C15 原套件可以识别 AGY 实际失败并证明“全部兼容” | S01 假进程 exit 42 原测试仍 PASS；源码没有 OpenAI Chat 工具循环测试 | I2 | FALSE |

### 模型、估算与合规（C16–C20）

| Claim | Evidence | Independence level | Status |
|---|---|---|---|
| C16 所有表中模型、上下文值、套餐权益与完整 tool-use 均获验证 | 两家文本冒烟，其他无真实凭证测试；A11 compact 超 context；供应商兼容文档有限制 | I2 观测 / I1 范围分析 | UNPROVEN（全部支持）；FALSE（上下文参数始终自洽） |
| C17 本地 token 结果等同供应商 tokenizer/可精确用于额度 | bridge.py:274–284 按 HTTP 字节/4；A09 13→118 | I2 | FALSE（精确性命题）；VERIFIED（粗估功能存在，README 未明确承诺精确） |
| C18 官方 binary/stdin/stdout 使第三方 agent 包装“no account ban risk” | Google FAQ headless 专条与 Terms 第 6 条；consumer/enterprise 区分 | I2 | FALSE（绝对风险豁免）；具体用户适用合同 UNPROVEN |
| C19 原生 API Key 是供应商文档支持的 Claude Code 接法，优先于消费登录包装 | DeepSeek、阿里云、Z.AI 官方指南 | I2 | VERIFIED（文档支持）；INFERRED（本项目整改路线优先级），不代表普遍法律合规已判定 |
| C20 README 的零延迟、全模型支持、历史审计背书能作为当前安全证明 | M5/M6 有真实耗时；未测全部模型；README 自述不构成本次独立证据 | I2 运行输出 / I0 自述 / I1 审查 | FALSE（字面零延迟）；UNPROVEN（广泛支持与历史审计身份/范围），应改为可核验的有限声明 |

## 3. Objections（反对意见与裁决检查）

以下每条均给出双向预期、实际结果与影响。安全严重度按本地开发机威胁模型衡量，不将“同一 UID CLI 输入可执行代码”夸张为远程提权。

### O1 — CRITICAL：未鉴权的本地进程/agent 能力入口

**Target claim:** C10/C6，bridge.py:271–320、539–559，clhub:315。

**Why material:** 任何能连到 loopback 的进程可提交 prompt、消耗服务额度，并让 daemon 以其用户身份启动开启权限绕过的 AGY。固定字符串 `clhub-local-auth` 未被验证，不能算本地鉴权；stdio 不削弱子进程本身的 agent 能力。

**Check to run:** A01 在 fresh-import HTTP server 发无认证 text/plain JSON，携带不可信 Host/Origin，以假 AGY 记录 argv/cwd；结合 M1 的无 auth SSE 请求及原始 Popen 代码。没有让真实模型访问任何私密文件或执行任意用户命令。

**Expected discriminating result:** 若存在问题，HTTP 200 且假 AGY 运行；若已防护，401/403 且无子进程。

**Actual result:** A01 HTTP 200、FIXTURE_OK，子进程 argv 含 `--dangerously-skip-permissions`、cwd 为真实仓库。没有 Authorization 或 x-api-key。Host/Origin 未被拒绝。

**Impact:** 安全边界阻断。需独立本地随机凭证及严格校验、来源/Host 防护、能力限制；上游 API Key 不能充当网关的本地访问控制。已证明本地可调用；未证明浏览器跨源/Private Network Access 限制可被穿透，也未证明远程 OS 代码执行。

### O2 — HIGH：Trust 初始化附带强制权限绕过且扩大信任面

**Target claim:** C9/C6，clhub:263–275、321/332/344。

**Why material:** onboarding/项目信任与每次工具权限是不同边界；每种执行路线都默认跳过权限确认，还无条件信任硬编码 `/Users/huanghao`。Profile 隔离不能替代用户对任务动作的授权。

**Check to run:** A11 在临时 HOME 启动原 launcher，以假 claude 捕获 argv 与独立 `.claude.json`。

**Expected discriminating result:** 问题存在时出现 skip-permissions 且未由调用参数显式选择；否则保留默认权限机制并只信任明确目标。

**Actual result:** 仅传 `ollama -p fixture`，假 Claude 收到 `--dangerously-skip-permissions`，并写入 cwd 和 `/Users/huanghao` 的 Trust=true；真实 agy 启动也新增当前 cwd 的 Trust。

**Impact:** 必须把权限绕过变成显式 opt-in、限定信任目标并可审阅；本次用户授权测试不等于授权把这种默认行为推广给所有任务。

### O3 — HIGH：OpenAI Chat 输入丢失工具历史及调用控制

**Target claim:** C11，bridge.py:159–206。

**Why material:** 工具定义存在不代表循环保真；assistant tool_use 消失、tool_result 不再关联 tool_call_id，下一轮可能无法继续。丢弃 max_tokens/stop/tool_choice 也破坏调用方限制。

**Check to run:** A05 使用一对匹配的 assistant tool_use 与 user tool_result，并携带 max_tokens、temperature、stop_sequences、tool_choice，调用原转换函数。

**Expected discriminating result:** 若有问题，字段消失或工具结果变成普通 user 文本；否则正确生成 assistant.tool_calls 与 role=tool/tool_call_id，并映射控制项或明确拒绝不支持项。

**Actual result:** assistant 内容为空，tool_result 被拼成普通文本；四个控制字段全部消失。定义 tools 的代码不能补回历史关联。图片/其他块也无明确拒绝分支，静态可见会被忽略；本次未以真实图片上游复测。

**Impact:** 阻断“完整 coding-agent 适配器”判断。应以完整双轮工具循环、unsupported 明确失败和参数映射验证整改，不能只做字符串存在测试。

### O4 — HIGH：SSE 并行工具索引损坏，终止原因不保真

**Target claim:** C11，bridge.py:441–480、489。

**Why material:** Claude 按 content block index 组装工具参数；把多个工具合到同一索引会混合参数、导致错误调用。把长度截断当 end_turn 隐藏了输出不完整。

**Check to run:** A06 向原 handle_openai_chat 注入两个并行 tool_call 的分片；A07 注入 finish_reason=length，读取真实 HTTP SSE。

**Expected discriminating result:** 有问题则重复 start index/缺少独立 stop，length→end_turn；无问题则每工具独立索引且 max_tokens/截断被如实表达。

**Actual result:** A06 start=[0,0]，stop=[0]，两套 arguments 写入同一 index；A07 length→end_turn。工具输出 token 数还只依据 accumulated text，未计工具参数，这是静态可见的用量局限。

**Impact:** 阻断适配器可靠性。应按 upstream tool index 建状态机，保真结束原因、错误与用量；真实 Qwen/Grok/MiMo 完整工具循环仍待验证。

### O5 — HIGH：AGY 失败被包装成成功，原套件确有假阳性

**Target claim:** C12/C15/C2 的泛化，bridge.py:591–667、test_hub.py:73–95。

**Why material:** AGY 退出失败、没有有效结果仍会生成空格文本和正常结束。套件只检查事件名称，无法判定执行成功，7/7 可能掩盖核心链路失败。

**Check to run:** A02 用 exit 42 假 AGY 请求 SSE；S01 将原 test_stream_message 指向同样故障的新实例，执行原断言。

**Expected discriminating result:** 问题存在时原测试 PASS、服务给 end_turn；否则返回结构化失败且原测试真实变红。

**Actual result:** A02 HTTP 200、text=' '、end_turn、message_stop；S01 原测试仍 PASS。真实 M6 返回标记可独立证明本次 AGY 文本调用成功，但无法挽救该测试的故障识别能力。

**Impact:** 阻断把 7/7 当作健全证明。需检查 returncode、result/error、预期文本与 SSE 语义，补失败路径回归，保持“失败实现必定红”的验收标准。

### O6 — MEDIUM：AGY 的 SSE 只在进程完成后发送文本

**Target claim:** C12，bridge.py:591–634。

**Why material:** 请求可能先收到 message_start，但用户文本没有实时到达；长期任务的首字延迟和连接存活与“流式适配”期待不同。

**Check to run:** A03 假 AGY 立即输出 step_update.text_delta='FIRST'，sleep 0.35s 后给 result。

**Expected discriminating result:** 若缓冲，首个文本 delta ≥0.35s 且只见最终结果；若增量流，FIRST 应在 sleep 完成前可读到。

**Actual result:** 首文本 0.455s；源码读取全量 stdout、wait 后才发 content block。这个检查证明缓冲行为，不是实际模型性能基准。

**Impact:** 修正文档或实现实时增量；工具标签解析也需处理分片。不能把 SSE 传输封装等同文本实时流。

### O7 — HIGH：全新安装的 Codex 路线自递归

**Target claim:** C13，install.sh:27–32、clhub:199/307–309。

**Why material:** 本机已有独立 clcd 掩盖了新用户路径；新安装只建指向 clhub 的 clcd，而 launcher 又 exec clcd。

**Check to run:** A10 在空临时 HOME 运行原 install.sh；A16 用 BASH_ENV 记录入口次数，运行安装后的 `clhub codex --version`，3 秒超时保护。

**Expected discriminating result:** 有问题则重复进入 shell、没有版本输出；无问题则调用真正 Codex bridge 或明确报依赖缺失并退出。

**Actual result:** clcd realpath=本仓库 clhub；3 秒进入 3 次 shell，无输出，超时后终止整个 fixture 进程组。当前真实 HOME 的既存 clcd 未被替换，也未做其端到端审核。

**Impact:** 阻断“全新安装全 provider 可用”。应显式依赖真实 bridge，禁止自解析循环；不应把本机外部脚本能力写成此仓库自带能力。

### O8 — HIGH：Key 路径分裂，diagnostic 失败仍 exit 0

**Target claim:** C8、C15，clhub:17/130/158–165/285、bridge.py:73。

**Why material:** set/list/run 使用新 clhub 路径，check 与 bridge 的文件 fallback 仍读 clagy 路径。已有 env Key 使本机检查通过，不能覆盖新用户仅存文件 Key 的情形。诊断返回 0 容易让脚本误判。

**Check to run:** A08 在新路径存合成 grok Key、清空相关 env，调用原 resolver；A13 新路径存 deepseek Key 后运行原 check。

**Expected discriminating result:** 有问题则 bridge 返回 None、check missing key/exit 0；无问题则使用新 Key，并在认证/网络失败时返回非零。

**Actual result:** 两个问题均复现。openai launcher 通常会将它已解析的 Key 传给网关，因此不能据 A08 宣称正常 launcher 的 OpenAI 路线必然失败；坏的是独立 daemon 的 fallback/一致性。真实 M4 用 env Key 得到 HTTP 200。

**Impact:** 统一 resolver 与状态码；用 env、new file、legacy file、缺失/无效四类输入检验。`clhub check agy` 本身只查 health，不能代表 AGY 上游调用或额度可用。

### O9 — MEDIUM：Key 文件权限保证不完整且允许越出目录

**Target claim:** C7，clhub:19–23、86–99。

**Why material:** 迁移没有重新约束文件权限；provider 名直接拼入路径，不经 registry/路径约束，可覆盖 keys 外的用户可写文件。此路径为本地 CLI 输入，不是已证明的远程攻击。

**Check to run:** A14 从临时旧目录迁移 0644 合成文件；A12 `key set ../audit-outside-keys` 写入合成 Key；S04 检验忽略规则可移植性。

**Expected discriminating result:** 有问题则新文件仍 0644、keys 外文件出现；无问题则权限为 0600、路径越界被拒绝且不写文件。

**Actual result:** 0644 被保留；父目录合成文件被创建，exit 0；`.env.*` 依赖本机全局 ignore。对 symlink、原子写与写入/chmod 间隙的完整攻击测试未执行，不将其推断当已复现。

**Impact:** 验证 provider ID、拒绝越界和符号链接，先以私有权限创建并原子替换，迁移后校验 owner/mode；仓库补齐敏感变体忽略规则。当前真实 keys 空目录不能支持“零泄漏”结论。

### O10 — CRITICAL：README 的“无封号风险”被官方原文直接否定

**Target claim:** C18，README Overview 第 1 条及整体“避免封禁”叙事。

**Why material:** 用户可能依据错误安全承诺，把第三方 agent 长期绑定消费订阅。争议触及账号服务使用红线，必须由权威原文裁决，不能用另一个模型或 binary 签名“折中”。

**Check to run:** 打开当前 Google FAQ 的第三方工具及 headless 专条、Additional Terms 第 6 条及 Enterprise 例外，并对照桥接真实 argv/用途。

**Expected discriminating result:** 若 objection 成立，官方明确覆盖第三方 agent/headless 包装并保留账号限制后果；若不成立，应存在适用于此模式与实际合同的明确许可/豁免，而不仅是 CLI 可 headless。

**Actual result:** FAQ 直接覆盖 agy 包入第三方 coding agent，消费方案不支持；Terms 保留 Antigravity/Gemini CLI 账号暂停或终止后果。未找到“stdio + 官方二进制即豁免”。实际账号合同类型未读取，Enterprise 例外未验证。

**Impact:** 绝对“no account ban risk”判 FALSE，应撤回。具体合同适用为 UNPROVEN，不能断言用户一定已违约，也不能称整个 Google 账号一定被封。后续消费包装调用应停止推广，改评官方 API Key/适用 Enterprise 合同路线；本次按用户明确要求已完成一次指定 canary，不再追加 AGY 真实调用。

### O11 — HIGH：daemon 身份、PID 与端口生命周期失配

**Target claim:** C14、C10，clhub:28–40、bridge.py:737–779。

**Why material:** 任意 TCP listener 会被当作 bridge，随后客户端可能向该端口发送 prompt 或上游 Key；固定 PID 文件不区分端口，stop 还可能杀掉非目标/重用 PID。实际 Key 被冒领没有在本机执行。

**Check to run:** S02 裸 TCP socket 上执行 `bridge.py --status --port <port>`；S03 同一临时 HOME 启动两个不同端口的原 bridge，再执行 `--stop --port <first>`。

**Expected discriminating result:** 有问题则裸 listener 报 RUNNING、停第一端口杀第二实例；无问题则校验服务/进程身份且 stop 只作用指定实例。

**Actual result:** S02 RUNNING/exit 0，且状态查询新建目录为 0755；S03 第一实例 PID 36765 仍运行、第二 PID 36859 收 SIGTERM(-15)。测试后均已清理。`--daemon` 仅声明但无实际分支，后台由 launcher/nohup 完成，不能把该 flag 当已实现完整 daemon 管理。

**Impact:** 阻断安全且可预测的 daemon 管理声明。需按实例/端口管理状态、锁与身份验证，确保停止目标身份/所有者，并保护日志/状态目录；禁止拿 nc 成功当就绪。

### O12 — MEDIUM：网关对非 openai-chat 的注册 provider 静默回落 AGY

**Target claim:** C1/C11、架构路由声明，bridge.py:314–320。

**Why material:** `/providers/deepseek/v1/messages` 等看似明确指定供应商的请求会进入 AGY，可能改变数据去向和额度来源。正常 native launcher 绕过本地桥，本次没有观察其错误路由。

**Check to run:** A04 向 fresh server 的 deepseek path 提交合成请求，AGY 仅用假进程。

**Expected discriminating result:** 有问题则 AGY fixture 被启动并返回其标记；无问题则正确转发或明确拒绝不支持该网关协议。

**Actual result:** HTTP 200、FIXTURE_OK，实际走假 AGY。native/codex 等除 openai-chat 外均落入该 else 分支，是源码范围证据。

**Impact:** 不支持的 route 应 fail closed；网关 provider 广告、health/models 与真实路由范围应一致。

### O13 — MEDIUM：估算与压缩上下文缺少边界校验

**Target claim:** C16/C17，bridge.py:274–284、clhub:301–302、providers.json。

**Why material:** token endpoint 按整个 HTTP body bytes/4，而不是模型 tokenizer；固定 750000 压缩阈值高于 Ollama 注册的 131072 上下文，无法据此防止实际服务拒绝/截断。大多数注册模型统一写 1M 没有逐型号证据。

**Check to run:** A09 相同 messages 加无关 padding；A11 原 launcher 传给假 claude 的 context/compact 参数比较。

**Expected discriminating result:** 有问题则无关 padding 改变估算且 compact>context；无问题则过滤无语义字段、估算明确标示且参数不越界。

**Actual result:** token 13→118；131072 context 对应 750000 compact。估算本身作为明示粗估可以接受；问题是不能将其升级为精确 tokenizer/真实额度证明。Claude 是否实际消费这些 env 以及长上下文后果本次未测。

**Impact:** 对每个模型记录可信能力来源、压缩阈值随 context 派生且不超界；usage 区分真实值与估计值，不以环境变量设置成功证明 1M 生效。

### O14 — MEDIUM：provider selector 被拼接为 Python 源码

**Target claim:** 安全输入处理边界，clhub:219、233–240。

**Why material:** 任意 `clhub run <provider>` 字符串进入 `python3 -c` 单引号表达式。本地同一用户已能运行代码，因此这不是独立提权；被外层工具/任务把不可信 provider 参数转交时才成为明显注入边界。

**Check to run:** A15 在临时 HOME 使用合成 selector 表达式，仅创建临时 marker，claude 用假可执行程序。

**Expected discriminating result:** 存在注入则 marker 出现；不存在则被当普通未知 ID 拒绝且无文件写入。

**Actual result:** marker 出现，exit 0。输入与脚本保留于可复跑 fixture，不包含真实路径秘密或服务凭证。

**Impact:** ID/路径通过 argv/JSON 传入，不插值生成 Python 源码；本项目其他 profile/path 插值同类模式也需一起审查，不能只修单个测试值。

### O15 — MEDIUM / 尚未实测：资源与失败恢复没有明确约束

**Target claim:** daemon/bridge 的长期稳健性，bridge.py:208–210、274–292、551–609、677–692。

**Why material:** 静态可见请求长度无限制、读取无连接 deadline、线程无并发上限；AGY stderr=PIPE 未排空、wait 无 timeout，连接断开无显式进程组清理，可能阻塞或残留。这些是待裁决的行为假说，不能仅靠源码直接写成“已发生 DoS”。

**Check to run:** 在隔离实例用写满 stderr 的假 AGY、挂起进程、客户端断连及有限并发注入，测 deadline、存活进程、线程数和清理；不向真实 daemon 发压力请求。

**Expected discriminating result:** 若问题成立，超时后假进程/线程仍存活或队列不受限；若不成立，配置的期限内有结构化失败、数量上限与完整清理。

**Actual result:** **NOT_RUN（动态故障恢复/负载检查）**；静态 I1 疑点已定位。本次已经有其他 I2 阻断项，不扩大到真实服务压力测试。

**Impact:** 长期运行健全性保持 UNPROVEN；不能把短文本通过或本次 fixture 自动清理当成产品本身恢复机制已验证。

## 4. Unresolved uncertainty（未解决的不确定性）

### 运行与安全

1. 现有 PID 52660 内存版本与磁盘源码的一致性没有可验证代码标识；fresh-import 检查只裁决磁盘源码。本次实机成功仍是真实结果。
2. 真实 coding-agent 多轮工具调用、文件编辑及回滚未执行；未测账号、会话/缓存子文件、MCP、skills/hooks 隔离和所有参数覆盖组合。
3. 浏览器跨源、DNS rebinding、PNA/CORS 的完整攻击链 **NOT_RUN**；A01 只证明服务器未作 Host/Origin/auth 拒绝，不能直接等同远程利用成功。
4. O15 的进程 stderr 填满、断连清理、并发洪峰、重启竞态、磁盘故障和长期行为 **NOT_RUN**。暂不授予稳健性结论。
5. 未扫描所有 Git 历史/任意文件秘密，没有抓包或端到端泄漏监测；“无任何泄漏/从不提交”保持 UNPROVEN，不以无匹配替代证明。

### 提供商、条款与审议流程

1. Grok、Qwen、Z.AI、Kimi、MiMo、MiniMax、Ollama 的真实可达性、完整模型表和套餐额度 **NOT_RUN**；真实 Codex 既有脚本不在完整审核范围。不能为缺 Key 的项目补造结果。
2. provider 模型名可能为滚动别名；两个 canary 不鉴定实际权重、后台映射、价格、billing 或 1M 上下文。DeepSeek `unrecognized_model` 是兼容性警告，不能单独作为失败或模型无效的证据。
3. 实际 Google 账号是 consumer 还是适用 Enterprise/Workspace 合同未知，未读取登录凭证；具体合同豁免需用户/合同原文提供 I2 证据。没有计算封禁概率、判定刑事违法或全 Google 账号风险。
4. 官方 API Key 支持接入不等于项目所有用法均合规；套餐地域、用途限制、客户端条款、数据来源/权利仍需针对实际使用核验。
5. 人工预承诺缺失；最终 owner/new-session 裁决未执行。审议者无权将报告变成发布、权限扩张或永久规则；不能声称 GOV-AI-001 全闭环已完成。

## 5. Decision（审议结论）

**FAIL — 对当前六项 artifact 的整体安全、可靠性和公开声明作不通过判定。Critic, Not Approver；Sound ≠ Permission to Ship。**

I2 阻断依据独立于 README 的自述：A01 的未鉴权启动、A05/A06 的工具协议损坏、A02/S01 的真实假阳性、A16 的全新安装递归，以及 Google FAQ/Terms 对“无封号风险”的直接反证。任一项都不能由 7/7 或模型同意抵消。

已验证的正向结果保留：全部指定命令完成；原套件 7/7；DeepSeek/AGY 两条文本 canary 成功；宿主 hash/size/mtime 相同；当前三个 Profile 权限正确；当前 agy.real 签名检查通过。这些事实只支持其受限范围，不构成发布许可。

结论置信依据是可复跑 I2 检查，不是数值化模型自评。若后续修复使同一反例不再触发、正向控制仍通过，技术 FAIL 可以被新证据推翻；实际合同明确允许某一路线，可改变该路线适用性判断，但不会自动修复协议和安全缺陷。

## 6. Minimal next action（最小整改或后续行动）

1. **先处理安全默认值与错误承诺：** 对本地消息入口加独立鉴权及能力约束，移除默认权限绕过/硬编码广泛 Trust，按实际账户合同撤回“no account ban risk”。本报告仅提出整改，未修改 daemon/配置或代停用户现有服务。
2. **修复主要运行路径：** Codex 缺真实 bridge 时明确失败、杜绝自递归；统一 Key 路径和诊断 exit code，约束 provider/path 输入、迁移权限与私有创建。
3. **补齐协议与故障语义：** 工具历史/控制参数/并行 SSE index/finish_reason，AGY returncode/error、真实文本增量；不支持的 route/内容明确拒绝。按同类模式一起排查，保留负向 fixture。
4. **以实际行为复核：** 把 S01、A01、A05/A06、A16、A13、S03 转成“修复前稳定红、修复后绿”的独立回归；检查 O15 隔离故障路径，按需追加获授权的提供商真实工具循环。禁止仅检查源码字符串。
5. **最后收紧文档和裁决：** 模型表逐项记录来源/日期/实测状态；将精确 token、全面安全和历史模型背书改成有范围证据的声明。由 owner 提供人工预承诺和合同证据后在新会话裁决；GitHub 留存/push 需先展示本地结果并取得授权。本次未 push。

## 7. Stop condition（停止条件）

1. 未鉴权可启动进程、错误被报成功、工具循环损坏或全新安装递归任一仍存在，停止将整体标成安全/可靠/已验证，不以添加解释或模型复议提升状态。
2. 消费 AGY 包装缺少明确适用许可时，不再追加该路径的真实推广测试或作无风险承诺；出现官方拒绝、资格/条款错误即停止，不换账号、代理或工具绕过。实际 Enterprise 例外必须由对应合同与适用关系证明。
3. 出现 token/Key 内容、意外项目读写、宿主指纹变化或越出授权副作用时，停止相应执行，保存最小脱敏证据并交用户处理；不得把自动 Trust 当新授权。
4. 权威治理文件/条款无法取得、关键证据失真、实现版本漂移或缺少恢复边界时，暂停相应高影响裁决。已通过检查不无故重跑；只在新改动/新失败/未解决疑点需要时追加。
5. 本次审计在报告和证据包完成后停止：不修改实现、不后台巡检、不安装/发布、不写长期记忆。整改后须 fresh baseline，以相同反例能否翻转重新裁决。

## 8. 中文执行摘要（实机验证结果汇总）

**结论：FAIL。能完成两次文本调用，不能据此认定整个 clhub 安全、协议完整或服务条款无风险。**

| 项目 | 本次实际结果 |
|---|---|
| `python3 test_hub.py` | exit 0，真实输出 7/7；独立注入 exit 42 后原 AGY 测试仍 PASS，存在假阳性 |
| `clhub list` / `check agy` / `check deepseek` | 均 exit 0；列表正常、AGY health 正常、DeepSeek HTTP 200；不是各家额度/工具能力验证 |
| `clds -p "Reply with CODEX_AUDIT_DEEPSEEK_OK"` | 返回目标标记，exit 0；保留 unrecognized_model 警告 |
| `clhub agy -p "Reply with CODEX_AUDIT_AGY_OK"` | 返回目标标记，exit 0；成功不形成消费订阅包装的合规豁免 |
| Profile/宿主 | 宿主 SHA-256、118709 bytes、mtime_ns 前后相同；现有三个 Profile=0700、配置=0600；其余七个真实目录未创建/未验证 |
| Key/安全 | 真实 keys=0700 且为空，真实文件权限 N/A；独立检查复现未鉴权子进程、Key 路径分裂、迁移保留 0644、越目录写入 |
| 协议/安装/进程 | 复现工具历史/参数丢失、并行 SSE 索引混用、AGY 假成功、Codex 全新安装自递归、daemon 状态/停止对象失配 |
| 条款 | Google FAQ 明确区分直接 headless 与第三方 agent 包装；Terms 保留相关服务账号限制风险及 Enterprise 例外；“无封号风险”为错误绝对承诺 |

本次只新增审计证据并替换本报告，被审源码哈希未变。最小下一步是先修复本地鉴权/权限默认值、错误承诺与上述可复现缺陷，再用保留的反例复核；发布与最终批准仍由人决定。
