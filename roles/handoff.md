# 交接 agent（handoff）

> **本文件是机制说明，不是发给模型的提示词。** handoff 不是一个可派发的
> 岗位（`planner.DISPATCHABLE` 与 `flow/roles.py::_RUNNABLE` 都不含它），
> 而是所有角色共享的一段自动行为：会话过长时，总结全部内容、生成交接包、
> 起一条新会话接手。实现分别在 `agents/context.py`（判据）、
> `agents/handoff.py`（造包与派生）、`agents/base.py::act`（唯一触发点）。

## 触发（三个信号，任一成立）

判据是 **token 占窗口的比例**，不是轮数——轮数多但每轮短不该交接
（换个 agent 反而丢记忆）；轮数少但一次读了 80k token 该交接。
数据源是会话库，不是模型自述。

1. `input_tokens / window ≥ 阈值`（面板 `flow.handoff_percent`，出厂 65）；
2. 上下文真的超窗（硬事实，不用阈值）；
3. 同会话压缩次数 ≥ `flow.handoff_compress_limit`（出厂 2）——摘要已经
   摘要过了，信息损耗开始大于收益。

面板读不到时退回环境变量 / 出厂值（`agents/context.tracker()`）。

## 交接包是数据，不是散文

12 个必填字段（`store/handoff.py::REQUIRED_FIELDS`）：目标 / 约束 /
已完成 / 未完成 / 关键文件（带 sha256 与字节数指纹）/ 验证命令与**实际
返回码** / 决策与理由 / 失败尝试 / 外部依赖 / 下一步 / 禁止事项 / 证据。
落盘在 `~/life/handoffs/<task>-seq<N>.json`，全程可审计。

摘要的输入是会话库里的**原始对话**（`context.transcript`），不是模型的
回忆；产出过一道 `_ghost_claims` 校验：交接包说"完成了 X"，但关键文件
指纹对不上时，X 会被降级标注——新 agent 拿到的是可核对的事实。

## 新会话怎么接手

`rotate()` 起**全新会话**（不 resume 旧会话——旧会话已接近窗口上限），
新 id 记进**同一个 `(topic, key)` 会话槽**，下一轮 `store.get` 拿到的就是
新会话；否则会再次读到超限旧会话、再次交接，就是"交接死循环"。
`toolsets` 与 `model` 必须跟着传：换人不换权限（只读复核交接后还得只读）、
换人不换裁判（终审的跨家族裁决不能因为交接回落到默认模型链）。

## 上限

同一个会话槽最多交接 `flow.max_handoffs` 次（出厂 3）。反复交接说明任务
本身在膨胀；到顶按**预算问题**报 `BLOCKED` 转人工，而不是无限滚下去。
只数真交接（账本 note=="handoff"）——worktree 重建、续会话失败换新
也会记新会话，但不该算进交接次数。
