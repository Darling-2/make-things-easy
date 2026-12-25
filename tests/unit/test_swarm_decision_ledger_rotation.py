#!/usr/bin/env python3
"""decision gate 账本接共用轮转测试（第三十八批）。

钉住的语义（每条对应一种"看起来没事"的失效）：
  * 归档段 pending 读面看不见/裁决不了 → 阻塞谓词误放行或
    裁决人无从下手；要求读面跨段、保留段 pending 照常
    裁决/取消/留言、can_advance 照常挡。
  * 清理段 pending 静默消失 → unit 无声解阻、resolve 只报
    「没有 gate」；要求先落 expired 墓碑行 + 审计再删段，
    resolve/cancel 明说轮转清理过期。
  * 删段失败后原 pending 行复活 → 已过期又挡回来；要求同
    gate_id 最新段（墓碑）胜出。
  * dedupe 命中顺手轮转 → 刚返回的 pending 被过期；要求
    dedupe 命中不轮转不清。
  * 轮转开关关/配置写错挡住创建 → 裁决面瘫痪；要求照常
    创建、rotation 信息明说，读面仍跨段读已有归档。
全程临时目录真文件 IO，不碰真 home。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.flow import decision_gate as DG          # noqa: E402
from agent_stack.flow import human_actions as HA          # noqa: E402
from agent_stack.gateways.external import ledger_rotation as ROT  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
    else:
        _bad.append(name)
        print(f"  ✗ {name} {detail}")
    return bool(cond)


T0 = datetime(2026, 12, 22, 10, 0, 0)
_ENVS = (ROT.ROTATION_ENV, ROT.MAX_LINES_ENV, ROT.MAX_BYTES_ENV,
         ROT.KEEP_SEGMENTS_ENV)
_ORIG = {k: os.environ.get(k) for k in _ENVS}


def set_rot(**kw) -> None:
    for k in _ENVS:
        os.environ.pop(k, None)
    os.environ[ROT.MAX_BYTES_ENV] = "0"      # 只看行数维，确定性触发
    os.environ.update(kw)


def mk(life: Path, unit: str, **kw) -> dict:
    return DG.create_gate(f"问题 {unit}", options=["a", "b"],
                          topic="t1", unit_id=unit, life=life, now=T0,
                          **kw)


def archives(life: Path) -> list[Path]:
    return ROT.archive_segments(life / DG.GATES_FILE)


try:
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)

        print("[A] 轮转后保留段 pending 跨段可裁决/取消/留言")
        life = base / "a"
        life.mkdir()
        set_rot(**{ROT.MAX_LINES_ENV: "2", ROT.KEEP_SEGMENTS_ENV: "2"})
        g1 = mk(life, "u1")["gate"]["gate_id"]
        g2 = mk(life, "u2")["gate"]["gate_id"]
        out3 = mk(life, "u3")
        g3 = out3["gate"]["gate_id"]
        check("创建触发轮转并明说", out3.get("rotation", {}).get("rotated")
              and len(archives(life)) == 1, f"{out3.get('rotation')}")
        lst = DG.list_gates(life=life, now=T0)
        check("读面跨段 pending 全见", lst["count"] == 3
              and lst["segments"] == 2 and lst["archive_segments"] == 1,
              f"{lst['count']} {lst['segments']}")
        check("list 带轮转状态", lst["rotation"]["enabled"]
              and lst["rotation"]["max_lines"] == 2)
        check("归档 pending 照常挡", not DG.can_advance(
            topic="t1", unit_id="u1", life=life)[0])
        res = DG.resolve_gate(g1, "a", life=life, now=T0)
        check("归档 pending 可裁决", res["ok"]
              and DG.get_gate(g1, life=life)["status"] == "resolved")
        check("裁决后放行", DG.can_advance(
            topic="t1", unit_id="u1", life=life)[0])
        msg = DG.add_message(g2, "补充信息", who="human", life=life,
                             now=T0)
        check("归档 pending 可留言", msg["ok"]
              and len(DG.get_gate(g2, life=life)["thread"]) == 2)
        can = DG.cancel_gate(g2, reason="不再成立", life=life, now=T0)
        check("归档 pending 可取消", can["ok"]
              and DG.get_gate(g2, life=life)["status"] == "cancelled")
        g4 = mk(life, "u4", dedupe_key="k4")["gate"]["gate_id"]
        mk(life, "u5")   # active [g3,g4] 到阈值 → 再轮转
        again = mk(life, "u4", dedupe_key="k4")
        check("dedupe 跨段命中归档 pending",
              again["result"] == "already"
              and again["gate"]["gate_id"] == g4)
        check("pending 计数不重复", DG.list_gates(life=life)["count"]
              == 3)   # g3/g4/g5

        print("[B] 清理段 pending 明说过期（墓碑 + 审计）")
        life = base / "b"
        life.mkdir()
        set_rot(**{ROT.MAX_LINES_ENV: "1", ROT.KEEP_SEGMENTS_ENV: "1"})
        ga = mk(life, "ua")["gate"]["gate_id"]
        gb = mk(life, "ub")["gate"]["gate_id"]   # 轮转 [ga] 归档保留
        outc = mk(life, "uc")                    # 轮转 [gb]，清理 [ga]
        rot = outc.get("rotation") or {}
        check("清理明说过期名单", rot.get("expired") == [ga]
              and rot.get("pruned") == 1, f"{rot}")
        check("创建 detail 明说过期", "过期" in outc["detail"])
        row_a = DG.get_gate(ga, life=life)
        check("墓碑行 expired 且理由写明", row_a["status"] == "expired"
              and "轮转清理过期" in row_a["resolution"]["note"])
        check("list expired 可见墓碑",
              DG.list_gates(status="expired", life=life)["count"] == 1)
        check("过期解除阻塞", DG.can_advance(
            topic="t1", unit_id="ua", life=life)[0])
        # 第三十九批审计账本同接轮转：跨保留段读（后续动作审计
        # 会继续轮转，过期行终被清理出保留窗口，故在此刻验）。
        audit = HA.read_audit_rows(life)
        check("过期落审计", any(
            a.get("action") == "gate_expire_rotation"
            and a.get("target") == ga for a in audit))
        res = DG.resolve_gate(ga, "a", life=life, now=T0)
        check("resolve 过期明说而非没有 gate", not res["ok"]
              and "过期" in res["why"] and "没有" not in res["why"],
              f"{res.get('why')}")
        can = DG.cancel_gate(ga, reason="x", life=life, now=T0)
        check("cancel 过期明说", not can["ok"] and "过期" in can["why"])
        msg = DG.add_message(ga, "hi", who="human", life=life, now=T0)
        check("过期线程封存", not msg["ok"] and "expired" in msg["why"])
        check("保留段 pending 仍可裁决",
              DG.resolve_gate(gb, "b", life=life, now=T0)["ok"])

        print("[C] keep=0：刚归档段即清理，pending 过期明说")
        life = base / "c"
        life.mkdir()
        set_rot(**{ROT.MAX_LINES_ENV: "1", ROT.KEEP_SEGMENTS_ENV: "0"})
        ga = mk(life, "ua")["gate"]["gate_id"]
        outb = mk(life, "ub")
        check("keep=0 过期名单", (outb.get("rotation") or {})
              .get("expired") == [ga] and not archives(life))
        check("keep=0 墓碑在现役段",
              DG.get_gate(ga, life=life)["status"] == "expired"
              and DG.list_gates(life=life)["count"] == 1)

        print("[D] 开关关不轮转；已有归档仍跨段读/改")
        life = base / "d"
        life.mkdir()
        set_rot(**{ROT.ROTATION_ENV: "off", ROT.MAX_LINES_ENV: "1"})
        ga = mk(life, "ua")["gate"]["gate_id"]
        mk(life, "ub")
        mk(life, "uc")
        check("off 不产生归档段", not archives(life)
              and DG.list_gates(life=life)["count"] == 3)
        set_rot(**{ROT.MAX_LINES_ENV: "1", ROT.KEEP_SEGMENTS_ENV: "3"})
        mk(life, "ud")   # 轮转 [ga,gb,gc] 归档
        check("开后轮转归档", len(archives(life)) == 1)
        set_rot(**{ROT.ROTATION_ENV: "off", ROT.MAX_LINES_ENV: "1"})
        check("off 时归档 pending 仍可裁决",
              DG.resolve_gate(ga, "a", life=life, now=T0)["ok"])
        mk(life, "ue")
        check("off 时创建不新增归档", len(archives(life)) == 1)

        print("[E] 配置写错不挡创建，rotation 明说")
        life = base / "e"
        life.mkdir()
        set_rot(**{ROT.MAX_LINES_ENV: "abc"})
        out = mk(life, "ua")
        check("配置错照常创建", out["ok"]
              and "不是整数" in (out.get("rotation") or {})
              .get("config_error", ""), f"{out.get('rotation')}")
        check("配置错不轮转", not archives(life))

        print("[F] 墓碑胜出：删段失败残留的原 pending 不复活")
        life = base / "f"
        life.mkdir()
        set_rot(**{ROT.ROTATION_ENV: "off"})
        ga = mk(life, "ua")["gate"]["gate_id"]
        row = DG.get_gate(ga, life=life)
        (life / (DG.GATES_FILE + ".20261222000000.000001")).write_text(
            json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        tomb = DG._expire_tombstone(row, now=T0)
        (life / DG.GATES_FILE).write_text(
            json.dumps(tomb, ensure_ascii=False) + "\n", encoding="utf-8")
        check("最新段墓碑胜出", DG.get_gate(ga, life=life)["status"]
              == "expired" and DG.list_gates(life=life)["count"] == 0)
        check("不复活挡路", DG.can_advance(
            topic="t1", unit_id="ua", life=life)[0])

        print("[G] dedupe 命中不轮转不清")
        life = base / "g"
        life.mkdir()
        set_rot(**{ROT.MAX_LINES_ENV: "1", ROT.KEEP_SEGMENTS_ENV: "0"})
        ga = mk(life, "ua", dedupe_key="k")["gate"]["gate_id"]
        again = mk(life, "ua", dedupe_key="k")
        check("dedupe 命中返回已有", again["result"] == "already"
              and again["gate"]["gate_id"] == ga)
        check("命中不轮转不过期", not archives(life)
              and DG.get_gate(ga, life=life)["status"] == "pending")

        print("[H] 已终态随段清理无墓碑")
        life = base / "h"
        life.mkdir()
        set_rot(**{ROT.MAX_LINES_ENV: "1", ROT.KEEP_SEGMENTS_ENV: "1"})
        ga = mk(life, "ua")["gate"]["gate_id"]
        DG.resolve_gate(ga, "a", life=life, now=T0)
        mk(life, "ub")            # 轮转 [ga resolved] 归档
        outc = mk(life, "uc")     # 轮转 [gb]，清理 [ga resolved]
        check("终态清理不产墓碑", (outc.get("rotation") or {})
              .get("expired") == []
              and DG.get_gate(ga, life=life) is None)
        check("保留行计数", DG.list_gates(status="", life=life)["count"]
              == 2)

        print("[I] 空账本读面不落文件")
        life = base / "i"
        life.mkdir()
        lst = DG.list_gates(life=life, now=T0)
        check("空账本 count/segments 真零", lst["count"] == 0
              and lst["segments"] == 0 and lst["archive_segments"] == 0)
        check("读面不建账本/lock 文件", not list(life.iterdir()),
              f"{list(life.iterdir())}")
finally:
    for k, v in _ORIG.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v

print(f"\n{_ok} 通过 / {len(_bad)} 失败")
if _bad:
    print("失败：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
