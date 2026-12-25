"""首次上手一条龙 —— setup / doctor --quick 的人读判定。

现状问题（2026-12-22 产品审计）：新用户 clone 后先被 README 要求
跑 6 条测试，install.sh 硬要求预装 Hermes 且不说去哪装，doctor
是约 800 行 bash 内部检查清单（实测 30 秒跑不完、裸抛 traceback、
假绿、remedy 死循环指向会立刻退出的 install）。十分钟跑通第一
个真任务基本不可能。

本模块只做**只读探测 + 结论先行**，不写配置、不碰密钥：

    quick_check() -> {verdict, ready, checks[{id,label,status,
                      detail,next_cmd}], next_step{label,cmd}|None,
                      example_task}

纪律：
- 只查阻塞项（Python 版本、agent 后端、数据目录可写），目标
  5 秒内出结论；深度体检仍走 diagnostics / doctor --full。
- 每条红项必须带 next_cmd（UserError 同纪律）；顶部只给**一条**
  下一步——新用户不需要一份清单，需要先敲哪一条。
- 探测失败是结果不是异常；未知写明未知，不假绿。
- ready 时直接给示例任务命令，让「装好了」落到「跑通第一个」。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

EXAMPLE_GOAL = "在当前目录生成一份 README 草稿：说明这个项目做什么、怎么运行，"
"写完后列出你实际验证过的命令"


def _check(cid: str, label: str, status: str, detail: str,
           next_cmd: str = "") -> dict:
    if status == "blocked" and not next_cmd:
        raise ValueError(f"onboarding 检查 {cid} 阻塞但无 next_cmd")
    return {"id": cid, "label": label, "status": status,
            "detail": detail, "next_cmd": next_cmd}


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
    ready = not blocked
    if ready:
        verdict = "可以开始了：后端可用，提交第一个任务试试"
        next_step = {
            "label": "提交示例任务并盯着它跑",
            "cmd": f'python3 scripts/flow.py submit "{EXAMPLE_GOAL}"',
            "then": "python3 scripts/flow.py cockpit",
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
    for c in report["checks"]:
        mark = "✓" if c["status"] == "ok" else "✗"
        lines.append(f"  {mark} {c['label']}：{c['detail']}")
    step = report.get("next_step") or {}
    if step.get("cmd"):
        lines.append(f"  下一步（{step['label']}）：{step['cmd']}")
    if step.get("then"):
        lines.append(f"  然后看驾驶舱：{step['then']}")
    lines.append(f"  {report['note']}")
    return "\n".join(lines)


AGENT_CLIS = ("hermes", "claude", "codex", "gemini", "aider")


def init_minimal(*, config_dir: Path | None = None,
                 topics_root: Path | None = None,
                 life_dir: Path | None = None,
                 which=None) -> dict:
    """最小配置向导（setup --init）：只做安全落盘，绝不覆盖/碰密钥。

    - 数据目录不存在则创建；
    - config/agents.json 不存在时从样例复制最小版（已存在原样保留）；
    - 探测 PATH 上的 agent CLI 并如实报告（探测到不等于已接通，
      backend_status 才是判定）；
    - 返回每一步做了什么 + 一条下一步。
    """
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

    agents_json = config_dir / "agents.json"
    example = config_dir / "agents.example.json"
    if agents_json.exists():
        steps.append({"step": "config/agents.json", "result": "kept",
                      "detail": "已存在，未覆盖"})
    elif example.exists():
        agents_json.write_text(example.read_text(encoding="utf-8"),
                               encoding="utf-8")
        steps.append({"step": "config/agents.json", "result": "created",
                      "detail": "从 agents.example.json 复制最小配置"})
    else:
        steps.append({"step": "config/agents.json", "result": "skipped",
                      "detail": "样例不存在，未生成"})

    detected = [name for name in AGENT_CLIS if which(name)]
    steps.append({"step": "agent CLI 探测",
                  "result": "found" if detected else "none",
                  "detail": ("PATH 上发现：" + "、".join(detected))
                  if detected else "PATH 上未发现已知 agent CLI"})
    report = quick_check(topics_root=topics_root)
    return {"contract": "onboarding-init/v1", "steps": steps,
            "detected_agent_clis": detected,
            "ready": report["ready"], "verdict": report["verdict"],
            "next_step": report["next_step"]}
