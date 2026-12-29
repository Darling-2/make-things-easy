#!/usr/bin/env python3
"""handoff.py — 上下文交接检查点

为什么需要
----------
长任务会跨会话：上下文满了、进程崩了、模型换了、任务超时重跑。现在这些情况
只会"重跑"，前序工作全部作废——而重跑往往还要重新踩一遍已经踩过的坑。

MUSE 的做法是每个子任务后把有效流程沉淀成过程记忆；Anthropic 的长任务 harness
用一份结构化的进度文件跨会话传递。两者共同的要点是：**交接的是一份可核实的
检查点，不是一段自然语言总结**。

核心规则（设计总纲 R7）
----------------------
新实例读到检查点后，必须**重新核实实际状态**：`changed_files` 里的每个文件重算
sha256，与记录不符就以实际为准并报漂移。不允许仅凭旧实例的总结就认定前序工作
正确——否则一个错误判断会被连续传给多个实例，看起来像"多次验证"，实际是
同一错误被重复引用。

规则 R8：同一任务连续交接上限 3 次。达到上限必须改策略或暂停，
不允许无限启动新实例。

用法
----
    handoff.py save --task <id> --from-json <file|->   # 写一个检查点
    handoff.py save --task <id> --goal "目标" --next "下一步" \
                    --file scripts/x.py --state running
    handoff.py load --task <id> [--json]              # 读 + 核实漂移
    handoff.py verify --task <id> --evidence "cmd -> rc=0"   # 记验证证据
    handoff.py list

退出码：0 正常；1 参数/IO 错误；3 交接次数超限；4 发现状态漂移
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sqlite3
import subprocess
import json
import sys
import time
from datetime import datetime
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.ports import exec as PEXEC  # 唯一执行实现
from agent_stack.ports import gitcmd as GITCMD  # 宿主 git 硬化入口

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sandbox as SANDBOX  # noqa: E402  模型命令的执行边界

from agent_stack.runtime.paths import home as _paths_home

HOME = _paths_home()
ROOT = HOME / ".hermes" / "state" / "handoffs"
MAX_HANDOFFS = 5
VERSION = 1


def _max_handoffs() -> int:
    """同一个任务最多交接几次——面板值优先，`MAX_HANDOFFS` 只是退路。

    交接次数是「换一个实例继续啃同一块硬骨头」的持久度。把它写死在源码里，
    等于由编译期决定 agent 能啃多硬，这和「高自主」直接矛盾。
    """
    try:
        from agent_stack import limits as _L
        v = _L.overlay_pipeline().get("max_handoffs")
        if v is not None:
            return max(1, int(v))
    except Exception:  # noqa: BLE001  # noqa: swallow（面板坏了照旧跑；面板真坏了 /api/limits 返回 ok:false，该看的是那里）
        pass
    return MAX_HANDOFFS

# 规格要求的 12 个字段，一个不能少
REQUIRED = [
    "task_id", "original_goal", "current_state", "completed_work",
    "changed_files", "failed_attempts", "remaining_work", "next_action",
    "constraints", "artifacts", "checkpoint_version", "handoff_reason",
]


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _sha(p: Path) -> str:
    try:
        h = hashlib.sha256()
        with p.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 16), b""):
                h.update(chunk)
        return h.hexdigest()[:16]
    except OSError:
        return ""


def _path(task_id: str) -> Path:
    safe = "".join(c for c in str(task_id) if c.isalnum() or c in "-_")
    return ROOT / f"{safe or 'unknown'}.json"


def _load_raw(task_id: str) -> dict:
    p = _path(task_id)
    if not p.exists():
        return {"task_id": task_id, "seq": 0, "history": [], "latest": None}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"task_id": task_id, "seq": 0, "history": [], "latest": None}


def _write_raw(task_id: str, d: dict) -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    p = _path(task_id)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def _workspace_root(fields: dict) -> Path:
    """解析交接包工作区根：显式字段优先，否则 AGENT_STACK_ROOT/仓库根。"""
    return Path(str(fields.get("workspace")
                    or (Path(os.environ.get("AGENT_STACK_ROOT")
                             or Path(__file__).resolve().parent.parent))
                    )).expanduser()


def _fingerprint_changed_files(fields: dict, root: Path) -> list[dict]:
    """把 fields.files 转成带 sha256 的 changed_files；相对路径按 workspace 解析。

    **存相对路径**，指纹按 workspace 算。原来把相对路径解析成 ~/agent-stack 的
    绝对路径，导致 topic 的 workspace（或 worktree）里的文件永远"不存在"——
    校验必然失败。相对路径还能跨 worktree 复用（同一任务在不同 worktree 里跑）。
    """
    changed: list[dict] = []
    for item in (fields.get("files") or []):
        rel = str(item)
        q = Path(rel).expanduser()
        full = q if q.is_absolute() else (root / rel)
        changed.append({
            "path": rel,
            "sha256": _sha(full) or "missing",
        })
    return changed


def _build_checkpoint(task_id: str, fields: dict) -> dict:
    """从调用方字段组装检查点结构（changed_files 稍后由指纹步骤填充）。"""
    return {
        "task_id": task_id,
        "original_goal": str(fields.get("original_goal") or ""),
        "current_state": str(fields.get("current_state") or "running"),
        "completed_work": fields.get("completed_work") or [],
        "changed_files": [],
        "failed_attempts": fields.get("failed_attempts") or [],
        "remaining_work": fields.get("remaining_work") or [],
        "next_action": str(fields.get("next_action") or ""),
        "constraints": fields.get("constraints") or [],
        "artifacts": fields.get("artifacts") or [],
        "checkpoint_version": VERSION,
        "handoff_reason": str(fields.get("handoff_reason") or ""),
        # 规格 §2.8 要求交接包里带验收命令——继任者要靠它知道"什么算完成"。
        # 第一版漏了这个字段，导致校验永远报"字段为空：verify_commands"。
        "verify_commands": [str(c) for c in (fields.get("verify_commands") or [])],
        "created_at": now(),
    }


def save(task_id: str, fields: dict) -> tuple[int, str]:
    """写一个检查点。返回 (rc, 说明)。"""
    d = _load_raw(task_id)
    _mh = _max_handoffs()
    if int(d.get("seq") or 0) >= _mh:
        return 3, (f"任务 {task_id} 已交接 {d['seq']} 次，达上限 {_mh}。"
                   f"按 R8 必须改策略（换模型/缩范围/拆任务）或暂停，不允许再开新实例。")

    ck = _build_checkpoint(task_id, fields)
    root = _workspace_root(fields)
    ck["changed_files"] = _fingerprint_changed_files(fields, root)

    d["seq"] = int(d.get("seq") or 0) + 1
    d["latest"] = ck
    d.setdefault("history", []).append(ck)
    _write_raw(task_id, d)

    missing = [f["path"] for f in ck["changed_files"] if f["sha256"] == "missing"]
    note = f"检查点 #{d['seq']} 已写（{len(ck['changed_files'])} 个文件）"
    if missing:
        note += f"；{len(missing)} 个文件当时不存在：{', '.join(missing[:3])}"
    return 0, note


def load(task_id: str) -> tuple[int, dict, list[str]]:
    """读检查点并核实漂移。返回 (rc, checkpoint, drift)。"""
    d = _load_raw(task_id)
    ck = d.get("latest")
    if not ck:
        return 1, {}, [f"任务 {task_id} 没有检查点"]

    drift: list[str] = []
    for f in ck.get("changed_files") or []:
        p = Path(f.get("path") or "")
        cur = _sha(p) or "missing"
        want = f.get("sha256") or ""
        if cur != want:
            drift.append(f"{p.name}：记录 {want[:8]} → 实际 {cur[:8]}")
    rc = 4 if drift else 0
    return rc, ck, drift


def record_verify(task_id: str, evidence: str) -> tuple[int, str]:
    """记验证证据。设计总纲 R6：没有 verify_evidence 不算完成。"""
    d = _load_raw(task_id)
    ck = d.get("latest")
    if not ck:
        return 1, f"任务 {task_id} 没有检查点，无法记验证"
    ck["verify_evidence"] = str(evidence)[:600]
    ck["verified_at"] = now()
    d["latest"] = ck
    if d.get("history"):
        d["history"][-1] = ck
    _write_raw(task_id, d)
    return 0, f"已记验证证据（{len(str(evidence))} 字符）"


def _cmd_list() -> int:
    if not ROOT.is_dir():
        print("还没有任何检查点")
        return 0
    for f in sorted(ROOT.glob("*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001  # noqa: swallow（检查点文件坏了跳过，列表里少这一条）
            continue
        ck = d.get("latest") or {}
        print(f"  {f.stem:<24} seq={d.get('seq')} "
              f"state={ck.get('current_state')} at={ck.get('created_at')}")
    return 0


def _cmd_pkg(task: str) -> int:
    rc, ck, _ = load(task)
    if not ck:
        print(f"任务 {task} 没有检查点"); return 1
    d = _load_raw(task)
    print(_render_md(task, int(d.get("seq") or 1), ck))
    return 0


def _cmd_validate(path: str, workspace: str) -> int:
    ok, probs = validate_pkg(Path(path), Path(workspace))
    if ok:
        print(f"✓ {path} 合格")
        return 0
    print(f"✗ {path} 不合格：")
    for x in probs[:8]:
        print(f"  · {x}")
    return 1


def _cmd_scribe(task: str, topic: str) -> int:
    ws = HOME / "topics" / topic / "workspace"
    prog = HOME / "topics" / topic / "progress.jsonl"
    lt = {}
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import topic as _tp
        lt = (_tp.ledger_load(topic).get("tasks") or {}).get(task) or {}
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到任务账本就用空 dict：交接包少一格任务状态，交接本身照写）
        pass
    rc, msg = scribe(task, topic, prog, ws, lt)
    print(msg)
    return rc


def _cmd_save(args) -> int:
    fields: dict = {
        "original_goal": args.goal,
        "current_state": args.state,
        "next_action": args.next_action,
        "handoff_reason": args.reason,
        "files": args.file,
        "failed_attempts": args.failed,
        "remaining_work": args.remaining,
        "artifacts": args.artifact,
        "constraints": args.constraint,
    }
    if args.from_json:
        try:
            if args.from_json == "-":
                extra = json.load(sys.stdin)
            else:
                extra = json.loads(
                    Path(args.from_json).read_text(encoding="utf-8"))
            for k, v in extra.items():
                if k == "files":
                    fields["files"] = list(v or [])
                elif k in fields:
                    fields[k] = v
        except Exception as exc:  # noqa: BLE001
            print(f"读 --from-json 失败：{type(exc).__name__}: {exc}",
                  file=sys.stderr)
            return 1
    rc, msg = save(args.task, fields)
    print(msg)
    return rc


def _cmd_load(args) -> int:
    rc, ck, drift = load(args.task)
    if args.json:
        print(json.dumps({"checkpoint": ck, "drift": drift},
                         ensure_ascii=False, indent=2))
        return rc
    if not ck:
        print(drift[0])
        return rc
    print(f"任务 {ck.get('task_id')} · 状态 {ck.get('current_state')} · "
          f"{ck.get('created_at')}")
    print(f"  原始目标：{ck.get('original_goal') or '（未填）'}")
    print(f"  下一步：  {ck.get('next_action') or '（未填）'}")
    print(f"  交接原因：{ck.get('handoff_reason') or '（未填）'}")
    print(f"  改过的文件：{len(ck.get('changed_files') or [])} 个")
    for f in ck.get("changed_files") or []:
        print(f"    · {Path(f['path']).name}  {f['sha256'][:8]}")
    for label, key in (("已完成", "completed_work"),
                       ("失败过", "failed_attempts"),
                       ("待完成", "remaining_work"), ("约束", "constraints"),
                       ("产物", "artifacts")):
        vals = ck.get(key) or []
        if vals:
            print(f"  {label}：")
            for x in vals[:6]:
                print(f"    - {str(x)[:100]}")
    if ck.get("verify_evidence"):
        print(f"  验证证据：{ck['verify_evidence'][:120]}")
    if drift:
        print("  ⚠ 状态漂移（以实际为准）：")
        for d in drift:
            print(f"    ! {d}")
    return rc


def _cmd_verify(task: str, evidence: str) -> int:
    rc, msg = record_verify(task, evidence)
    print(msg)
    return rc


def main() -> int:
    ap = argparse.ArgumentParser(prog="handoff")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("save")
    s.add_argument("--task", required=True)
    s.add_argument("--from-json", help="从一个 JSON 文件读字段（- 表示 stdin）")
    s.add_argument("--goal", default="")
    s.add_argument("--state", default="running")
    s.add_argument("--next", dest="next_action", default="")
    s.add_argument("--reason", default="")
    s.add_argument("--file", action="append", default=[])
    s.add_argument("--failed", action="append", default=[])
    s.add_argument("--remaining", action="append", default=[])
    s.add_argument("--artifact", action="append", default=[])
    s.add_argument("--constraint", action="append", default=[])

    l = sub.add_parser("load")
    l.add_argument("--task", required=True)
    l.add_argument("--json", action="store_true")

    v = sub.add_parser("verify")
    v.add_argument("--task", required=True)
    v.add_argument("--evidence", required=True)

    sub.add_parser("list")
    pk = sub.add_parser("pkg"); pk.add_argument("--task", required=True)
    va = sub.add_parser("validate"); va.add_argument("path")
    va.add_argument("--workspace", default=".")
    sc = sub.add_parser("scribe"); sc.add_argument("--task", required=True)
    sc.add_argument("--topic", required=True)
    tr = sub.add_parser("triggers"); tr.add_argument("--session", default="")

    args = ap.parse_args()

    if args.cmd == "list":
        return _cmd_list()
    if args.cmd == "pkg":
        return _cmd_pkg(args.task)
    if args.cmd == "validate":
        return _cmd_validate(args.path, args.workspace)
    if args.cmd == "scribe":
        return _cmd_scribe(args.task, args.topic)
    if args.cmd == "triggers":
        need, why = triggers(args.session)
        print(("需要交接：" if need else "不需要交接") + "；".join(why))
        return 0 if need else 1
    if args.cmd == "save":
        return _cmd_save(args)
    if args.cmd == "load":
        return _cmd_load(args)
    if args.cmd == "verify":
        return _cmd_verify(args.task, args.evidence)
    return 1

# ── 交接包（markdown 形态，规格 §2.8）───────────────────────
# 为什么同时有 JSON 和 md：
#   JSON（上面的 save/load）给机器用，做漂移检测与次数上限；
#   md（下面）给人/继任模型用，因为继任者要"读一份文档"而不是解析 JSON。
# 两者共用同一个 seq，md 文件按 handoffs/<task>-<n>.md 命名。
PKG_DIR = HOME / "handoffs"
# 规格 §2.8 的字段顺序（也是 md 里的二级标题顺序）
PKG_FIELDS = [
    ("task_id", "任务唯一标识"),
    ("original_goal", "原始目标（交接时不许改写）"),
    ("current_state", "当前状态"),
    ("completed_work", "已完成的工作及证据"),
    ("changed_files", "已修改文件（路径 + 指纹）"),
    ("failed_attempts", "失败的尝试及原因"),
    ("remaining_work", "尚未完成的工作"),
    ("next_action", "建议的下一步"),
    ("constraints", "约束 / 预算 / 验收条件"),
    ("artifacts", "成果位置"),
    ("verify_commands", "验收命令（会被真实执行）"),
    ("handoff_reason", "为什么需要交接"),
]


def _render_md(task_id: str, seq: int, ck: dict) -> str:
    lines = [f"# 交接包 {task_id} #{seq}", ""]
    for key, desc in PKG_FIELDS:
        lines.append(f"## {key}")
        lines.append(f"<!-- {desc} -->")
        val = ck.get(key)
        if key == "changed_files":
            # changed_files 在 JSON 里是 [{path, sha256}]，渲染成 "path sha256"。
            # 直接 str(dict) 会写出 `{'path': ...}`，校验时被当成路径、必然找不到文件。
            items = [f"{x.get('path')} {x.get('sha256')}"
                     if isinstance(x, dict) else str(x) for x in (val or [])]
            for v in items:
                lines.append(f"- {v}")
            if not items:
                lines.append("")
        elif isinstance(val, list):
            if not val:
                lines.append("")
            for v in val:
                lines.append(f"- {v}")
        elif key == "changed_files":
            lines.append("")
        else:
            lines.append(str(val or ""))
        lines.append("")
    lines.append(f"## checkpoint_version\n{VERSION}\n")
    return "\n".join(lines)


def save_pkg(task_id: str, fields: dict) -> tuple[int, str]:
    """写一份交接包（md + 同步 JSON），并做字段校验。"""
    rc, msg = save(task_id, fields)
    if rc != 0:
        return rc, msg
    d = _load_raw(task_id)
    ck = d["latest"]
    seq = int(d.get("seq") or 1)
    PKG_DIR.mkdir(parents=True, exist_ok=True)
    f = PKG_DIR / f"{task_id}-{seq}.md"
    f.write_text(_render_md(task_id, seq, ck), encoding="utf-8")
    return 0, f"{msg}；交接包 {f.name}"


def parse_pkg(path: Path) -> dict:
    """解析交接包 md。按 `## 字段名` 切段，列表项以 `- ` 开头。"""
    txt = path.read_text(encoding="utf-8")
    out: dict = {}
    cur = None
    for line in txt.splitlines():
        if line.startswith("## "):
            cur = line[3:].strip()
            out.setdefault(cur, [])
            continue
        if cur is None:
            continue
        if line.startswith("<!--"):
            continue
        if line.startswith("- "):
            out[cur].append(line[2:].strip())
        elif line.strip():
            out[cur].append(line.strip())
    # 单值字段还原成字符串
    for k, v in list(out.items()):
        if k in ("task_id", "original_goal", "current_state", "next_action",
                 "handoff_reason", "checkpoint_version"):
            out[k] = " ".join(v).strip()
    return out


def validate_pkg(path: Path, workspace: Path) -> tuple[bool, list[str]]:
    """校验交接包：字段非空 / 引用文件存在 / verify_commands 可执行。

    这是"不合格打回一次，再不行走书记员"的第一道门。
    """
    probs: list[str] = []
    if not path.exists():
        return False, [f"交接包不存在：{path}"]
    d = parse_pkg(path)
    for key, _ in PKG_FIELDS:
        if key == "checkpoint_version":
            continue
        val = d.get(key)
        if not val:
            probs.append(f"字段为空：{key}")
    # changed_files 里带指纹的，文件必须真实存在
    for item in (d.get("changed_files") or []):
        rel = str(item).split()[0] if str(item).strip() else ""
        if not rel or rel.startswith("（"):
            continue      # 占位项（"（本次无可记录的改动）"）不是路径，跳过
        q = Path(rel)
        target = q if q.is_absolute() else (workspace / rel)
        if not target.exists():
            probs.append(f"引用文件不存在：{rel}")
    # verify_commands 必须能跑（rc 不为 127 = 命令存在）
    for c in (d.get("verify_commands") or [])[:3]:
        # 交接包里的 verify_commands 也是模型写的。这里只为判断"命令是否存在"，
        # 但它照样会真的执行——所以同样要过词表 + 沙箱。
        why = SANDBOX.refuse_reason(c)
        if why:
            probs.append(f"验证命令含特权/越界动作，拒绝：{c}")
            continue
        argv, _note = SANDBOX.wrap(c, workspace)
        try:
            r = PEXEC.run(argv, capture_output=True,
                               timeout=30, cwd=str(workspace))
            if r.returncode == 127:
                probs.append(f"验证命令不存在：{c}")
        except Exception as exc:  # noqa: BLE001
            probs.append(f"验证命令跑不起来：{c}（{type(exc).__name__}）")
    return (not probs), probs


def _read_progress_outcomes(progress: Path) -> tuple[list[str], list[str]]:
    """读 progress.jsonl 最近 20 行，按 ok 分成已完成/失败两条展示列表。"""
    works: list[str] = []
    failed: list[str] = []
    if not progress.exists():
        return works, failed
    for line in progress.read_text(encoding="utf-8").splitlines()[-20:]:
        try:
            r = json.loads(line)
        except Exception:  # noqa: BLE001  # noqa: swallow（progress.jsonl 坏行跳过，已完成清单少这一条）
            continue
        tgt = f"{r.get('task')}：{r.get('note') or ''}（{r.get('duration')}s，"
        tgt += f"{r.get('rounds')} 轮）"
        (works if r.get("ok") else failed).append(tgt)
    return works, failed


def _changed_files_with_sha(workspace: Path) -> list[str]:
    """git diff 出的改动文件，逐条附上 workspace 内 sha；git 不可用时返回空。"""
    changed: list[str] = []
    try:
        # workspace 是 agent 可写的，diff 走 gitcmd 硬化防 textconv 执行
        try:
            r = GITCMD.run(["diff", "--name-only", "HEAD"],
                           cwd=workspace, timeout=20)
        except GITCMD.GitConfigDanger as exc:
            print(f"! {exc}", file=sys.stderr)
            r = PEXEC.ExecResult(127, "", str(exc))
        for rel in (r.stdout or "").splitlines():
            if rel.strip():
                changed.append(
                    f"{rel.strip()} {_sha(workspace / rel.strip()) or 'missing'}")
    except Exception:  # noqa: BLE001  # noqa: swallow（git diff 跑不动就不列"改了哪些文件"：交接包少这一节，会话照样接上）
        pass
    return changed


def _scribe_fields(workspace: Path, ledger_task: dict | None,
                  works: list[str], failed: list[str],
                  changed: list[str]) -> dict:
    """把进度/diff/账本组装成 save_pkg 所需 fields（空列表给占位文案）。"""
    lt = ledger_task or {}
    return {
        "original_goal": lt.get("goal") or "（书记员未能从账本取到目标）",
        "current_state": lt.get("state") or "running",
        "completed_work": works or ["（progress.jsonl 里没有成功记录）"],
        # 下面几项也必须非空，否则交接包过不了校验
        "failed_attempts": failed or ["（书记员未发现失败记录）"],
        "remaining_work": ["按 verify_commands 补齐未通过项"],
        "next_action": (lt.get("next_action")
                        or "先跑 verify_commands 看当前失败项，再针对性修改"),
        "constraints": ["只改 write_set 内文件", "不改 tests/ 与 config/frozen.json"],
        "artifacts": [str(workspace)],
        "handoff_reason": "书记员重建（执行者未留下交接包，可能被 kill -9）",
        # 没有改动时给一个占位路径，否则 changed_files 为空 → 校验必报空。
        # 用 workspace 里真实存在的 .gitkeep 之类不现实，这里显式写占位并说明。
        "files": [c.split()[0] for c in changed] or ["（本次无可记录的改动）"],
        "verify_commands": lt.get("verify_commands") or [],
        "workspace": str(workspace),
    }


def scribe(task_id: str, topic: str, progress: Path, workspace: Path,
           ledger_task: dict | None = None) -> tuple[int, str]:
    """书记员兜底：用 progress.jsonl + git diff + 账本重建交接包。

    为什么需要：执行者可能在崩溃前来不及写交接包（kill -9 就是这种情况）。
    这时不能让人工去拼，得有一个**不依赖旧会话**的重建路径——
    它读的是落盘的事实（进度、diff、账本），不是对话记忆。
    """
    works, failed = _read_progress_outcomes(progress)
    changed = _changed_files_with_sha(workspace)
    fields = _scribe_fields(
        workspace, ledger_task, works, failed, changed)
    return save_pkg(task_id, fields)


# ── 触发器（从会话库检测，不依赖模型自觉）────────────────────
CONTEXT_WINDOW = int(os.environ.get("HANDOFF_CONTEXT_WINDOW", "131072"))
INPUT_RATIO = float(os.environ.get("HANDOFF_INPUT_RATIO", "0.65"))
COMPRESS_LIMIT = int(os.environ.get("HANDOFF_COMPRESS_LIMIT", "2"))


def triggers(session_id: str = "", db: Path | None = None) -> tuple[bool, list[str]]:
    """判断是否需要交接。三个条件任一成立。

    数据源是**会话库**，不是模型自述——模型不会主动说"我该交接了"。

    schema 自适应：`sessions` 表不一定有 `session_id` 列（实测这一版没有），
    所以先 `pragma table_info` 探测，没有就退回"最新一行 + 最近 50 条压缩记录"。
    第一版硬写 `where session_id=?` 直接 OperationalError。
    """
    db = db or (HOME / ".hermes" / "state.db")
    if not db.exists():
        return False, []
    reasons: list[str] = []
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        cols = {r[1] for r in c.execute("pragma table_info(sessions)")}
        idcol = "session_id" if "session_id" in cols else ""

        if idcol and session_id:
            row = c.execute(f"select input_tokens from sessions where {idcol}=?",
                            (session_id,)).fetchone()
        else:
            row = c.execute("select input_tokens from sessions "
                            "order by rowid desc limit 1").fetchone()
        if row and row[0]:
            ratio = float(row[0]) / max(1, CONTEXT_WINDOW)
            if ratio >= INPUT_RATIO:
                reasons.append(f"input 占比 {ratio:.0%} ≥ {INPUT_RATIO:.0%}"
                               f"（{row[0]}/{CONTEXT_WINDOW}）")

        # 压缩次数：**只在能确定会话时才用**。
        # 试过"数最近 50 条"，结果把跨会话的历史累计算进来，默认阈值下就误报
        # "近期压缩 3 次 ≥ 2"，让每个任务一上来就触发交接。
        # 归不到单会话时宁可不用这个信号——input 占比与上下文超限仍然有效。
        try:
            ucols = {r[1] for r in c.execute("pragma table_info(session_model_usage)")}
            if "session_id" in ucols and session_id:
                n = c.execute("select count(*) from session_model_usage "
                              "where task='compression' and session_id=?",
                              (session_id,)).fetchone()[0]
                if n >= COMPRESS_LIMIT:
                    reasons.append(f"同会话压缩 {n} 次 ≥ {COMPRESS_LIMIT}")
        except Exception:  # noqa: BLE001  # noqa: swallow（查不到压缩次数就当没有：只少一条换会话的理由，不拦交接）
            pass
        c.close()
    except Exception as exc:  # noqa: BLE001
        return False, [f"读会话库失败：{type(exc).__name__}"]
    return bool(reasons), reasons


if __name__ == "__main__":
    sys.exit(main())
