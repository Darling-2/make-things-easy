# ADR-0002：单 driver 租约

- 状态：Accepted
- 日期：2026-11（随 flow 服务落地）
- 相关：`ops/engine.py`、`scripts/flow.py`、`systemd/agent-flow.service`

## 背景

Topic/Unit 的推进是"读状态 → 调模型 → 写状态"。如果 CLI、控制台、常驻服务
同时推进同一个 Topic，会重复调用模型、重复合并、甚至互相覆盖状态。
多主推进是这类系统最常见的事故源。

## 决策

- 同一时刻只允许一个 driver 推进：`ops/engine.py` 用租约文件 + 进程/心跳判定
  "谁是司机"。
- `agent-flow.service` 是默认 driver；CLI 的 `flow run` 只问引擎，不自行裁决。
- 控制台/外部工具只读或写"请求"，不直接 step Topic。
- 服务 active 只说明进程在跑；新代码是否生效看 `agent-stack doctor` 的 `running_stale` 与源码
  哈希判断部署是否真的生效。

## 后果

- 不能靠多开 flow 进程横向扩展；并发靠 Unit/task 级并行与模型会话池。
- driver 崩溃由 supervisor 拉起，租约过期后接管。
- 所有推进入口必须先拿租约；绕过租约的脚本视为 bug。
