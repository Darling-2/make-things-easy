---
name: daily-refresh
description: "每日刷新：刷新 ~/life/SYSTEM-STATUS.md 系统状态卡并打印 flow.py status 总览。适用于手动触发每日刷新、定时任务入口、或开工前确认系统当前状态。入口脚本 skills/daily-refresh/refresh.sh 支持 --help。"
version: "1.0.0"
stub: true
---

# daily-refresh（发现存根）

触发条件见上方 `description`。本文件只保留发现信息；完整指南不写死在这里
（避免与运行版本漂移），按当前运行版本取：

    agent-stack skills get daily-refresh

仓库内置权威正文：`skills/daily-refresh/guide.md`；用户技能目录
`~/.agent-stack/skills/<name>/SKILL.md` 由 `agent-stack skills publish` 维护。
