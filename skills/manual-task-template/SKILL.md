---
name: manual-task-template
description: "手工任务→技能的起稿模板：把反复手工执行的步骤写成可复用的技能目录（SKILL.md + guide.md + run.sh）。适用于同一手工任务做了第二次、步骤已固定、要沉淀给下次复用的时候。复制到新技能目录再填写。"
version: "0.1"
stub: true
---

# manual-task-template（发现存根）

触发条件见上方 `description`。本文件只保留发现信息；完整指南不写死在这里
（避免与运行版本漂移），按当前运行版本取：

    agent-stack skills get manual-task-template

仓库内置权威正文：`skills/manual-task-template/guide.md`；用户技能目录
`~/.agent-stack/skills/<name>/SKILL.md` 由 `agent-stack skills publish` 维护。
