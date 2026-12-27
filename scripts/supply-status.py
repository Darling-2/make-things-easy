#!/usr/bin/env python3
"""多路并发供应池状态：每路权重、软停顿、硬暂停、成功/429/挂死计数。

只读：不写状态、不发模型请求（只读已落盘池状态 + 计算当前供应池快照）。

用法：
    python3 scripts/supply-status.py
    python3 scripts/supply-status.py --json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from agent_stack.agents import supply_pool as SP  # noqa: E402
from agent_stack.runtime import capability_host as CH  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv
    try:
        snap = SP.status()
    except Exception as exc:  # noqa: BLE001
        print(f"供应池读取失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    out = {"supply_pool": snap, "probe_cooldowns": CH.health_state()}
    if as_json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    print(f"enabled={snap.get('enabled')} stall_s={snap.get('stall_s')} "
          f"device_limit={snap.get('device_limit')}")
    print("supply\tprovider\tkind\tweight\tin\tlimit\tpeak\tsoft_left\t"
          "hard_left\tok\t429\tstalls\tlast")
    for name, s in sorted((snap.get("supplies") or {}).items()):
        print("\t".join([
            name, str(s.get("provider") or "-"), str(s.get("kind") or ""),
            str(s.get("weight")), str(s.get("inflight")),
            str(s.get("limit")), str(s.get("peak_limit")),
            str(s.get("soft_left_s")), str(s.get("hard_left_s")),
            str(s.get("ok")), str(s.get("rate_fails")),
            str(s.get("stalls")), str(s.get("last_kind") or "-"),
        ]))
    provs = snap.get("providers") or {}
    if provs:
        print("\nprovider\tinflight/max\tsource\tprior_rpm\tlearned_s\t"
              "tight\teff_rpm\teff_gap\t429\tstarts_60s")
        for name, pv in sorted(provs.items()):
            print("\t".join([
                name, f"{pv.get('inflight')}/{pv.get('max_inflight')}",
                str(pv.get("source") or "-"),
                str(pv.get("prior_rpm") or "-"),
                str(pv.get("learned_spacing_s") or "-"),
                str(pv.get("tight")),
                str(pv.get("eff_rpm") or "-"),
                str(pv.get("eff_min_gap_s")),
                str(pv.get("rate_429", 0)),
                str(pv.get("starts_60s")),
            ]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
