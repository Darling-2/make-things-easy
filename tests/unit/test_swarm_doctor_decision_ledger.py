#!/usr/bin/env python3
"""swarm doctor 账本面扩 decision gate 账本（第三十九批）测试。

钉住：decision 行段数/轮转状态与 gate 状态计数
（pending/expired/resolved/cancelled/unknown，同 gate_id
最新段胜出、expired 墓碑不复活、归档段 pending 照常计数）、
全保留段扫描（scan_window null、不截断，pending 可能在任一
段）、坏行计数且进 warnings（无其它面代报）、读不出 error
进 warnings 且计数 null 不冒充、只有归档段时现役大小真零、
路径口径（AGENT_STACK_LIFE_DIR > AGENT_STACK_HOME/life >
HOME/life，注入 env 无 home 时 null 不偷读）、大小/行数
阈值警告与 trigger/push 同口径（超阈按轮转未生效归因）、
snapshot/render 集成、只读不落文件（含不落 .lock）。
全程临时目录 + 注入 env，不联网、不碰真 home。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_doctor as SD              # noqa: E402
from agent_stack.flow import decision_gate as DG             # noqa: E402
from agent_stack.gateways.external import ledger_rotation as ROT  # noqa: E402
from agent_stack.store.topic import TopicStore               # noqa: E402

_ok = 0
_bad: list[str] = []
T0 = datetime(2026, 12, 23, 10, 0, 0)
_ROT_ENVS = (ROT.ROTATION_ENV, ROT.MAX_LINES_ENV, ROT.MAX_BYTES_ENV,
             ROT.KEEP_SEGMENTS_ENV)
_ORIG = {k: os.environ.get(k) for k in _ROT_ENVS}


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name} {detail}")
    return bool(cond)


def _row(state: dict) -> dict:
    return next(r for r in state["ledgers"] if r["name"] == "decision")


def _codes(snap: dict) -> set:
    return {w["code"] for w in snap["warnings"]}


def _env(tmp: Path, life: Path, **extra) -> dict:
    return {"AGENT_STACK_TRIGGER_LEDGER": str(tmp / "trigger.jsonl"),
            "AGENT_STACK_A2A_PUSH_LEDGER": str(tmp / "push.jsonl"),
            "AGENT_STACK_LIFE_DIR": str(life), **extra}


def _set_rot(**kw) -> None:
    for k in _ROT_ENVS:
        os.environ.pop(k, None)
    os.environ[ROT.MAX_BYTES_ENV] = "0"      # 只看行数维，确定性触发
    os.environ.update(kw)


def _mk(life: Path, unit: str) -> str:
    out = DG.create_gate(f"问题 {unit}", options=["a", "b"],
                         topic="t1", unit_id=unit, life=life, now=T0)
    return out["gate"]["gate_id"]


def main() -> int:
    try:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg_dir = tmp / "config"
            cfg_dir.mkdir()
            store = TopicStore(tmp / "topics")

            # ── 不存在真零 + 全扫描口径明示 ──
            life = tmp / "life-none"
            row = _row(SD.ledger_states(env=_env(tmp, life)))
            check("不存在：exists False/大小行数 gate 全真零",
                  row["exists"] is False and row["size_bytes"] == 0
                  and row["total_lines"] == 0 and row["gate_count"] == 0
                  and row["pending_count"] == 0
                  and row["expired_count"] == 0
                  and row["gate_counts"] == {
                      "pending": 0, "resolved": 0, "cancelled": 0,
                      "expired": 0, "unknown": 0}
                  and row["segments"] == 0
                  and row["archive_segments"] == 0)
            check("全保留段扫描口径：scan_window null/不截断",
                  row["scan_window"] is None
                  and row["truncated"] is False
                  and row["rotation"]["built_in_rotation"] is True)
            check("不存在零 issues 不误报", row["issues"] == [])

            # ── 真 gate + 真轮转：归档 pending 照常计数 ──
            life = tmp / "life-rot"
            life.mkdir()
            _set_rot(**{ROT.MAX_LINES_ENV: "2",
                        ROT.KEEP_SEGMENTS_ENV: "2"})
            g1 = _mk(life, "u1")
            _mk(life, "u2")
            _mk(life, "u3")          # 现役到阈值 → 轮转归档 [g1,g2]
            env = _env(tmp, life,
                       **{ROT.MAX_LINES_ENV: "2",
                          ROT.MAX_BYTES_ENV: "0",
                          ROT.KEEP_SEGMENTS_ENV: "2"})
            row = _row(SD.ledger_states(env=env))
            check("轮转后段数/pending 跨段计数",
                  row["segments"] == 2 and row["archive_segments"] == 1
                  and row["pending_count"] == 3
                  and row["gate_count"] == 3
                  and row["total_lines"] == 3
                  and row["rotation"]["built_in_archive_count"] == 1
                  and row["rotation"]["max_lines"] == 2
                  and row["rotation"]["keep_segments"] == 2,
                  f"{row['segments']} {row['gate_counts']}")
            DG.resolve_gate(g1, "a", life=life, now=T0)
            row = _row(SD.ledger_states(env=env))
            check("归档 pending 裁决后 resolved 计数跟上",
                  row["pending_count"] == 2
                  and row["gate_counts"]["resolved"] == 1)

            # ── 真轮转清理：expired 墓碑计数 ──
            life = tmp / "life-exp"
            life.mkdir()
            _set_rot(**{ROT.MAX_LINES_ENV: "1",
                        ROT.KEEP_SEGMENTS_ENV: "1"})
            _mk(life, "ua")
            _mk(life, "ub")          # 轮转 [ua] 归档保留
            _mk(life, "uc")          # 再轮转，[ua] 段清理 → expired
            env = _env(tmp, life,
                       **{ROT.MAX_LINES_ENV: "1",
                          ROT.MAX_BYTES_ENV: "0",
                          ROT.KEEP_SEGMENTS_ENV: "1"})
            row = _row(SD.ledger_states(env=env))
            check("清理过期 expired 计数/pending 不含墓碑",
                  row["expired_count"] == 1
                  and row["pending_count"] == 2
                  and row["gate_count"] == 3
                  and row["segments"] == 2, f"{row['gate_counts']}")

            # ── 手工段形状：墓碑胜出/坏行/unknown/缺 status ──
            life = tmp / "life-manual"
            life.mkdir()
            (life / "decision-gates.jsonl.20261222010000.000001") \
                .write_text(
                    json.dumps({"gate_id": "g_old",
                                "status": "pending"}) + "\n"
                    + json.dumps({"gate_id": "g_tomb",
                                  "status": "pending"}) + "\n",
                    encoding="utf-8")
            (life / "decision-gates.jsonl").write_text(
                json.dumps({"gate_id": "g_tomb",
                            "status": "expired"}) + "\n"
                + json.dumps({"gate_id": "g_new",
                              "status": "pending"}) + "\n"
                + json.dumps({"gate_id": "g_nostatus"}) + "\n"
                + json.dumps({"gate_id": "g_weird",
                              "status": "weird"}) + "\n"
                + "not json\n"
                + json.dumps(["not", "dict"]) + "\n"
                + json.dumps({"status": "pending"}) + "\n",
                encoding="utf-8")
            snap = SD.snapshot(store=store, env=_env(tmp, life),
                               config_dir=cfg_dir)
            row = _row(snap["ledgers"])
            check("墓碑胜出不复活/缺 status 算 pending/unknown 明示",
                  row["gate_counts"] == {
                      "pending": 3, "resolved": 0, "cancelled": 0,
                      "expired": 1, "unknown": 1}
                  and row["gate_count"] == 5
                  and row["superseded_rows"] == 1,
                  f"{row['gate_counts']}")
            check("原始行数/有效/坏行真数（坏 JSON/非对象/缺 id）",
                  row["total_lines"] == 9 and row["valid_rows"] == 6
                  and row["bad_rows"] == 3
                  and row["segments"] == 2
                  and row["archive_segments"] == 1
                  and row["size_bytes"]
                  == (life / "decision-gates.jsonl").stat().st_size)
            check("坏行进 warnings 一份（无其它面代报）",
                  sum(c == "decision_ledger_bad_rows"
                      for c in _codes(snap)) == 1)
            check("unknown 状态记 info 不进 warnings",
                  "decision_gate_unknown_status"
                  in {i["code"] for i in row["issues"]}
                  and not any("unknown" in c for c in _codes(snap)))
            text = SD.render_text(snap)
            check("render decision 行带 pending/expired/全扫描口径",
                  "decision gate 账本" in text
                  and "pending 3" in text and "expired 1" in text
                  and "全保留段扫描" in text)

            # ── 只有归档段：现役大小真零，pending 照常 ──
            life = tmp / "life-arch-only"
            life.mkdir()
            (life / "decision-gates.jsonl.20261222010000.000001") \
                .write_text(json.dumps(
                    {"gate_id": "g1", "status": "pending"}) + "\n",
                    encoding="utf-8")
            row = _row(SD.ledger_states(env=_env(tmp, life)))
            check("只有归档段 exists/现役大小真零/pending 计数",
                  row["exists"] is True and row["size_bytes"] == 0
                  and row["pending_count"] == 1
                  and row["segments"] == 1
                  and not any(i["code"] == "ledger_stat_failed"
                              for i in row["issues"]))

            # ── 路径口径：LIFE_DIR > STACK_HOME/life > HOME/life ──
            row = _row(SD.ledger_states(env={
                **_env(tmp, tmp / "explicit-life"),
                "AGENT_STACK_HOME": str(tmp / "stack-home"),
                "HOME": str(tmp / "home")}))
            check("AGENT_STACK_LIFE_DIR 优先",
                  row["path"] == str(tmp / "explicit-life"
                                     / "decision-gates.jsonl"))
            row = _row(SD.ledger_states(env={
                "AGENT_STACK_TRIGGER_LEDGER": str(tmp / "trigger.jsonl"),
                "AGENT_STACK_A2A_PUSH_LEDGER": str(tmp / "push.jsonl"),
                "AGENT_STACK_HOME": str(tmp / "stack-home"),
                "HOME": str(tmp / "home")}))
            check("AGENT_STACK_HOME/life 次之",
                  row["path"] == str(tmp / "stack-home" / "life"
                                     / "decision-gates.jsonl"))
            row = _row(SD.ledger_states(env={
                "AGENT_STACK_TRIGGER_LEDGER": str(tmp / "trigger.jsonl"),
                "AGENT_STACK_A2A_PUSH_LEDGER": str(tmp / "push.jsonl"),
                "HOME": str(tmp / "home")}))
            check("HOME/life 兜底",
                  row["path"] == str(tmp / "home" / "life"
                                     / "decision-gates.jsonl"))
            row = _row(SD.ledger_states(env={}))
            check("注入 env 无 home 路径/计数全 null 不偷读",
                  row["path"] is None and row["size_bytes"] is None
                  and row["gate_counts"] is None
                  and row["pending_count"] is None
                  and row["expired_count"] is None)

            # ── 读不出：error 进 warnings，计数 null ──
            life = tmp / "life-dir"
            (life / "decision-gates.jsonl").mkdir(parents=True)
            snap = SD.snapshot(store=store, env=_env(tmp, life),
                               config_dir=cfg_dir)
            row = _row(snap["ledgers"])
            check("账本是目录读不出：error/计数 null 不冒充",
                  bool(row["error"]) and row["size_bytes"] is None
                  and row["total_lines"] is None
                  and row["gate_counts"] is None)
            warn = next((w for w in snap["warnings"]
                         if w["code"] == "decision_ledger_unreadable"),
                        None)
            check("读不出进 warnings error 级带 remedy",
                  warn is not None and warn["level"] == "error"
                  and "pending 计数未知" in warn["message"])
            check("render 读不出来明说",
                  "decision gate 账本" in SD.render_text(snap)
                  and "读不出来" in SD.render_text(snap))

            # ── 阈值警告同口径（调小阈值钉逻辑）──
            life = tmp / "life-manual"
            old_bytes, old_lines = SD.LEDGER_WARN_BYTES, \
                SD.LEDGER_WARN_LINES
            try:
                SD.LEDGER_WARN_BYTES = 10
                SD.LEDGER_WARN_LINES = 3
                snap = SD.snapshot(store=store, env=_env(tmp, life),
                                   config_dir=cfg_dir)
                codes = _codes(snap)
                check("大小/行数超阈 decision 都 warn",
                      "ledger_size_over_threshold:decision" in codes
                      and "ledger_lines_over_threshold:decision"
                      in codes, str(codes))
                warn = next(w for w in snap["warnings"] if w["code"]
                            == "ledger_lines_over_threshold:decision")
                check("行数警告带全扫描口径与轮转未生效归因",
                      "全保留段扫描" in warn["message"]
                      and "轮转" in warn["message"])
                off = SD.snapshot(
                    store=store, config_dir=cfg_dir,
                    env=_env(tmp, life,
                             **{ROT.ROTATION_ENV: "off"}))
                warn = next(w for w in off["warnings"] if w["code"]
                            == "ledger_size_over_threshold:decision")
                check("轮转被关超阈文案按因明说",
                      "轮转已被 AGENT_STACK_LEDGER_ROTATION 关闭"
                      in warn["message"])
            finally:
                SD.LEDGER_WARN_BYTES, SD.LEDGER_WARN_LINES = \
                    old_bytes, old_lines
            snap = SD.snapshot(store=store, env=_env(tmp, life),
                               config_dir=cfg_dir)
            check("阈值内无 decision 大小/行数警告不误报",
                  not any("over_threshold" in c and "decision" in c
                          for c in _codes(snap)))

            # ── 只读不落文件（含不落 .lock）──
            before = {str(p.relative_to(life)): p.read_bytes()
                      for p in life.rglob("*") if p.is_file()}
            SD.snapshot(store=store, env=_env(tmp, life),
                        config_dir=cfg_dir)
            after = {str(p.relative_to(life)): p.read_bytes()
                     for p in life.rglob("*") if p.is_file()}
            check("只读不落文件不改账本不落 lock",
                  before == after
                  and not (life / "decision-gates.jsonl.lock").exists())
    finally:
        for k, v in _ORIG.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    return 1 if _bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
