#!/usr/bin/env python3
"""golden 回放评测器：同题重放，让「系统变好/变坏」有对照实验。

baseline（eval_baseline.py）给的是**历史观察**；回放给的是**对照实验**——
同一个 goal 再走一遍管道，新账本与旧账本并排，质量差异就是系统改动
（新提交/新旋钮/新供给）的真实效果。这是对标结论里缺的最后一块
（LangSmith eval 模式：golden 数据集回放评测）。

用法：
  --list                列出可回放的 golden（closed 且 48h 内没重放过）
  --dry-run <topic>     显示重放计划（不提交、不烧额度）
  --replay <topic>      真重放：submit 同 goal 新 topic（**会烧真额度**——
                        重放走完整流水线：规划→执行→验证→盲审）
重放的 topic 走正常流水线，产出口径与普通交付完全一致——对比才有意义。
闭环后的并排评分（golden 行 v2）是 eval_baseline 的下一版。
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

LIFE = Path(os.environ.get("AGENT_STACK_HOME") or Path.home()) / "life"
EVAL_DIR = LIFE / "eval"
#: 同一个 golden 48h 内只重放一次：防重放风暴（每次都是真金白银的额度）。
REPLAY_COOLDOWN_H = 48.0


def _latest_baseline() -> dict | None:
    """最近的基线文件；没有就说明 eval_baseline 还没跑过。"""
    try:
        p = sorted(EVAL_DIR.glob("baseline-*.json"))[-1]
        return json.loads(p.read_text(encoding="utf-8"))
    except (IndexError, OSError, ValueError):  # noqa: swallow（没有基线文件：提示先跑 eval_baseline，不崩）
        return None


def _replay_log() -> list[dict]:
    from agent_stack.ports import state as PSTATE
    return PSTATE.JsonState(EVAL_DIR).read_lines("replays.jsonl")


def candidates() -> list[dict]:
    """可回放的 golden：closed、有 goal、48h 内没重放过。"""
    base = _latest_baseline()
    if not base:
        return []
    log = _replay_log()
    now = time.time()

    def last_replay(topic: str) -> float:
        for r in log:
            if r.get("source") == topic:
                try:
                    return datetime.strptime(
                        r.get("at", ""), "%Y-%m-%d %H:%M:%S").timestamp()
                except ValueError:
                    return 0.0
        return 0.0

    out = []
    for g in base.get("goldens", []):
        if not g.get("goal"):
            continue
        lr = last_replay(str(g.get("topic")))
        if lr and (now - lr) / 3600.0 < REPLAY_COOLDOWN_H:
            continue
        out.append({**g, "last_replay_h":
                    round((now - lr) / 3600.0, 1) if lr else None})
    return out


def replay(source: str, *, dry_run: bool = True) -> dict:
    """重放一个 golden：同 goal 的新 topic（走完整流水线）。

    名字前缀 `replay-`（账本里一眼认出对照实验）；goal 原样（对照实验
    的前提是题目不变）；note 记来源，回放链可追溯。
    """
    base = _latest_baseline()
    g = next((x for x in (base or {}).get("goldens", [])
              if x.get("topic") == source), None)
    if not g:
        return {"ok": False, "why": f"golden 里没有 {source}（先跑 eval_baseline）"}
    if not str(g.get("goal") or "").strip():
        return {"ok": False, "why": "golden 行没有 goal，无法重放"}
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    new_name = f"replay-{source[:48]}-{stamp}"
    plan = {"ok": True, "source": source, "new_name": new_name,
            "goal": g["goal"][:120],
            "mode": "dry-run" if dry_run else "replay"}
    if dry_run:
        plan["note"] = "dry-run：不提交。确认后加 --replay 真跑（烧真额度）"
        return plan
    from agent_stack.flow import intake
    ir = intake.submit(
        g["goal"], origin="human", submitted_by="eval-replay",
        note=f"eval-replay:{source}", name=new_name,
        skip_complexity_gate=True)
    from agent_stack.ports import state as PSTATE
    PSTATE.JsonState(EVAL_DIR).write_lines(
        "replays.jsonl",
        _replay_log() + [{"at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                          "source": source, "topic": ir.topic.name}])
    return {"ok": True, "source": source, "new_topic": ir.topic.name,
            "mode": "replay"}


def main() -> int:
    args = sys.argv[1:]
    if not args or args[0] == "--list":
        cands = candidates()
        if not cands:
            print("没有可回放的 golden——先跑 python3 scripts/eval_baseline.py")
            return 0
        print(f"可回放的 golden（{len(cands)} 条，48h 冷却内已滤掉）：")
        for g in cands:
            print(f"  {g['topic'][:52]:54s} ws {g.get('ws_ok')}/{g.get('ws_total')}"
                  f"  {g.get('hours')}h  {'（重放过 ' + str(g['last_replay_h']) + 'h 前）' if g.get('last_replay_h') else ''}")
        print("重放单个：python3 scripts/eval_replay.py --dry-run <topic>")
        return 0
    if len(args) >= 2 and args[0] in ("--dry-run", "--replay"):
        r = replay(args[1], dry_run=(args[0] == "--dry-run"))
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0 if r.get("ok") else 1
    print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main())
