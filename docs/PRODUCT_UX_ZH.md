# 产品与交互：任务驾驶舱契约

> 2026-12-22 产品审计结论：系统是「运维控制台」不是「任务驾驶舱」。
> 数据层投影约 20 份各算状态，第一眼是机器健康；中途控制要人填
> unit_id/request_id/epoch；新用户十分钟跑不通第一个任务。
> 本页是产品面的收敛方向与已落地契约，代码为准。

## 人只记八个动词

```
setup     首次上手快速体检：能不能开始、先敲哪一条
submit    提交目标
cockpit   任务驾驶舱：现在干什么/卡在哪/花多少/还差什么/需要你什么
watch     盯着一个任务推进（终态/需你决定时退出，退出码可脚本化）
pause     暂停整个任务（--instruction 带新目标/约束，恢复时重规划）
resume    恢复暂停的任务（内部参数系统自解）
steer     中途补一句要求（不回退阶段；改目标用 pause --instruction）
result    看交付结果卡验收
```

内部命令（quad-pause/quad-resume/escalation 等）保留给脚本与调试，
不再作为人的入口宣传。`scripts/` 其余脚本是内部面。

## TaskCockpit v1 契约（apps/cockpit.py）

CLI `flow.py cockpit [--json]` 与 dashboard
`GET /api/console/cockpit` 共用同一份投影，前端/通知只渲染不算状态：

- `verdict`：一句话结论（几个需要你决定/卡住/在推进）。
- `attention[]`：待决定队列。needs-human 自由文本条目翻译成决策卡：
  问题、选项、每个选项的后果、不决定的默认结果、截止（未知明说）。
  特别地 resolve/snooze **不唤醒任务**，卡片上必须明说。
- `tasks[]`：人类状态枚举（needs_you/blocked/failed/paused/
  running/queued/done/legacy/unknown）、headline 一句人话、
  now（在干什么）、blocker（卡在哪、等谁）、progress（子任务
  完成比、还差什么）、spend（任务级 calls/token/活跃时长与预算
  对照）、decision、next_actions、freshness（停滞提示）。
- 纪律：读不到写 `null + unknown_reason` 不写 0；phase/gate/
  unit_id 等黑话不进 headline，翻译表只此一份；
  `next_actions` 只列当前状态真正可执行的动作，命令可直接复制。
- 金额不估算：没有价格事实源，编钱数比没有更糟；token 账本未
  记录时明说未知。

## 人话控制语义

- `pause <任务>`：根 Unit 闭包安全点暂停；带 `--instruction`
  则归档并在恢复时按新要求重规划（epoch+1）。这是「改目标/
  加硬约束」的正规入口。
- `resume <任务>`：pause_id/epoch 从账本自解，人不填内部参数。
- `steer <任务> "<要求>"`：落人工意见注入后续会话，**不回退**
  已完成阶段；与改目标的区别在输出里明说。
- 全部走既有受控机制（quad_intervention / intervention），
  审计与安全点语义不变；产品层只做参数解析与人话翻译。

## 错误契约（apps/user_error.py）

每个用户可见错误必须回答：发生了什么、为什么、下一步敲什么。
`UserError.next_cmd` 必填，缺失构造即抛——把 diagnostics 的
remedy 纪律推广为机制。人读与 JSON 双渲染同源；traceback 不进
用户面。watch 退出码：0 完成、1 失败、3 需要你决定、4 超时。

## 上手（apps/onboarding.py）

`agent-stack setup`（等价 `flow.py setup`，`doctor --quick` 亦通）
只查阻塞项（Python、agent 后端、数据目录），
结论先行、只给一条下一步、红项必带修法；ready 时直接给示例
任务命令。默认只读探测；`setup --init` 接 bootstrap 发现逻辑
（2026-12-30 批2）：探测 PATH 上 agent CLI 与活网关，生成
default 指向可用后端的 agents.json（已存在绝不覆盖、不碰
密钥）；探测不到任何后端不生成假配置、如实报阻塞给安装
指引。此前复制样例生成 hermes 配置的假向导已退役。深度
体检仍走 `agent-stack doctor` / diagnostics，四者分工见
docs/README.md §5。

## 验收（apps/acceptance.py）

- `accept <任务>` 记录验收收据（幂等），系统拿到人的结局信号。
- `reject <任务> --reason "..."` 记录打回收据并立链接原交付的
  返工任务（原目标+打回原因+原交付位置，在原成果上修正）；
  原任务保持 closed，终态证据不被改写；同因重复打回幂等。

## 修订（apps/amendment.py）

- `amend <任务> --goal/--constraint`：版本化修订账本
  （amendments.jsonl，前后 brief 哈希），确定性重建 brief，
  并暂停任务使恢复时按新任务书重规划；原始目标不改写，
  有效目标可回放；已交付拒绝修订，指向 reject。
- 驾驶舱投影含 amendment 版本与最近一条修订。

## 结构化决策（flow/human_decision.py + apps/decision.py）

- needs-human 行可带 `decision` schema：question / options
  （id+label+effect）/ default_if_no_decision / deadline
  （未知 null）。形状单一事实源在 flow 层
  `flow/human_decision.py`（flow 写者不能 import apps，
  形状下沉后两边共用）；写者缺字段构造即抛。
- 系统写者已迁移（2026-12-30 批3）：discovery 个人提案
  （approve/reject）、quad_governance 治理停机、decision_gate
  镜像（含 Orca gate，options/deadline/timeout 策略派生）、
  security-audit、patch-selfheal、life_archive。outbox 写者在
  store 冻结区，未迁移。
- 人点选业务选项落 `resolved.choice`，消费端优先读 choice
  （个人提案 approve→立项/reject→归档），note 关键词仅作
  旧行兜底；gate 裁决走 option，与 choice 不混用。
- `flow.py ask <任务> --question ... --option "选项:后果"
  --default "..."` 是人工结构化写入入口，同问题幂等、加锁
  落账、topic 校验存在。驾驶舱优先结构化字段，旧自由文本
  行翻译兜底。

## 同源收敛（2026-12-30 批4）

- console 总览 hero 主结论与待办卡改渲染 overview 内嵌的
  cockpit 摘要（verdict/attention，与 `/cockpit` 同一份投影）；
  机器健康（急停/服务失败/诊断）降为并列警示条，安全信号
  不被任务结论盖住。console 动作白名单补 gate_option/choice，
  与驾驶舱同 handler 形状。
- phase/state 标签单一事实源在后端 `apps/cockpit.labels()`，
  随 overview/pulse/cockpit 投影下发；console.js 已删自有
  译名表，读不到回退英文原词。obs 的 STAGE_CN 是限额阶段域，
  不是 phase 表。
- 轮询短期收敛：cockpit/flow 条件请求（ETag）+ 超时 +
  失败保留旧数据并标注已旧秒数；obs 限额轮询失败显形。
  SSE 事件流未做。
- docscheck 补刀：根 README 双语版纳入扫描、裸
  `agent-stack <cmd>` 与 `flow.py <cmd>` 核对、核心命令
  help 反向完整性（收窄清单，八动词核 flow.py --help）。

## 未完成（诚实标注）

- 默认入口仍为 `/console`；驾驶舱已补齐八动词 UI 形态与
  验收闭环、console 总览已同源，是否升 `/cockpit` 为默认
  入口或折进总览后删除，待用户决定（完整度对比：驾驶舱
  下任务/看进度/介入/验收/决策全通，缺运维下钻与设置；
  console 13 页签全能力，任务面已同源但信息密度高）。
- doctor 仍是 bash 内部清单（`--full` 开关不存在，参数被
  吞）；quick 已收敛，深度体检待迁移到 diagnostics 结构
  并给 CLI 入口。bin/agent-stack 八动词缺席与 resume 撞名
  （系统恢复 vs 任务恢复）待用户拍板改名方案。
- 待决通知催办未做：gate/治理/个人提案仍静默落账等
  dashboard；outbox 写者在 store 冻结区未迁移，驾驶舱
  outbox 批准/拒绝 affordance 未做（console 回执页是入口）。
- brief 版本化 amendment 已落地（apps/amendment.py，
  见上「修订」段），不再是未完成项。
