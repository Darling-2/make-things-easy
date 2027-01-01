# 仓库地图：哪份是源码，哪份是历史

> 目的：避免把旧发布副本、运行快照或 patch/staging 工作区当成当前源码。
> **唯一权威源码是当前仓库**（版本以 `pyproject.toml` 为准，当前为 v6.88.0）。

## 1. 当前仓库的权威入口

| 路径 | 作用 | 是否权威 |
| --- | --- | --- |
| `pyproject.toml` | 包名、版本、Python 版本要求与打包配置 | 是，版本单一事实源 |
| `src/agent_stack/` | 核心 Python 包（契约、端口、运行时、网关、流程、存储、应用层） | 是 |
| `scripts/`、`bin/` | CLI、HTTP 网关、看板、外部信箱与运维入口 | 是（现役入口，不是废弃目录） |
| `config/` | 默认策略、模型/供应商路由与无密钥样例模板 | 是；真实密钥放 `config/private/`（被 git 忽略） |
| `roles/`、`skills/`、`hooks/`、`plugins/` | 角色提示、复用技能、钩子与插件 | 是 |
| `dashboard/` | 控制台静态界面与前端资源 | 是 |
| `systemd/` | Linux 用户级服务模板 | 是（模板，按部署环境调整） |
| `tests/` | 脚本式离线回归与静态闸门 | 是 |
| `docs/` | 架构、接入、安全与发布说明 | 是 |

## 2. 仓库外/不随仓库分发的内容

- **历史发布副本、运行快照、设计草稿、旧版文档**：只用于对照，不是当前源码；
  不要用旧副本覆盖本仓库。
- **个人运行配置与数据**：`config/private/`、`config/stack.env`、本机复制的 agent
  配置（模板见 `config/agents.example.json`）、`topics/`、`life/`（探索者/管理者状态、校准与评测结果）、
  `deliverables/`、日志、状态库和截图均不提交。
- **模型密钥、provider 账户、个人 Hermes profile、聊天正文和真实交付物**：
  按 `config/README.md` 与 `docs/SECURITY_AND_GITHUB_ZH.md` 在目标机器重建。

## 3. 本次发布包保留与排除的内容

**保留**：核心 Python 包、角色/技能/插件/hooks、dashboard 静态界面、CLI/运维脚本、
systemd 服务模板、离线测试、无密钥配置样例与公开文档。

**排除**：真实密钥与个人配置、运行目录与数据库、日志、聊天记录、真实交付物、
内部工作分析（`analysis/`）、未进入现役的设计草稿、历史归档、截图、live 探针与个人密钥查看脚本。
2026-12-28 已从公开树移除内部 `analysis/` 报告、v7 设计草稿 `DESIGN-SPEC.md` / `DESIGN-PREVIEW.html` 与过时的
内部删除计划文档；这些内容只保留在 Git 历史中，不再作为当前源码或文档入口。

**测试口径（2027-01-01 v7 收尾）**：`tests/unit/` **320** 个单测文件、`tests/` **66** 个顶层回归脚本、
lint 覆盖 **525** 个 Python 文件、Git 跟踪文件 **1179** 个；2027-01-01 全量实跑
`tests/run-local.py -j 8` 为 **390 通过 / 0 失败 / 0 跳过**，跳过原因与平台边界见
`docs/TESTING-INVENTORY.md`。2026-12-31 的 **383 通过 / 0 失败 / 4 跳过** 是历史批次结果。
Linux/Windows 保持可移植与测试可跑，当前真实运行验收以 macOS 为准。

## 4. 如何验证当前项目完整

```bash
python3 tests/run-local.py
python3 scripts/lint.py
python3 scripts/arch-map.py --check
python3 tests/test-architecture.py
python3 scripts/docscheck.py
python3 scripts/entrypoint-check.py
python3 scripts/hygiene.py --summary
python3 scripts/privacy-scan.py
./bin/agent-stack doctor
```

Linux / Raspberry Pi / Windows 可跑对应可移植用例与静态闸，依赖 Linux 内核/服务的用例会在汇总里列明跳过原因；
真实运行验收以 macOS 本机为准。发布内容不包含真实密钥与运行数据，克隆后不能直接连模型；部署前按
`config/README.md` 配置。
