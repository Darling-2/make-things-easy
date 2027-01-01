# 能力上限与分解质量（feat/capability-ceiling）

> 核对基线：本文是能力上限线的设计/计量记录，已并入 v6.84.0 七线整合并随后续版本合入 main（2026-12-26 核对）；其中"系统优于单 agent 仍未证明"的结论仍然有效（2026-12-26 二次复核不变）；当前验证状态见 [STATUS_ZH.md](STATUS_ZH.md) §8。

结论先说：此前系统擅长拒绝格式不完整的计划，却没有机制证明
“这个拆法比 solo / 另一种拆法更好”——经济学闸门不在主拆分
路径、planner/checker 成本记 0、校准分组键恒空、单 agent
基线臂已退役。本批把计量、接地信号、经济学、校准、对照实验
五条线接进主路径；**系统优于单 agent 尚待测量**，真实 pilot
完成后再下结论。

## 本批落地

1. **统一计量缝**：网关每次真实 HTTP 调用往 `attempts.Meter`
   累加 in/out token；planner/checker/交接摘要结算按实际入账，
   上游不回 usage 按预留估算收费并标注 estimated——未知用量按估算计费。此前规划与审查恒记 0，硬预算闸只约束会话 token，
   equal-budget 在计量层就不成立。
2. **接地信号**：`planner_evidence` 升级为相关性排名索引 +
   耦合图（Python import 边 + 多语言 RepoMap：`core/repomap.py` 覆盖 TS/JS/Go/Rust/C/C++ 的导入边与符号骨架，hub = 共享状态热点；Python 边为空时 `grounded_signals` 用多语言 links/hubs 喂同一套耦合分析）；`grounded_signals`
   从耦合图/契约完整度/写集重叠/工作区规模算客观信号，
   `blend_signals` 以 0.7 权重压过 planner 自报。证据包永不
   硬截断 JSON。
3. **经济学进 C4 主路径**：宏观拆分跑 `assess()`，接地耦合
   ≥0.8 或净值深负确定性拒绝；通过时程序真分配 `budget_share`
   （合计 ≤0.85，按 estimates 比例）、子 Unit 落 `shape/signals`，
   决策（含经济学证据）落盘并进 checker 材料。C4 改走 planner
   调查回路（此前最高杠杆决策反而最盲）。动态委派执行
   `max_children`/shape 语义（scout_solo 不许带子节点）。
4. **校准闭环修活**：`spec.shape` 真落盘（拆分形状/结构形状/
   solo）；attempt 账本 checker 行带真实 calls/tokens/wall；
   calibration 识别 checker 词表（accept/revise/reject，此前
   rework_rate 恒 0），且成本护栏——拆分每成功成本 > solo
   1.5 倍不降门槛。调度下游只计未终态、老化惩罚封顶、价值
   按份额成本归一、整合优先于新执行。
5. **F1 终审收紧**：独立性不受 execution_mode 影响（direct
   不再自选降级终审）；生产者集合取全树 + planner；评分卡
   未评估（无聚合证据/任务书）时 checker pass 不放行。
6. **equal-budget 对照可跑**：新增 S1 单 lead 基线臂（同一
   session driver/供给/沙箱/staged config/总预算，一个 lead
   会话循环自检迭代）；Q1/S1 同 `setup_files` 初始状态、隐藏
   验收后置、ABBA 交错执行、超帽 censored 按失败计（ITT）；
   主指标改为隐藏验收 `passed` 的题级配对差 + bootstrap CI +
   置换 p，escaped 降为过程次指标。`quad_bench` 同步预算硬
   执法、用量未知标注、per-family 配对差与 capability_claim
   门槛（真实模式/用量全已知/模型-供给一致/≥10 题）。
7. **真任务集（100% 冻结终极盲测考卷，严禁接入自动 RSI 晋升/超参搜索/策略筛选）**：`eval/equal-budget-pilot.json` 20 题十 family
   各 2（并行广度/强耦合负对照/接口演化/故障注入/长上下文/
   重构/调试/长程/集成/性能），难度分层 easy6/medium9/hard5，
   预算帽 200k/300k/500k（单臂合计 6.4M）；初始隐藏验收
   全部失败，`scripts/validate-pilot-tasks.py` 可复跑逐题验证；
   `quad-bench-pilot.json` 同步（goal→prompt，余字段一致）。

## 怎么跑真实 pilot（一条命令）

```bash
# 1) 先 preflight：查任务集/预算/供给/本地网关，不烧额度
python3 scripts/eval_paper.py pilot-preflight --executor live

# 2) 一条命令跑完并出判读报告（断点续跑：中断后同命令重跑只补没跑的格）
python3 scripts/eval_paper.py pilot --executor live --yes-live
#    缺省 = eval/equal-budget-pilot.json（20 题难度分层帽）× Q1,S1 × k=3
#    = 120 格，token 帽总上限 38.4M（实际消耗通常远低于帽；帽是止损不是目标）
#    产物：~/life/eval/pilot.jsonl（账本）+ pilot.report.md/.json（判读）
#    预算三元组：逐题 budget_tokens（难度分层）+ 任务集顶层
#    budget{wall_s:1800, tool_calls:200} 作逐题缺省；--budget-wall-s /
#    --budget-tool-calls 可统一覆盖（两臂同帽）；--budget-tokens 只作
#    逐题缺帽时的兜底。live 每臂先过 preflight（后端/供给探活/三元组/
#    隐藏验收），供给快照 sha 与 plan/review 模型跑前预注册进报告，
#    账本行带 supply_snapshot 供审计对账。

# 管道自检（fake，capability_claim=false（非能力结论））
python3 scripts/eval_paper.py pilot --executor fake --k 1 --out /tmp/smoke.jsonl

# 已有账本单独判读
python3 scripts/eval_paper.py collect --runs ~/life/eval/pilot.jsonl \
  --base S1 --md ~/life/eval/pilot.report.md
```

> 注：这里的 `k=3` 只指离线 equal-budget pilot 的同题重复测量次数（统计功效用），与生产主路 Arena 硬锁 `k=1` 无关；它不是生产交付策略，也严禁接入自动 RSI 晋升/筛选。

供给配置：`config/providers.json` 的 egress 指向可用 provider，
密钥通过环境变量或 `config/private/secrets.env` 提供（模板
`config/stack.env.example` 只列变量名，不要把密钥写进仓库其他文件）；
本地网关型供给
（127.0.0.1）preflight 会做 TCP 连通性检查，网关没起直接报错
中止，不假跑。live 必须显式 `--yes-live`（preflight 先报格数与
帽上限再确认）。预计成本量级：20 题分层帽单臂合计 6.4M，k=3 两臂 120 格
帽上限 38.4M；按免费池/聚合网关供给现金成本可为零，付费供给
按你的单价 × 实际消耗（报告里有每臂 tokens/success 与总消耗）
估算，先 k=1 跑 40 格（帽上限 12.8M）看实际量级再决定 k=3。
“免费”必须以供应商当前实时目录、凭据要求和出口计费闸共同验证；rank 表是可变快照，不是价格证明。当前 LLM7 实时目录无免费档且直连需 `LLM7_TOKEN`，故配置为默认收费，不能作为免密免费测试路线。

## 判读标准（预注册，跑前钉死）

- 20 题 × k=3 仍只能检出较大效应；题数才是有效样本，
  同题重复是伪重复，不冒充 n。每 family 只有 2 题，
  分 family 差只作诊断不作结论。
- go：配对差点估计 ≥ +10pp 且 CI 下界 > −5pp、每成功成本
  ≤ S1 的 1.5 倍 → 扩到 20–40 题确证。
- no-go：点估计 ≤ 0 → 先修分解经济学/调度再测，不加题掩盖。
- 中间地带：加题不加 k。分 family 看：parallel_breadth 应赢、
  coupled_negative 不应输太多；负对照输很多而 breadth 没赢
  = 拆分闸太松，是可行动诊断。

## 未证明 / 已知限制

- 真实 pilot 未跑（本环境无真实模型供给）；fake 结果仅验证管道。
  live 一键路径的接线阻塞已修（双臂矩阵 preflight、顶层 budget
  保留、wall/tool 贯通、verdict 与 equal_budget_audit 取严合一、
  供给快照一致性替代单模型字符串闸）；无密钥环境实测
  pilot-preflight/pilot live 均 fail-closed 拒绝且不写账本。
  修通接线 ≠ 已证明：优于单 agent 仍未证明，等真实供给跑完判读。
- S1 会话用量累计/delta 语义按保守口径取增量，未知用量行
  `capability_claim=false`；CLI agent 无用量回报时成本不可比。
- 多语言仓库映射已随规划证据包提供给 planner（TS/JS/Go/Rust/C/C++ 导入边与骨架）；`grounded_signals` 在纯 Python import 边为空时改用 RepoMap 多语言 `links/hubs` 计算 coupling 与 shared_state（非 Python 项目不再回落 0.15 盲放），纯 Python 输出逐字不变。
- 多候选分解、树手术一等化、F1 干净快照重跑 verify 仍是
  下一批（见审计结论），不在本批冒充完成。

## 第二批（仪式拆除 / F1 真复验 / 树手术 P1 / 计划评分）

- **仪式拆除**：purpose×kind 矩阵、unknowns 必须 explorer、
  aspects 填表（孤儿/evidence/词表）、parallel 无独立对硬拒绝
  全部降 warn；真闸门保留（依赖环、恒真 verify、build 树
  verification+context 责任、children 契约）。unknowns 可由任一
  task 认领或标 assumption 放行。
- **F1 干净快照复验**（`flow/final_verify.py`）：最终树形态在
  git worktree 快照 + 聚合产物上重跑全部 verify 命令，失败
  确定性打回带归属；纯环境失败走 infra 不烧轮次；build 类
  零判据堵死 pass。**holdout 隔离**：任务书 `holdout_commands`
  落 topic 私有区、sha256 承诺、prompt/材料/账本不出现原文。
- **树手术 P1 纯函数**（`flow/tree_surgery.py`）：rebalance
  份额守恒/终态冻结、真 prune 只退役目标子树（依赖者阻断
  报错不静默 discard）、份额失衡检测与调剂提议。store 接线
  （journal/CAS/安全点）为下一批。
- **计划评分**（`flow/plan_scoring.py`）：确定性多维评分落
  C4 决策账本（`plan_score` + `second_candidate` 触发判定）；
  硬问题候选淘汰、接地信号防自报刷分。权重未校准，只作
  候选间相对比较；第二候选生成接线等对账数据。

未做：生成式 holdout、双裁判 panel 接线、树手术 store 执行
接线、第二候选实际生成、真实 pilot（仍未跑）。

## 第三批接线（树手术执行 / 第二候选生成）

- governance 安全点队列新增 `rebalance_shares`/`prune_subtree`：
  纯函数计划 ok 才执行，journal 落盘、epoch/rev CAS、同
  request_id 重放幂等；prune 只退役目标子树、兄弟与已完成
  产物不动，依赖者阻断报错。份额失衡在等待期自动调剂
  （确定性 request_id 防重复，失败留痕不阻断）。
- C4 第二候选实际生成：触发命中时不同透镜 steer、只给形状
  摘要防锚定、成本封顶（信封 15%/根预算 2% 预估判定、实际
  计量记账）、两候选同接地信号评分、落选存
  `phase4_candidates.json`、同 epoch 防重烧。

未做：merge/reparent/split-existing、prune 产物归档、manager
手术免升级直达、生成式 holdout、双裁判 panel、真实 pilot。

## 第四批（对账闭环 / partial_delivery 降级）

- F1 终局往 attempt 账本记对账行：预测 net/score/estimates
  vs 实际 tokens/返工/每成功成本/estimate_ratio，同 unit+epoch
  去重、无预测不编造；`calibration.reconciliation_summary`
  只读汇总（n<20 不调权重）。评分权重校准从此有数据地基。
- partial_delivery 结构化：失败子必须有合法处置
  （degraded/pruned 列未满足清单、replaced_by 指向已完成
  替代者）才可完成，scorecard 标 `degraded` 不冒充 ready；
  无处置仍硬拦。不再全有全无，也不再无记录放行。

## 第五批（生成式 holdout / 双裁判 panel / 快照口径修复）

- 生成式 holdout：无用户判据的 build 类在 C1 前由独立 verify
  角色生成，控制面直落私有区 + sha256 承诺，executor 全程
  不可见；恒真/危险/失败整批 degraded 不编造。
- 双裁判 panel 按需：大树（Unit≥12/文件≥20）或 degraded 且
  确定性闸全绿时才启用，infra 不烧轮次。
- 快照口径修复：F1 快照 = HEAD + 工作区当前形态（未提交
  交付产物），避免 verify 找不到刚交付文件误判产物失败。

## 第六批（Pilot 落地包）

- `eval_paper.py` 新增 `pilot-preflight` / `pilot` 子命令（`preflight` 为 live 就绪 fail-closed 检查）与
  `collect --md`：preflight 校验任务集（hidden 验收/预算帽/
  family）、两臂齐全、live 供给（key_env 是否配置、本地网关
  TCP 连通、model-rank 有 alive 条目）、续跑账本可读，缺供给
  明确报错拒绝假跑；pilot 一条命令 preflight → run-matrix
  （断点续跑）→ 判读报告 md+json，live 须 `--yes-live`。
- 判读机械化：passed 配对差 + bootstrap CI + 置换 p + 每成功
  成本比 + capability_claim 门槛（全 live/用量全已知/配对
  ≥10 题/两臂格子齐/供给 sha 一致），输出 go/no-go/
  inconclusive/not_claimable 与分 family 差。门槛不满足只报
  数字、不下结论。
- fake 一键 smoke 实测：20 格跑通、报告 not_claimable、重跑
  断点续跑 0 新跑。真实 pilot 仍未跑（本环境无供给，preflight
  live 如实拒绝）——在用户机器一条命令即可。

## 第七批（树手术 reparent / merge 执行接线）

- `tree_surgery.reparent_plan` / `merge_plan` 纯计划 + governance
  安全点队列 `reparent_subtree` / `merge_siblings` 执行（journal
  + epoch/rev CAS + 幂等重放，与 prune/rebalance 同路径）。
- reparent：环/终态冻结/活跃 attempt/份额守恒（新父级子合计
  ≤0.85）/依赖等待环显式拒绝；指令须挂目标现父级。
- merge：同父兄弟、absorbed 退役 superseded_by survivor、子
  Unit 收养改挂、依赖边改指 survivor、份额合并超限拒绝、
  kind 冲突拒绝静默合并契约。
- 未做：manager 手术免升级直达、prune 产物归档、merge 后
  survivor 计划自动重规划（靠既有治理指令注入）。

## 第八批（证据账本：explorer/planner 证据闭环进 C4）

- `flow/evidence_ledger.py`：调查回读、explorer 聚合工件、
  接地耦合图统一为带 id 条目（来源/置信/哈希，置信为未校准
  来源口径初值）；调查回读落 `evidence_ledger.json`。
- C4 prompt 给证据 id 清单，children 用 `evidence_refs` 引用；
  未知 id 确定性拒绝（伪造证据），写集重叠程序推断映射标
  inferred，无证据子目标显式 unbacked 落决策账本 + 事件。
- 计划评分新增 evidence_coverage 维度（权重 0.10，经济学
  0.35→0.30、契约完整 0.10→0.05，未校准）。
- 未做：证据引用与实际返工/成本的事后归因（对账分组已可
  按 coverage 切，权重校准等真实数据 n≥20）。

## 第九批（分解质量事后评分：证据闭环下半）

- 对账行新增 `predicted_evidence_coverage`（决策账本 coverage
  优先、plan_score 维度兜底），预测三件套 net/score/coverage
  与实际成败/返工/每成功成本/estimate_ratio 同账可比。
- `calibration.decomposition_review` 只读分桶报告（coverage/
  score/net 三组桶 + unknown 桶不冒充 0 + Pearson 相关），
  `scripts/decomposition-review.py --topic-dir/--attempts`
  出 markdown；n<20 只报告不调权重（既有护栏）。
- n≥20 且高低桶各 ≥10、信号差够大时生成权重建议，只落
  建议账本 `pending_review`（指纹幂等），永不自动改
  plan_scoring 权重——确认走人工/校准环。
- 未做：真实数据归因（等真实运行积累对账行）；建议确认后
  的权重应用仍走 tune 纪律人工触发。

## 第十批（预算收敛模式状态机）

- soft_exceeded 单点布尔升级为五级状态机 normal/watch/
  converge/reserve_only/exhausted（0.70/0.85/0.95/1.00），
  压力比取各维度 spent/cap 最大值，无帽不编造压力。
- 动作逐级收紧：watch 停第二候选；converge 停新动态委派
  （replaces_unit_id 恢复重试豁免）+ wave=1；reserve_only
  只保整合/验证/返工。升级立即、降级过 0.05 迟滞带防抖。
- 根状态落 inherit_context + 变化事件；planner 信封文本
  显示状态与压力比。硬帽硬停口径不变。
- 未做：burn-rate 份额再分配、关键路径优先（候选①②）；
  阈值未用真实账本校准。

## 第十一批（关键路径优先调度）

- 新纯模块 `flow/critical_path.py`：dependents 图最长下游链，
  节点权重 = 剩余预算份额（share_path × 剩余比例，有
  estimates 才扣已耗）；终态/retired 不计入不穿越，环边
  截断标记不崩（环的 fail-closed 仍归调度刷新）。
- `_ready_priority` 评分叠加链长×20：窄而深的长链压过
  宽而浅的 downstream 计数；整合优先/老化封顶不变。
- 收敛模式 wave_cap 时只跑关键路径 ready（链长 ≥ 最大
  ×0.9），整合相位保留，非关键本拍不补位、下一拍重算；
  过滤留 `critical_path_only` 事件。
- 未做：链长权重 20 与容差 0.9 未用真实账本校准；
  burn-rate 份额再分配仍未做。

## 第十二批（burn-rate 份额再分配）

- `tree_surgery.burn_rate_rebalance` 纯函数：投影终局消耗比
  = 已耗比/进度比（线性外推显式标注），投影 >1.0 的未终态子
  在烧光前（事后 80% 饥饿线之前）从 headroom 与投影 <0.5
  闲置兄弟调剂；donor 保留投影等值×1.25 安全垫，增幅封顶
  现份额 50%，守恒/下限/终态冻结与 rebalance 一致。
- 无消耗/进度数据或进度 <0.1 样本太小列 unknown 不编造速率；
  runner 进度信号：容器子树终态占比、叶子阶段序位封顶 0.8。
- `_maybe_auto_rebalance` 改 burn-rate 优先、事后失衡兜底，
  同一 governance 队列 journal/CAS/幂等路径，来源落账。
- 未做：投影阈值/安全垫未用真实账本校准；速率非线性
  （返工突发）靠下一拍重算，不做预测承诺。

## 第十三批（checker 验证强度分级）

- 新纯模块 `flow/verify_tier.py`：spec 风险词/写集规模/
  证据账本 hub 命中/接地信号定 low/standard/high 三级。
  分级只做加法：low/standard 与分级前口径完全一致（不加
  税不降级）；high 级 direct 不再跳过 E1 模型审查、checker
  必须跨家族独立、pass 阈值抬到 0.65（与 family_degraded
  取 max，单家族不绕过）、材料深度翻倍。
- 接线 E1（`_explore_or_execute` + `_check(verify_tier=)`）；
  等级与命中理由落 verdict 与 attempt 账本
  （`verify_tier` 字段），对账可按 tier 分组校准阈值。
- 未做：C2/C3 未接分级（E1 先行验证口径）；阈值
  （写集 8/信号 0.7/pass 0.65）未用真实账本校准。

## 第十四批（失败恢复策略分级）

- `flow/recovery_policy.py` 纯函数：失败分类（verify/checker/
  infra/budget/unknown）×剩余预算比×证据覆盖×尝试轮次×健康
  兄弟 → 建议路径（局部返工/换策略重试/降级/剪枝/等 infra/
  升级人工）+理由。infra 不烧返工、预算将尽不开新重试、证据
  薄弱换策略、checker 连 reject 换策略；未知输入标 unknown
  不编造。
- 接入 partial 决策点：每失败行落 recovery_recommendation，
  事件带 recovery_paths；父级处置与建议不一致落
  recovery_override 记录可对账。建议是默认路径不是硬闸。

## 第十五批（上下文预算分配质量）

- 新纯模块 `flow/context_allocation.py`：父级整合 prompt 的
  子结果份额按失败状态/关键路径权重（dependents/显式权重）/
  证据覆盖/预算份额定权重，失败（240）>关键路径（200）>
  普通（80）>健康叶子（40）保底，剩余权重水位填充；信号
  缺席不编造（无信号=叶子基线并标注）。
- `bounded_child_results` 接入分配（替代均分）；失败行
  phase/failure_reason 此前被 shape 整个丢掉，现必须进有界
  摘要；截断紧凑标注丢弃量（s/a/f），标注预留进预算计算、
  超限从低 tier 摘要回收不撑破硬预算；runner 注入兄弟
  dependents 数作关键路径代理。
- 未做：权重/保底阈值未用真实账本校准；任务书/证据包与
  子结果间的跨类分配未做（本批只治子结果内部均分）。

## 第十六批（equal-budget 任务集扩容与难度分层）

- 任务集 10→20 题：新增 refactor/debug/long_horizon/
  integration/performance 五 family 各 2，原五 family 不变；
  十 family 各 2。难度 easy6/medium9/hard5（依据文件数/
  估计步骤数 `estimated_steps`），预算帽 200k/300k/500k
  分层，单臂合计 6.4M token 帽。
- 逐题初始隐藏验收全失败实测（20/20 rc=1）；新 10 题参考解
  逐题验证可解（解不入库，避免泄漏）。可复跑校验：
  `python3 scripts/validate-pilot-tasks.py`（schema/难度帽/
  两集同步/初始全失败，超时单独标注）。
- 难度口径三处单一事实：validator / eval_paper preflight /
  quad_bench validate_manifest 同表执法，帽与难度不一致
  preflight 拒绝；quad_bench fake/command 两路逐题帽执法
  （行内带 difficulty 与逐题 budget）。
- 未做：难度标注未经真实通过率校准（estimated_steps 是
  设计估计）；真实 pilot 仍未跑，20 题 k=3 帽上限 38.4M，
  先 k=1 看量级。

## 第十七批（能力账本聚合报告）

- `scripts/capability-report.py --topic-dir <dir> [--md/--json]`：
  只读聚合六处分散账本为一份 markdown——拆分预测 vs 实际
  （calibration 对账口径）、证据覆盖分布、验证 tier 返工率、
  恢复建议采纳率（待决不计分母、推翻单列）、收敛状态历史、
  每成功成本滑动趋势。无数据显式标注（—/无记录），不编造。
- 聚合纯函数 `flow/capability_report.py` 复用 calibration /
  attempt_ledger / recovery_policy 既有口径，不另造指标。
- 未做：真实账本数据下的趋势判读（等真实运行积累）；
  报告未接 dashboard（CLI 先行）。

## 第十八批（第二候选证据对称 + 落选 regret）

- 修复评分不对称：首候选 plan_score 原在证据标注前计算
  （只计显式引用率），第二候选在标注后（含推断半权重），
  比较系统性低估首候选；现统一标注后评分，第二候选
  prompt 补 evidence_refs 指令。
- 落选事后价值：`plan_scoring.candidate_regret` 纯函数 +
  对账行字段（candidate_margin/runner_up_score/
  candidate_regret/regret_close_call/runner_evidence_*），
  字面 regret、close-call、证据优势三信号分开记。

## 第十九批（生成式 holdout 判据质量）

- 新模块 `flow/holdout_quality.py`：承诺落账前三重评估——
  空目录初始态实测（同一沙箱 verify 通道）剔除初始就通过的
  无判定力命令，环境不可执行标 unknown 不误杀；行为覆盖
  分类（existence/behavior/unknown），全部仅存在性标 weak
  随承诺落账、终审 detail 可见，不静默当强判据；冗余
  （归一重复/同目标同类/token 高重叠）剔除。全部被剔整批
  degraded（no_discriminating_commands）。quality 不含命令
  原文，进事件账本与 final_verify 结果。
- 未校准：冗余 Jaccard 0.85、实测超时 15s 为初值；判据
  强度与终审拦截率的事后归因等真实数据。

## 整合附录（第二十批自检，2026-12-22）

全量本地回归（sandbox=off 模拟 CI）：186 过 / 4 失败 / 11 跳过。
失败判定：test-layering（新脚本直调 subprocess.run，真回归，
已改走 ExecPort）；test_quad_unit 3 项预算暂停（收敛状态落账
bump root rev 后 ready 快照未刷新致 CAS 冲突，真回归，已刷新）；
test_quad_sandbox 5 项与 test_unit_aggregation 1 项在 origin/main
同条件复现，属 sandbox=off/本地 git 环境基线，非本线回归。

### 高冲突文件本线改动摘要（供整合裁决）

- `flow/quad_runner.py`（+1243/−66，最大冲突面）：计量缝结算、
  C4 经济学+证据标注+第二候选、F1 快照复验/panel/回落单裁判、
  partial 处置+恢复建议、收敛状态机接线、关键路径调度、
  verify_tier 接线、holdout 生成。语义点：双裁判 panel 只在
  大树/degraded 且确定性闸全绿时启用，infra 回落单裁判独立
  终审（不降级放行）；与其它线若有终审改动，以「确定性闸先行、
  独立家族、infra 不挂死」为准合并。
- `flow/final_verify.py`（新）：干净快照复验，跳过 FAILED Unit
  判据（已记 partial 未满足清单），快照=HEAD+工作区形态。
- `flow/task_brief.py`（+176/−5）：holdout 私有区承诺+sha256+
  quality 持久化，用户判据不被生成判据偷换。
- capability_claim 单一源：`scripts/eval_paper.py` pilot 判读
  为能力结论口径（全 live/用量已知/配对≥10/供给一致才 claimable），
  `flow/quad_bench.py` 的 `_claim` 为 bench 行级门槛；两者若与
  其它线冲突，保留 eval_paper 判读为唯一能力结论来源，quad_bench
  只作行级标注。
- 其余新模块（tree_surgery/plan_scoring/evidence_ledger/
  critical_path/verify_tier/recovery_policy/context_allocation/
  holdout_quality/capability_report）为新增文件，冲突面低；
  `docs/ARCHITECTURE_ZH.md` §14.1 计数 122 与
  `docs/TESTING-INVENTORY.md` 需与其它线新测试合并后重数。

## 第二十一批（生成式 holdout 提交前复核与 strict 沙箱提示修正，2026-12-28）

- 真实缺陷：一次本地端到端验收中生成式 holdout 把 `longest_word("alpha beta gamma")`
  的等长并列期望写成 `"gamma"`（任务书为等长取最先出现，应为 `"alpha"`），导致
  正确实现被 F1 干净快照复验误杀并连续返工升级。生成 prompt 现要求断言前按
  任务书逐字核对边界规则（并列/等长/先后/大小写/空白/排序/空输入/异常）、
  优先不变量断言、字面量先重算。
- 提交前新增独立 `verify_holdout_review` 逐条复核：对每个 assert 找出任务书
  规则，涉及边界的必须重算；只剔除与任务书明确矛盾的整条命令，全部剔除则
  显式降级 `review_rejected_all`，复核失败/不可用保留原命令不阻断；复核发生在
  一次承诺 commit 之前，不改变 holdout 判据承诺后不可改写的纪律；事件只记
  `review_status`/`review_rejected` 不记命令原文。`test_holdout_panel.py` 覆盖
  保留/剔除/全拒/不可用四条路径。
- `context_budget` 的 Tier 3 提示改为如实说明 strict 沙箱只挂载工作区与任务包，
  宿主 repo/topic 路径不可达时不要反复重试或绕过沙箱（宽松沙箱仍全树只读可寻址）。
## 第二十二批（任务包重跑卫生、短 planner 角色说明与复核瞬时重试，2026-12-28）

- `prompt_pack.write_text_pack(..., prune=True)`：同一 task 重跑/返工重写文件包时
  清掉上一轮遗留且本轮不再生成的材料文件（例如 FEEDBACK.md / VISIBILITY.md），
  避免 agent 扫目录读到过期打回意见；`visibility_markdown` 抬头不再无条件声称
  Tier 3 全树可寻址，改为说明 strict 沙箱只挂载工作区与任务包、不可达时直接用已有材料。
- `roles/planner.md` 收短为与 executor/explorer 一致的任务型角色说明，去掉与 Quad
  任务会话不一致的旧 v2 JSON 任务图模板；控制面 C1/C4 结构化规划仍走独立 JSON 通道。
- `_review_generated_holdout` 对本地 CLI 瞬时失败重试一次后再判 unavailable；一次真实端到端
  验收 closed/succeeded（scorecard 100，F1 pass，holdout 5 条），
  运行轮次复核瞬时 unavailable 后独立真实模型复跑返回全 keep；单测覆盖重试成功路径。
