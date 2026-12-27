# CLI 引擎适配：`config/runtime.json`

> 本文只讲**本机 CLI 通路**。把角色交给 HTTP / 文件信箱看
> [AGENT-ADAPTER.md](AGENT-ADAPTER.md)。按 agent 的 CLI manifest
> （本机 agents.json 驱动条目名 = `claude`/`codex`/`minimax` 等，
> 含 `argv_template` 与 `json_output` 信封）见 AGENT-ADAPTER.md §2.1。

## 1. 出厂等价

`config/runtime.json` 不存在、坏档、`engine != "command"` 或模板坏时，
会话层走与历史完全相同的 Hermes 命令：

```
hermes --profile <p> -t <tools> -z <prompt> [-m <model> --provider <p>] [--resume <id>]
```

即"装了新版本但没改配置"不会改变任何行为。

## 2. 字段

| 键 | 作用 |
|---|---|
| `engine` | `"hermes"`（默认）或 `"command"` |
| `bin` | hermes 可执行文件路径；env `HERMES_BIN` 优先于它 |
| `argv_template` | `engine=command` 时的 argv 模板（列表） |
| `session_id_regex` | 从 CLI 输出抓取会话 id 的正则（一个捕获组） |
| `sandbox` | `"auto"`（默认）/ `"required"` / `"off"`，或 `{"mode": ...}` |

`session_id_regex` 用于没有 Hermes `state.db` 的 CLI（claude/codex/自研）：
抓得到就续会话，抓不到就新开，不伪造续跑。示例：

```json
{"engine": "command", "session_id_regex": "\"session_id\"\\s*:\\s*\"([^\"]+)\""}
```

## 3. argv 模板

模板条目两种形态：

```json
{
  "engine": "command",
  "argv_template": [
    "claude", "-p", "{prompt}", "--profile={profile}",
    {"when": "model", "argv": ["--model", "{model}"]},
    {"when": "resume", "argv": ["--resume", "{resume}"]}
  ]
}
```

- 字符串条目：渲染后**任一占位符为空就整条剔除**——所以标志与值必须写在
  同一条（`--model={model}`），拆成两条会在值为空时丢值留标志。
- `{"when": "<变量>", "argv": [...]}`：变量非空才展开。
- 占位符：`{profile}`、`{tools}`、`{prompt}`、`{prompt_file}`、`{model}`、
  `{provider}`、`{resume}`。
- `{prompt_file}` 会把提示词写成内容寻址文件（部分 harness 只从文件读，
  且 argv 有长度上限）；文件在 `<AGENT_STACK_HOME>/builder/prompt-files/`。

契约：rc=0 视为会话成功，stdout 全文视为产物；与 Hermes 通路同口径。

## 4. 非 Linux 平台

`engine=command` 在 Windows / macOS 上走可移植执行器：

- 不依赖 `/proc`、inotify、pidfd 或 Hermes 的 state.db；
- 超时先杀进程树（Windows 用 `taskkill /T /F`，POSIX 用进程组），
  返回 rc=124，不伪装成正常退出；
- 判活与"会话是否结束"退化为"进程是否退出"；这是平台能力边界，
  不是会话假装还活着。

## 5. 沙箱策略

`runtime/sandbox.py` 仍然只实现 bwrap。是否要求它由 `sandbox` 决定：

- `auto`：Linux 要求 bwrap（缺了就拒绝起会话）；其他平台显式降级；
- `required`：任何平台都要求，缺了就拒绝；
- `off`：明确关闭（日志与转录里记 `sandbox=off`）。

降级不是静默的：会话日志会打印原因，转录 `meta.sandbox` 记录本次状态。
Quad 的合并验收在策略要求 bwrap 时仍 fail-closed；策略因非 Linux 平台的
`auto` 关闭隔离时，验收命令走该平台的 shell 执行，并在事件/聚合事务记录
中写明未隔离原因。仅应对可信任务启用这类降级；Windows/macOS 的文件系统
写边界不等价于 Linux bwrap。
