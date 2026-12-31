"""POSIX bash 与 Windows Python 入口共享的轻量 CLI 命令。

第一批只收只读、低运维风险、可逐字节对齐的命令。需要服务安装/启停、
平台特权、模型切换、真实消息写入或复杂编排的命令仍留在 ``bin/agent-stack``
与对应 scripts/ 中；本模块不假装覆盖它们。

路径一律走 ``agent_stack.runtime.paths``：测试设置 ``AGENT_STACK_HOME`` /
``AGENT_STACK_ROOT`` 后，不会读到真实用户目录或仓库外配置。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from agent_stack.runtime.paths import stack_root, topics_dir

__all__ = [
    "HELP_TEXT",
    "MIGRATED_COMMANDS",
    "agents",
    "inbox",
    "keys",
    "main",
    "tasks",
    "task",
    "tools",
    "unit",
    "version",
]

MIGRATED_COMMANDS = (
    "version",
    "tasks",
    "keys",
    "unit",
    "tools",
    "inbox",
    "agents",
    "task",
)

HELP_TEXT = """agent-stack — 跨平台 Python 入口

  已迁移到共享 Python 实现（POSIX bash 与 Windows 原生入口同输出/退出码）：
    version                打印版本
    tasks                  任务与 Unit 账本概览
    keys [list|test|login]  密钥配置状态（只报有无，不打印值）
    unit                   unit.* 面板语义自检
    tools                  人工工具清单
    inbox <agent>          查看消息收件箱
    agents                 消息队列视角的 agent 列表与本机发现
    task "<目标>"          submit 的兼容别名

  其他常用命令仍由 POSIX bash 入口、scripts/ 或平台服务后端承载，例如
  status/doctor/install、loop/halt/resume、supervisor、tiers、dash/console、
  platform、needs-human 等。Windows 原生 launcher 尚未迁移的命令会明确
  报错并建议使用 Git Bash/WSL，不会假装成功。

  完整命令清单：bin/agent-stack --help
"""


def _color(code: str) -> str:
    return code if sys.stdout.isatty() else ""


def _hdr(text: str) -> None:
    print(f"\n{_color(chr(27) + '[1m')}{text}{_color(chr(27) + '[0m')}")


def _ok(text: str) -> None:
    print(f"  {_color(chr(27) + '[32m')}✓{_color(chr(27) + '[0m')} {text}")


def _warn(text: str) -> None:
    print(f"  {_color(chr(27) + '[33m')}!{_color(chr(27) + '[0m')} {text}")


def _bad(text: str) -> None:
    print(f"  {_color(chr(27) + '[31m')}✗{_color(chr(27) + '[0m')} {text}")


def _run_script(script: str, args: list[str], root: Path) -> int:
    """运行仓库 scripts/ 下的 Python 入口；list argv，不经过 shell。"""
    env = os.environ.copy()
    src = root / "src"
    env["PYTHONPATH"] = str(src) + os.pathsep + env.get("PYTHONPATH", "")
    env["AGENT_STACK_PYSRC"] = str(src)
    env["AGENT_STACK_ROOT"] = str(root)
    try:
        completed = subprocess.run(
            [sys.executable, str(root / "scripts" / script), *args],
            cwd=str(root), env=env)
    except OSError as exc:
        print(f"agent-stack: 无法启动 {script}: {exc}", file=sys.stderr)
        return 1
    return completed.returncode


def _run_module(module: str, args: list[str], root: Path) -> int:
    """运行 ``python -m agent_stack...``；list argv，不经过 shell。"""
    env = os.environ.copy()
    src = root / "src"
    env["PYTHONPATH"] = str(src) + os.pathsep + env.get("PYTHONPATH", "")
    env["AGENT_STACK_PYSRC"] = str(src)
    env["AGENT_STACK_ROOT"] = str(root)
    try:
        completed = subprocess.run(
            [sys.executable, "-m", module, *args],
            cwd=str(root), env=env)
    except OSError as exc:
        print(f"agent-stack: 无法启动模块 {module}: {exc}", file=sys.stderr)
        return 1
    return completed.returncode


def version(_args: list[str] | None = None) -> int:
    """保留原 bash 的引号输出：``agent-stack "6.88.0"``。"""
    path = stack_root() / "pyproject.toml"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:  # noqa: swallow（对齐原 bash：grep/sed 无输入时静默返回 0）
        return 0
    for line in text.splitlines():
        if line.startswith("version") and "=" in line:
            value = line.split("=", 1)[1].strip()
            print(f"agent-stack {value}")
            return 0
    return 0


def _read_json_dict(path: Path) -> dict:
    """读取 JSON 对象；缺失/坏文件按空对象（保留原 bash 容错）。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):  # noqa: swallow（坏 meta/unit/ledger 跳过）
        return {}
    return data if isinstance(data, dict) else {}


def _quad_units(topic_dir: Path) -> list[dict]:
    out: list[dict] = []
    for p in sorted((topic_dir / "nodes").glob("*/unit.json")):
        unit = _read_json_dict(p)
        if unit:
            out.append(unit)
    return out


def _quad_unit_counts(units: list[dict]) -> tuple[list, int, int, int]:
    """Quad 行的单元计数：active（未退役未替代）/ 完成 / 失败 / 进行中。"""
    active = [u for u in units
              if str(u.get("control_state") or "") != "retired"
              and not str(u.get("superseded_by") or "")]
    done = sum(1 for u in active if str(u.get("phase") or "") == "COMPLETED")
    fail = sum(1 for u in active if str(u.get("phase") or "") == "FAILED")
    pend = max(0, len(active) - done - fail)
    return active, done, fail, pend


def _quad_state(meta: dict, phase: str, root_phase: str) -> str:
    """Quad 行的状态列：paused > 终态(带 outcome) > 进行中(带根阶段)。"""
    paused = (bool(meta.get("paused")) or phase in ("paused", "pausing")
              or bool(meta.get("paused_by")))
    if paused:
        return "paused"
    if phase in ("closed", "failed"):
        outcome = str(meta.get("terminal_outcome") or "")
        return f"{phase}/{outcome or root_phase or '?'}"
    return f"{phase}/{root_phase or '?'}"


def _quad_mtime(meta_path: Path, topic_dir: Path) -> str:
    """meta + 各 unit/events 文件的最近修改时间；竞态删除的文件跳过。"""
    files = [meta_path,
             *((topic_dir / "nodes").glob("*/unit.json")),
             *((topic_dir / "nodes").glob("*/events.jsonl"))]
    mtimes = []
    for p in files:
        try:
            mtimes.append(p.stat().st_mtime)
        except OSError:  # noqa: swallow（竞态删除的文件不参与最近时间）
            pass
    return (datetime.fromtimestamp(max(mtimes)).strftime("%Y-%m-%d %H:%M")
            if mtimes else "—")


def _quad_row(topic_dir: Path, meta: dict, meta_path: Path) -> str:
    units = _quad_units(topic_dir)
    active, done, fail, pend = _quad_unit_counts(units)
    root_id = str(meta.get("unit_id") or meta.get("root_topic_id") or "")
    root_unit = next((u for u in units
                      if str(u.get("unit_id") or "") == root_id), {})
    phase = str(meta.get("phase") or "?")
    root_phase = str(root_unit.get("phase") or "")
    state = _quad_state(meta, phase, root_phase)
    last = _quad_mtime(meta_path, topic_dir)
    return (f"  {topic_dir.name:<22} Quad {state:<22} Unit 共 {len(active)}"
            f" / 完成 {done} / 进行中 {pend} / 失败 {fail}   最近 {last}")


def _legacy_row(topic_dir: Path, ledger_path: Path) -> str | None:
    if not ledger_path.is_file():
        return None
    tasks_data = _read_json_dict(ledger_path).get("tasks") or {}
    if not isinstance(tasks_data, dict):
        return None
    states = [str(v.get("state") or "") for v in tasks_data.values()
              if isinstance(v, dict)]
    pend = sum(1 for s in states if s == "pending")
    run = sum(1 for s in states if s == "running")
    done = sum(1 for s in states if s == "succeeded")
    fail = sum(1 for s in states if s.startswith("failed"))
    last = max([str(v.get("updated_at") or "")
                for v in tasks_data.values() if isinstance(v, dict)] or [""])
    return (f"  {topic_dir.name:<22} 待办 {pend} / 进行中 {run} / 已完成 {done}"
            f" / 失败 {fail}   最近 {last[:16] or '—'}")


def tasks(_args: list[str] | None = None) -> int:
    """只读汇总 legacy ledger 与 Quad topic；输出格式对齐原 bash heredoc。"""
    root = topics_dir()
    if not root.is_dir():
        print("  （还没有任何 topic）")
        return 0

    rows: list[str] = []
    for d in sorted(root.iterdir()):
        if not d.is_dir():
            continue
        meta_path = d / "meta.json"
        meta = _read_json_dict(meta_path) if meta_path.is_file() else {}
        if str(meta.get("engine_version") or "") == "quad_step_v1":
            rows.append(_quad_row(d, meta, meta_path))
            continue
        row = _legacy_row(d, d / "ledger.json")
        if row:
            rows.append(row)

    if not rows:
        print("  （还没有任何 topic 账本）")
        return 0

    for row in rows:
        print(row)
    print()
    print("  某个项目的详情: agent-stack topic status <topic>")
    print("  Quad 交付结果:  agent-stack result <topic>")
    print("  自主推进器:     agent-stack loop status（司机是谁由 systemd/launchd 状态决定）")
    return 0


def _keys_template_names(template: Path) -> list[str]:
    """stack.env.example 模板里声明的密钥名（按出现顺序去重）。"""
    names: list[str] = []
    if not template.is_file():
        return names
    for line in template.read_text(encoding="utf-8", errors="replace").splitlines():
        match = re.match(r"^\s*([A-Z][A-Z0-9_]*)\s*=", line)
        if match and match.group(1) not in names:
            names.append(match.group(1))
    return names


def _keys_provider_names(names: list[str]) -> list[str]:
    """providers.json 里各供应商的 key_env 并入清单；providers 缺/坏时跳过。"""
    from agent_stack import config as C
    try:
        providers = json.loads(
            (C.CONFIG / "providers.json").read_text(encoding="utf-8"))
        for row in (providers.get("providers") or {}).values():
            key_env = str((row or {}).get("key_env") or "").strip()
            if key_env and key_env not in names:
                names.append(key_env)
    except (OSError, ValueError):  # noqa: swallow（providers 缺/坏时仍列模板密钥）
        pass
    return names


def _keys_print(names: list[str]) -> None:
    """只报是否已配置，不打印密钥值。"""
    from agent_stack import config as C
    print("上游/平台密钥（只报是否已配置，不打印密钥值）")
    configured = 0
    for name in names:
        if C.secret(name):
            configured += 1
            print(f"  ✓ {name:<24} 已配置")
        else:
            print(f"  · {name:<24} 未配置")
    print(f"\n已配置 {configured}/{len(names)} 项")


def keys(args: list[str] | None = None) -> int:
    """密钥配置清单；test/login 保留原入口的转发与退出码。"""
    args = list(args or [])
    action = args[0] if args else "list"

    if action == "test":
        return _run_script("selftest.py", ["models", *args[1:]], stack_root())

    if action == "login":
        platform = args[1] if len(args) > 1 else ""
        if platform in ("wecom", "telegram"):
            _warn(
                "消息平台直接配置用：agent-stack platform "
                f"{platform} ...（上游模型密钥写入 config/private/secrets.env）")
            return 2
        _bad("用法: agent-stack keys login <wecom|telegram>（上游模型密钥请写入 config/private/secrets.env）")
        return 2

    if action not in ("list", ""):
        _bad("用法: agent-stack keys [list|test|login <平台>]")
        return 2

    # 延迟 import：keys list 不需要模型/网关模块的重依赖。
    from agent_stack import config as C

    root = stack_root()
    template = Path(os.environ.get("AGENT_STACK_KEYS_TEMPLATE")
                    or root / "config" / "stack.env.example")
    names = _keys_template_names(template)
    names = _keys_provider_names(names)
    _keys_print(names)

    for path in C.secret_files():
        print(f"  {path}: {'存在' if path.is_file() else '缺失'}")

    issues = C.secret_permission_issues()
    if issues:
        print("  ! 敏感文件权限过宽：")
        for issue in issues:
            print(f"    - {issue}")
    return 0


def unit(args: list[str] | None = None) -> int:
    """unit.* 面板自检。

    直接执行时沿用原 bash 行为：配置语义失败也返回 0，由调用方看输出；
    ``AGENT_STACK_UNIT_PROBE=1`` 时返回非零，供 doctor 聚合全局 fail 计数。
    """
    del args
    _hdr("递归三角单元闸")
    probe = os.environ.get("AGENT_STACK_UNIT_PROBE") == "1"
    failed = False
    try:
        from agent_stack import limits

        path = stack_root() / "config" / "limits.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        problems = limits.unit_panel_problems(data)
        if problems:
            failed = True
            for problem in problems:
                print(f"      ✗ {problem}")
            _bad("unit.* 配置语义问题（明细见上）→ 改 config/limits.json")
        else:
            unit_cfg = data.get("unit") or {}
            print(
                f"      cutover={bool(unit_cfg.get('intake_cutover'))} "
                f"max_depth={unit_cfg.get('max_depth', 1)} "
                f"wave_size={unit_cfg.get('wave_size')} "
                f"dynamic_budget={bool(unit_cfg.get('dynamic_budget'))} "
                f"adapt_promotion={bool(unit_cfg.get('adapt_promotion'))} "
                f"b3_gate_passed={bool(unit_cfg.get('b3_gate_passed'))}")
            _ok("unit.* 语义一致（容器入口/波次/提升触发/深度三条件）")
    except Exception as exc:  # noqa: swallow（保留原 bash 诊断：读不动配置时打印异常类型）
        failed = True
        print(f"      unit 限额面板读不动：{type(exc).__name__}")
        _bad("unit.* 配置语义问题（明细见上）→ 改 config/limits.json")

    if probe and failed:
        return 1
    return 0


def tools(_args: list[str] | None = None) -> int:
    _hdr("人工工具（不常驻，按需手动跑）")
    print("""  这些脚本没有自动调用方，是给人用的。用法一律 python3 scripts/<名字> --help。

  配置类
    refresh-models.py       重排模型优先链（平时由 due.py 的 model_refresh 到期跑）
    build-model-catalog.py  重建 config/model-catalog.json

  探活类

  改代码用
    safe_edit.py            脚本化修改的唯一入口：命中必须恰好一次
    lint.py                 静态检查（未定义名字 / 吞异常 / 语法）

  测试桩
    fake-hermes.py          假模型桩：零 token 跑端到端

  留档（已应用过的一次性补丁）
    patch-rsi.py            给 rsi_loop.py 加事件驱动入口""")
    return 0


def inbox(args: list[str] | None = None) -> int:
    args = list(args or [])
    if not args:
        print(
            "用法: agent-stack inbox <agent> [--unread] [--mark-read]",
            file=sys.stderr)
        return 1
    return _run_script("tell.py", ["inbox", *args], stack_root())


def agents(_args: list[str] | None = None) -> int:
    root = stack_root()
    # 原 bash 即使 tell.py 非零也会 echo 空行并继续发现矩阵，这里保持该顺序。
    _run_script("tell.py", ["agents"], root)
    print()
    return _run_module("agent_stack.apps.discovery", [], root)


def task(args: list[str] | None = None) -> int:
    """旧 task 别名：参数校验后转发 flow submit。"""
    args = list(args or [])
    goal = ""
    name = ""
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in ("--topic", "--name"):
            if index + 1 >= len(args):
                _bad(f"{arg} 需要一个名称")
                return 2
            name = args[index + 1]
            index += 2
            continue
        if arg in ("--tier", "--parallel", "--workers", "--dry-run"):
            _bad(
                f"{arg} 属于已退役的经典 Pipeline；任务现由 Quad-Step 调度，"
                "请移除此参数")
            return 2
        if arg in ("-h", "--help"):
            _hdr("用法")
            print('  agent-stack task "目标" [--topic 名字]')
            print("  等价于 agent-stack submit \"目标\" [--name 名字]")
            print("  新任务进入 Quad-Step Unit 树；由唯一推进服务处理。")
            return 0
        if arg.startswith("--"):
            _bad(f"未知参数：{arg}")
            return 2

        goal = arg if not goal else f"{goal} {arg}"
        index += 1

    if not goal:
        _bad("缺少目标")
        print('  agent-stack submit "你想让系统做什么"')
        return 2

    flow_args = ["submit", goal, "--origin", "human"]
    if name:
        flow_args.extend(["--name", name])
    return _run_script("flow.py", flow_args, stack_root())


_HANDLERS = {
    "version": version,
    "tasks": tasks,
    "keys": keys,
    "unit": unit,
    "tools": tools,
    "inbox": inbox,
    "agents": agents,
    "task": task,
}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help", "help"):
        print(HELP_TEXT)
        return 0

    command, rest = args[0], args[1:]
    handler = _HANDLERS.get(command)
    if handler is None:
        print(
            f"agent-stack: '{command}' 仍由 POSIX bash 入口/平台后端承载，"
            "Windows 原生 Python 入口尚未迁移。",
            file=sys.stderr)
        return 1
    return handler(rest)


if __name__ == "__main__":
    raise SystemExit(main())
