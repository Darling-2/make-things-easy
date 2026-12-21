# 能力上限与分解质量（feat/capability-ceiling）

结论先说：此前系统擅长拒绝格式不完整的计划，却没有机制证明
“这个拆法比 solo / 另一种拆法更好”——经济学闸门不在主拆分
路径、planner/checker 成本记 0、校准分组键恒空、单 agent
基线臂已退役。本批把计量、接地信号、经济学、校准、对照实验
五条线接进主路径；**系统优于单 agent 仍未证明**，真实 pilot
跑完前不许宣称。

## 本批落地

1. **统一计量缝**：网关每次真实 HTTP 调用往 `attempts.Meter`
   累加 in/out token；planner/checker/交接摘要结算按实际入账，
   上游不回 usage 按预留估算收费并标注 estimated——未知不等于
   免费。此前规划与审查恒记 0，硬预算闸只约束会话 token，
   equal-budget 在计量层就不成立。
2. **接地信号**：`planner_evidence` 升级为相关性排名索引 +
   Python 导入耦合图（hub = 共享状态热点）；`grounded_signals`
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
   门槛（真实模式/用量全已知/模型一致/≥10 题）。
7. **真任务集**：`eval/equal-budget-pilot.json` 10 题五 family
   各 2（真代码/真 bug/接口迁移/故障注入/长上下文定位），
   初始状态隐藏验收全部失败（已逐题验证不是已解题）；
   `quad-bench-pilot.json` 同步替换玩具题。

## 怎么跑真实 pilot

```bash
# smoke：fake 只验管道（capability_claim=false）
python3 scripts/eval_paper.py run-matrix \
  --task eval/equal-budget-pilot.json --arms Q1,S1 --k 1 \
  --executor fake --budget-tokens 300000 --out /tmp/smoke.jsonl

# 真实 pilot：烧真实额度，先确认供给与预算
python3 scripts/eval_paper.py run-matrix \
  --task eval/equal-budget-pilot.json --arms Q1,S1 --k 3 \
  --executor live --budget-tokens 300000 --out ~/life/eval/pilot.jsonl
python3 scripts/eval_paper.py collect \
  --runs ~/life/eval/pilot.jsonl --base S1
```

## 判读标准（预注册，跑前钉死）

- 10 题 × k=3 只能检出大效应（≥25pp 量级）；题数才是有效
  样本，同题重复是伪重复，不冒充 n。
- go：配对差点估计 ≥ +10pp 且 CI 下界 > −5pp、每成功成本
  ≤ S1 的 1.5 倍 → 扩到 20–40 题确证。
- no-go：点估计 ≤ 0 → 先修分解经济学/调度再测，不加题掩盖。
- 中间地带：加题不加 k。分 family 看：parallel_breadth 应赢、
  coupled_negative 不应输太多；负对照输很多而 breadth 没赢
  = 拆分闸太松，是可行动诊断。

## 未证明 / 已知限制

- 真实 pilot 未跑（本环境无真实模型供给）；fake 结果不代表能力。
- S1 会话用量累计/delta 语义按保守口径取增量，未知用量行
  `capability_claim=false`；CLI agent 无用量回报时成本不可比。
- 接地耦合只覆盖 Python 导入图；其他语言回落自报信号。
- 多候选分解、树手术一等化、F1 干净快照重跑 verify 仍是
  下一批（见审计结论），不在本批冒充完成。
