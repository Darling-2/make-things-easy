# 贡献指南

1. 变更前先阅读 `docs/ARCHITECTURE_ZH.md` 和 `docs/AUDIT_FINDINGS_ZH.md`，确认新旧 runner 与状态契约的边界。
2. 领域逻辑写在 `src/agent_stack/`，进程/外部工具适配放在 gateway/runtime/ports；避免把业务流程复制到脚本入口。
3. 为状态转换、失败传播、并发和重试增加可重复的离线回归测试。测试必须使用临时目录和虚构凭据。
4. 使用 `python3 tests/run-local.py`、`python3 scripts/lint.py`、`python3 scripts/docscheck.py` 和 `python3 scripts/privacy-scan.py` 做本地检查。
5. 不提交 API key、个人数据、机器路径、运行数据库或 live 请求结果。新增配置项必须提供无秘密样例和迁移说明。
6. 涉及状态 schema、并发、权限、预算、重试或外部回传的改动，应说明失败模式、兼容策略和恢复办法。

提交前检查：`git diff --check`、完整测试入口、`python3 scripts/privacy-scan.py`（敏感信息扫描，0 命中才过）、文档更新，以及是否改变旧 Topic 的恢复/兼容行为。

