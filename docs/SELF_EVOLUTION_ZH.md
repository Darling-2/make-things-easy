# 自主进化闭环（SELF_EVOLUTION）

> 分支 `feat/self-evolution`（基线 main `bfa1b38` v6.80.1）；**已并入七线整合 v6.84.0 并随 v6.85.0 合入 main**。
> 本文保留该线的设计记录与审计证据；其中"分支状态/未合并"等表述为当时快照，当前实现以 [STATUS_ZH.md](STATUS_ZH.md) 为准（核对：2027-01-01）。
>
> **当前校准（2027-01-01）**：自动演化闭环现役实现为 `flow/evolution.py`、`flow/autonomy.py`、`flow/evolution_experiment.py`、`flow/calibration.py`、`flow/lessons.py`、`flow/skill_curator.py`。双轨 Harness²：Manager（INV 内治轨，离线 file 工具）只产 0-Token 静态规则候选（故障样本正例必拦 + 全仓 0 误报双盲验真后进 `config/learned-gates.json`）或 ResearchBounty；Explorer（DOM 外拓轨，70% 响应悬赏 / 30% 自由巡航）经断网沙箱实测后只写领域胶囊，物理禁止修改 `src/agent_stack/`。`eval/equal-budget-pilot.json` 为 100% 冻结盲测考卷，严禁接入自动进化/超参/筛选；策略演进只用 World Pool 0-Token 重放、隔离开发校准集与线上观察窗（`L0 <= 2` / `L2 CoP`）。
> 双角色定义不变：**explorer 向外**（高强度联网研究同类项目/GitHub/
> 论文，与自身对比产 adopt/adapt/reject）、**manager 向内**（监控
> 自身指标与运行历史，从内部证据提改进）。本页记录闭环如何真正
> 转起来、此前断在哪、外部机制 adopt/adapt/reject 的判定与来源。

## 1. 此前断点（审计证据）

1. **结局无人回写**：`autonomy.note_integrated` 与
   `proposal_lineage.mark_outcome` 在生产代码里零调用者。提案立项
   后交付还是失败，系统自己不知道——没有复盘的自进化是自产自销。
2. **队列静默截断**：提案住在 `autonomy.json` 数组里，`_save`
   截尾 20 条，待用提案会被挤掉且无痕。
3. **选择 FIFO**：`_pick_seed` 按入队顺序取第一条，不看价值/
   成本/风险；`reuse_mode=reject`（明确不学）的提案也会被选为种子。
4. **去重只看队列**：提案用掉/挤出后同类问题重新研究、重新提案。
5. **calibration 基本不触发**：只在 quad 判定路径喂单 topic 行，
   对比组各 20 条的门槛在单 topic 里几乎攒不满；且指纹只比历史
   最后一条，两个 topic 交替调用同一批证据能反复推阈值；调完
   不评估调好调坏。
6. **explorer 浅**：GitHub 按 updated 排序、只看搜索摘要一句话、
   确定性分析器按关键词覆盖率判 adapt（无许可证也 adapt）、
   不记得研究过什么。
7. **manager 恒真信号**：全历史指标让旧失败永远触发同一提案；
   最大文件 >3000 行每轮必提。无 agent 设备上管理者工具会话
   两次撞满 900s 超时（life/manager 会话没在无 Hermes 环境真跑过
   的根源之一）。
8. **life.py 死环**：旧 life 进化环脚本（原 scripts/ 下的 life.py，已退役删除）的 observe→propose→
   implement→audit→integrate→archive 无任何调度者（无 systemd
   单元/调度器入口），且深度绑定 Hermes profile。活着的自主线
   只有 `agent-autonomy.service → flow/autonomy.tick()`。life 环
   的盲审/checkpoint 思想已由 Quad checker + 冻结区 + 本账本
   承接；`life.py` 已在 v7 退役删除，当前自主线只有 `agent-autonomy.service → flow/autonomy.tick()`。

## 2. 闭环形状（本分支落地）

```
explorer（向外）──┐
                  ├─▶ 进化账本 proposed ─▶ 评分选择 ─▶ discovery 检查者
manager（向内）───┘        │                              │
                          │                    通过 selected / 否决 evaluation_failed
                          │                              │
                          │                         Quad intake 立项
                          │                              │
                          └──── 对账 reconcile ◀── topic closed/failed
                                     │
                              landed/failed + 复盘
                                     │
                    战绩（来源/主题 landing 率）─▶ 回到评分与研究排序
```

- **进化账本** `flow/evolution.py`：只追加事件账
  `<life>/evolution/ledger.jsonl`，状态机
  `proposed → selected → landed/failed`，旁支
  `evaluation_failed` / `rejected_knowledge`（reject 负知识）/
  `expired`。非法转移拒绝落账；`autonomy.json` 的 proposals
  降为投影（控制台兼容），截尾不再丢提案。
- **评分选择**：确定性纯函数，分项可核对——分析器可信度、证据、
  来源质量、成本、风险、预期收益是否可复盘、弱主题、来源/主题
  战绩、等待老化。reject 永不选中；点名冻结区路径的提案
  `needs_human`，不自动选择（自进化不自动落地自己的评判标准）。
- **对账**：autonomy 每轮 tick 先对账（先于节流与开关判断：
  结局回写是账务不是探索），selected 提案的 topic 终局即回写
  landed/failed + 复盘（预期收益 vs 轮数/结局），并记产出账。
  幂等：状态转移成功的那一次才计数。
- **全历史去重 + 冷却重访**：同类问题对全部历史做新颖度检查；
  终局 30 天内抑制重提，期满允许（世界会变，永久封禁也是失忆）。
- **calibration 真学习** `flow/calibration.py`：manager 体检喂
  全 topic attempt 账本；显著性 z 闸 + 成本意识（拆分每成功
  token 成本 >2 倍不降门槛）；指纹与全部历史比对；状态带锁；
  **调后评估**——调整记录基线，新 attempt 攒够 40 条自动评估，
  成功率跌/返工率涨 ≥15 个百分点自动回滚并留痕。
- **explorer 深挖 + 研究记忆**：GitHub 按 stars 排、结构化
  license/stars/archived 信号；深挖 README/正文摘录（有界预算）；
  已研究来源（账本 seen_urls）不再重复分析；被反复 reject 的
  主题与落地率垫底主题降权；对比基线带内部实况数字；确定性
  分析器对无许可证/已归档/无证据方案判 reject。
- **manager 趋势**：近 7 天 vs 此前窗口，退化才提案；指标快照
  对比，恒真信号无变化不重复提。
- **风险分级 + fitness + 枯竭自证**（借 life 环机制迁移）：
  提案按触及面分 auto（docs/skills）/guarded（src/scripts/不明，
  评分扣分）/defer（冻结，需人批）；结局打 fitness 可比较分
  （交付为正、轮数扣分，manual/expired 不进排名），战绩带
  avg_fitness；summary 诊断说清无合格提案时为什么、在飞多少、
  冷却何时到期（区分查过真没有与结构性枯竭）。
- **探索奖励 + 在飞停滞**：评分含 UCB 式主题探索奖励（同主题
  尝试越少越高、有界衰减，防单主题占满队列/单线爬山）；selected
  超 14 天无结局的提案在诊断里点名停滞，供 manager 复盘。
- **无 agent 降级**：manager/explorer 先 `backend_status` 预检，
  无可用后端（无 Hermes/CLI、无 http/api/mailbox 配置）立刻
  确定性降级。已在无 Hermes 的 VM 实跑：manager 体检 5.4s 完成
  （此前路径两次 900s 超时），explorer 真实联网一轮完成并产出
  负知识入账。

## 3. 外部机制 adopt / adapt / reject

| 机制 | 来源 | 判定 | 理由 |
|---|---|---|---|
| append-only 进化档案 + 血统，队列只是投影 | DGM（arXiv:2505.22954，archive of generated agents）；SICA/ADAS 同样保留 archive | **adopt** | 直接修断点 1/2/4；本系统落为事件账 + 状态机，比保存 agent 变体更贴合提案制 |
| 按性能 + 探索程度采样/选择 | DGM 父代选择（性能 sigmoid × 子代数新颖度）；SICA 效用函数含成本与时间 | **adapt** | 落为确定性评分（价值/成本/风险/证据/战绩/老化），不做随机采样——企业级要可核对"为什么先选它" |
| 效用含成本：贵出来的成功不算赢 | SICA（arXiv:2504.15228）utility = 性能/成本/时间加权 | **adapt** | calibration 成本比闸 + 评分成本分项 |
| 新颖度检查防重复提案 | AI Scientist 式 novelty check（既有 progress_ledger 已借鉴） | **adopt（扩围）** | 从只看队列扩到全历史 + 冷却重访 |
| 自动课程 + 技能库式长期记忆 | Voyager（arXiv:2305.16291）automatic curriculum + skill library | **adapt** | 研究记忆（seen_urls/负知识/战绩排序）即课程与记忆的确定性版；不引入向量库依赖（stdlib-only） |
| 自我改代码、无冻结边界 | DGM/SICA 全代码库自改 | **reject** | 与冻结区/生产判断分离冲突；DGM 亦报告过删幻觉检测刷分的 reward hacking。本系统自进化只经提案→检查者→Quad，冻结区需人批 |
| meta-agent 与 target 分离（ADAS） | ADAS（arXiv:2408.08435） | **adapt** | explorer/manager 提议、discovery 检查、Quad 执行的分离已是此形；不引入 DSL 限制 agent |
| 基准分数作为唯一进化判据 | DGM/SICA 以 SWE-bench 等为判据 | **reject（暂）** | 本系统同预算基准仍只有 fake 数据（STATUS §8），拿未证明的基准当进化判据是自说自话；先用真实结局战绩，pilot 跑通后再议 |

来源（检索核实）：DGM https://arxiv.org/abs/2505.22954 ；
SICA https://arxiv.org/html/2504.15228 ；
ADAS arXiv:2408.08435（见 SICA 论文引用与综述）；
Voyager https://arxiv.org/pdf/2305.16291v2.pdf 。

## 4. 操作面

```bash
python3 scripts/autonomy.py --status        # 总览（含进化账本计数）
python3 scripts/autonomy.py --evolution     # 待选评分/战绩/最近结局
python3 scripts/autonomy.py --calibration   # 阈值/调后评估/历史
python3 scripts/autonomy.py --calibration-rollback
python3 scripts/autonomy.py --reconcile     # 手工对账（tick 也会自动做）
python3 scripts/autonomy.py --once          # 跑一轮（自己判空闲/节流）
```

关停：面板 `autonomy.enabled=false` 或停 `agent-autonomy` 服务；
HALTED 急停同样生效。对账在关停时仍会做（账务不烂账），探索/
体检/立项全停。

## 5. 未证明项（如实标注）

- 战绩学习需要真实提案结局积累：账本刚上线时评分主要靠证据/
  成本分项，战绩分项样本 ≥2 才生效。
- explorer 模型 analyzer 仍需真实 agent/API 联调（本 VM 无
  agent，实跑的是确定性降级路径 + 真实联网取数/深挖）。
- calibration 调后评估依赖 attempt 行的 `ts`（本分支起写入）；
  旧行无 ts 按基线处理，评估在新数据攒够后才触发。
- life.py 死环未删：等用户决策后与 Hermes 绑定面一起退役。

## 6. 二期（2026-12-30）：从"交付"到"兑现"

一期审计后新发现的断点（代码证据）：

1. **fitness 奖错了东西**：landed 直接 ~1.0，`expected_benefit`
   自由文本从不对照真实指标——系统学的是"容易交付"，不是
   "真的变好"（Goodhart）。
2. **discover 调度饿死**：默认 `interval_s == explorer_every_s
   == 3600` 且 explorer 配额 == 每日总配额 == 12，每轮 tick
   explorer 必然到期，唯一消费提案立项的 discover 轮次
   结构性永不发生——只产提案、不落地。
3. **失败不能进化**：反思改进版与原样重提同罪，被新颖度
   检查一并抑制；提案彼此独立、无谱系。

二期落地：

- **实验契约** `flow/evolution_experiment.py`：每条提案带
  可证伪假设 + 可自动复测指标（注册表：success_rate /
  tokens_per_attempt / checker_disagreement_rate /
  failure_mode_rate）+ 立项时程序实测基线（不采信自报）+
  target（夹合理区间，假目标刷不了 confirmed）+ 护栏指标
  （GEPA Pareto 思想：主指标赢了护栏破了仍判 regressed）+
  观察窗/最少样本。manager 确定性提案自动派生，explorer
  模型 schema 要求自报，缺失者立项时按主题派生。
- **兑现验证**：landed 观察窗满由 autonomy 对账顺带
  `verify_landed` 判定 confirmed/regressed/inconclusive
  落账；fitness 未验证封顶 0.6、confirmed 按 realized_rel
  加分、regressed 转负且**自动生成回滚/修复提案入队**
  （带 parent_id 谱系，经同一检查链立项）。
- **backlog 感知调度**：有合格待选提案时 discover 优先于
  explorer（先消费再生产），堆积 ≥3 时优先于 manager 排水。
- **变体谱系**：`parent_id` + `variant_note`；合法变体
  （父已终局/已 regressed、写清改动、每父 ≤3）豁免与父及
  同父变体的新颖度抑制；评分含谱系潜力分项。

外部机制判定（二期新增）：GEPA（arXiv:2507.19457，MIT）
Pareto/护栏 **adapt**（护栏维度不可交易，不引入依赖）；
DGM 经验验证（arXiv:2505.22954）从"验交付"深化为
"验兑现" **adopt**；ADAS archive 父代选择
（arXiv:2408.08435）落为谱系潜力分项 **adapt**；
AlphaEvolve 式全自动代码进化 **reject**（与冻结区/生产
判断分离冲突，同 DGM 全自改判定）。

未证明：兑现判定需真实 attempt 数据积累（样本门槛保护，
数据不足判 inconclusive 不硬判）；指标为全局近窗口径，
单提案归因含任务结构噪声——护栏+样本门槛+噪声带是
缓解，不是因果证明。
