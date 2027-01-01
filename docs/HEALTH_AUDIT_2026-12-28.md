# make-things-easy 全景体检与改进报告

> 采集时点：2026-12-28 20:36–20:50 GMT+8；基于本地工作树 `7dda4c6` 与 GitHub 公开 API 快照。
> 分析路径：全景体检（路径 C）+ 源码深度学习（路径 B）+ 实际改进落地。开源项目状态变化快，建议 3 个月后复查本报告末尾的指标。

---

## 一、结论速览

**结论**：**谨慎引入，建议 POC**——这是一套工程纪律罕见地严谨、但体量与复杂度已经失控的早期个人项目。作为「递归多智能体交付系统」的架构与工程化学习样本价值很高；作为生产系统引入前，必须先解决 CI 长期红与零覆盖率两道硬缺口。

**健康度总评（生产引入权重）**：⭐3.2 / 5

| 维度 | 得分 | 权重 | 一句话依据 |
|---|---|---|---|
| 活跃度与维护状态 | 3.0 | 20% | 12 天内 156 次提交、极活跃，但 0 tag / 0 release、main 分支近 5 次 CI 全红，持续性未验证 |
| 工程质量 | 3.5 | 25% | 5 平台矩阵 + 324 条脚本回归 + 9 道确定性门禁，但无覆盖率统计、无 lockfile、CI 未绿 |
| 架构设计 | 4.0 | 15% | 分层/AST 锁/10 份 ADR/状态矩阵完整，但 6 个 >3000 行上帝模块、139 处复杂度热点 |
| 社区健康 | 2.0 | 15% | 2 名贡献者（前 1 人占 69.2%），巴士系数 1；1 star / 0 fork / 0 issue |
| 安全与合规 | 3.5 | 20% | MIT 宽松许可、沙箱/隐私扫描/预算租约设计扎实，但无依赖漏洞扫描、默认 `mode=unrestricted` |
| 生态成熟度 | 2.5 | 5% | 41 篇文档与中英 README 完整，但无外部使用者、无示例项目与生产案例 |

**适用场景**：单机自托管研究、多智能体编排架构学习、有能力的团队在隔离环境 POC。
**不建议直接用于**：无专人维护的生产环境、强合规场景、需要社区长期支持的业务依赖。

---

## 二、项目概况

| 项目 | 数据 |
|---|---|
| 仓库 | `Darling-2/make-things-easy`（个人账号，2026-12-17 创建） |
| 语言 / 技术栈 | Python 3.10–3.12（CI），运行期 **零第三方依赖**；可选 `pyyaml` / `otel` / `tiktoken` |
| Stars / Forks / Open Issues | 1 / 0 / 0（GitHub API，2026-12-28） |
| 提交数 / 贡献者 | 156 次（全部在 2026-12）；`Darling-2` 108（69.2%）、`TRAE` 60（38.5%，含跨分支）、`Orca` 1 |
| 版本 / 标签 | `pyproject.toml` 6.85.0，**git tag 0 个，GitHub Release 0 个** |
| 许可 | MIT（`LICENSE`，无传染性、允许闭源集成与商用） |
| 代码规模 | 892 个跟踪文件；Python 约 271k 行（`src` 126.7k / `scripts` 41.8k / `tests` 103.5k）；276 个测试文件 |

**定位**：把一条目标变成递归 Unit 树，在项目级共享工作区中执行，经 C1/C2/E1/C3/C4/F1 确定性闸门与检查者验证后交付真实产物；Quad 为唯一引擎，agent 通过可插拔壳（CLI / HTTP / mailbox / API）接入。

---

## 三、架构与核心实现

```mermaid
flowchart TB
  subgraph 入口层
    CLI["bin/agent-stack / scripts/flow.py"]
    GW["scripts/agent-gateway.py :9300<br/>scripts/agent-dashboard.py :9200"]
  end
  subgraph 控制面 flow
    INTAKE["intake / engine_router"]
    QUAD["quad_runner（5922 行）<br/>C1→C2→E1→C3→C4→F1"]
    DECOMP["quad_decomposition / quad_delegation<br/>quad_governance / quad_intervention"]
  end
  subgraph 领域层
    CONTRACTS["contracts：Topic/QuadUnit/Verdict/Defect"]
    AGENTS["agents：shell.py + drivers/"]
    OPS["ops：checker / hygiene / privacy"]
    STORE["store：jsonio / quad / transcripts / outbox"]
  end
  subgraph 执行边界
    PORTS["ports：exec / state / clock / session / gitcmd"]
    RUNTIME["runtime：sandbox(bwrap) / capacity / liveness"]
  end
  CLI --> INTAKE --> QUAD
  GW --> INTAKE
  QUAD --> DECOMP
  QUAD --> AGENTS --> PORTS
  QUAD --> OPS --> AGENTS
  QUAD --> STORE --> PORTS
  QUAD --> RUNTIME
```

**架构亮点**
- **依赖方向由机器锁定**：`contracts → ports → runtime → gateways → agents → flow → apps`，`scripts/arch-map.py --check` 与 `tests/test-architecture.py`（45/0）双向校验；10 份 ADR 记录关键权衡。
- **生产与判断分离**：检查者由控制面调起，生产者不能自审；单家族时显式降级并把阈值抬到 0.75（`flow/quad_runner.py:1088-1116`）。
- **状态合法性矩阵**：9×4×6=216 组合正向/负向枚举（`tests/unit/test_quad_unit.py`），状态是可验证合约。
- **安全纵深**：沙箱 `--clearenv` + 路径规范化 + 预算租约 + 哈希链审计 + `privacy-scan.py` CI 门禁；历史 P0 见 `docs/RELIABILITY_SECURITY_ZH.md`。

**架构异味（量化）**
- **上帝模块**（`scripts/hygiene.py` 新增侦察面，≥3000 行）：`apps/swarm/doctor.py` 7026 行、`flow/quad_runner.py` 5922 行、旧 life 进化环脚本 `life.py`（原在 scripts/ 下，已退役删除，当时 4646 行）、`apps/swarm/views.py` 4109 行、`apps/console.py` 3767 行、`scripts/eval_paper.py` 3601 行。
- **上帝函数**（圈复杂度 ≥40 或 ≥250 行）：139 处；Top 3 为 `agents/session.py:702 _run_inner`（复杂度 253 / 728 行）、`apps/console.py:1150 project_tree`（200 / 431 行）、`flow/deliverables.py:275 collect`（196 / 508 行）。
- **决策集中在巨型条件链**：`quad_runner.py` 同时承载调度、闸门、返工、委派与交付，是后续演进的最大单点。

---

## 四、工程化体检

| 检查项 | 状态 | 证据 | 评价 |
|---|---|---|---|
| CI/CD 配置 | ⚠️ | `.github/workflows/ci.yml`：5 平台 × Python 3.10/3.11/3.12 | 覆盖面优秀，但 main 分支近 5 次已完结运行全失败；耗时 25m32s；actions 仍为 Node 20 版（已升级） |
| 测试分层与覆盖率 | ⚠️ | 276 个脚本式测试；基线 323 通过 / 1 失败 / 31 跳过 | 无覆盖率统计、无门槛；31 跳过中多数为 Linux 专有/外部依赖，已在 `run-local.py` 登记理由 |
| 静态质量门禁 | ✅ | `scripts/lint.py` / `scripts/arch-map.py --check` / `tests/test-architecture.py` / `scripts/docscheck.py` / `scripts/entrypoint-check.py` / `scripts/privacy-scan.py` / `scripts/hygiene.py` | 自研零依赖门禁体系，连吞异常理由与复用率都做了棘轮，专业团队水准 |
| 构建与包管理 | ⚠️ | `pyproject.toml`、setuptools data-files、零运行依赖 | 可打包，但无 lockfile、未实测 clean clone 安装；`data-files` 与清单靠测试钉住 |
| 依赖治理 | ⚠️ | `dependencies = []`，`dev = [pyyaml]`，无 Dependabot/漏洞扫描 | 运行期供应链面极小是最大优势；CI actions 更新与漏洞扫描原缺失（已补 Dependabot） |
| 版本与发布管理 | ❌ | version 6.85.0、CHANGELOG 176 KB，**0 tag / 0 release** | 版本只在代码与文档里，无法 `pip install agent-stack==6.85.0`；无 tag 触发发布流水线（已补 workflow） |
| 文档工程 | ⚠️ | 中英 README、41 篇 docs、10 份 ADR、SECURITY/CONTRIBUTING | 体系完整但体量失衡：`STATUS_ZH.md` 64 KB 按日期堆叠、`SWARM_ORCA_REUSE_ZH.md` 94 KB；9 篇文档被卫生周检标为可能过期 |
| 可观测与运维 | ✅ | dashboard :9200、gateway :9300、哈希链审计、OTel 可选管线、优雅停止 | 默认回环绑定 + token 门，运维面完整 |

**判读**：适用项内缺失/部分约 7 项——门禁与测试纪律属专业团队水准，短板集中在**发布链路、CI 健康度与覆盖率度量**。

---

## 五、风险清单（按严重程度）

| 级别 | 风险 | 影响 | 缓解措施 |
|---|---|---|---|
| 🔴 阻断级 | **CI 长期红且 README 徽章无警示**：GitHub API 显示 `main` 上最近 5 次已完结运行全部 `failure`（2026-12-25/26/27），4/5 矩阵在「全量回归」失败、macOS 在「文档一致性」失败；最新一次仍在跑 | 新贡献者与引入方无法获得可验证的绿色基线，README 徽章与实际状态背离 | 先修跨平台失败与 docscheck，再要求 main 连续 N 次绿；CI 未绿期间在 README 明示状态 |
| 🔴 阻断级 | **无 tag / 无 release**：版本声称 6.85.0，但 `git tag` 为空、无 GitHub Release、无发布工作流 | 外部无法按版本安装/审计/升级，SemVer 承诺无法兑现 | 已补 `.github/workflows/release.yml`（tag→版本校验→全量门禁→build→Release）；需打 `v6.85.0` 并验证 |
| 🟡 需缓解 | **macOS 进程身份指纹依赖外部 `ps`**：`ports/process.py::_ps_identity` 在受限沙箱里 `ps` 被拦（EPERM），`identity()` 返回 None，导致 `test_execution_adapter.py` 失败；退化后 `terminate` 失去 pid 复用保护 | 基线 323/1/31，与文档所写 324/0/31 不符；误杀风险上升 | **已修复**：新增 libproc `proc_pidinfo` 原生通道（微秒级、不启子进程），`ps` 仅作兜底；新增独立回归测试 |
| 🟡 需缓解 | **零覆盖率统计**：324 条测试全绿也无法回答「核心链路覆盖多少」 | 回归保护强度不可量化，删代码无门禁 | 在单一 CI 矩阵腿引入 `coverage` + 子进程采集，设保守棘轮阈值 |
| 🟡 需缓解 | **6 个上帝模块 + 139 处复杂度热点** | 修改 `quad_runner.py` / `doctor.py` 的风险与认知成本持续上升 | 已在 `hygiene.py` 增加复杂度侦察；按 Top 3 函数逐步拆分，新增函数设复杂度棘轮 |
| 🟡 需缓解 | **巴士系数 1**：`Darling-2` 占 69.2% 提交，`TRAE` 38.5%（含跨分支），外部贡献者 0 | 单人精力变化即停滞 | 补齐 GOVERNANCE / CODEOWNERS、good first issue、可复现的本地开发一键脚本 |
| 🟡 需缓解 | **默认配置 `mode: unrestricted`**（`config/limits.json`）：`attempt_budget.per_day=0`、`external.submit_per_day=0`、独立检查器配置关闭 | 自托管研究合适，生产部署若无外部限额会烧额度 | 在生产部署使用 `config/limits.json` 预设（如 `cautious`）并显式配置日预算；文档标明出厂口径是「研究 unrestricted」 |
| 🟢 可观察 | 10 组小重复、12 个跨 ≥3 文件魔法数字、9 篇文档过期候选、`FUNDING.yml` 占位模板 | 维护摩擦缓慢累积 | 周检报告持续跟踪；文档过期候选按版本发布节奏回填 |
| 🟢 可观察 | `sha1` 用于 dedup / ETag 等非安全用途（约 15 处） | 无已知碰撞利用路径 | 无需改动；若用于防篡改签名则改 SHA-256 |

> 合规边界：许可判断为方向性结论，具体法律决策请咨询专业法务。

---

## 六、本轮实际改进

| 文件 | 改动 | 目的 |
|---|---|---|
| `src/agent_stack/ports/process.py` | 新增 `_darwin_libproc_identity()`，`identity()` 在 macOS 优先走 `libproc` 的 `proc_pidinfo` | 修复真实失败测试；消除对外部 `ps` 的依赖，pid 复用指纹从秒级提升到微秒级 |
| `tests/unit/test_execution_adapter.py` | 新增 `test_darwin_identity_independent_of_ps` | 钉住「`ps` 不可用时身份指纹仍工作、同进程稳定、不同进程不同」 |
| `.github/workflows/ci.yml` | `checkout@v4→v7`、`setup-python@v5→v7`、`permissions: contents: read`、`concurrency` 取消被取代运行 | 消除 Node 20 弃用告警、收窄权限、减少 5 路矩阵空转 |
| `.github/workflows/release.yml`（新增） | tag 触发：版本一致性校验 → 发布前门禁 → `python -m build` → GitHub Release | 补齐从 0 到 1 的发布链路 |
| `.github/dependabot.yml`（新增） | GitHub Actions 每周自动更新 | 消除 CI 依赖陈旧风险 |
| `scripts/hygiene.py` | 新增第 5 个侦察面「复杂度热点 / 上帝模块」并进摘要 | 把技术债从主观感受变成每周可量化清单 |
| `.envrc`、`environment.yml` | 去掉硬编码 `$HOME/miniconda3/bin/conda`；补齐文件尾换行 | 跨机器可移植（miniconda/miniforge/micromamba） |

**验证**：`tests/unit/test_execution_adapter.py` 14/14（修复前 13 条中 1 条失败）；`scripts/lint.py` 377 文件通过；`tests/test-architecture.py` 45/0；`scripts/arch-map.py --check` / `scripts/docscheck.py` / `scripts/entrypoint-check.py` / `scripts/privacy-scan.py` / `git diff --check` 全绿；`scripts/hygiene.py --summary` 输出新增复杂度面。修复前全量基线为 323 通过 / 1 失败 / 31 跳过；修复后的全量回归在本次采集环境中被工具层的批量删除保护拦在第 127/355 个测试文件（非产品失败），因此未取得完整的改后总计，需在 CI 或独立终端复跑确认。

---

## 七、下一步行动建议

1. **让 CI 真正变绿（最高优先级）** — 为什么：README 徽章与引入信任全靠它；怎么做：在 Ubuntu / Windows / macOS 各跑一次 `python tests/run-local.py` 与 `python scripts/docscheck.py`，定位失败用例并修；修完后把 `release.yml` 的门禁当作发版强制条件。
2. **打首个正式 tag `v6.85.0`** — 为什么：兑现版本承诺并验证新建的发布流水线；怎么做：先确认 CI 绿，再 `git tag v6.85.0 && git push origin v6.85.0`，核查 Release 资产与 `pyproject.toml` 版本一致。
3. **引入覆盖率棘轮** — 为什么：324 条测试缺可量化保护；怎么做：在单一 CI 腿安装 `coverage`，用 `COVERAGE_PROCESS_START` + `sitecustomize` 采集子进程，先只出报告，下一版设只增不减的阈值。
4. **拆分 Top 3 上帝函数** — 为什么：`_run_inner` / `project_tree` / `collect` 是最高风险改动点；怎么做：按职责抽纯函数并补单测，每拆一个在 `hygiene.py` 报告里复核复杂度下降。
5. **补治理与社区入口** — 为什么：巴士系数 1、0 外部贡献者；怎么做：新增 `GOVERNANCE.md` / `CODEOWNERS`、2–3 个 `good first issue` 与 clean-clone 快速上手脚本。
6. **生产部署另配限额** — 为什么：出厂 `unrestricted` 面向研究；怎么做：使用 `config/limits.json` 的非 unrestricted 预设，设置 `global_daily_calls` / `global_daily_tokens` 与 `unit.require_independent_checker=true`。

**POC 验证点**（若按生产引入评估）：① 连续 3 天 CI 5 平台全绿；② clean clone + `pip install .` 后 `agent-stack-bootstrap` 与 `tests/run-local.py` 通过；③ 单 Topic 真实任务跑完 C1→F1 且 final_verify 全过；④ 在受限沙箱下 pid 身份校验与 terminate 行为正确；⑤ 限额预设下连续运行 24h 无预算泄漏。

---

## 八、面向高星项目的传播改造（第二轮，同日）

> 定位从「生产引入评估」切换为「个人开源项目成长为高星项目」后，补充了以**首次体验与传播**为核心的改造。高星项目的第一瓶颈在于陌生人能否在 30 秒内看到价值，机制数量在此之后。

| 改造 | 解决什么 | 证据 |
|---|---|---|
| `scripts/demo.py` + `agent-stack demo` | 首次使用者无 key 就看不到系统做什么；这是 star 转化的最大摩擦 | 复用 `eval_paper` 已验证的隔离环境，注入 fake llm/session/checker，但**控制面、verify、评分卡、交付全为真**；实测 5 步 / 1.4s / `closed/COMPLETED` / `unittest Ran 3 tests OK` / scorecard 100 / 0 key / 0 网络 |
| `tests/unit/test_demo.py` | 防止 demo 退化成假成功的装饰 | 两次运行确定性、verify 输出、scorecard、`mode=fake` 诚实标注；已登记 A14 清单（276） |
| 中英 README 重构 | 原首屏 19 KB 内部变更日志，陌生人 10 秒抓不到价值与差异化 | 顶部新增「30 秒演示」+「Why Agent Stack」对比表；Quick start 以 demo 为第一步；4 段历史发布记录折叠进 `<details>`；新增贡献/Star CTA |
| `GOVERNANCE.md` + `.github/CODEOWNERS` | 巴士系数 1、无明确协作与审批路径 | 明确 BDFL→Reviewer 晋升、冻结区人工审批、ADR 与发布规则 |
| `ci.yml` 快速门前置 + 失败日志上传 | 原先 20 分钟全量回归跑完才暴露 docscheck 红；外部贡献者无法读日志（API 需 admin 权限） | 静态/架构/文档/卫生/隐私门先跑，失败时用 `upload-artifact@v7` 上传 `run-local.log` |
| `docs/assets/banner.svg` | 横幅版本号停在 v6.77.0 | 同步为 v6.85.0 |
| `docs/assets/demo.svg` | 演示只有文字，GitHub 首屏缺视觉锚点 | 与 banner 同色系的终端演示卡片，嵌入中英 README |
| `docs/GETTING_STARTED_EN.md` | 深度文档几乎全中文，英文用户无法完成「demo→真模型→首次交付」 | 英文 10 分钟上手路径，含 gate 说明与故障排查表 |
| `docs/GOOD_FIRST_ISSUES.md` | 巴士系数 1、无结构化新手任务 | 基于 `hygiene.py` 真实数据整理 8 个可认领任务（GF-1…GF-8）与验收标准 |
| `CONTRIBUTING.md` | 未链接新建的治理/新手任务/英文指南 | 补充第 0 步与治理入口 |

**验证**：`tests/unit/test_demo.py` 1/1、`test_execution_adapter.py` 14/14、`test-hygiene-gate.py` 17/0、`test_privacy_scan.py` / `test_cli_parity.py`（9/9）/ `test_config_paths.py` 全过；全套静态、文档、架构、入口与隐私门禁全绿。全量回归在本采集环境中两次都被工具层的批量删除保护拦在 `test_escalation.py`（第 127/356、128/356 个文件，非产品失败），需在独立终端或 CI 复跑取得最终总计。

**公开的 CI 红仍是当前最高优先级**：已把快速门前置与日志工件补上，下一次 push 即可在无 admin 权限下定位 Linux/Windows 的具体失败用例；修绿后应打 `v6.85.0` 触发新建的 release 工作流。

## 九、复查指标（建议 3 个月后）

CI 近 10 次成功率 · tag/release 数量与节奏 · `tests/run-local.py` 通过/失败/跳过与覆盖率 · `hygiene.py` 复杂度热点数 · 贡献者数与巴士系数 · 外部 star/fork/issue 数。
