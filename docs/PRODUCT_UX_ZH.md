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
任务命令。默认只读探测；`setup --init` 是最小配置向导：
建数据目录、从样例生成 agents.json（已存在绝不覆盖）、
探测 PATH 上 agent CLI 并如实报告，不碰密钥。深度体检仍走
`agent-stack doctor` / diagnostics。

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

## 结构化决策（apps/decision.py）

- needs-human 行可带 `decision` schema：question / options
  （label+effect）/ default_if_no_decision / deadline（未知 null）。
- `flow.py ask <任务> --question ... --option "选项:后果"
  --default "..."` 是结构化写入入口，同问题幂等；写者缺字段
  构造即抛。驾驶舱优先结构化字段，旧自由文本行翻译兜底。
- 存量写者（autonomy/discovery/governance）迁移到 decision_row
  是后续批次，schema 已就绪。

## 未完成（诚实标注）

- 驾驶舱页面已落地为独立 `/cockpit`（待我决定队列 + 任务卡 +
  决策按钮/暂停/恢复/验收，与 CLI 同源动作白名单）；2026-12-26
  已从控制台导航与总览「待你处理」卡提供直达入口（不再隐形），
  默认入口仍为 `/console`；是否升默认入口或折进总览后删除，待
  后续产品决定。flow/obs 降为下钻、删重复轮询随该决策推进。
- brief 版本化 amendment（改目标使受影响计划失效的显式账本）
  尚未落地；pause --instruction 是当前等价路径。
- doctor --full 仍是 bash 内部清单；quick 已收敛，full 待迁移
  到 diagnostics 结构。
