# ADR-0006：保持模块化单体 + 单 driver 租约，不做服务化

- 状态：**Accepted**（决策即现状，非新增改动）
- 日期：2026-12-27（补记；原评审提案于同日 [系统架构评审与目标架构设计.md](../../analysis/系统架构评审与目标架构设计.md) §6）
- 相关：`ops/engine.py`（唯一 driver 租约）、`runtime/capacity.py`（单机容量准入）、
  `pyproject.toml`（`dependencies = []`）、AGENTS.md §2

## 上下文

编排层约 4 万行、单进程、线程池 + 子进程会话；准入以单机内存为计量单位；
`dependencies = []` 是硬约束；目标部署是单机 / Raspberry Pi / 个人 Mac。
失败隔离已由「租约 + CAS + 事件信封 + 四态检查」提供。

## 决策

保留**单进程控制面 + 单 driver 租约**；不把编排拆成微服务，也不引入多进程 worker。
失败隔离靠租约、CAS、事件信封（F3）而不是进程边界；并发靠容量准入
（`runtime/capacity.py`，最小占用单位 = 一次 agent 会话）。

## 备选（未采用）

- **微服务拆分**：拒绝——一致性成本、零依赖姿态、Pi 上跑不动。
- **多进程 worker**：推迟——目前没有吞吐证据说明线程池不够，CPU 密集段先靠
  `concurrency.system_budget_mb` 与线程预算约束。

## 后果

- 正面：运维简单（systemd --user 一个 `agent-flow` 推进器）、问题定位单一时间线、
  事件账本天然单调（单写者）。
- 负面：CPU 密集段互相拖慢；多机 / 多租户需求出现时须重开本 ADR（评审 §7 已记）。