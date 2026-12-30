# Alma 与成熟程序复用对照（2026-12-30）

> 研究对象已核实：`yetone/alma`（MIT），AI agent harness + herdr GUI
> 客户端。Alma 让 Claude Code、Codex、pi 等外部 agent 继续运行在
> herdr 中，读取 transcript、识别等待输入/审批状态并回送回答；同时
> 自带多 provider agent、skills、MCP、浏览器与本地记忆。Alma 本体
> MIT，bundled third-party code 保留各自许可证；本文只借机制与协议
> 形状，未复制 Alma 代码。herdr / herdr-core 为 Apache-2.0 外部运行时。

## 结论

Alma 最值得学的不是 GUI，也不是把它的 Go/Node/移动端栈搬进 mte，
而是它被真实事故打磨出的**外部 agent 适配与监督层**：按执行环境
发现 agent、幂等启动并确认首条消息真正提交、session 绑定宁可
歧义不绑错、统一 transcript 事件、融合 hook/transcript/屏幕/进程
判状态、提问/审批结构化回送、失败显式分类。

但 Alma 是监督层，不是确定性交付控制面：它不掌握 Quad 分解、
预算信封、checker 独立性、verify-green merge、单一结算与交付
权威。mte 的主协议应走 **ACP（Agent Client Protocol）**——结构化
session/prompt/tool/permission/cancel 事件——herdr 只作可选终端
监督，transcript/屏幕解析只作观测与恢复证据，永不当完成证明。

## Adopt / Adapt / Reject

| 机制 | 裁决 | mte 落点 |
|---|---|---|
| ACP 结构化会话（initialize/session/new/load/prompt/update/permission/cancel） | **Adopt** | `agents/drivers/acp.py` 首选结构化驱动，替换 argv 模板 + stdout 刮取 + 状态猜测 |
| Alma 外部 agent 预设表（claude/codex/gemini/agy 的 ACP 启动命令与 install hint） | **Adopt 形状** | ACP driver `PRESETS` + manifest `acp_command`；不自动下载执行 vendor installer |
| 发现区分 installed / not_installed / unknown；按执行环境探测 | **Adopt** | registry descriptor `discovery_state`；login-shell 探测因执行 rc 风险只作显式 opt-in 后续项 |
| 幂等 launch、typed≠submitted≠turn_started、session 绑定置信等级 | **Adopt 设计** | 后续批次：launch journal + binding confidence，歧义 fail-closed |
| 统一 AgentEvent、append-only cursor、tool call/result 关联 | **Adopt 设计** | ACP `session/update` 为规范事件源；vendor transcript 只作辅助证据 |
| needs-input / working / done-unread 注意力模型、提问/审批按钮 | **Adapt** | decision gate 单一权威；ACP permission 进 tool approval，不新造账本 |
| skill 渐进披露、工具 catalog/active 分离、ToolSearch 只激活已准入工具 | **Adapt** | skill 是外部指令，`allowed-tools` 与 Unit 授权取交集；tool model 只排序不授权 |
| compaction checkpoint 确定性骨架 + hard-facts carry-over；retry 分类 + 双上限；postmortem→回归测试 | **Adopt 设计** | 后续批次移植到 session_compress / gateway retry；摘要永不作状态事实源 |
| MCP 健壮性（分页游标防环、工具名冲突、超时分层） | **Adapt** | 保留 mte sandbox/audit/approval；官方 SDK 作 optional extra 评估，server 自报安全不降审批 |
| magpie 模型供应 sidecar | **Adopt 外部程序** | 已有 preset；live 验证后收缩自研 provider 翻译/供应池，预算与家族独立性仍归 mte |
| herdr / herdr-core 终端监督 | **Adapt 可选** | 只作 driver boundary 后的监督面；不是 sandbox、不是权限 broker，socket 不得对 agent 可达 |
| beads backlog / AG-UI console 投影 | **Adapt 投影** | 不替换 Quad store / 内部事件账本 |
| Alma 默认 auto-approve、文件编辑不审批、headless `auto` | **Reject** | 与 sandbox 默认拒绝、工具审批不变量冲突；ACP permission 默认 ask、永不选 allow_always |
| 模型自行拆分/选工具授权/派 subagent 自证完成 | **Reject** | 程序掌握拆分/预算/验证/合并/交付；子结果只是证据 |
| 真实 Chrome 登录态、进程内插件、订阅账号 cloaking、静默模型降级 | **Reject** | 插件须 out-of-process + sandbox；fallback 必须显式标注并重新准入 |
| vendor Alma 全栈、屏幕刮取作主协议、transcript 文本作完成证据 | **Reject** | 维护面与证据等级都不成立 |

## 第一批已落地（本分支）

- 新增 ACP driver（Python stdlib NDJSON JSON-RPC，零新依赖）：
  initialize 能力协商、session/new、session/load 续跑（失败不静默
  新开）、session/prompt、agent_message_chunk 收集、tool_call/
  plan/usage_update 事件入 meta、session/request_permission 进
  mte tool approval（硬黑名单优先、默认 ask、只选 allow_once/
  reject_once）、超时发 session/cancel 后收尸、stderr 有界排空。
- clientCapabilities 明确声明 fs/terminal 不提供：agent 用自己的
  工具在 mte sandbox 内工作，ACP 不成为沙箱绕过通道。
- manifest 新增 `acp_command`/`acp_args`（claude/codex/gemini/
  opencode/goose/qwen/kimi/copilot/agy），registry 报告 acp 协议
  与 discovery_state；config 校验补齐全部驱动类型（含此前漏掉的
  orca/scripted/openai_agents/desktop）。
- 未证明：真实 Claude/Codex 等 ACP adapter 的 live 联调（本机无
  对应 adapter 与登录态）；fake ACP server 契约测试只证明协议
  形状。equal-budget pilot 仍未跑，Quad 优于单 agent 未证明。

## 后续批次顺序

1. launch journal + session binding confidence + 统一 AgentEvent 账本。
2. MCP/A2A 官方 SDK optional extra 替换手写 wire（保留 guard/audit）。
3. magpie live 集成后收缩 provider 翻译与供应池重复逻辑。
4. compaction checkpoint / retry 双上限 / skill 渐进披露移植。
5. herdr-core 可选监督 driver（socket 隔离或 trusted-session 明示）。
