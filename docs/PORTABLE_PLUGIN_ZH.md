# 便携插件架构：任意设备、任意 agent、任意 API

目标：不锁死。系统像插件一样装在任何设备上（电脑/服务器/树莓派/容器），
用这台机器上已有的 agent 与模型供应，厂商与模型升级不影响系统本身。

## 三层解耦

```
Unit 树（控制面：分解/预算/验证/交付）   ← 本系统，只认契约
   │  spec.agent / cognitive_type / 角色路由
Agent 层（claude/codex/hermes/gemini/opencode/aider/任意 CLI·HTTP·信箱·API）
   │  各自协议或经聚合网关
模型供应层（magpie / LiteLLM / OpenRouter / Ollama / 任意 OpenAI 兼容端点）
```

- **控制面不认厂商**：只认工作契约（deliverable/acceptance/interface/ports）
  与执行壳协议（RunRequest/RunResult）。换 agent 不改流程。
- **Agent 层可发现**：`agents/registry.discover()` 按 PATH 发现本机已装
  CLI agent；新 agent 在 config/agents.json（样例 config/agents.example.json） 声明 driver 即可接入，
  不必改代码。描述符 schema 带版本、未知字段容忍，厂商升级加字段不破。
- **每 Unit 选 agent**：`spec.agent` 指定，优先级 Unit > 角色 > 默认；
  指定者不可用时走显式 fallback 链并标记 degraded 写进转录，绝不静默换人。
  例：第一个 Unit 用 claude、第二个用 codex、checker 用 hermes。
- **供应层外包聚合**：模型池化/协议翻译/额度/故障转移交给成熟项目——
  magpie（本地网关 :3425，OpenAI/Anthropic/Gemini 三协议，池化订阅计划）
  或 LiteLLM（100+ provider，proxy :4000），或任意 OpenAI 兼容端点。
  本系统只做健康探测与模型列表读取（`gateways/model/external_gateway`），
  不存厂商密钥、不硬编码模型名；新模型发布由网关吸收。

## 任意设备

- 运行时 Python 标准库 only：有 Python ≥3.10 就能跑控制面。
- Linux 有 bwrap 沙箱全能力；macOS/Windows 控制面+编排+外部驱动，
  沙箱显式降级。systemd 是可选部署形态，不是前提；无 systemd 时
  `scripts/flow.py run` 单步推进、gateway/dashboard 独立起。
- 数据根可配（AGENT_STACK_HOME/TOPICS），仓库不存运行状态。

## 未来裕量（防锁死规则）

1. 协议优先于 SDK：只依赖 OpenAI/Anthropic/Gemini 兼容协议与 CLI argv，
   不 import 任何厂商 SDK。
2. 描述符/契约带 schema 版本、未知字段容忍、缺字段不编造。
3. 能力协商而非名字判断：按 capabilities/cognitive_type 路由，
   不写 `if agent == "某厂商"`。
4. 供应与执行双可换：agent 可换、网关可换、模型可换，任一层升级
   不要求其他层改代码；降级必须显式可见。
5. 新执行形态（A2A/MCP/远程沙箱等）以新 driver type 接入，
   旧 driver 保持兼容。
