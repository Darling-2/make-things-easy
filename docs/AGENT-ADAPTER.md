# Agent 接入契约：任何运行时都能当执行者

> 本文回答一个问题：**怎样让一个系统外的 agent 在这个系统里干活，并且
> 它的结果、文件、对话都被系统留下来。**
> 运行细节看 [ARCHITECTURE_ZH.md](ARCHITECTURE_ZH.md)；CLI 引擎参数看
> [RUNTIME-ADAPTER.md](RUNTIME-ADAPTER.md)。

## 0. 一句话模型

控制面（`flow/`）只认角色：可派工作流角色为 `explorer / planner / executor /
assembler`（`flow/roles.py::_RUNNABLE`），`checker` 由控制面调用，`manager` 做巡检/提议，
`handoff` 是程序化交接。角色只产出提示词。系统**不再直接使用 Hermes**，而是使用一个
统一的“壳”（`agents/shell.py`）：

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

### 3.3 默认 agent（只有 API 时）

壳里没有 `agent`、只有 `api` 时，系统用默认 agent 包住模型 API：角色提示词
作为输入，模型回答作为这一轮输出。API 支持 `mode: "openai"`（默认）或
`envelope`（`{messages, model}` → `{output, usage}`）。

`tools` 是显式开关，默认 `none`：

| `tools` | 能力 |
|---|---|
| `none` | 纯模型调用（规划 / 审查 / 汇总等不需要动手的角色） |
| `files` | `read_file` / `write_file` / `list_dir`，路径限制在 cwd 内 |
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
工具级证据时，把摘要放进 `output`、`conversation` 或 `meta`。系统不假装自己
看见了对端的每一次工具调用。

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
