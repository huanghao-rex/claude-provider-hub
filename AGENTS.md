# claude-provider-hub (`clhub`)

遵循 `/Users/huanghao/governance/constitutions/REX-PRODUCER-001.md` 与 `/Users/huanghao/governance/policies/GOV-AI-001-independent-verification.md`。

## 不可自动化替代的边界
- 入口：`clhub`（多 Provider 启动器，含 `clagy` 等别名）+ `bridge.py`（本地回环 `127.0.0.1:58488`）。
- 严禁读取、保存或外发 Google / Claude 账号私有 token 或凭据；配置隔离至对应 `~/.claude-*` profile（静态边界由 `test_governance_boundaries.py` 执法）。

## 验收命令
```bash
python3 -m unittest test_governance_boundaries.py
```
