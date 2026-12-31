---
name: daily-refresh
description: "每日刷新：刷新 ~/life/SYSTEM-STATUS.md 系统状态卡并打印 flow.py status 总览。适用于手动触发每日刷新、定时任务入口、或开工前想确认系统当前状态的时候。可运行 skills/daily-refresh/refresh.sh（支持 --help）。"
license: MIT
metadata:
  author: "agent-stack"
  version: "1.0.0"
  tags: "daily-refresh, system-status, ops, scheduled"
---

# 每日刷新（daily-refresh）

## 这条技能做什么

把"每日刷新"落成两条**真实存在**的命令，按顺序执行，不调用模型：

| 顺序 | 命令 | 作用 |
|---|---|---|
| 1 | `python3 scripts/system_status.py` | 刷新 `~/life/SYSTEM-STATUS.md` 系统状态卡（版本、git HEAD、服务状态、交付指标、最近交付等） |
| 2 | `python3 scripts/flow.py status` | 打印流程总览（topic 各相位数量、在飞任务、队列） |

入口脚本 `skills/daily-refresh/refresh.sh` 只是把这两条按序跑一遍，根目录
`ROOT` 由脚本位置推导（`skills/daily-refresh/../..`），因此从任意当前目录调用都可以。

## 什么时候用

- 定时任务（launchd / systemd timer / cron）每天触发一次；
- 你要读 `~/life/SYSTEM-STATUS.md` 之前，先确认它是刚刷新的；
- 想快速看系统当前状态（topic 相位分布、在飞任务）。

## 怎么跑

```bash
bash skills/daily-refresh/refresh.sh --help   # 只看用法，退出码 0
bash skills/daily-refresh/refresh.sh          # 跑完整刷新
```

也可以单独跑其中一条：

```bash
python3 scripts/system_status.py
python3 scripts/flow.py status
```

## 成功判据

- `refresh.sh --help` 退出码 0，打印用法；
- `refresh.sh` 退出码 0，先输出 `SYSTEM-STATUS.md 已刷新（<路径>）`，再输出 `flow.py status` 的 JSON；
- 任一条失败，脚本以非零退出码结束（`set -euo pipefail`），不会静默当成功。

## 坑

- 旧文档里那个不存在的中间刷新脚本已废弃：仓库里没有它，每日刷新就是上面两条命令。
- 脚本必须在仓库内运行（它按自身位置推导 `ROOT`）；不要复制到仓库外单独用。
- `system_status.py` 写的是 `~/life/SYSTEM-STATUS.md`（运行状态，不进仓库）；
  仓库里不存运行数据，别把状态卡提交回仓库。
- 状态卡是只读快照，不是控制面；要改流程状态用 `python3 scripts/flow.py` 的
  对应子命令，不要手改状态卡。
