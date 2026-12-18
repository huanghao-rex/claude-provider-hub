# claude-provider-hub (`clhub`) · L1 项目地图

遵循 `/Users/huanghao/governance/constitutions/REX-PRODUCER-001.md` 与 `/Users/huanghao/governance/policies/GOV-AI-001-independent-verification.md`。

- **定位**：面向 Claude Code CLI 的零依赖、本地优先多 Provider 启动器与协议桥（Python 3.8+ stdlib + Shell）。
- **版本与兼容真源**：`VERSION`、`compatibility.json`、`providers.json`。

## 不可自动化替代的边界

- 入口：`clhub`（多 Provider 启动器，含 `clagy` 等别名）+ `bridge.py`（本地回环 `127.0.0.1:58488`）。
- 严禁读取、保存或外发 Google / Claude 账号私有 token 或凭据；配置隔离至对应 `~/.claude-*` profile，严禁触碰宿主 `~/.claude.json`（静态边界由 `test_governance_boundaries.py` 执法）。

## 源码与目录拓扑

| 路径 | 职责边界 | 核心文件 |
|---|---|---|
| 根目录启动与运维 | CLI 入口、安装卸载、统一诊断、自升级、配置快照回滚、白名单发版打包、只读 Sidecar 服务、模型与 Profile 同步、状态栏 | `clhub`（`clagy -> clhub`）、`install.sh`、`uninstall.sh`、`doctor.py`、`upgrade.py`、`config_snapshot.py`、`package_release.py`、`sidecar_server.py`、`model_sync.py`、`profile_sync.py`、`clhub-statusline.sh`、`agy-account-statusline.sh` |
| `bridge.py` + `clhub_bridge/` | 本地回环协议桥与核心模块：AGY 多账号/轮换/额度探针、多协议入口（Anthropic/OpenAI Chat/Responses）、用量与成本账本、预算护栏、主动告警、只读 Web 看板、自定义站点/协议覆盖、编排器导出、零 Token 探活、自定义单价、熔断器与跨 Provider 回退、上游瞬态重试、运维观测 CLI、场景路由、SSE 遥测、工具参数 JSON 修复、协议转换 | `bridge.py`、`clhub_bridge/agy_accounts.py`、`agy_rotation.py`、`agy_usage.py`、`alerts.py`、`breaker.py`、`budget.py`、`dashboard.py`、`endpoints.py`、`ingress.py`、`ledger.py`、`ops.py`、`orchestrator.py`、`ping.py`、`pricing.py`、`router.py`、`telemetry.py`、`tool_args.py`、`transformers.py`、`upstream.py` |
| `specs/` | 熔断器状态机 TLA+ 形式化规约 | `CircuitBreaker.tla`、`CircuitBreaker.cfg` |
| 根目录配置与测试 | Provider 清单、兼容矩阵、治理边界与单元回归测试 | `providers.json`、`compatibility.json`、`VERSION`、`test_governance_boundaries.py` 及各模块 `test_*.py`（`test_clagy.py -> test_hub.py`） |
| `macos/` | 原生 macOS SwiftUI 活体图标轮盘启动器（左轴右窗弧轮、12 家网关真实状态探活、国内/国际与包月站点一键切换、API Key 清洗与预检、原地安全写密钥并拉起终端，零触碰 `~/.claude.json`） | `macos/Sources/ClhubDialApp.swift`、`LivingDialView.swift`、`ProviderService.swift`、`macos/build_app.sh`（产物 `dist/clhub.app`） |

## 验收命令

```bash
# 静态治理与隔离边界检查（隔离沙箱内可直接运行）
python3 -m unittest test_governance_boundaries.py

# 无端口绑定核心单测（隔离沙箱内可直接运行）
python3 -m unittest test_governance_boundaries test_agy_accounts test_agy_rotation test_breaker_fsm test_upstream_retry test_model_sync test_upgrade test_config_snapshot test_package_release test_doctor

# 离线白名单打包与隔离安装冒烟校验（产物输出至 dist/v<VERSION>/）
python3 package_release.py

# 全量单元测试（含 127.0.0.1 回环桥与 ~/.config/clhub，需宿主机环境）
python3 -m unittest discover -s . -p 'test_*.py'

# 端到端联调脚本（依赖真实本地桥与 Claude CLI，需宿主机环境）
python3 test_hub.py

# Faber 静态 HIG 棘轮审计（改 macos/ UI 后默认只审改动文件；全量体检加 --all）
./scripts/faber-audit.sh
./scripts/faber-audit.sh --all
```

- 地图维护：增删核心入口、模块或配置真源时同步更新本文件；`CLAUDE.md` 保持指向 `AGENTS.md` 的软链，不另建副本。
