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

## 4. 平台执行器与原生能力

三平台都使用各自原生机制，不再存在"非 Linux 降级为无沙箱/无服务"的路径：

- **Linux**：bubblewrap 沙箱（默认拒绝最小可见、`--unshare-net`、`--clearenv`、strict 工具链闭包、overlay）、systemd `--user` 服务（`agent_stack.ops.services`）、`/proc` 判活/资源指标、POSIX `flock`、`priv-exec` 特权 helper。
- **macOS**：Seatbelt `/usr/bin/sandbox-exec` 沙箱（默认 deny、系统/Python/工具链只读白名单、只写工作区/显式可写路径、`allow_network=False` 用 `deny network*` 真禁网、`/usr/bin/env -i` 清环境、后端不可用 fail-closed）、launchd LaunchAgent 服务（`plistlib` 生成 plist + `launchctl bootstrap/bootout/kickstart/print`）、`libproc`/`ps` 判活与启动令牌、`flock` 共享/独占锁、`host_statistics*`/`sysctl`/`proc_pid_rusage` 资源指标、`bin/agent-stack`。
- **Windows**：纯 ctypes AppContainer + Job Object 沙箱（`CreateAppContainerProfile`、`SECURITY_CAPABILITIES`/`STARTUPINFOEXW`、按 AppContainer SID 精确授权目录、默认无网络 capability SID、`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`、不可用 fail-closed）、Task Scheduler 用户任务服务（`schtasks` + 生成 XML + `service_runner` PID/日志包装）、`GetProcessTimes` 启动令牌、`LockFileEx`/`UnlockFileEx` 真共享/独占锁、`GlobalMemoryStatusEx`/`GetSystemTimes`/`GetProcessTimes` 指标（Windows 无 `loadavg` 原生等价物，如实返回 `None` 而不是伪 0）、Windows 原生入口 `bin\agent-stack.cmd` / `bin\agent-stack.ps1` / `bin/agent-stack.py`。

`engine=command` 在 Windows / macOS 上走可移植执行器 `agents/drivers/local.py`：POSIX 用独立进程组（`start_new_session` + `killpg`），Windows 用带身份校验的进程树终止（`taskkill /T /F` 兜底 + 句柄级 kill）；超时统一 rc=124，不伪装成正常退出。判活/会话结束使用各平台原生进程判活（Linux `/proc`、macOS libproc、Windows `OpenProcess`+`GetExitCodeProcess`/`GetProcessTimes`），取不到返回 unknown/None。

## 5. 沙箱策略

`runtime/sandbox.py` 对三平台统一分发：Linux → bubblewrap，macOS → `runtime/sandbox_seatbelt.py`（Seatbelt），Windows → `runtime/sandbox_windows.py`（AppContainer + Job Object）。是否要求沙箱由 `core/sandbox_policy.py::decision` 决定：

- `auto`：**三平台都要求各自原生沙箱**；后端不可用、profile/AppContainer/命名空间建不起来时 `require_quad_sandbox()` / `wrap*` 抛 `SandboxUnavailable` fail-closed，不返回 off、不静默裸跑；未知平台同样 fail-closed。
- `required`：任何平台都要求 OS 隔离，缺了就拒绝起会话。
- `off`：显式关闭（仅运维显式配置，日志与转录里记录 `sandbox=off` 留痕）。

契约一致：`wrap` / `wrap_argv` / `wrap_quad` / `wrap_overlay_session` 返回 `(argv, note)`；`note` 命中 `is_isolated_note()`（`已隔离`/`已在沙箱内`）才表示隔离生效；降级/未隔离路径必须带明确 note 与 `sandbox.*.degraded` 事件。Seatbelt/AppContainer 的 env 都只导出安全白名单 + 调用方显式 `env`，并设置 `AGENT_STACK_SANDBOXED=1`；宿主密钥不进子进程。

诚实边界：
- macOS Seatbelt 对 overlay 会话（`overlay_paths`）在无原生 overlay 挂载能力时采用**显式只读降级**（清楚记录 `sandbox.overlay.degraded` + note；设置 `AGENT_STACK_REQUIRE_OVERLAY_DISCARD=1` 时硬失败）；它仍保持默认拒绝最小可见，不会静默全盘只读。Windows AppContainer 无原生 overlayfs/bind mount，采用每会话临时副本 + 静态 argv/cwd/env 路径改写，动态拼接路径不保证重定向（失败/大目录复制失败即 fail-closed）。
- `scripts/priv-exec` 的特权 helper 是 Linux 专属；macOS/Windows 的 `runtime/priv.py::available()` 显式返回 False 并给出原因，特权动作 fail-closed 不假装可用，需要管理员操作时走人工授权流程。
- 服务层在 macOS/Windows 的 `failed_units` 等概念按各平台真实语义返回（无失败状态概念时为空列表，不可达/未安装与查询失败区分 `unknown`/`not-installed`，不伪 0/active）。
