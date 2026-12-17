---
name: agent-stack
description: "Use when the user asks to run a big task on the Pi's multi-agent system (agent-stack), submit goals to it, check its progress, intervene in a running topic, or read its delivery reports. Covers the stack_* tools, the web console, and the etiquette of the two entry lines."
version: 1.0.0
author: agent-stack
license: MIT
platforms: [linux]
metadata:
  hermes:
    tags: [agent-stack, multi-agent, orchestration, console, delivery]
---

# agent-stack —— 树莓派多智能体系统的使用手册

## 这是什么

`~/agent-stack` 是一台跑在树莓派上的多智能体交付系统：接目标 → 规划 → 并行执行 →
验证 → 跨家族盲审 → 合并 → 终审 → 交付。每一步都要客观证据（命令退出码、测试数、
另一个模型家族的裁决），不接受"我觉得做完了"。

你（外部 Hermes）通过五个 `stack_*` 工具与它协作，这些都是**注册好的插件工具**，
直接调用即可。

## 五个工具

| 工具 | 什么时候用 | 返回什么 |
|---|---|---|
| `stack_status` | 想知道系统整体在干什么 | 阶段、在飞工作流、队列、健康、你的提交额度、`how_to` 提示 |
| `stack_topics` | 想列出所有 topic | 每条的名字/阶段/优先级/来源 |
| `stack_workstreams` | 想看某条 topic 的细节 | 工作流（子任务）与各自轮数 |
| `stack_submit` | 有一个**复杂目标**要交给它 | 立项结果（topic 名、优先级、抢占列表） |
| `stack_handoff` | 想读某工作流的交接包 | 12 段结构化交接包（换班时的完整上下文） |

## 提交目标（最重要的一条）

**复杂目标才值得交给它**：需要多步执行、多文件协作、集成验证的事。
单句小请求（"写个周报""改个配置""回答个问题"）系统会直接拒绝——那种活
你自己做更快。这是刻意的复杂度闸门。

- 好的目标："重构调度层并把评测管道接上，迁移数据库后部署验证"
- 差的目标："帮我写个 hello world"

提交后会自动打 P0 优先级并**抢占在飞工作流**（它们在阶段边界让路，办完恢复）。
有每日提交配额（`stack_status` 里的 `submit_quota`），重复提交同一目标不重复占额。

## 网页控制台（可视化操作）

```
http://<host>:9200/console?t=<DASH_TOKEN>
```

`DASH_TOKEN` 在 `~/agent-stack/config/private/secrets.env`（兼容旧版 `config/stack.env`，`grep DASH_TOKEN` 取值）。
控制台五页：**总览**（引擎/租约/急停/设备/在飞）、**主题**（每条 topic 的阶段、
轮数、介入流水、事件）、**架构**、**设置**（全部参数旋钮+预设）、**事件**（全流水）。
可以在这里直接：暂停/恢复/重试/介入/提交/调旋钮。每 5 秒自动刷新。

## 人工介入（网页或 CLI）

网页：主题详情页 → 写 prompt → 选 scope：
- `plan` 打回规划部 / `workstream` 只打回某张工单（已完成部分不作废）/
  `assembly` 打回总装 / `final` 带意见重审 / `topic` 只带话不动阶段。

CLI：`python3 ~/agent-stack/scripts/flow.py intervene <topic> "你的话" --scope plan`

介入会清零该阶段轮数计数（新方向不算旧账）；**没跑成不算送达**（上游 429 时
你的话留在队列里，下一轮自动再喂）。

## 交付与报告

- 交付报告落 `~/life/reports/<topic>-<时间戳>.md`；
- 手机 Telegram 会收到 `✅ 交付：<topic>` 摘要（同一份 24h 内只推一次）；
- 终审裁判与生产者**异家族**（防同门放水），裁决独立性标注 `cross`。

## 礼仪与故障手册

- **别刷提交**：一条大目标在跑时，先看 `stack_topics` 再决定要不要加塞。
- **阶段卡住**：`PAUSED (flow:upstream)` = 上游 429 自暂停，按冷却自动恢复，
  别动它；`PAUSED (flow:manual)` = 人按的停，只有控制台/CLI 能恢复。
- **failed 的 topic** 自主线会自动带缺陷清单重试（有上限），超限才转人工——
  你不需要替它重试，除非人点名。
- **终审裁判在日志里**（`终审裁判=… rank=…`）；对裁决有异议走人工介入，别绕过闸门。
- 急停/恢复：`bash ~/agent-stack/bin/agent-stack halt | resume`。

## 一分钟上手

```
1. stack_status                     # 看系统空不空、自己还有几次提交额度
2. stack_submit {"goal": "…复杂目标…"}
3. stack_topics                     # 拿到 topic 名
4. stack_workstreams {"topic": "<名>"}   # 看它拆成了哪几部分、各自几轮
5. 网页控制台盯进度；需要纠偏就 intervene
6. 完成后读 ~/life/reports/ 里的交付报告
```

## 让用户看见（Bot Desktop 展示通道）

运行环境可以提供桌面远程访问；认证信息必须通过本机安全配置传递，不要写入仓库或日志。
要把某个网页展示给用户：

```bash
DISPLAY=:20 XAUTHORITY=$HOME/.hermes/bot-desktop/Xauthority \
  nohup $HOME/.hermes/tools/chromium-1208/chrome-linux/chrome --new-window "<url>" \
  --user-data-dir=$HOME/.hermes/bot-desktop/chrome-profile >/dev/null 2>&1 &
```

注意：必须用 hermes 自管 chrome（1208 版）；snap chromium 沙箱读不到 Xauthority。
无头截图/抓取走 agent-browser（同一 chrome，AGENT_BROWSER_EXECUTABLE_PATH）。
