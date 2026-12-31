# Agent-facing 文本审计（规则增殖治理 · 2026-12-31）

> 依据：土豆姐「Audit all unstructured agent-facing text」四步法（盘点 → 可机检的迁移后删
> → 盲测消融 → 清理）；Anthropic 多 agent 治理实验（Claude 会话约 1/5 新增规则、约
> 1/100 删除规则 → 规则增殖是真实失败模式）。
> 本审计只做**盘点与建议**，不直接删改 AGENTS.md；删减需单独评审（AGENTS §7 纪律）。
> 范围：`AGENTS.md`（冷启动 AI 入口）+ `docs/README.md`（文档索引）中面向 AI 的阅读约定。
> 统计口径：2026-12-31 工作区实测。

## 1. 存量（实测）

| 文件 | 行数 | 字节 | 面向 |
|---|---:|---:|---|
| `AGENTS.md` | 117 | 14,463 | 冷启动 AI agent（必读；预算上限 16,384 B） |
| `docs/STATUS_ZH.md` | 789 | 65,440 | 当前状态口径（按需读；预算上限 80,000 B） |
| `README.md` | 257 | 23,636 | 人类主页 |
| `docs/README.md` | 82 | 6,078 | 文档索引（预算上限 12,288 B） |
| `docs/*.md` | 35 个文件 | — | 顶层文档（含索引） |
| `docs/**/*.md` | 75 个文件 | — | 全部文档 |

> 复测口径（2026-12-31 晚）：`python3 scripts/docscheck.py` 的 `agent_doc_budget()` 每次自动统计
> `AGENTS.md` / `docs/README.md` / `docs/STATUS_ZH.md` / `roles/*.md` / `skills/*/guide.md` 的
> 行数与字节并报超预算项（报告型，不改退出码）。上表以该函数 + `wc` 实测刷新，别再手写易漂移的旧数字。

对照 Anthropic 提到的外部经验：规则文件 50 行左右时模型遵循率最高、堆到 400 行明显下滑
（二手社区数据，仅作方向参考）；`AGENTS.md` 已接近 260 行 / 21 KB，是「规则增殖」风险区。

## 2. 四步法第 1 步：盘点与分类

分类口径（沿用土豆姐的 3 类）：
- **A 重复代码/类型**：代码或契约已表达，文字只是复述 → 可删 / 改为指针；
- **B 可机检**：能用 lint / 测试 / AST / docscheck / schema 校验的规则 → 迁到闸门后删文字；
- **C 不可约判断**：语境、取舍、审美、价值判断 → 保留为文字（精简）。

### 2.1 抽样清单（按条，非全量）

| # | 位置 | 文本（简述） | 类型 | 建议 |
|---|---|---|---|---|
| 1 | `AGENTS.md` §2 顶层目录树 | 每层职责 + 「依赖只能向下，AST 锁死」 | A/B | 目录事实在 `scripts/arch-map.py` 与 `tests/test-architecture.py` 已强校验；AGENTS 可压缩成一行指针 |
| 2 | §2 角色词表（`_RUNNABLE`、checker 控制面等） | 代码 `flow/roles.py` 已是事实源 | A | 改为「以 `flow/roles.py` 为准，禁 `if role ==` 由 lint 锁」；保留目的句 |
| 3 | §2 Topic 字段（`engine_version=quad_step_v1` 等） | `contracts/topic.py` 契约即事实 | A | 指向 `contracts/topic.py` 与 `store/quad.py`；AGENTS 只留不变量 |
| 4 | §2 Unit 九态转移 | `contracts/unit.py::QuadPhase` 合法转移表 | A | 保留一句「转移表以 `contracts/unit.py` 为准」，删枚举复述 |
| 5 | §2 「每波 ≤6、每 Unit ≤3 波」 | `quad_delegation.py::MAX_DYNAMIC_CHILDREN / MAX_DELEGATION_WAVES` | B | 可加单测钉常量（已有 `delegation_reference_text` 注入），AGENTS 删具体数字 |
| 6 | §2 「`context_budget` 硬编码 2400 已废弃」 | 历史痕迹 | A | 直接删（现状在 `context_budget.py` / STATUS） |
| 7 | §2 「并发准入默认 4GB/300MB 保留线/75% 收紧」 | `runtime/capacity.py` + `limits.py` 合法域 | A/B | 保留「默认拒绝超卖 + 阈值来自 limits」一句；数字指向 `limits.py` |
| 8 | §2 「`depends_on` 未知/祖先/失败/环 fail-closed」 | 有单测与校验实现 | B | 可加一条对 AGENTS 的「不变量 ↔ 测试」映射表（见 §3）；AGENTS 删细节 |
| 9 | §4 「找什么去哪」30+ 行映射表 | 与 `docs/ARCHITECTURE-MAP.md` / `docs/README.md` 重叠 | A | 保留高频 8–10 个入口；其余指向 `docs/README.md` 索引（docscheck 已核对路径存在） |
| 10 | §6 「运行时事实」（服务、数据根、外部接口、部署≠生效） | 多处与 STATUS/ARCH 重复 | B | 「部署≠生效 / running_stale」已有 `doctor` 检查；保留一句 + 指针，数字/路径交给 `config/limits` 与 `runtime/paths.py` |
| 11 | §8 验证闸门（8 条命令 + 期望输出） | `scripts/docscheck.py` / `tests/run-local.py` 自检；`docscheck` 的计数闸会核对部分数字 | B | 可做成 `scripts/verify-all.sh` 或 Makefile 目标，AGENTS 只说「跑闸门清单」 |
| 12 | §9 主要缺口段 | 明确写「最新口径见 STATUS，本节不复制易漂移数字」 | C | ✅ 已是好写法（用指针，不复制副本），推广到更多节 |
| 13 | §5 现役 vs 历史 | 判断性（避免误判） | C | 保留；可压缩「历史快照」举例 |
| 14 | §7 改代码的规矩（精确编辑/吞异常白名单/冻结区/负向测试/不 push） | 部分是流程判断、部分可机检 | B/C | 冻结区已有 `config/frozen.json` + 测试；「吞异常白名单」有 `lint` 扫描；保留最核心 4 条 |
| 15 | `docs/README.md` 5 个体检的分工表 | 投影自 CLI 帮助文本 | B | 可用 `docscheck`/`config validate` 检查帮助与文档一致性（已有 `help_mismatches`），可只留指针 |
| 16 | `docs/STATUS_ZH.md` 顶部「当前状态速览」 | 信息密度高、多为派生计数 | B | 计数已有 docscheck；把「已落地」条目改短句 + 链接即可，避免版本迭代时双份维护 |

### 2.2 统计（粗估）

- **A 类（可删/改指针）**：约 6–8 条（复述字符串枚举/数字/目录树/技能表）。
- **B 类（可机检 → 迁闸）**：约 5–7 条（阈值数字、路径/入口清单、计数、契约转移表、角色词表）。
- **C 类（不可约判断）**：核心不变量、solo 默认原则、失败不是成功、冻结区纪律、人类介入边界——
  **这些不能删**，只能保持简短，防止被 A/B 的噪声淹没。

> 结论：`AGENTS.md` 里真正不可约的判断大约只占 1/3；其余可以「压成指针」。这与
> 土豆姐的结论一致：目标是**把上下文留给真正需要判断的事情**，文字多少其次。

## 3. 可落地的「规则 ↔ 闸门」映射（B 类迁移的样板）

| 规则 | 现在谁保证 | 迁移动作 |
|---|---|---|
| 依赖只能向下 | `tests/test-architecture.py` + `scripts/arch-map.py --check` | AGENTS 只留「改完必跑」，删目录树职责复述 |
| 角色可派子集 = `_RUNNABLE` | `flow/roles.py` + `test-architecture` 角色覆盖 | 删枚举列举，改「以 flow/roles.py 为准」 |
| Unit 状态合法转移 | `contracts/unit.py::QuadPhase` 合法转移表 | 删转移枚举；保留阶段语义一句话 |
| 文档版本单一事实源 | `ops/docscheck.py::version_drift` | 保留「不要手改版本号，docscheck 会红」 |
| 文档路径引用存在 | `ops/docscheck.py::stale_doc_paths` | 同上 |
| 数字计数（测试文件/跟踪文件/lint 文件） | `docscheck.count_mismatches` | 保留规则，删解释段 |
| 吞异常白名单 | `scripts/lint.py` | 保留一行（不写全清单） |
| 冻结区不可自动落地 | `config/frozen.json` + 单测 | 保留一句，其余指向 `frozen.json` |

**建议新增的轻量闸（先报告，不拦门）**：
- `docscheck` 增加一个 `agent_doc_budget()` 报告项：`AGENTS.md` 行数/字节超过约定阈值（如
  300 行 / 24 KB）时给 warning（不改变退出码），逼规则增长可见。实现落点：`ops/docscheck.py`
  + 对应单测；是否纳入 CI 由评审决定。

## 4. 不建议做的

- 不要一次性大删 AGENTS.md：它包含**冷启动 agent 的导航地图**，删错会把 onboarding 弄坏。
- 不要把「不变量 / 冻结区 / 人类介入边界」从文字里删掉：它们是判断，不是可机检项。
- 不要为「省 token」而折叠 `docs/README.md` 索引：索引是文档的入口，`docscheck.orphan_docs` 也依赖它。

## 5. 下一步（建议顺序）

1. 人工评审本表，挑 3–5 条 A 类做一次小 PR（指针对标、删复述）。
2. 对 B 类做一次「先加闸、再删字」的迁移（每迁一条加一条负向测试）。
3. 可选：对核心长期指令做一次盲测消融（土豆姐四步法第 4 步；只对长期/高频指令做，
   因每次 9+ 次真实任务成本高；日常纠错仍走「错误类型→修复方式」表）。
4. 把「§9 用指针不复述数字」的写法作为 AGENTS 的新增内容约定：以后新增内容优先写指针。
