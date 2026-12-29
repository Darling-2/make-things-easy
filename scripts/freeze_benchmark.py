#!/usr/bin/env python3
"""冻结基准（用户口径 2026-11-14：考生改不了考卷）。

自进化的评分永远用**现役**基准快照：候选改动生效前的那一份。沙盒里可以
实验改基准/评测器，但改完的考卷要成为下一任，必须先打赢现任考卷——
所以「证明更好」这一步的分数，必须由现任考卷测出。

快照（life/eval/benchmark-frozen.json）：
  payload = {frozen_at, git_head,
             exam_files: {路径: sha256}（回归入口+fixtures+评测器三件）,
             regression: {cmd, gate: "0 失败"},
             baseline: 冻结时的参考数字}
  hash    = sha256(canonical(payload))

用法：
  python3 scripts/freeze_benchmark.py            # 冻结/重冻
  python3 scripts/freeze_benchmark.py --verify   # 校验（评分前必调）
  python3 scripts/freeze_benchmark.py --json     # 机器可读
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from agent_stack.ports import state as PSTATE  # noqa: E402
# 根路径推导的唯一出处（原逐字重复的 _stack/_life，2026-11-15 收编）。
from agent_stack.runtime.paths import life_dir as _life, stack_root as _stack  # noqa: E402

#: 考卷文件：改了它们 = 改了考卷，必须重冻才能继续评分
EXAM_FILES = [
    "tests/run-local.py",
    "tests/_fixtures.py",
    "scripts/eval_baseline.py",
    "scripts/eval_replay.py",
    "scripts/eval_compare.py",
    # equal-budget pilot 考卷与评测器：改考卷/判读口径同样必须重冻
    "eval/equal-budget-pilot.json",
    "eval/quad-bench-pilot.json",
    "scripts/validate-pilot-tasks.py",
    "src/agent_stack/flow/quad_bench.py",
    "src/agent_stack/flow/benchmark_contracts.py",
    "src/agent_stack/flow/trajectory_export.py",
    "src/agent_stack/flow/eval_annotation.py",
    "scripts/eval_paper.py",
    "src/agent_stack/flow/eval_paper_pilot.py",
    "src/agent_stack/flow/pilot_stats.py",
]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _latest_baseline() -> dict:
    try:
        files = sorted(_life().glob("eval/baseline-*.json"))
        if not files:
            return {}
        d = json.loads(files[-1].read_text(encoding="utf-8"))
        return {k: d.get(k) for k in
                ("at", "first_pass_rate", "skip_continue_rate",
                 "skip_continue_recent", "median_hours", "closed_total")}
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（没有基线=参考数字留空，不挡冻结）
        return {"error": type(exc).__name__}


def _git_head(stack: Path) -> str:
    """解析 HEAD（symref → 真提交）；读不到给空串。"""
    try:
        head = (stack / ".git" / "HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref: "):
            ref = head[5:].strip()
            return (stack / ".git" / ref).read_text(
                encoding="utf-8").strip()
        return head
    except OSError:  # noqa: swallow（无 git=HEAD 留空，哈希仍可算）
        return ""


def freeze() -> dict:
    """冻结/重冻考卷。返回写盘后的快照。"""
    import time as _t

    stack = _stack()
    head = _git_head(stack)
    exam = {}
    for rel in EXAM_FILES:
        f = stack / rel
        exam[rel] = _sha(f.read_bytes()) if f.is_file() else "missing"
    golden: list[str] = []
    try:
        sys.path.insert(0, str(stack / "src"))
        from agent_stack.store.topic import TopicStore as _TS
        _st = _TS(Path(os.environ.get("AGENT_STACK_TOPICS")
                       or (Path(os.environ.get("AGENT_STACK_HOME") or Path.home())
                           .expanduser() / "topics")))
        for _top in _st.list():
            if _top.phase == "closed" and "终审通过" in str(_top.closed_reason or ""):
                golden.append(_top.name)
        golden = sorted(golden)[-50:]
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（考题集读不到留空，不挡冻结）
        golden = [f"error: {type(exc).__name__}"]
    payload = {
        "frozen_at": _t.strftime("%Y-%m-%d %H:%M:%S"),
        "git_head": head,
        "exam_files": exam,
        "regression": {"cmd": "python3 tests/run-local.py",
                       "gate": "0 失败"},
        "baseline": _latest_baseline(),
        "golden": golden,
        "golden_note": "B 阶段回放门的考题集（终审通过的 golden）",
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    snap = {"payload": payload, "hash": _sha(blob.encode("utf-8"))}
    PSTATE.JsonState(_life()).write("eval/benchmark-frozen.json", snap)
    return snap


def verify(path: str = "eval/benchmark-frozen.json") -> tuple[bool, str]:
    """校验现役考卷：payload 重算哈希必须一致，考卷文件哈希必须与快照一致。"""
    try:
        snap = PSTATE.JsonState(_life()).read(path)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（读不到=没有考卷，拒绝评分）
        return False, f"基准快照读不到：{type(exc).__name__}: {exc}"
    if not isinstance(snap, dict) or "hash" not in snap:
        return False, "快照形状不对（缺 hash）"
    payload = snap.get("payload") or {}
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    if _sha(blob.encode("utf-8")) != snap.get("hash"):
        return False, "payload 哈希不一致（快照被改）"
    stack = _stack()
    for rel, want in (payload.get("exam_files") or {}).items():
        f = stack / rel
        got = _sha(f.read_bytes()) if f.is_file() else "missing"
        if got != want:
            return False, f"考卷文件被改：{rel}"
    return (True, f"考卷完好（head={str(payload.get('git_head'))[:12]}，"
                  f"冻结于 {payload.get('frozen_at')}）")


def refresh_if_stale(*, log=None) -> bool:
    """HEAD 变了或考卷缺失 → 自动换届（每任 HEAD 一份考卷）。

    生产路径：flow.py 启动时调用。考卷换届是正常操作（考卷随当前代码
    走）；"防改考卷"针对的是沙盒评分场景——评分用候选生效前的快照。
    """
    log = log or (lambda m: None)
    try:
        snap = PSTATE.JsonState(_life()).read("eval/benchmark-frozen.json")
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到=缺考卷，冻结）
        snap = None
    head_now = _git_head(_stack())
    if snap and isinstance(snap.get("payload"), dict)             and snap["payload"].get("git_head") == head_now:
        return False
    snap = freeze()
    log(f"考卷换届：HEAD={str(snap['payload'].get('git_head'))[:12]}，"
        f"hash={snap['hash'][:16]}…")
    return True


def main() -> int:
    if "--verify" in sys.argv:
        ok, why = verify()
        print(("✓ " if ok else "✗ ") + why)
        return 0 if ok else 1
    snap = freeze()
    if "--json" in sys.argv:
        print(json.dumps(snap, ensure_ascii=False, indent=1))
        return 0
    print(f"已冻结考卷（{snap['payload']['frozen_at']}，"
          f"hash={snap['hash'][:16]}…）；评分前用 --verify 校验")
    return 0


if __name__ == "__main__":
    sys.exit(main())
