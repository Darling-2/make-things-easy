---
name: failed-units
description: "处理 Quad 单元失败与升级：定位 failed topic、查看 escalation 与介入流水、用受控升级决议重开或保留失败。适用于 flow status/topics 里出现 failed、或 quad-escalations 里有 open 升级的时候。"
license: MIT
metadata:
  author: "agent-stack"
  version: "1.0.0"
  tags: "quad, failed-unit, escalation, recovery, ops"
---

# Quad 单元失败 / 升级的真实恢复流程（failed-units）

## 先纠正一个旧误解

Quad Unit 是 agent-stack 的递归执行单元，**不是 systemd 服务**：没有
`journalctl -u <unit>`，也没有 `systemctl restart <unit>`。失败原因、缺陷
清单和证据都记在 topic 账本与 escalation 记录里，恢复只能走受控升级决议
（`quad-escalation-resolve`）。

## 什么时候用

- `python3 scripts/flow.py status` 或 `python3 scripts/flow.py topics --phase failed`
  里出现 `failed`；
- `python3 scripts/flow.py quad-escalations <topic>` 里看到 `status: open` 的升级记录；
- 需要决定一个失败 Unit 是 `reopen` 还是 `keep_failed`。

## 步骤

### 1. 看总览与失败 topic

```bash
python3 scripts/flow.py status
python3 scripts/flow.py topics --phase failed
```

`topics --phase failed` 列出 topic 级失败（含 `unit_id`、`terminal_outcome`）。
Unit 级失败看下一步的升级记录——它们不一定让整个 topic 变 failed。

### 2. 读升级记录（不要跳过）

```bash
python3 scripts/flow.py quad-escalations <topic> [unit]
```

每条 escalation 就是一次失败升级，重点字段：

| 字段 | 含义 |
|---|---|
| `escalation_id` | 决议时要传的 ID |
| `unit_id` | 失败 Unit |
| `unit_rev` / `epoch` | 决议时要传的 `--expected-rev` / `--expected-epoch` |
| `status` | `open`（待决议）/ 已决议 |
| `cause` / `gate` / `failed_from_phase` | 失败原因、卡在哪个门、从哪个相位失败 |
| `defects` / `verdict` / `reasons` | 缺陷清单、评分卡与判词 |
| `evidence` | 证据相对路径（如 `nodes/<unit>/checks/F1.json`） |

参数取值**以这份输出为准**，不要凭记忆猜 ID、rev 或 epoch。

### 3. 看介入流水与证据

```bash
python3 scripts/flow.py interventions <topic>
```

先读 `defects` / `verdict` / `evidence` 与介入流水，确认根因、是否已经有人
处理过，再决定 `reopen` 还是 `keep_failed`。智能恢复/打回前不看 escalation
与证据就重开，只会让同一个 fingerprint 再失败一次。

### 4. 下受控决议

```bash
# --decision 取 reopen（回到 failed_from_phase 续跑）或 keep_failed（保持失败并关闭升级）
python3 scripts/flow.py quad-escalation-resolve <topic> <unit> <escalation_id> \
  --decision reopen \
  --request-id <唯一请求ID> \
  --expected-rev <escalation.unit_rev> \
  --expected-epoch <escalation.epoch> \
  --reason "为什么这样决议" \
  --evidence "<escalation.evidence 里的相对路径>" \
  --by <你的名字>
```

- `--decision reopen`：回到 `failed_from_phase` 续跑；`keep_failed`：保持失败并关闭升级。
- `--request-id` 是幂等键：同一次决议重试复用同一个 ID，换决议要换新 ID。
- `--expected-rev` / `--expected-epoch` 与账本不一致会被冲突拒绝——说明 Unit 已被
  别处推进，回到第 2 步重读后再下决议。
- `--evidence` 可重复（append），至少给一条能核对的证据路径；`--reason` 写清依据。

### 5. 验证与记录

```bash
python3 scripts/flow.py quad-escalations <topic> <unit>   # status 应已不是 open
python3 scripts/flow.py status                              # reopen 后看是否离开 failed
python3 scripts/flow.py topics --phase failed
```

把 `escalation_id`、决议、`reason`、`evidence` 写进交接或报告。`keep_failed` 是
如实保留失败，不要写成"已恢复"。

## 坑

- **不要**对 Quad Unit 用 `journalctl` / `systemctl`：那是系统服务，不是执行单元。
- Unit 处于活动尝试、非 `FAILED` 相位、或控制态不是 `running` 时，决议会被拒；
  先解除暂停/隔离（如 `python3 scripts/flow.py quad-resume <topic> <unit> --request-id <ID> --expected-epoch <epoch>`），再决议。
- 同一 `error_fingerprint` 反复出现时，别反复 `reopen`：回到缺陷清单修根因，
  或补一个能拦住它的检查，再重开。
- `interventions` 是人工介入流水，不代替 escalation；两者都要看。
