# Agent 接入契约：任何运行时都能当执行者

> 本文回答一个问题：**怎样让一个系统外的 agent 在这个系统里干活，并且
> 它的结果、文件、对话都被系统留下来。**
> 运行细节看 [ARCHITECTURE_ZH.md](ARCHITECTURE_ZH.md)；CLI 引擎参数看
> [RUNTIME-ADAPTER.md](RUNTIME-ADAPTER.md)。

## 0. 一句话模型

控制面（`flow/`）只认角色：可派工作流角色为 `explorer / planner / executor /
assembler`（`flow/roles.py::_RUNNABLE`），`checker` 由控制面调用，`manager` 做巡检/提议，
`handoff` 是程序化交接。角色只产出提示词。系统通过一个
统一的“壳”（`agents/shell.py`）调用 agent（不再直接使用 Hermes）：

| 壳 / 驱动 | 壳里是谁 | 说明 |
|---|---|---|
| `cli`（默认壳） | 本机 CLI | Hermes / `argv_template`；行为与旧版一致 |
| `http` | 任意 HTTP agent | 远程 agent 服务、反代后的端点 |
| `mailbox` | 系统外目录 | 另一台机器 / 容器 / 人工，最通用的接口 |
| `api` | 默认 agent + 模型 API | 只有 API、没有指定 agent 时使用 |
| `shell` | `agent` 或 `api` | 角色指向它；壳里可随时换 |

壳的选择结果（`shell` / `backend`）会写进日志与转录，所以“壳里换成了谁”
对系统可见；但流程与角色层不需要改一行。没有本机 agents.json（从
`config/agents.example.json` 复制而来）时，默认壳就是 CLI，行为与 6.54
一致。配置写了未知类型会直接报错，不会静默换人执行。

## 1. 配置

复制 `config/agents.example.json` 为同目录的本机 agents.json（已被 Git
忽略）。结构：

```json
{
  "default": "cli",
  "roles": {"executor": {"driver": "worker-shell"}},
  "drivers": {
    "remote": {"type": "http", "mode": "envelope",
               "endpoint": "http://127.0.0.1:3000/agent"},
    "api-model": {"type": "api", "endpoint": "http://127.0.0.1:3001/v1/chat/completions",
                  "model": "", "api_key_env": "AGENT_API_KEY", "tools": "none"},
    "worker-shell": {"type": "shell", "agent": "remote", "api": "api-model"},
    "api-shell": {"type": "shell", "api": "api-model"},
    "mailbox": {"type": "mailbox", "channel": "worker",
                "root": "~/agent-stack-mailbox"}
  }
}
```

- `roles.<role>.driver` 按角色覆盖；未覆盖的角色用 `default`。
- 角色条目里的其他键会覆盖对应驱动条目（例如单独给 checker 换 `model`）。
- `roles.<role>.model` 可在会话层直接固定该角色模型；常规生产建议 planner/executor/常规 checker 使用低价模型，并保持两个独立低价模型家族互审（避免 `family_degraded`）；高阶旗舰模型只走 C4 拆解 / F1 终审 / 同指纹连败 ≥2 诊断的提权槽（Topic 级调用 ≤5%，见 `agents/model_tier.py`），不要把常规 planner/checker 全量绑定到高价推理模型。未配置时仍走模型策略（difficulty / supply pool / 模型档位）。
- `type` 缺省时取驱动实例名；实例名 `cli / hermes / command` 都表示本机 CLI。
- 壳规则很短：有 `agent` 用 agent（`agent: "cli"` 也合法，走本机 CLI）；
  没有 agent、只有 `api` 用默认 agent 包住 API；两者都没有或壳里再套壳
  → 拒绝起会话。

## 2. CLI 驱动（本机任何命令）

`cli` 驱动由 `config/runtime.json` 决定具体命令行：

- `engine: "hermes"`（默认）：`hermes --profile <p> -t <tools> -z <prompt>`；
- `engine: "command"`：按 `argv_template` 渲染，见
  [RUNTIME-ADAPTER.md](RUNTIME-ADAPTER.md)。

任何"吃一条提示词、把结果写到 stdout、rc=0 表示成功"的 CLI 都能当执行者。
非 Linux 平台不再依赖 `/proc`、inotify 或 Hermes 的 state.db：会话层改走
可移植进程执行器（超时收尸，rc=124），不会假装会话还活着。

如果该 CLI 会在输出里打印会话 id，配置 `session_id_regex`（带一个捕获组）
即可让"继续上一段记忆"对它生效；抓不到就是空串，下一轮新开，不伪造续跑。

注意：上下文交接（handoff）依赖会话 id 才能确认"新会话已接手"。没有会话 id
的 CLI 在触发交接时会 fail-closed（明确报错，不重复开工）。要让长任务在
非 Hermes CLI 上也能交接，请配置 `session_id_regex`，或改用 `http` /
`mailbox` 驱动（它们可以返回自己的会话 id）。

### 2.1 每 agent 的 CLI manifest（`argv_template` / `json_output`）

`type: "cli"` 的驱动条目名若是内置清单里的 agent（`claude` / `codex` /
`gemini` / `opencode` / `aider` / `qwen` / `kimi` / `minimax` /
`codebuddy` / `copilot` / `doubao`），会话层按它
的 manifest 启动（`agents/manifests.py::BUILTIN`），不再走全局 Hermes 模板；
条目里的 `command` / `argv_template` / `family` / `resume` / `json_output`
等字段覆盖内置值；也可在 `config/agents.d/<name>.json` 放用户 manifest。
`command` 只换二进制时模板头同步换成新命令。

- `argv_template`：与 [RUNTIME-ADAPTER.md](RUNTIME-ADAPTER.md) 同口径的模板
  （`{prompt}` / `{resume}` / `{model}`…，`{"when": "resume", "argv": [...]}`
  条件展开），必须含 `{prompt}` 或 `{prompt_file}`。
- `json_output`：CLI 用 `--output-format json` 把结果包进 JSON 信封/事件流时，
  声明字段路径（点号分隔）：`text` 是正文，可选 `session_id` /
  `input_tokens` / `output_tokens` / `model_name` / `model_provider`。事件流
  还可声明 `event_type`（事件类型字段路径，如 `type`）与 `event_types`
  （允许的事件类型列表，如 `["assistant.message"]`），避免把同样带
  `data.content` 的 `assistant.reasoning` 思考事件当成正文。会话层
  （`agents/session.py` + `core/execution.py::unwrap_cli_output`）据此拆出
  正文、回填会话 id（用于续跑 `--resume`/`--session`）、用量与模型名并写入
  转录与用量账本；支持单个 JSON 对象、JSON 数组（`codebuddy`）、JSONL 事件流
  （`copilot`）以及前后混有日志行的输出（`doubao`），元数据可以来自不同
  对象。输出不是该信封或正文为空时原样透传，不吞报错。

内置 `minimax` 对应 MiniMax Code 官方终端 CLI（npm 包 `@minimax-ai/code`，
二进制 `mcode`），无头形态：

```
mcode exec --output-format json [--session <mvs_id>] -- <prompt>
```

stdout 是单条 `ExecResult` JSON（`output` / `sessionId` / `usage` /
`model`），与桌面端共享 `~/.minimax` 登录凭证。配置示例（驱动键名必须叫
`minimax` 才继承内置清单）：

```json
{"default": "minimax", "roles": {},
 "drivers": {"minimax": {"type": "cli", "command": "mcode",
                         "family": "minimax", "resume": true}}}
```

其余三个同样按官方登录态、无额外凭证文件运行的 CLI 清单（真机验证
2026-12-27 macOS）：

| 清单名 | 无头形态 | stdout 形状 / `json_output` | 续会话 |
|---|---|---|---|
| `codebuddy` | `codebuddy -p <prompt> --output-format json -y` | JSON 数组，末尾 `type=result` 的 `result`/`session_id`/`usage`，模型在 `providerData.model` | `--resume <id>` |
| `copilot` | `copilot -p <prompt> --output-format json --allow-all` | JSONL 事件流：按 `event_types=["assistant.message"]` 取 `data.content` / `data.model`，`result.sessionId` | `--resume <id>` |
| `doubao` | `doubao [-p <prompt>] --output-format json --permission-mode always_allow` | 单对象：`result.content`（正文）、`session_id` | `--resume <id>`（放在 `-p` 前） |

`config/agents.example.json` 里也有 `minimax` / `codebuddy` / `copilot` /
`doubao` 预设（不在 `default` 路径上，显式配置后才生效）。只配了这些
CLI agent 时，`default` 决定默认执行者，`roles` 可把 `planner` / `checker`
分别交给不同 agent（例如 `{"planner": {"driver": "doubao"},
"checker": {"driver": "copilot"}}`），实现控制面与生产者的隔离。

控制面调用（`ctx.llm` / `ctx.checker`）只需要输出 JSON，不需要改文件；
`roles.<角色>` 条目里可内联 `argv_template` 覆盖该角色的启动模板，而同一
驱动作为执行者回退时仍用带工具的完整模板。例如 `copilot` 做 checker 时
加 `--available-tools --disable-builtin-mcps`（空工具列表且禁用内置 MCP，模型
看不到工具）并保留 `--output-format json`，`doubao` 做 planner 时去掉
`--permission-mode always_allow`：既避免 checker 在空临时目录里发起工具调用
拖慢/污染判定，也减少不必要的权限面。

**只有 CLI agent 时控制面也走壳**：Quad 的 `ctx.llm`（C1/C4 planner 的
JSON 决策、holdout 生成）与 `ctx.checker`（C1/C2/E1/C3/C4/F1 闸门判定）
原本直连 `gateways.model.complete_json`（需要 API key）。若壳把对应角色
（`planner` / `checker`）解析为本机 CLI manifest agent，
`agents/shell_backend.py` 让这两类调用新起一个隔离壳会话（空临时 cwd、
`fresh=True` 无续会话、`role_prompt=False` 不拼角色说明书），从输出里取
第一个 JSON 对象，非 JSON 带提醒重试一次；checker 记账 `auditor` 取信封
模型名并标注 `auditor_route: "shell-cli"`。未配置本机 CLI manifest 时逐
参数转回原网关函数，既有部署零变化。此时同一 CLI agent family 既是生产者
又是审查者：`flow/quad_runner._available_model_families` 如实只报该单一
family，`_check` 走既有单家族降级（`family_degraded` + 阈值 0.75），标记
跨家族盲审未启用。CLI agent 自带启动+推理时延（thinking 模型单次可达数分钟），
控制面走壳调用的有效超时取调用方值与下限的较大者，下限默认 420 秒，可用
env `AGENT_STACK_SHELL_CLI_TIMEOUT` 覆盖（模型网关路径不受影响）。

### 2.2 ACP 驱动（结构化会话，首选）

支持 Agent Client Protocol 的 agent/adapter 用 `type: "acp"` 接入，
不再走 argv 模板 + stdout 刮取：`initialize` 能力协商 →
`session/new` / `session/load` → `session/prompt`，`session/update`
事件（消息块、tool_call、plan、usage）结构化回收进转录 meta，
`session/request_permission` 进 mte 工具审批（默认 `ask`，只选
allow_once/reject_once，永不 blanket 放行；硬黑名单优先）。
client 不提供 fs/terminal 能力，agent 用自己的工具在 sandbox 内
工作。预设命令见 `agents/drivers/acp.py::PRESETS`
（claude/codex/gemini/opencode/goose/qwen/kimi/copilot/agy），
adapter 由用户安装，系统不自动下载执行 installer。配置示例：

```json
{"drivers": {
  "claude-acp": {"type": "acp", "command": "acp-extension-claude",
                 "permission_mode": "ask", "family": "claude"},
  "opencode-acp": {"type": "acp", "command": "opencode",
                   "args": ["acp"], "permission_mode": "ask"}}}
```

`session/load` 失败不静默新开（显式 `resume_fallback_new: true`
才降级并标注）；未知 stopReason/空输出如实失败；usage 只认
agent 明报的 input/output tokens。复用决策见
[ALMA_REUSE_ZH.md](ALMA_REUSE_ZH.md)。

## 3. HTTP 驱动

端点由配置**完整给出**，系统不拼接供应商路径、不猜协议。两种模式：

### 3.1 `envelope`（默认）

请求：

```json
{
  "protocol": "agent-stack/http@1",
  "role": "executor",
  "prompt": "完整提示词（含角色身份）",
  "cwd": "/abs/path/to/worktree",
  "session_id": "上一轮的会话 id，空串表示新开",
  "model": "配置或调用方指定的模型",
  "topic": "topic 名",
  "key": "会话槽",
  "difficulty": "normal"
}
```

响应（`rc` 缺省为 0）：

```json
{
  "rc": 0,
  "output": "DONE\n交付说明……",
  "session_id": "remote-42",
  "model": "实际使用的模型",
  "usage": {"input": 123, "output": 456},
  "files": ["/abs/path/report.md"],
  "conversation": [{"role": "assistant", "content": "完整对话（可选）"}],
  "meta": {"agent": "remote-name"}
}
```

### 3.2 `openai`

请求体是 OpenAI 兼容的 `{model, messages, stream:false}`；响应取
`choices[0].message.content`，用量取 `usage.prompt_tokens / completion_tokens`，
会话 id 取 `id`。鉴权：`api_key_env` 指向的环境变量会作为
`Authorization: Bearer <value>` 发出；`headers` 可追加静态头。

失败语义：非 2xx、网络错误、响应不是 JSON → `rc=1` 并带 HTTP 状态码；
不会把传输失败记成 agent 的产物缺陷。

### 3.2b `anthropic`（Messages 协议，厂商壳直连）

`mode: "anthropic"` 走 Anthropic Messages 协议（`POST <base>/messages`）：
`endpoint` 可以是基址（`.../v1`）、`.../chat/completions`（自动改写为
`/messages`）或完整 `/messages`；鉴权用 `x-api-key`（不是 Bearer，密钥仍按
`api_key_env` 的 `config.secret` 单入口取），带 `anthropic-version: 2023-06-01`。
system 消息提到顶层 `system`；原生工具调用与 OpenAI 形状双向转换
（`tool_calls`↔`tool_use`、`role=tool`↔`tool_result`），上层工具循环无感；
`usage.input_tokens/output_tokens` 入账；`stop_reason=max_tokens` 与空内容
仍按 `TRUNCATED`/`EMPTY` 报错。

厂商壳预设（`config/agents.example.json`，默认都不启用，复制为本机
`agents.json` 后才生效；密钥放 `config/private/secrets.env` 或环境变量）：

| 驱动 | 协议 | 端点 / 最便宜模型示例 | 密钥 |
|---|---|---|---|
| `minimax-api` | `anthropic` | `https://agent.minimaxi.com/mavis/api/v1/llm/v1` · `MiniMax-M3.1-Flash` | `MINIMAX_API_KEY` |
| `doubao-api` | `openai` | `https://ark.cn-beijing.volces.com/api/v3/chat/completions` · 按账号填最便宜模型 | `ARK_API_KEY` |

说明：本机 MiniMax Code 的 `~/.minimax/config.yaml` 里 `apiKey` 是
host-managed 占位（`sk-xxx`），真实调用需在 App 内或提供真实
`MINIMAX_API_KEY`；Trae CN 的 `trae-cn chat` CLI 只把提示词送进桌面端
窗口、无 stdout 输出，因此不冒充 headless CLI agent；Doubao 桌面端无
CLI/无本地 API key，需 `ARK_API_KEY` 才能真机测。

### 3.2c `desktop`（项目自带的桌面 GUI agent 壳）

厂商桌面 agent（Trae CN / 豆包 / MiniMax Code 等）没有 headless CLI/API 时，
项目自己的壳直接像人一样操作桌面 App：`type: "desktop"`（别名 `gui` /
`computer_use`），**不依赖 Trae 或任何厂商的 computer-use 运行时**：

- 后端 `macos`（默认）：纯标准库 `ctypes` 调 macOS 系统框架
  ApplicationServices（AXUIElement 读/写控件）与 CoreGraphics（键盘事件）：
  激活/打开 App → 找 `AXTextArea`/`AXTextField` 输入框写入提示词（AX 写值，
  失败则聚焦 + 剪贴板 `Cmd+V`）→ 回车提交 → 轮询 `AXStaticText` 直到新回复
  稳定或匹配 `completion_regex` → 返回回复文本。
- 文件改动由**项目自己算**：运行前后对 `req.cwd` 做 sha256 快照对比（跳过
  `.git`/`node_modules`/链接/>2MB），新增/修改/删除写进
  `meta.desktop.files_changed`，不靠 App 自报。
- 权限：macOS 需给运行 agent-stack 的宿主进程授予「辅助功能」（系统设置 →
  隐私与安全性 → 辅助功能）；未授权时 `check()` fail-closed 明确报错，
  不发送任何键鼠事件。
- 非 macOS / 想接外部 GUI 桥：`backend: "command"`，命令从 stdin 收
  `{app, prompt, cwd, role, ...}`，stdout 回 `{"output": "..."}`。
- 预设（`config/agents.example.json`，默认不启用）：`minimax-gui`
  （app `MiniMax Code`）、`doubao-gui`（app `Doubao`）、`trae-gui`
  （app `Trae CN`，`new_chat_keys: "cmd+n"`）；可选 `input_hint`（按
  placeholder 选输入框）、`new_chat_keys`、`submit_key`、`settle_s`、
  `poll_s`、`completion_regex`。

### 3.2d `computer_use: true`（给 agent 用的桌面工具面）

`desktop` 驱动是“一轮固定流程”；要让**项目的 agent 自己去使用**桌面
厂商 agent（Trae CN / 豆包 / MiniMax Code 等），在 `api` 驱动里开
`computer_use: true`：ApiAgent 的工具循环会多出 9 个桌面工具（OpenAI
function schema；Anthropic 模式自动转 `tool_use`），由模型自己决定步骤：

| 工具 | 作用 |
|---|---|
| `desktop_apps` | 列当前运行的桌面 App（名称/pid） |
| `desktop_open` | 打开/激活 App（可带工作区目录） |
| `desktop_ui` | 读 App UI 树（带 `[ref]` 编号；可按 hint 过滤） |
| `desktop_click` | 点击 `desktop_ui` 返回的 ref 元素（AXPress/聚焦） |
| `desktop_type` | 往输入框写文字（ref 缺省选第一个 AXTextArea/Field） |
| `desktop_key` | 发组合键（`enter` / `cmd+v` / `cmd+n` / `esc`…） |
| `desktop_texts` | 读窗口当前可见文本（AXStaticText） |
| `desktop_snapshot` | 对工作区拍 sha256 快照作基线 |
| `desktop_diff` | 对比基线报告文件新增/修改/删除 |

实现见 `agents/computer_use.py`，底层复用项目自己的 `MacBackend`
（AX/CGEvent，不依赖 Trae/厂商 computer-use）；测试可注入 `_gui_backend`。
工具失败以 `ERROR: ...` 文本回给模型（权限未授予/找不到元素等），模型可
换路继续；`tools` 可为 `"none"` 只给桌面工具，也可叠加 `files`/`full`。
示例驱动 `minimax-agent`（Anthropic 模式 + 最便宜 Flash + computer_use）
与 `doubao-agent`（OpenAI 模式 + computer_use）在 `config/agents.example.json`。

### 3.3 默认 agent（只有 API 时）

壳里没有 `agent`、只有 `api` 时，系统用默认 agent 包住模型 API：角色提示词
作为输入，模型回答作为这一轮输出。API 支持 `mode: "openai"`（默认）、
`anthropic`（Messages 协议，见 §3.2b）或 `envelope`（`{messages, model}` →
`{output, usage}`）。

`tools` 是显式开关，默认 `none`：

| `tools` | 能力 |
|---|---|
| `none` | 纯模型调用（规划 / 审查 / 汇总等不需要动手的角色） |
| `files` | `read_file`（支持 start_line/end_line 分页带行号）/ `write_file` / `list_dir` / `edit_file`（唯一命中精确替换，.py/.json 落盘前语法预检）/ `outline_file` / `search_code`，路径限制在 cwd 内；ACI 工具带 depth_tier 步数预算与连续 3 次相同失败纠偏 |
| `full` | `files` + `run_command`（60 秒超时，输出截断） |

工具协议：模型需要动作时只输出一个 JSON 对象
`{"tool": "...", "args": {...}}`；否则输出最终答复并以 `DONE` /
`BLOCKED:` 收尾。默认 agent 不联网、不装依赖、不越界；需要完整能力时，
把壳里的 `agent` 指向真正的 agent。

## 4. Mailbox 驱动（重 agent 放在系统外）

最通用的接口是目录 + JSON。系统派发任务后**同步等待**结果（带超时）：

```
<root>/<channel>/inbox/<task_id>.json          ← 系统写
<root>/<channel>/inbox/<task_id>.prompt.txt    ← 提示词全文
<root>/<channel>/outbox/<task_id>.json         ← 外部 agent 写
```

任务信封（系统写）：

```json
{
  "protocol": "agent-stack/mailbox@1",
  "task_id": "20261211-153000-executor-a1b2c3d4",
  "created_at": "2026-12-11 15:30:00",
  "role": "executor",
  "model": "",
  "cwd": "/abs/path",
  "timeout_s": 3600,
  "resume_session_id": "",
  "prompt": "前 4000 字",
  "prompt_truncated": false,
  "prompt_file": "/abs/.../<task_id>.prompt.txt",
  "reply": {"outbox": "/abs/.../outbox/<task_id>.json"},
  "accept": "写回结果 JSON 的字段说明"
}
```

结果（外部 agent 写）：

```json
{
  "rc": 0,
  "output": "DONE\n……",
  "session_id": "外部自己的会话 id（可空）",
  "model": "",
  "usage": {"input": 0, "output": 0},
  "files": ["/abs/path/report.md"],
  "conversation": [{"role": "user", "content": "提示词"},
                   {"role": "assistant", "content": "最终回答"}],
  "meta": {"agent": "claude-code"}
}
```

`conversation` 可选：给了就以它作为该轮的控制台对话记录，不再用
"提示词 + 最终输出"拼一份近似记录。`agent-inbox.py complete` 用
`--conversation-file <json>` 提交它。

外部一侧只需要两条命令：

```bash
python3 scripts/agent-inbox.py list   --channel worker
python3 scripts/agent-inbox.py show   <task_id> --channel worker
python3 scripts/agent-inbox.py complete <task_id> --channel worker \
    --output-file ./report.md --file ./report.md --agent claude-code
```

超时 → `rc=124`，错误信息里带任务目录；系统停止 → `stopped`，调用方不记
缺陷、不重试。结果文件写坏（不是 JSON 对象）会重试到超时，并带回最后一次
真实解析错误。

## 5. 捕获：结果、文件、对话都进系统

每一轮（无论哪个驱动）结束都会写进 topic 自己的转录账本：

```
<topics>/<topic>/transcripts/<key>.jsonl
<topics>/<topic>/captures/<key>/<时间戳>/<文件>
```

- 转录行字段：`role / driver / model / session_id / rc / elapsed /
  input_tokens / output_tokens / prompt / output / error / note / files / meta`；
- 单段文本上限 64KB，超出截断并标记 `prompt_truncated / output_truncated`；
- 外部驱动声明的 `files` 会复制进来并记 `sha256`；单文件 32MB、单轮 100 个
  为上限，超出的写进 `skipped_files`，不静默丢；
- 会话槽名里的 `:`、`/` 会转成安全文件名，不会跑出 topic 目录。

读取方式：

- 控制台会话页：Hermes 会话库读不到时自动回退到这份转录；
- HTTP 接口：`GET /v1/tasks/<name>/transcripts?key=<槽位>`；
- 代码：`agent_stack.store.transcripts.entries/messages`。

边界：默认转录是**轮级**的（提示词 + 最终输出 + 产物 + 用量），不是工具调用
级的逐条轨迹。外部 agent 可以把完整对话放进 `conversation` 一并纳入；需要
工具级证据时，把摘要放进 `output`、`conversation` 或 `meta`。系统只读取对端写进摘要的内容，
不追踪每一次工具调用。

## 6. 平台矩阵（诚实的边界）

| 能力 | Linux | macOS | Windows |
|---|---|---|---|
| 控制面 / 数据层 / 转录 / HTTP 网关 | ✅ | ✅ | ✅ |
| CLI 驱动（任意命令） | ✅（含判活租约） | ✅（可移植执行器） | ✅（taskkill 收尸） |
| HTTP / mailbox 驱动 | ✅ | ✅ | ✅ |
| bwrap 沙箱 | ✅ 默认 fail-closed | ❌ `auto` 显式降级 | ❌ `auto` 显式降级 |
| systemd 服务 | ✅ | ❌（用前台命令 / 自管进程） | ❌（同上） |
| git worktree / 交付包 | ✅ | ✅（需 git） | ✅（需 git） |

沙箱策略在 `config/runtime.json`：`auto`（默认，Linux 要求 bwrap，其他平台
降级并留痕）、`required`（任何平台都要求）、`off`（显式关闭）。降级会写日志
与转录的 `meta.sandbox=off`，不会静默发生。

## 7. 安全边界

- HTTP 网关默认只绑 `127.0.0.1`；配置 token 后强制校验，未配置时只接受
  **直连回环**请求，并在启动时警告；带 `X-Forwarded-For` / `X-Real-IP`
  的请求视为经过代理，无 token 时一律拒绝，避免反代把匿名接口暴露出去；
- 访问日志会把 `?t=` / `?token=` 的值替换成 `***`，token 不落日志；
- 网关内置 32 个并发处理上限与 30 秒读写超时；超限返回 503，慢客户端
  不会无限占用线程；
- 转录不记录环境变量与密钥；HTTP 驱动只从 `api_key_env` 指定的变量取密钥；
- 产物复制有大小/数量上限，且目标固定在 topic 的 `captures/` 下；
- mailbox 目录是**外部可写**的：任务 id 只允许单层安全文件名（拒绝 `..`
  与斜杠），请只把信箱根暴露给可信 agent；系统会把结果里的 `files` 当作
  该 agent 的交付物复制并哈希，但不会执行它们。
