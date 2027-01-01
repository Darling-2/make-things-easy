"""本机能力发现矩阵：平台 + agent + 网关 + MCP + 配置（只读）。

把 agents/registry.discover 与 gateways/model/external_gateway.probe
接进生产入口（agent-stack agents），并补齐新用户第一眼要回答的
全部问题：这台机器是什么平台、装了什么 agent、magpie/LiteLLM/
Ollama 网关活没活（带鉴权探测，密钥只报有无）、agents.json 声明
了哪些 MCP server、配置与密钥文件在不在。探测失败是结果不是
异常，网关没起就如实报 ok=False，不伪造健康。

默认只读且不起子进程：``probe=True`` 才逐个跑 agent ``--version``，
``probe_mcp=True`` 才真拉起已启用的 MCP server 数工具。旧字段
``agents`` / ``gateways`` 形状不变，其余分区为增补。

冒烟（``smoke=True``，CLI ``--smoke``）是 opt-in 的真机留证：
逐个已发现 CLI agent 用 manifest 模板跑最小提示、每个活网关发
一条最小 chat、每个已启用 MCP server 数工具，结果进
``matrix["smoke"]``。它费 token、起进程，所以默认不跑——
未显式开启时 smoke 分区如实标 skipped，不伪装已验证。内置
manifest 模板的 ``builtin-unverified`` 与真网关/MCP 实连，
靠用户在自己机器上跑一次冒烟留证（``--smoke-out`` 存 JSON）。
"""
from __future__ import annotations

import json
import os
import platform
import signal
import subprocess
import sys
import sysconfig
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

#: pip/pipx 分发必须带齐的出厂资源（相对资源根）。核过运行时读者：
#: config/*.json 出厂默认（config.py/limits.py/core/execution/
#: flow/workspace 冻结清单等按 <root>/config 读）、roles/*.md
#: （core/capabilities.role_prompt）、dashboard 页面与 vendor
#: （scripts/agent-dashboard.py 按 <root>/dashboard 读）。
#: skills/ 无 src 运行时读者（是给外部 agent 的技能文档），不入包。
#: 本机运行态 JSON（agents/hermes-profiles/life/capabilities）与
#: config/private 是用户数据/密钥，不进清单；MANIFEST.in 另用 exclude
#: 防止 config/*.json 通配把它们带进 sdist。god-file-exemptions.json
#: 只被未入包的 scripts/hygiene.py 读取，属 CI 策略文件，随 sdist 源快照
#: 但不进 wheel data-files/本清单。
#: pyproject 的 data-files 与 MANIFEST.in 必须与此清单一致，
#: test_v683_portability 与 test_packaging_smoke 钉住不漂移。
REQUIRED_RESOURCES = (
    "config/actions.json", "config/agents.example.json",
    "config/capabilities.example.json",
    "config/frozen.json", "config/life.example.json",
    "config/limits.json", "config/model-limits.json",
    "config/model-provenance.json", "config/model-rank-kind.json",
    "config/model-rank.json", "config/models.json",
    "config/providers.json", "config/rateplan.json",
    "config/runtime.json", "config/scheduler.json",
    "config/comment-baseline.json", "config/learned-gates.json",
    "config/selfheal.json", "config/stack.env.example",
    "config/a2a-delegates.example.json",
    "config/hermes-profiles.example.json",
    "config/tool-approval.example.json", "config/triggers.example.json",
    "config/webhook-proxy.nginx.example.conf",
    "config/webhook-proxy.caddy.example",
    "config/webhooks.json", "config/webhooks.example.json",
    "config/schemas/runtime.schema.json",
    "roles/assembler.md", "roles/checker.md", "roles/executor.md",
    "roles/explorer.md", "roles/handoff.md", "roles/manager.md",
    "roles/planner.md", "roles/scribe.md",
    "dashboard/console.html", "dashboard/console.css",
    "dashboard/console.js", "dashboard/cockpit.html",
    "dashboard/flow.html", "dashboard/obs.html",
    "dashboard/manifest.webmanifest",
    "dashboard/icon-192.png", "dashboard/icon-512.png",
    "dashboard/vendor/light-ui/light-ui.js",
    "dashboard/vendor/light-ui/running-border.css",
    "dashboard/vendor/light-ui/LICENSE",
    "dashboard/vendor/light-ui/NOTICE",
)


def _env_get(environ, key: str):
    """environ 显式给的优先，缺键回落进程环境（部分字典不遮蔽真 env）。"""
    if environ is not None and key in environ:
        return environ[key]
    return os.environ.get(key)


def repo_layout_root() -> Path | None:
    """clone 布局的仓库根；包安装形态下返回 None。

    判据与 runtime/paths.stack_root 同源（config/frozen.json 存在），
    但不做它的 ~/agent-stack 回落——那正是包形态要区分开的。
    """
    source_root = Path(__file__).resolve().parents[3]
    if (source_root / "config" / "frozen.json").is_file():
        return source_root
    return None


def packaged_resource_root() -> Path | None:
    """wheel data-files 落点 <data>/share/agent-stack；不存在返回 None。"""
    candidates = [Path(sysconfig.get_path("data")) / "share" / "agent-stack",
                  Path(sys.prefix) / "share" / "agent-stack"]
    for cand in candidates:
        if (cand / "config" / "frozen.json").is_file():
            return cand
    return None


def resource_root() -> Path | None:
    """出厂资源根：仓库布局优先，包布局（share/agent-stack）回落。"""
    return repo_layout_root() or packaged_resource_root()


def user_config_root(environ=None) -> Path:
    """包安装形态的用户配置根：平台等价的 ~/.config/agent-stack。

    Windows 用 %APPDATA%，其余 XDG_CONFIG_HOME 或 ~/.config。
    结构与仓库根同形（其下 config/、roles/、dashboard/），
    这样 AGENT_STACK_ROOT 指向它时其余模块零改动。
    """
    home = (_env_get(environ, "AGENT_STACK_HOME")
            or _env_get(environ, "HOME") or str(Path.home()))
    if platform.system() == "Windows":
        base = _env_get(environ, "APPDATA") or str(
            Path(home) / "AppData" / "Roaming")
    else:
        base = _env_get(environ, "XDG_CONFIG_HOME") or str(
            Path(home) / ".config")
    return Path(base) / "agent-stack"


def resolve_root(root=None, environ=None) -> tuple[Path, str]:
    """配置根解析（双路兼容）：显式 > AGENT_STACK_ROOT > 仓库布局
    > 用户配置目录。返回 (根, 形态 repo|user-config|explicit)。"""
    if root:
        return Path(root), "explicit"
    explicit = str(_env_get(environ, "AGENT_STACK_ROOT") or "").strip()
    if explicit:
        return Path(explicit), "explicit"
    repo = repo_layout_root()
    if repo is not None:
        return repo, "repo"
    return user_config_root(environ), "user-config"


def _root(root) -> Path:
    return resolve_root(root)[0]


def _platform(which) -> dict:
    def tool(name):
        path = which(name)
        return {"present": bool(path), "path": path or ""}

    return {
        "os": platform.system() or "unknown",
        "os_release": platform.release(),
        "arch": platform.machine() or "unknown",
        "python": ".".join(str(v) for v in sys.version_info[:3]),
        "python_executable": sys.executable,
        "git": tool("git"),
        "bwrap": tool("bwrap"),
        "systemd": tool("systemctl"),
    }


def _read_agents_config(root: Path) -> tuple[dict, str]:
    path = root / "config" / "agents.json"
    if not path.is_file():
        return {}, ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:  # noqa: swallow（坏配置进报告，不崩发现）
        return {}, f"agents.json 不可解析：{exc}"
    return (data if isinstance(data, dict) else {}), (
        "" if isinstance(data, dict) else "agents.json 顶层不是对象")


def _config_section(root: Path, agents_cfg: dict, cfg_error: str) -> dict:
    agents_path = root / "config" / "agents.json"
    secrets_path = root / "config" / "private" / "secrets.env"
    drivers = agents_cfg.get("drivers")
    return {
        "root": str(root),
        "agents_json": {"exists": agents_path.is_file(),
                        "path": str(agents_path), "error": cfg_error},
        "secrets_env": {"exists": secrets_path.is_file(),
                        "path": str(secrets_path)},
        "default_driver": str(agents_cfg.get("default") or ""),
        "drivers": sorted(drivers) if isinstance(drivers, dict) else [],
    }


def _mcp_section(agents_cfg: dict, *, probe_mcp: bool,
                 timeout: float) -> dict:
    """MCP 声明面：只报名字与启用状态；probe_mcp 才真起进程数工具。"""
    raw = agents_cfg.get("mcp_servers")
    servers = []
    if isinstance(raw, dict):
        for name in sorted(raw):
            decl = raw[name] if isinstance(raw[name], dict) else {}
            servers.append({
                "name": str(name),
                "enabled": decl.get("enabled") is not False,
                "command": str(decl.get("command") or ""),
                "tools": None, "error": "",
            })
    if probe_mcp and servers:
        try:
            from agent_stack.gateways.mcp import (discover_tools,
                                                  load_mcp_servers)
            normalized = load_mcp_servers(agents_cfg)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（声明非法进报告逐项标注）
            for row in servers:
                if row["enabled"]:
                    row["error"] = f"{type(exc).__name__}: {exc}"
            normalized = {}
        for row in servers:
            if not row["enabled"] or row["name"] not in normalized:
                continue
            try:
                tools = discover_tools(normalized[row["name"]],
                                       timeout=max(timeout, 5.0))
                row["tools"] = len(tools)
            except Exception as exc:  # noqa: BLE001  # noqa: swallow（单个 server 起不来不拖垮矩阵）
                row["error"] = f"{type(exc).__name__}: {exc}"
    return {"servers": servers,
            "declared": len(servers),
            "enabled": sum(1 for s in servers if s["enabled"]),
            "probed": bool(probe_mcp)}


def _probe_version(agent: dict, timeout: float) -> dict:
    """有界跑 ``<command> --version``；只证明二进制能报版本。"""
    command = str(agent.get("command") or "")
    if not command:
        return {"ok": False, "version": "", "error": "无 command 路径"}
    try:
        from agent_stack.agents import registry
        probe_cli = getattr(registry, "probe_cli", None)
        if probe_cli is not None:
            return dict(probe_cli(command, timeout=timeout))
    except Exception:  # noqa: swallow（注册表探测不可用时走本地有界探测）
        pass
    try:
        proc = subprocess.run([command, "--version"], capture_output=True,
                              text=True, timeout=timeout)
        out = (proc.stdout or proc.stderr or "").strip()
        return {"ok": proc.returncode == 0,
                "version": out.splitlines()[0][:120] if out else "",
                "error": ""}
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（探测失败是结果不是异常）
        return {"ok": False, "version": "",
                "error": f"{type(exc).__name__}: {exc}"}



#: 冒烟提示：不含任何用户数据，只证明模板/登录态/供给链能往返。
SMOKE_PROMPT = "只回复 OK，不要做任何其他事。Reply with exactly: OK"
SMOKE_DEFAULT_TIMEOUT = 60.0
_EXCERPT = 200


def _excerpt(text: str) -> str:
    return " ".join(str(text or "").split())[:_EXCERPT]


def _kill_group(proc: subprocess.Popen) -> None:
    """超时杀整个进程组（CLI agent 常再拉子进程，只杀父进程会留孤儿）。"""
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        else:
            proc.kill()
    except Exception:  # noqa: swallow（进程可能已自行退出，杀不到不算冒烟失败）
        pass


def _smoke_base_row(agent: dict) -> dict:
    manifest = agent.get("manifest") or {}
    return {"name": str(agent.get("name") or ""),
            "command": str(agent.get("command") or ""),
            "template_source": str(manifest.get("template_source") or ""),
            "status": "failed", "rc": None, "elapsed_s": None,
            "reply_ok": False, "output_excerpt": "",
            "stderr_excerpt": "", "error": ""}


def _render_smoke_argv(tmpl):
    """渲染冒烟模板；失败/空 argv 返回 (None, 错误文案)，成功返回 (argv, "")。"""
    try:
        from agent_stack.core.execution import render_template
        argv = render_template(list(tmpl), prompt=SMOKE_PROMPT)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（模板渲染失败是冒烟结果）
        return None, f"模板渲染失败：{type(exc).__name__}: {exc}"
    if not argv:
        return None, "模板渲染出空 argv"
    return argv, ""


def _run_smoke_subprocess(argv, env: dict, timeout: float,
                          started: float, row: dict) -> dict:
    """在临时空目录真跑一次；超时杀进程组、起不来/正常结束都回填 row。"""
    try:
        with tempfile.TemporaryDirectory(prefix="agent-stack-smoke-") as td:
            proc = subprocess.Popen(
                argv, cwd=td, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, start_new_session=(os.name == "posix"))
            try:
                out, err = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill_group(proc)
                try:
                    out, err = proc.communicate(timeout=5)
                except Exception:  # noqa: swallow（杀后收尸失败，超时结论不变）
                    out, err = "", ""
                row["elapsed_s"] = round(time.monotonic() - started, 3)
                row["error"] = f"超时 {timeout}s 已杀进程组（不重试）"
                row["output_excerpt"] = _excerpt(out)
                row["stderr_excerpt"] = _excerpt(err)
                return row
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（起不来是冒烟结果）
        row["elapsed_s"] = round(time.monotonic() - started, 3)
        row["error"] = f"{type(exc).__name__}: {exc}"
        return row
    row["elapsed_s"] = round(time.monotonic() - started, 3)
    row["rc"] = proc.returncode
    row["output_excerpt"] = _excerpt(out)
    row["stderr_excerpt"] = _excerpt(err)
    row["reply_ok"] = "OK" in (out or "").upper()
    if proc.returncode == 0 and (out or "").strip():
        row["status"] = "ok"
    elif proc.returncode == 0:
        row["error"] = "rc=0 但无输出：不算成功回复"
    else:
        row["error"] = f"rc={proc.returncode}"
    return row


def _smoke_cli_agent(agent: dict, timeout: float) -> dict:
    """一个已发现 CLI agent 的冒烟：manifest 模板真渲染、真执行。

    在临时空目录跑（不碰用户工作区），不重试。native（hermes）
    无 argv 模板——它走原生会话形状，冒烟如实标 skipped，
    不拿模板路径冒充原生路径已验证。
    """
    manifest = agent.get("manifest") or {}
    row = _smoke_base_row(agent)
    tmpl = manifest.get("argv_template") or []
    if manifest.get("native") or not tmpl:
        row["status"] = "skipped"
        row["error"] = "native agent 无 argv 模板（走原生会话形状），模板冒烟不适用"
        return row
    argv, render_error = _render_smoke_argv(tmpl)
    if render_error:
        row["error"] = render_error
        return row
    # 模板头是命令名，发现结果是绝对路径：用发现路径执行，
    # 不依赖冒烟进程的 PATH 与发现时一致。
    if row["command"]:
        argv[0] = row["command"]
    env = {**os.environ, **(manifest.get("env") or {})}
    started = time.monotonic()
    return _run_smoke_subprocess(argv, env, timeout, started, row)


def _chat_endpoint(base_url: str) -> str:
    """网关 base_url → chat endpoint。路径后缀从预设生成器取
    （单一事实源在 external_gateway），不在此再写一份。"""
    from agent_stack.gateways.model import external_gateway
    ref = external_gateway.resolve("ollama")
    suffix = external_gateway.driver_defaults("ollama")["endpoint"][
        len(ref["base_url"]):]
    return str(base_url or "").rstrip("/") + suffix


def _skipped_smoke_row(gw: dict, error: str) -> dict:
    """构造一个 skipped 的冒烟结果行。"""
    return {"gateway": str(gw.get("gateway") or ""),
            "base_url": str(gw.get("base_url") or ""),
            "status": "skipped", "model": "", "http_status": None,
            "elapsed_s": None, "reply_ok": False,
            "output_excerpt": "", "error": error}


def _build_smoke_request(gw: dict, model: str, key: str):
    """构造最小 chat 请求（密钥只进 Authorization 头）。"""
    payload = {"model": model,
               "messages": [{"role": "user", "content": SMOKE_PROMPT}],
               "max_tokens": 16, "stream": False}
    return urllib.request.Request(
        _chat_endpoint(str(gw.get("base_url") or "")),
        data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json",
                 "Accept": "application/json",
                 **({"Authorization": f"Bearer {key}"} if key else {})})


def _smoke_http_exchange(req, timeout: float, opener=None):
    """执行冒烟请求。

    成功返回 (status, body, elapsed, None, "")；HTTPError 返回
    (code, "", elapsed, "HTTP {code}", 响应体摘录)；其它异常返回
    (None, "", elapsed, "{异常类型}: {消息}", "")。
    """
    started = time.monotonic()
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        elapsed = round(time.monotonic() - started, 3)
        try:
            detail = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: swallow（错误体读不到只报状态码）
            detail = ""
        return int(exc.code), "", elapsed, f"HTTP {exc.code}", _excerpt(detail)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（连不上是冒烟结果）
        elapsed = round(time.monotonic() - started, 3)
        return None, "", elapsed, f"{type(exc).__name__}: {exc}", ""
    return status, body, round(time.monotonic() - started, 3), None, ""


def _parse_smoke_reply(body: str, status: int):
    """把响应体解析成回复文本并判定成功；返回 (摘录, reply_ok, 状态, 错误)。"""
    try:
        data = json.loads(body)
        content = ((data.get("choices") or [{}])[0]
                   .get("message") or {}).get("content")
    except Exception:  # noqa: swallow（非 JSON 响应按无回复处理并留摘录）
        content = None
    if isinstance(content, list):
        content = "".join(str(part.get("text") or "")
                          for part in content if isinstance(part, dict))
    text = str(content or "")
    excerpt = _excerpt(text or body)
    reply_ok = "OK" in text.upper()
    if status == 200 and text.strip():
        return excerpt, reply_ok, "ok", ""
    error = (f"HTTP {status} 但无回复内容" if status == 200
             else f"HTTP {status}")
    return excerpt, reply_ok, "failed", error


def _smoke_gateway(gw: dict, timeout: float, *, opener=None,
                   root=None, environ=None) -> dict:
    """一个网关预设的冒烟：活网关选第一个模型发最小 chat。

    未响应/无模型/要密钥但没配 → skipped 并说明，不发请求。
    密钥只进请求头，永不进报告行。
    """
    from agent_stack.gateways.model import external_gateway
    row = {"gateway": str(gw.get("gateway") or ""),
           "base_url": str(gw.get("base_url") or ""),
           "status": "failed", "model": "", "http_status": None,
           "elapsed_s": None, "reply_ok": False,
           "output_excerpt": "", "error": ""}
    if not gw.get("ok"):
        return _skipped_smoke_row(gw, "网关未响应（见 gateways 分区），不发 chat")
    models = [str(m) for m in (gw.get("models") or []) if str(m)]
    if not models:
        return _skipped_smoke_row(gw, "网关活着但 /models 无模型可选")
    key_env = str(gw.get("key_env") or "")
    if key_env and not gw.get("key_present"):
        return _skipped_smoke_row(gw, f"要密钥但 {key_env} 未配置，不发 chat")
    row["model"] = models[0]
    key = (external_gateway.read_key(key_env, root=root, environ=environ)
           if key_env else "")
    req = _build_smoke_request(gw, row["model"], key)
    status, body, elapsed, error, excerpt = _smoke_http_exchange(
        req, timeout, opener=opener)
    row["elapsed_s"] = elapsed
    if error is not None:
        row["http_status"] = status
        row["error"] = error
        row["output_excerpt"] = excerpt
        return row
    row["http_status"] = status
    excerpt, reply_ok, state, parse_error = _parse_smoke_reply(body, status)
    row["output_excerpt"] = excerpt
    row["reply_ok"] = reply_ok
    row["status"] = state
    if parse_error:
        row["error"] = parse_error
    return row


def _smoke_mcp_rows(section: dict) -> list[dict]:
    rows = []
    for s in section.get("servers") or []:
        if not s.get("enabled"):
            rows.append({"name": s.get("name", ""), "status": "skipped",
                         "tools": None,
                         "error": "disabled：冒烟不启用未授权 server"})
        elif s.get("error"):
            rows.append({"name": s.get("name", ""), "status": "failed",
                         "tools": None, "error": s["error"]})
        else:
            rows.append({"name": s.get("name", ""), "status": "ok",
                         "tools": s.get("tools"), "error": ""})
    return rows


def run_smoke(agents: list, gateways: list, agents_cfg: dict, *,
              timeout: float = SMOKE_DEFAULT_TIMEOUT, opener=None,
              root=None, environ=None,
              mcp_section: dict | None = None) -> dict:
    """opt-in 冒烟全量：CLI 模板 + 网关最小 chat + MCP 数工具。

    只在调用方显式要求时跑（费 token/起进程）。每项独立成败，
    一项失败不拖垮其余；不重试（冒烟证明的是此刻这条链）。
    """
    timeout = max(float(timeout or SMOKE_DEFAULT_TIMEOUT), 0.1)
    cli = [_smoke_cli_agent(a, timeout) for a in agents or []]
    gws = [_smoke_gateway(g, timeout, opener=opener, root=root,
                          environ=environ) for g in gateways or []]
    section = mcp_section
    if section is None or not section.get("probed"):
        section = _mcp_section(agents_cfg or {}, probe_mcp=True,
                               timeout=timeout)
    mcp = _smoke_mcp_rows(section)
    rows = cli + gws + mcp
    return {
        "ran": True,
        "prompt": SMOKE_PROMPT,
        "timeout_s": timeout,
        "cli": cli, "gateways": gws, "mcp": mcp,
        "summary": {
            "ok": sum(1 for r in rows if r["status"] == "ok"),
            "failed": sum(1 for r in rows if r["status"] == "failed"),
            "skipped": sum(1 for r in rows if r["status"] == "skipped"),
        },
    }


def write_smoke_out(matrix: dict, path) -> str:
    """冒烟留证 JSON：平台 + smoke 分区（摘录封顶、无密钥、
    无完整输出）。返回写入路径。"""
    doc = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "platform": matrix.get("platform") or {},
        "install": matrix.get("install") or {},
        "smoke": matrix.get("smoke") or {},
    }
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(doc, ensure_ascii=False, indent=2,
                                 default=str) + "\n", encoding="utf-8")
    return str(target)


def report(*, which=None, opener=None, gateways=("magpie", "litellm"),
           timeout: float = 2.0, root=None, probe: bool = False,
           probe_mcp: bool = False, environ=None,
           smoke: bool = False,
           smoke_timeout: float = SMOKE_DEFAULT_TIMEOUT) -> dict:
    """能力矩阵。gateways 默认保持 magpie/litellm（旧口径）；
    bootstrap 传 ("magpie", "litellm", "ollama") 全探。
    ``smoke=True`` 才跑 opt-in 冒烟（费 token/起进程）；默认
    smoke 分区如实标 skipped。"""
    from agent_stack.agents import registry
    from agent_stack.gateways.model import external_gateway
    which_fn = which or registry.augmented_which
    base, mode = resolve_root(root, environ)
    agents = registry.discover(which=which_fn)
    if probe:
        for agent in agents:
            if not agent.get("probe"):
                agent["probe"] = _probe_version(agent, timeout)
    probes = []
    for name in gateways:
        gw = external_gateway.resolve(name)
        probes.append(external_gateway.probe(
            gw, timeout=timeout, opener=opener, root=base,
            environ=environ))
    agents_cfg, cfg_error = _read_agents_config(base)
    mcp = _mcp_section(agents_cfg, probe_mcp=probe_mcp,
                       timeout=timeout)
    if smoke:
        smoke_section = run_smoke(
            agents, probes, agents_cfg, timeout=smoke_timeout,
            opener=opener, root=base, environ=environ,
            mcp_section=mcp if probe_mcp else None)
    else:
        smoke_section = {
            "ran": False,
            "skipped": "未显式 --smoke：冒烟费 token/起进程，默认不跑",
            "cli": [], "gateways": [], "mcp": [],
            "summary": {"ok": 0, "failed": 0, "skipped": 0},
        }
    res_root = resource_root()
    return {
        "install": {
            "mode": mode, "root": str(base),
            "resource_root": str(res_root) if res_root else "",
            "resources_present": bool(res_root) and all(
                (res_root / rel).is_file() for rel in REQUIRED_RESOURCES),
        },
        "platform": _platform(which_fn),
        "agents": agents,
        "gateways": probes,
        "mcp": mcp,
        "smoke": smoke_section,
        "config": _config_section(base, agents_cfg, cfg_error),
    }


def _render_install_platform(lines: list[str], rep: dict) -> None:
    inst = rep.get("install") or {}
    if inst:
        lines.append(
            f"安装形态：{inst.get('mode')} · 配置根 {inst.get('root')} · "
            f"出厂资源 {inst.get('resource_root') or '未找到'}"
            f"（{'齐全' if inst.get('resources_present') else '不齐/缺失'}）")
    plat = rep.get("platform") or {}
    if plat:
        def mark(tool):
            return "有" if (plat.get(tool) or {}).get("present") else "无"
        lines.append(
            f"平台：{plat.get('os')} {plat.get('os_release')} "
            f"({plat.get('arch')}) · Python {plat.get('python')} · "
            f"git {mark('git')} · bwrap {mark('bwrap')} · "
            f"systemd {mark('systemd')}")


def _render_agents(lines: list[str], rep: dict) -> None:
    lines.append("本机 agent（PATH 发现）:")
    agents = rep.get("agents") or []
    if not agents:
        lines.append("  （未发现已知 CLI agent；可在 config/agents.json 声明）")
        return
    for a in agents:
        version = (a.get("probe") or {}).get("version") or ""
        lines.append(f"  {a['name']:<10} {a.get('command', '')} "
                     f"[{','.join(a.get('capabilities') or [])}]"
                     + (f" {version}" if version else ""))


def _render_gateways(lines: list[str], rep: dict) -> None:
    lines.append("外部模型网关（magpie/LiteLLM/Ollama 聚合，带鉴权探测）:")
    for g in rep.get("gateways") or []:
        key = ""
        if g.get("key_env"):
            # 冒号分隔而非等号：避免日志密钥扫描把状态行误判为密钥赋值
            key = (f" 密钥 {g['key_env']}："
                   f"{'已配置' if g.get('key_present') else '未配置'}")
        if g.get("ok"):
            models = g.get("models") or []
            lines.append(f"  {g['gateway']:<10} OK {g['base_url']} "
                         f"模型 {len(models)} 个{key}"
                         + (f"（{', '.join(models[:5])}…）" if models else ""))
        else:
            lines.append(f"  {g['gateway']:<10} 未响应 {g['base_url']}{key} "
                         f"({g.get('error', '')})")
            if g.get("hint"):
                lines.append(f"             ↳ {g['hint']}")


def _render_mcp(lines: list[str], rep: dict) -> None:
    mcp = rep.get("mcp") or {}
    if not mcp:
        return
    servers = mcp.get("servers") or []
    if not servers:
        lines.append("MCP server：未声明（agents.json mcp_servers 为空）")
        return
    lines.append(f"MCP server（声明 {mcp.get('declared', 0)}，"
                 f"启用 {mcp.get('enabled', 0)}"
                 f"{'，已探工具数' if mcp.get('probed') else '，未拉起进程'}）:")
    for s in servers:
        tools = (f" 工具 {s['tools']} 个"
                 if s.get("tools") is not None else "")
        err = f" ({s['error']})" if s.get("error") else ""
        lines.append(f"  {s['name']:<10} "
                     f"{'enabled' if s.get('enabled') else 'disabled'}"
                     f" {s.get('command', '')}{tools}{err}")


def _smoke_elapsed(r: dict) -> str:
    return (f"{r['elapsed_s']}s"
            if r.get("elapsed_s") is not None else "-")


def _cli_smoke_line(r: dict) -> str:
    line = (f"  cli {r.get('name', ''):<10} {r.get('status')} "
            f"rc={r.get('rc')} {_smoke_elapsed(r)} "
            f"[{r.get('template_source', '')}]")
    if r.get("output_excerpt"):
        line += f" 回复：{r['output_excerpt']}"
    if r.get("error"):
        line += f" ({r['error']})"
    if r.get("status") == "failed" and r.get("stderr_excerpt"):
        line += f" stderr：{r['stderr_excerpt']}"
    return line


def _gateway_smoke_line(r: dict) -> str:
    line = (f"  网关 {r.get('gateway', ''):<10} {r.get('status')} "
            f"model={r.get('model') or '-'} "
            f"http={r.get('http_status')} {_smoke_elapsed(r)}")
    if r.get("output_excerpt"):
        line += f" 回复：{r['output_excerpt']}"
    if r.get("error"):
        line += f" ({r['error']})"
    return line


def _mcp_smoke_line(r: dict) -> str:
    line = f"  mcp {r.get('name', ''):<10} {r.get('status')}"
    if r.get("tools") is not None:
        line += f" 工具 {r['tools']} 个"
    if r.get("error"):
        line += f" ({r['error']})"
    return line


def _render_smoke(lines: list[str], rep: dict) -> None:
    smoke = rep.get("smoke") or {}
    if not smoke:
        return
    if not smoke.get("ran"):
        lines.append(f"冒烟：未跑（{smoke.get('skipped', '')}）")
        return
    summ = smoke.get("summary") or {}
    lines.append(
        f"冒烟（opt-in 真机留证，单项超时 "
        f"{smoke.get('timeout_s')}s）：ok {summ.get('ok', 0)} / "
        f"失败 {summ.get('failed', 0)} / "
        f"跳过 {summ.get('skipped', 0)}")

    for r in smoke.get("cli") or []:
        lines.append(_cli_smoke_line(r))
    for r in smoke.get("gateways") or []:
        lines.append(_gateway_smoke_line(r))
    for r in smoke.get("mcp") or []:
        lines.append(_mcp_smoke_line(r))


def _render_config(lines: list[str], rep: dict) -> None:
    cfg = rep.get("config") or {}
    if not cfg:
        return
    aj = cfg.get("agents_json") or {}
    se = cfg.get("secrets_env") or {}
    lines.append(
        f"配置：agents.json {'存在' if aj.get('exists') else '缺失'}"
        f"（驱动 {', '.join(cfg.get('drivers') or []) or '无'}"
        f"{'，默认 ' + cfg['default_driver'] if cfg.get('default_driver') else ''}）"
        f" · secrets.env {'存在' if se.get('exists') else '缺失'}"
        "（密钥只报有无）")
    if aj.get("error"):
        lines.append(f"  ⚠ {aj['error']}")


def render(rep: dict) -> str:
    lines: list[str] = []
    _render_install_platform(lines, rep)
    _render_agents(lines, rep)
    _render_gateways(lines, rep)
    _render_mcp(lines, rep)
    _render_smoke(lines, rep)
    _render_config(lines, rep)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(
        prog="agent-stack agents",
        description="本机能力矩阵：平台/agent/网关/MCP/配置（只读）")
    parser.add_argument("--json", action="store_true", help="机器可读输出")
    parser.add_argument("--probe", action="store_true",
                        help="逐个跑 agent --version（起子进程）")
    parser.add_argument("--probe-mcp", action="store_true",
                        help="真拉起已启用 MCP server 数工具")
    parser.add_argument("--smoke", action="store_true",
                        help="opt-in 真机冒烟：CLI 模板最小提示 + "
                             "活网关最小 chat + MCP 数工具"
                             "（费 token/起进程，默认不跑）")
    parser.add_argument("--smoke-timeout", type=float,
                        default=SMOKE_DEFAULT_TIMEOUT, metavar="秒",
                        help="冒烟单项超时（默认 60）")
    parser.add_argument("--smoke-out", default="", metavar="PATH",
                        help="冒烟留证 JSON 写到 PATH（无密钥/完整输出；"
                             "给了即隐含 --smoke）")
    parser.add_argument("--root", default="",
                        help="仓库根（默认文件位置推导）")
    parser.add_argument("--gateways", default="magpie,litellm,ollama",
                        help="逗号分隔的网关预设名")
    args = parser.parse_args(argv)
    names = tuple(n.strip() for n in args.gateways.split(",") if n.strip())
    rep = report(gateways=names, root=args.root or None,
                 probe=args.probe, probe_mcp=args.probe_mcp,
                 smoke=args.smoke or bool(args.smoke_out),
                 smoke_timeout=args.smoke_timeout)
    if args.smoke_out:
        print(f"冒烟留证已写 {write_smoke_out(rep, args.smoke_out)}")
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2, default=str))
    else:
        print(render(rep))
    smoke = rep.get("smoke") or {}
    if smoke.get("ran") and (smoke.get("summary") or {}).get("failed"):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
