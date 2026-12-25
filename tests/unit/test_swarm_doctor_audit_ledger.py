#!/usr/bin/env python3
"""swarm doctor 账本面扩 human-actions 审计账本第四行（第四十一批）测试。

钉住：audit 行段数/轮转状态/行数（只追加账，尾部窗口
有效/坏行真数同 trigger/push、truncated 明说）、真
append_audit_row 轮转后跨段计数、坏行进 warnings（无其它
面代报）、读不出 error 进 warnings 且计数 null 不冒充、
只有归档段时现役大小真零、路径口径（AGENT_STACK_LIFE_DIR
> AGENT_STACK_HOME/life > HOME/life，注入 env 无 home 时
null 不偷读）、大小/行数阈值警告同口径（超阈按轮转未
生效归因）、文案三本改四本、snapshot/render 集成、只读
不落文件。全程临时目录 + 注入 env，不联网、不碰真 home。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_doctor as SD              # noqa: E402
from agent_stack.flow import human_actions as HA             # noqa: E402
from agent_stack.gateways.external import ledger_rotation as ROT  # noqa: E402
from agent_stack.store.topic import TopicStore               # noqa: E402

_ok = 0
_bad: list[str] = []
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
    return next(r for r in state["ledgers"] if r["name"] == "audit")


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


def _audit_row(action: str) -> dict:
    return {"who": "human", "at": "2026-12-23 10:00:00",
            "action": action, "target": "H1-abc123",
            "result": "ok", "detail": ""}


def main() -> int:
    try:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg_dir = tmp / "config"
            cfg_dir.mkdir()
            store = TopicStore(tmp / "topics")

            # ── 第四行 + 不存在真零 + 窗口口径明示 ──
            life = tmp / "life-none"
            state = SD.ledger_states(env=_env(tmp, life))
            check("账本面五行顺序 trigger/push/decision/audit/denial",
                  [r["name"] for r in state["ledgers"]]
                  == ["trigger", "push", "decision", "audit", "denial"])
            row = _row(state)
            check("不存在：exists False/大小行数段数全真零",
                  row["exists"] is False and row["size_bytes"] == 0
                  and row["total_lines"] == 0
                  and row["valid_rows"] == 0 and row["bad_rows"] == 0
                  and row["segments"] == 0
                  and row["archive_segments"] == 0)
            check("尾部窗口口径：scan_window 明示/不截断/轮转真值",
                  row["scan_window"] == SD.LEDGER_SCAN_WINDOW
                  and row["truncated"] is False
                  and row["rotation"]["built_in_rotation"] is True)
            check("不存在零 issues 不误报", row["issues"] == [])
            check("账本面 note 文案五本账",
                  "五本账共用内置轮转" in state["note"]
                  and "trigger/push/audit/denial 写前" in state["note"])

            # ── 真 append + 真轮转：跨段行数 ──
            life = tmp / "life-rot"
            life.mkdir()
            _set_rot(**{ROT.MAX_LINES_ENV: "2",
                        ROT.KEEP_SEGMENTS_ENV: "3"})
            for i in range(5):
                assert HA.append_audit_row(life, _audit_row(f"a{i}"))
            env = _env(tmp, life,
                       **{ROT.MAX_LINES_ENV: "2",
                          ROT.MAX_BYTES_ENV: "0",
                          ROT.KEEP_SEGMENTS_ENV: "3"})
            row = _row(SD.ledger_states(env=env))
            check("轮转后段数/跨段总行有效行真数",
                  row["segments"] == 3 and row["archive_segments"] == 2
                  and row["total_lines"] == 5
                  and row["valid_rows"] == 5 and row["bad_rows"] == 0
                  and row["rotation"]["built_in_archive_count"] == 2
                  and row["rotation"]["max_lines"] == 2
                  and row["rotation"]["keep_segments"] == 3,
                  f"{row['segments']} {row['total_lines']}")

            # ── 手工形状：坏行计数 + 窗口截断 ──
            life = tmp / "life-manual"
            life.mkdir()
            (life / "human-actions.jsonl").write_text(
                json.dumps(_audit_row("resolve")) + "\n"
                + json.dumps(_audit_row("snooze")) + "\n"
                + "not json\n"
                + json.dumps(["not", "dict"]) + "\n"
                + json.dumps(_audit_row("retry")) + "\n",
                encoding="utf-8")
            snap = SD.snapshot(store=store, env=_env(tmp, life),
                               config_dir=cfg_dir)
            row = _row(snap["ledgers"])
            check("原始行数/有效/坏行真数（坏 JSON/非对象）",
                  row["total_lines"] == 5 and row["valid_rows"] == 3
                  and row["bad_rows"] == 2
                  and row["size_bytes"]
                  == (life / "human-actions.jsonl").stat().st_size)
            check("坏行进 warnings 一份（无其它面代报）",
                  sum(c == "audit_ledger_bad_rows"
                      for c in _codes(snap)) == 1)
            old_window = SD.LEDGER_SCAN_WINDOW
            try:
                SD.LEDGER_SCAN_WINDOW = 2
                row = _row(SD.ledger_states(env=_env(tmp, life)))
                check("窗口截断：有效/坏行只覆盖尾部窗口并明说",
                      row["truncated"] is True
                      and row["total_lines"] == 5
                      and row["valid_rows"] == 1
                      and row["bad_rows"] == 1
                      and "ledger_scan_truncated"
                      in {i["code"] for i in row["issues"]})
            finally:
                SD.LEDGER_SCAN_WINDOW = old_window

            # ── 只有归档段：现役大小真零，行数照常 ──
            life = tmp / "life-arch-only"
            life.mkdir()
            (life / "human-actions.jsonl.20261222010000.000001") \
                .write_text(json.dumps(_audit_row("recover")) + "\n",
                            encoding="utf-8")
            row = _row(SD.ledger_states(env=_env(tmp, life)))
            check("只有归档段 exists/现役大小真零/行数计数",
                  row["exists"] is True and row["size_bytes"] == 0
                  and row["total_lines"] == 1
                  and row["valid_rows"] == 1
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
                                     / "human-actions.jsonl"))
            row = _row(SD.ledger_states(env={
                "AGENT_STACK_TRIGGER_LEDGER": str(tmp / "trigger.jsonl"),
                "AGENT_STACK_A2A_PUSH_LEDGER": str(tmp / "push.jsonl"),
                "AGENT_STACK_HOME": str(tmp / "stack-home"),
                "HOME": str(tmp / "home")}))
            check("AGENT_STACK_HOME/life 次之",
                  row["path"] == str(tmp / "stack-home" / "life"
                                     / "human-actions.jsonl"))
            row = _row(SD.ledger_states(env={
                "AGENT_STACK_TRIGGER_LEDGER": str(tmp / "trigger.jsonl"),
                "AGENT_STACK_A2A_PUSH_LEDGER": str(tmp / "push.jsonl"),
                "HOME": str(tmp / "home")}))
            check("HOME/life 兜底",
                  row["path"] == str(tmp / "home" / "life"
                                     / "human-actions.jsonl"))
            row = _row(SD.ledger_states(env={}))
            check("注入 env 无 home 路径/计数全 null 不偷读",
                  row["path"] is None and row["size_bytes"] is None
                  and row["total_lines"] is None
                  and row["valid_rows"] is None
                  and row["segments"] is None)

            # ── 读不出：error 进 warnings，计数 null ──
            life = tmp / "life-dir"
            (life / "human-actions.jsonl").mkdir(parents=True)
            snap = SD.snapshot(store=store, env=_env(tmp, life),
                               config_dir=cfg_dir)
            row = _row(snap["ledgers"])
            check("账本是目录读不出：error/计数 null 不冒充",
                  bool(row["error"]) and row["size_bytes"] is None
                  and row["total_lines"] is None
                  and row["valid_rows"] is None)
            warn = next((w for w in snap["warnings"]
                         if w["code"] == "audit_ledger_unreadable"),
                        None)
            check("读不出进 warnings error 级带 remedy",
                  warn is not None and warn["level"] == "error"
                  and "审计历史计数未知" in warn["message"])
            check("render 审计行读不出来明说",
                  "human-actions 审计账本" in SD.render_text(snap)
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
                check("大小/行数超阈 audit 都 warn",
                      "ledger_size_over_threshold:audit" in codes
                      and "ledger_lines_over_threshold:audit" in codes,
                      str(codes))
                warn = next(w for w in snap["warnings"] if w["code"]
                            == "ledger_lines_over_threshold:audit")
                check("行数警告带窗口口径与轮转未生效归因",
                      "扫描只覆盖尾部" in warn["message"]
                      and "轮转" in warn["message"])
                off = SD.snapshot(
                    store=store, config_dir=cfg_dir,
                    env=_env(tmp, life,
                             **{ROT.ROTATION_ENV: "off"}))
                warn = next(w for w in off["warnings"] if w["code"]
                            == "ledger_size_over_threshold:audit")
                check("轮转被关超阈文案按因明说",
                      "轮转已被 AGENT_STACK_LEDGER_ROTATION 关闭"
                      in warn["message"])
            finally:
                SD.LEDGER_WARN_BYTES, SD.LEDGER_WARN_LINES = \
                    old_bytes, old_lines
            snap = SD.snapshot(store=store, env=_env(tmp, life),
                               config_dir=cfg_dir)
            check("阈值内无 audit 大小/行数警告不误报",
                  not any("over_threshold" in c and "audit" in c
                          for c in _codes(snap)))

            # ── 文案三本改四本 + snapshot/render 集成 ──
            sw = {s["name"]: s for s in SD.switch_states(
                _env(tmp, life))}
            check("开关面轮转文案五本账共用",
                  "五本账共用" in sw["ledger_rotation"]["note"])
            sw = {s["name"]: s for s in SD.switch_states(
                _env(tmp, life, **{ROT.ROTATION_ENV: "off"}))}
            check("轮转关闭文案五本账",
                  "五本账只追加" in sw["ledger_rotation"]["note"])
            sw = {s["name"]: s for s in SD.switch_states(
                _env(tmp, life, **{ROT.MAX_LINES_ENV: "x"}))}
            snap = SD.snapshot(
                store=store, config_dir=cfg_dir,
                env=_env(tmp, life, **{ROT.MAX_LINES_ENV: "x"}))
            warn = next((w for w in snap["warnings"]
                         if w["code"] == "ledger_rotation_config_error"),
                        None)
            check("轮转配置错误 warnings 文案五本账",
                  warn is not None and "五本账本轮不轮转"
                  in warn["message"])
            text = SD.render_text(SD.snapshot(
                store=store, env=_env(tmp, life), config_dir=cfg_dir))
            check("render 审计行带总行/窗口有效/坏行",
                  "human-actions 审计账本" in text
                  and "总行 5" in text and "窗口有效 3" in text
                  and "坏行 2" in text)

            # ── 只读不落文件 ──
            before = {str(p.relative_to(life)): p.read_bytes()
                      for p in life.rglob("*") if p.is_file()}
            SD.snapshot(store=store, env=_env(tmp, life),
                        config_dir=cfg_dir)
            after = {str(p.relative_to(life)): p.read_bytes()
                     for p in life.rglob("*") if p.is_file()}
            check("只读不落文件不改账本", before == after)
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
