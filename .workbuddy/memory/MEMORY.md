# 项目长期记忆 — agent-stack

## 项目架构记忆（必读）

本项目的架构约定与复用模式记录于：`<repo-root>/.workbuddy/memory/PROJECT_ARCHITECTURE.md`

- **项目定位**：面向 Linux/树莓派的递归单元式多智能体交付系统（agent-stack v6.85.0，Python ≥3.10，运行期零第三方依赖）。
- **迭代前必读**：修改代码前先读第 6 章（代码风格规范）与第 7 章（复用模式清单）；新代码放哪看 `docs/ARCHITECTURE-MAP.md` §5。
- **三条核心约定**：
  1. 运行期零第三方依赖（`pyproject.toml:dependencies=[]`），可选依赖必须可降级；
  2. 依赖只能向下：`contracts → ports → runtime → gateways → agents → flow → apps`，`store`/`ops` 横切，由 `scripts/arch-map.py --check` + `tests/test-architecture.py` AST 锁死；
  3. 状态文件只走 `store/jsonio.py` / `ports/state.py` 原子写；跨 Unit 更新走 `store/quad.py::cas_many`；冻结区 `config/frozen.json` 不可由 agent 自动提交。
- **复用入口**：第 7.0 节复用决策树 + 7.1 禁止重复实现清单（端口默认位、组合根 wiring、规划证据包、闸门/独立检查者、工作区验绿合并、统一准入、回执箱幂等、执行壳、文档/卫生扫描核心）。
- **模块明细**：`.workbuddy/memory/MODULE_INDEX.md`。
- **生成时间**：2026-12-26，状态：已校验（关键约定均读码核对；推断项已标 `⚠️ 推断`）。

## 常用验证命令

```bash
python3 scripts/lint.py
python3 scripts/arch-map.py --check
python3 tests/test-architecture.py
python3 scripts/docscheck.py
python3 scripts/entrypoint-check.py
python3 scripts/hygiene.py --summary
python3 scripts/privacy-scan.py
python3 tests/run-local.py
```
