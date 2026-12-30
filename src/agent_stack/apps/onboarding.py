"""首次上手一条龙 —— setup / doctor --quick 的人读判定。

现状问题（2026-12-22 产品审计）：新用户 clone 后先被 README 要求
跑 6 条测试，install.sh 硬要求预装 Hermes 且不说去哪装，doctor
是约 800 行 bash 内部检查清单（实测 30 秒跑不完、裸抛 traceback、
假绿、remedy 死循环指向会立刻退出的 install）。十分钟跑通第一
个真任务基本不可能。

``quick_check()`` 只做**只读探测 + 结论先行**，不写配置、不碰密钥：

    quick_check() -> {verdict, ready, checks[{id,label,status,
                      detail,next_cmd}], next_step{label,cmd,then}|None,
                      example_task}

``init_minimal()``（setup --init）是同一条上手路径的落盘半步：
复用 bootstrap 的发现/生成逻辑（discovery 能力矩阵 →
build_agents_config），探测到什么 agent 就把 default 指向什么；
探测不到任何后端时**不生成配置**、如实报阻塞——旧版复制
agents.example.json（default 落到 hermes）是「生成不可用配置
冒充成功」，已退役。已有 agents.json 绝不覆盖，不碰密钥
（secrets.env 模板合并仍是 bootstrap.py 的事）。

纪律：
- 只查阻塞项（Python 版本、agent 后端、数据目录可写），目标
  5 秒内出结论；深度体检仍走 diagnostics / doctor。
- 每条红项必须带 next_cmd（UserError 同纪律）；顶部只给**一条**
  下一步——新用户不需要一份清单，需要先敲哪一条。
- 探测失败是结果不是异常；未知写明未知，不假绿。
- ready 时直接给示例任务三步（submit → run → cockpit），让
  「装好了」落到「跑通第一个」；submit 只受理不推进，漏了 run
  任务会 queued 不动，三处 next-step 口径必须一致。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

EXAMPLE_GOAL = ("在当前目录生成一份 README 草稿：说明这个项目做什么、"
                "怎么运行，写完后列出你实际验证过的命令")


def _check(cid: str, label: str, status: str, detail: str,
           next_cmd: str = "") -> dict:
    if status == "blocked" and not next_cmd:
        raise ValueError(f"onboarding 检查 {cid} 阻塞但无 next_cmd")
    return {"id": cid, "label": label, "status": status,
            "detail": detail, "next_cmd": next_cmd}


def _sandbox_check() -> dict:
    """严格沙箱可构造性预检（只读；warn 不阻塞 ready，但明确提示）。"""
    try:
        from agent_stack.core import sandbox_policy as SPOLICY
        if SPOLICY.mode() == "off":
            return _check(
                "sandbox", "严格沙箱", "ok",
                "config/runtime.json 显式 sandbox=off（自担风险，会话转录留痕）")
        from agent_stack.agents import session as SESSION
        from agent_stack.runtime.sandbox_toolchain import probe_quad_profile
        profile = str(SESSION._execution_profile() or "worker")
        ok, why = probe_quad_profile(profile)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（探测失败作为警告显示，不抛给新用户）
        return _check(
            "sandbox", "严格沙箱", "warn",
            f"严格沙箱预检失败：{type(exc).__name__}: {exc}",
            "python3 scripts/flow.py setup --init")
    if ok:
        return _check("sandbox", "严格沙箱", "ok", why)
    return _check(
        "sandbox", "严格沙箱", "warn",
        f"{why}（不修复时首个真实会话会 fail-closed 暂停）",
        "python3 scripts/flow.py setup --init（补建最小 execution profile）")


def _ensure_execution_profile(steps: list[dict]) -> None:
    """严格沙箱前置：execution profile 的 state.db 缺失时补建最小空库。"""
    try:
        from agent_stack.core import sandbox_policy as SPOLICY
        if SPOLICY.mode() == "off":
            return
        from agent_stack.agents import session as SESSION
        from agent_stack.runtime.paths import home as _paths_home
        profile = str(SESSION._execution_profile() or "worker")
        pdir = _paths_home() / ".hermes" / "profiles" / profile
        db = pdir / "state.db"
        if db.is_file() and not db.is_symlink():
            steps.append({"step": "严格沙箱 profile", "result": "exists",
                          "detail": str(db)})
            return
        pdir.mkdir(parents=True, exist_ok=True)
        import sqlite3
        con = sqlite3.connect(str(db))
        try:
            con.execute("PRAGMA user_version=1")
            con.commit()
        finally:
            con.close()
        try:
            db.chmod(0o600)
        except OSError:  # noqa: swallow（权限收紧失败不阻止最小库通过沙箱校验）
            pass
        steps.append({"step": "严格沙箱 profile", "result": "created",
                      "detail": f"补建最小 execution profile：{db}"})
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（补建失败只记步骤，不抛给新用户）
        steps.append({"step": "严格沙箱 profile", "result": "error",
                      "detail": f"{type(exc).__name__}: {exc}"})


def quick_check(*, backend=None, topics_root: Path | None = None,
                python_version: tuple | None = None) -> dict:
    """阻塞项快速体检。参数可注入供测试；默认真探测。"""
    checks: list[dict] = []

    ver = python_version or sys.version_info[:3]
    if tuple(ver[:2]) >= (3, 10):
        checks.append(_check(
            "python", "Python 版本", "ok",
            f"Python {ver[0]}.{ver[1]}.{ver[2]}（需要 ≥3.10）"))
    else:
        checks.append(_check(
            "python", "Python 版本", "blocked",
            f"当前 Python {ver[0]}.{ver[1]}，需要 ≥3.10",
            "安装 Python 3.10+ 后重跑：python3 scripts/flow.py setup"))

    if backend is None:
        try:
            from agent_stack.agents import shell as SHELL
            backend = SHELL.backend_status()
        except Exception as exc:  # noqa: swallow（后端探测失败即阻塞项，不抛堆栈给新用户）
            backend = {"ok": False, "backend": "unknown",
                       "why": f"后端探测失败：{type(exc).__name__}: {exc}",
                       "hint": "运行 python3 scripts/flow.py setup 查看修法"}
    if backend.get("ok"):
        checks.append(_check(
            "backend", "Agent 后端", "ok",
            str(backend.get("why") or backend.get("backend") or "可用")))
    else:
        checks.append(_check(
            "backend", "Agent 后端", "blocked",
            str(backend.get("why") or "没有可用的 agent 后端"),
            str(backend.get("hint")
                or "在 config/agents.json 配置 agent 后端")))

    root = topics_root
    if root is None:
        try:
            from agent_stack.store.topic import TopicStore
            root = TopicStore().root
        except Exception:  # noqa: swallow（路径推导失败按不可写报阻塞）
            from agent_stack.runtime.paths import topics_dir as _paths_topics_dir
            root = _paths_topics_dir()
    probe = root
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    if os.access(probe, os.W_OK):
        checks.append(_check(
            "data_dir", "任务数据目录", "ok", f"{root}（可写）"))
    else:
        checks.append(_check(
            "data_dir", "任务数据目录", "blocked",
            f"{root} 不可写（最近存在的上级 {probe} 无写权限）",
            f"换一个可写目录：AGENT_STACK_TOPICS=~/topics "
            "python3 scripts/flow.py setup"))
    blocked = [c for c in checks if c["status"] == "blocked"]
    if not blocked:
        # 只在主阻塞项已解决时补严格沙箱预检（warn 不阻塞 ready）：后端
        # 缺失时清单保持原三项口径（坏后端优先，不拿次级警告干扰新用户）。
        checks.append(_sandbox_check())
    blocked = [c for c in checks if c["status"] == "blocked"]
    ready = not blocked
    if ready:
        verdict = "可以开始了：后端可用，提交第一个任务试试"
        # submit 只受理不推进：三步必须连着给，漏 run 任务会 queued
        # 不动（与 submit 输出、cockpit next_actions 同一口径）。
        next_step = {
            "label": "提交示例任务、推进一轮、看驾驶舱",
            "cmd": f'python3 scripts/flow.py submit "{EXAMPLE_GOAL}"'
                   " --name first-task",
            "then": "python3 scripts/flow.py run --topic first-task",
            "finally": "python3 scripts/flow.py cockpit",
        }
    else:
        first = blocked[0]
        verdict = f"还差 {len(blocked)} 步：先解决「{first['label']}」"
        next_step = {"label": f"解决：{first['label']}",
                     "cmd": first["next_cmd"], "then": ""}
    return {
        "contract": "onboarding-quick/v1",
        "ready": ready,
        "verdict": verdict,
        "checks": checks,
        "next_step": next_step,
        "example_task": EXAMPLE_GOAL,
        "note": "这是阻塞项快速体检（只读）；深度体检用 "
                "agent-stack doctor，任务状态用 flow.py cockpit",
    }


def render(report: dict) -> str:
    lines = [f"{'✓' if report['ready'] else '✗'} {report['verdict']}"]
    marks = {"ok": "✓", "warn": "!"}
    for c in report["checks"]:
        mark = marks.get(c["status"], "✗")
        lines.append(f"  {mark} {c['label']}：{c['detail']}")
        if c["status"] == "warn" and c.get("next_cmd"):
            lines.append(f"      修法：{c['next_cmd']}")
    step = report.get("next_step") or {}
    if step.get("cmd"):
        lines.append(f"  下一步（{step['label']}）：{step['cmd']}")
    if step.get("then"):
        lines.append(f"  然后推进一轮（submit 只受理不推进）：{step['then']}")
    if step.get("finally"):
        lines.append(f"  然后看驾驶舱：{step['finally']}")
    lines.append(f"  {report['note']}")
    return "\n".join(lines)


#: 旧版 setup --init 的 PATH 探测清单；现役发现走 registry manifest
#: （discovery 能力矩阵），此常量保留给既有引用方，不再是判定面。
AGENT_CLIS = ("hermes", "claude", "codex", "gemini", "aider")

#: 探测不到任何后端时的安装指引：说清装什么、装完重跑哪一条。
NO_BACKEND_NEXT = (
    "装一个 CLI agent（claude/codex/gemini/opencode/aider/hermes 任一，"
    "装到 PATH 上）或起本地网关（magpie/LiteLLM/Ollama）后重跑："
    "python3 scripts/flow.py setup --init")


def init_minimal(*, config_dir: Path | None = None,
                 topics_root: Path | None = None,
                 life_dir: Path | None = None,
                 which=None, opener=None) -> dict:
    """最小配置向导（setup --init）：安全落盘，绝不覆盖/碰密钥。

    - 数据目录不存在则创建；
    - agents.json 不存在时复用 bootstrap 发现/生成逻辑
      （discovery 能力矩阵 → build_agents_config）：探测到
      codex/claude 等 CLI agent 或活网关就生成 default 指向它的
      可用配置；探测不到任何后端则**不生成**，如实报阻塞并给
      安装指引（不再复制样例冒充成功）；
    - agents.json 已存在原样保留（重跑不覆盖；整份重生成走
      scripts/bootstrap.py --force，先备份）；
    - 不碰 secrets.env（模板键合并是 bootstrap.py 的事）；
    - 返回每一步做了什么 + 一条下一步。``which``/``opener``
      可注入供测试（PATH 探测与网关探活）。
    """
    import json
    import shutil
    which = which or shutil.which
    if config_dir is None:
        # 唯一推导走 runtime.paths.config_dir()：认 AGENT_STACK_ROOT，
        # 不再把源码树写死（隔离环境下曾把配置写回源码树）。
        from agent_stack.runtime.paths import config_dir as _paths_config_dir
        config_dir = _paths_config_dir()
    config_dir = Path(config_dir)
    steps: list[dict] = []

    for label, path in (("任务数据目录", topics_root),
                        ("life 目录", life_dir)):
        if path is None:
            continue
        path = Path(path)
        if path.is_dir():
            steps.append({"step": label, "result": "exists",
                          "detail": str(path)})
        else:
            path.mkdir(parents=True, exist_ok=True)
            steps.append({"step": label, "result": "created",
                          "detail": str(path)})

    # 与 bootstrap 同一份发现逻辑：能力矩阵（CLI agent + 本地网关
    # 探活）→ build_agents_config。root 取 config_dir 的父级
    # （配置根布局 <root>/config/agents.json，与 discovery 同形）。
    from agent_stack.apps import bootstrap as BS
    from agent_stack.apps import discovery
    matrix = discovery.report(
        which=which, opener=opener, gateways=BS.BOOTSTRAP_GATEWAYS,
        timeout=1.0, root=str(config_dir.parent))
    detected = [str(a.get("name") or "")
                for a in matrix.get("agents") or [] if a.get("name")]
    live_gateways = [str(g.get("gateway") or "")
                     for g in matrix.get("gateways") or [] if g.get("ok")]
    has_backend = bool(detected or live_gateways)
    steps.append({"step": "agent CLI 探测",
                  "result": "found" if detected else "none",
                  "detail": ("PATH 上发现：" + "、".join(detected))
                  if detected else "PATH 上未发现已知 agent CLI"})
    if live_gateways:
        steps.append({"step": "本地网关探测", "result": "found",
                      "detail": "活网关：" + "、".join(live_gateways)})

    agents_json = config_dir / "agents.json"
    default_driver = ""
    if agents_json.exists():
        steps.append({"step": "config/agents.json", "result": "kept",
                      "detail": "已存在，未覆盖（整份重生成走 "
                                "python3 scripts/bootstrap.py --force，"
                                "先备份）"})
    elif has_backend:
        config = BS.build_agents_config(
            matrix, generated_by="python3 scripts/flow.py setup --init")
        default_driver = str(config.get("default") or "")
        config_dir.mkdir(parents=True, exist_ok=True)
        agents_json.write_text(
            json.dumps(config, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        steps.append({"step": "config/agents.json", "result": "created",
                      "detail": f"按本机探测生成，default={default_driver}"
                                f"（驱动 {sorted(config['drivers'])}）"})
    else:
        steps.append({"step": "config/agents.json", "result": "skipped",
                      "detail": "未发现 CLI agent 且无活网关：未生成配置"
                                "（不拿不可用配置冒充成功）"})
    _ensure_execution_profile(steps)

    report = quick_check(topics_root=topics_root)
    ready, verdict = report["ready"], report["verdict"]
    next_step = report["next_step"]
    if not has_backend and not agents_json.exists():
        # 阻塞原因就是「没后端」：结论与下一步以安装指引为准，
        # 不让 quick_check 的后端 hint 把人绕回 bootstrap。
        ready = False
        verdict = "还差 1 步：先装一个 agent CLI（或起本地网关）"
        next_step = {"label": "解决：Agent 后端",
                     "cmd": NO_BACKEND_NEXT, "then": ""}
    return {"contract": "onboarding-init/v1", "steps": steps,
            "detected_agent_clis": detected,
            "live_gateways": live_gateways,
            "has_backend": has_backend,
            "default_driver": default_driver,
            "ready": ready, "verdict": verdict,
            "next_step": next_step}
