---
name: failed-units
description: "处理 Quad 单元失败与升级：定位 failed topic、读 escalation 与介入流水、用受控升级决议重开或保留失败。适用于 flow status/topics 出现 failed，或 quad-escalations 里有 open 升级的时候。"
version: "1.0.0"
stub: true
---

# failed-units（发现存根）

触发条件见上方 `description`。本文件只保留发现信息；完整指南不写死在这里
（避免与运行版本漂移），按当前运行版本取：

    agent-stack skills get failed-units

仓库内置权威正文：`skills/failed-units/guide.md`；用户技能目录
`~/.agent-stack/skills/<name>/SKILL.md` 由 `agent-stack skills publish` 维护。
