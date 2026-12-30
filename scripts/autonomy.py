#!/usr/bin/env python3
"""autonomy CLI —— 自主探索驱动器的命令行入口。

    autonomy --once        跑一轮（会自己判空闲/节流；被跳过时打印原因）
    autonomy --once --force 忽略空闲与节流，强制跑一轮（排障用）
    autonomy --status      当前状态：开关、上次、下一班、待用提议
    autonomy --loop        常驻（systemd 用）

为什么默认是 `--once` 而不是 `--loop`
------------------------------------
和 `flow.py` 同一个理由：一次跑一轮，人能在两步之间看见中间状态。
常驻模式只是把 `--once` 放进一个带信号处理的循环里，没有第二套逻辑。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "src"))
sys.path.insert(0, str(_ROOT / "scripts"))


def _log(msg: str) -> None:
    from datetime import datetime
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def _print_evolution(as_json: bool) -> int:
    from agent_stack.flow import evolution as EV
    s = EV.summary()
    if as_json:
        print(json.dumps(s, ensure_ascii=False, indent=1))
    else:
        print(f"进化账本：共 {s['total']} 条提案 {s['counts']}")
        diag0 = s.get("diagnostics") or {}
        if diag0.get("verification") or diag0.get("verification_due"):
            print(f"兑现验证：{diag0.get('verification')}，"
                  f"窗满待判 {diag0.get('verification_due')} 条")
        diag = s.get("diagnostics") or {}
        for stalled in diag.get("stalled_in_flight") or []:
            print(f"在飞停滞：{stalled['id']} → {stalled['topic']}"
                  f" 已 {stalled['days']} 天无结局，需复盘")
        if diag.get("starvation"):
            print(f"枯竭自证：{diag['starvation']}"
                  f"（在飞 {diag.get('in_flight', 0)}，"
                  f"需人批 {diag.get('needs_human_pending', 0)}）")
        print("待选（按评分）：")
        for p in s["pending_top"]:
            flag = " [需人批]" if p["needs_human"] else ""
            print(f"  {p['score']:+.2f} [{p['source']}/{p['theme']}"
                  f"/{p.get('risk_grade', '?')}]"
                  f" {p['problem']}{flag}")
            print(f"        {p['why']}")
        print(f"战绩：{json.dumps(s['track_record'], ensure_ascii=False)}")
        print("最近结局：")
        for p in s["recent_outcomes"]:
            print(f"  {p['state']} {p['topic']} {p['problem']}")
    return 0


def _print_status(st: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(st, ensure_ascii=False, indent=1))
        return
    s = st["state"]
    print(f"自主探索：{'开' if st['enabled'] else '关'}")
    print(f"  上次：{s.get('last_at') or '（还没跑过）'}"
          f"  kind={s.get('last_kind') or '-'}"
          f"  结果={s.get('last_result') or '-'}")
    print(f"  下一班最早：{st['next_earliest']}")
    print(f"  今天已跑：{s.get('count_today') or 0}"
          f"（上限 {st['limits']['max_per_day'] or '不限'}）")
    pend = st["pending_proposals"]
    print(f"  待用提议：{len(pend)} 条")
    for p in pend[:5]:
        print(f"    · {str(p.get('problem'))[:90]}")
    evo = st.get("evolution") or {}
    print(f"  进化账本：{evo.get('counts')}（--evolution 看详情）")


def _print_tick_result(out: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    elif out.get("skipped"):
        print(f"跳过：{out['skipped']}")
    else:
        print(f"完成：{json.dumps(out, ensure_ascii=False)[:400]}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="autonomy")
    ap.add_argument("--once", action="store_true", help="跑一轮")
    ap.add_argument("--force", action="store_true",
                    help="忽略空闲/节流（排障用；会真的起会话）")
    ap.add_argument("--status", action="store_true", help="打印状态")
    ap.add_argument("--loop", action="store_true", help="常驻循环")
    ap.add_argument("--evolution", action="store_true",
                    help="进化账本一页：状态计数/待选评分/战绩/最近结局")
    ap.add_argument("--calibration", action="store_true",
                    help="校准阈值状态：当前值/调后评估/历史")
    ap.add_argument("--calibration-rollback", action="store_true",
                    help="校准阈值回滚一步（留痕）")
    ap.add_argument("--reconcile", action="store_true",
                    help="进化对账：已立项提案的 topic 结局回写账本")
    ap.add_argument("--interval", type=int, default=60,
                    help="常驻模式下多久问一次（秒）")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    args = ap.parse_args(argv)

    from agent_stack.flow import autonomy as A

    if args.evolution:
        return _print_evolution(args.json)

    if args.calibration or args.calibration_rollback:
        from agent_stack.flow import calibration as CAL
        out = (CAL.rollback() if args.calibration_rollback
               else CAL.status())
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0

    if args.reconcile:
        from agent_stack.store.topic import TopicStore
        out = A.reconcile_evolution(TopicStore(), log=_log)
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0

    if args.status:
        _print_status(A.status(), args.json)
        return 0

    if args.loop:
        return A.main_loop(interval=args.interval, log=_log)

    if not args.once:
        ap.print_help()
        return 2

    out = A.tick(force=args.force, log=_log)
    _print_tick_result(out, args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
