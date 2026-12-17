# ADR-0003：外部交付回执箱

- 状态：Accepted
- 日期：2026-12-11（6.54.0）
- 相关：`store/delivery_outbox.py`、`flow/delivery_dispatch.py`、
  `gateways/external/api.py`、`plugins/agent_stack/`

## 背景

外部 Hermes 通过 `stack_submit` 提交目标后，Topic 可能几十分钟才关闭。
受理是同步的，完成是异步的；没有回执通道时，外部只能反复轮询 Topic 或去
控制台看，体验不像"一个 Agent"。

## 决策

- 外部提交带 `request_id` / `reply_to`，落在 `TopicTag`。
- Topic 终态时，`delivery_dispatch.finalize_topic` 先收口交付包，再写一条
  持久回执行（幂等 ID = `topic|request_id|outcome`）。
- 回执包含摘要、产物清单（path/bytes/sha256）、验证结论、`delivery_dir`。
- 投递默认写 `sent/<id>.json`；可选 `AGENT_STACK_DELIVERY_HOOK` 推真实渠道。
- 失败指数退避，超过上限转 `dead`；外部用 `stack_deliveries` 取回、
  `stack_delivery_ack` 确认。

## 后果

- at-least-once：极端情况下可能重复投递，靠幂等 ID 与外部 ack 去重。
- 回执行有界（summary/artifacts 上限），不把整份报告塞进回执。
- 回执是"交付已收口"的证据，不是"任务成功"的替代品；任务结果仍看 outcome
  与验证结论。
- 控制台尚未单列回执页；当前通过外部工具和 `flow deliveries` 查看。
