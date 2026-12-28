# 贡献指南

## 先读什么

0. 第一次接触？先跑 `./bin/agent-stack demo`（30 秒、零密钥，真实控制面 + 真 verify），再看 [docs/GETTING_STARTED_EN.md](docs/GETTING_STARTED_EN.md) 或 [docs/BEGINNER_GUIDE_ZH.md](docs/BEGINNER_GUIDE_ZH.md)。想找具体可做的任务，看 [docs/GOOD_FIRST_ISSUES.md](docs/GOOD_FIRST_ISSUES.md)。
1. 接手仓库先读 [AGENTS.md](AGENTS.md)（地图）与 [docs/ARCHITECTURE_ZH.md](docs/ARCHITECTURE_ZH.md)（现状）。
2. 确认边界看 [docs/ARCHITECTURE-MAP.md](docs/ARCHITECTURE-MAP.md)（分层/新代码放哪）、[docs/AUDIT_FINDINGS_ZH.md](docs/AUDIT_FINDINGS_ZH.md)（历史审计）与 [docs/STATUS_ZH.md](docs/STATUS_ZH.md)（当前限制）。
3. 改冻结区（`config/frozen.json` 列出的路径）必须先人工确认，不走自动提交；评审与晋升规则见 [GOVERNANCE.md](GOVERNANCE.md)，路径归属见 [.github/CODEOWNERS](.github/CODEOWNERS)。

## 开发约定

- 领域逻辑写在 `src/agent_stack/`，进程/外部工具适配放 `gateway/runtime/ports`；不要给旧兼容链（`legacy` / `workstream`）加新功能。
- 依赖只能向下：`contracts → ports → runtime → gateways → agents → flow → apps`；`store`/`ops` 横切，由 `scripts/arch-map.py --check` 与 `tests/test-architecture.py` 强制。
- 运行期保持零第三方依赖（`pyproject.toml` `dependencies = []`）；确需第三方只能进 `optional-dependencies` 且必须可降级。
- 新模块必须有"为什么存在"的模块 docstring；状态文件只走 `store/jsonio.py` 或 `ports/state.py`，禁止 `write_text` 直写。
- 为状态转换、失败传播、并发和重试补可重复的离线回归测试；测试是脚本式（`tests/unit/test_*.py` 与 `tests/test-*.py`），不是 pytest，新测试登记到 `docs/ARCHITECTURE_ZH.md` §14.1。
- 测试必须使用临时目录和虚构凭据。

## 提交前检查

```bash
python3 scripts/lint.py
python3 scripts/arch-map.py --check
python3 tests/test-architecture.py
python3 scripts/docscheck.py
python3 scripts/entrypoint-check.py
python3 scripts/hygiene.py --summary
python3 scripts/privacy-scan.py
python3 tests/run-local.py          # 至少跑受影响的 test_*.py
```

- 不提交 API key、个人数据、机器路径、运行数据库或 live 请求结果。
- 新增配置项必须提供无秘密样例（`config/*.example.json`）和迁移说明；改行为时同步 `docs/` 对应专题与 `CHANGELOG.md`。
- 涉及状态 schema、并发、权限、预算、重试或外部回传的改动，应在 PR 说明失败模式、兼容策略和恢复办法。
