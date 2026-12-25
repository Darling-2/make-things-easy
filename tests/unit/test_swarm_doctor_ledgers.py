#!/usr/bin/env python3
"""swarm doctor 账本文件面（第三十七批）测试。

钉住：trigger/push 两本账大小/总行数/窗口有效与坏行/截断、
轮转状态（内置轮转真值+env 配置、同目录内置段
.<时间戳>.<微秒>[-序号] 与手工归档 .1/.gz/日期后缀分开
探测、无关同名前缀不算）、阈值明示（警告 10 MiB/50000 行/
窗口 2000，轮转 10000 行/8 MiB/保留 3 段）且超阈按轮转
未生效归因进 warnings、配置错误 warn、阈值内零警告不误报、
坏行不重复造警告、
账本关闭历史大小照常报、不存在真零与路径无从定位 null
区分、读不出大小 null 不冒充、snapshot/render 集成、只读
不落文件。全程临时目录 + 注入 env，不联网。
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_doctor as SD              # noqa: E402
from agent_stack.store.topic import TopicStore               # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name} {detail}")
    return bool(cond)


def _row(state: dict, name: str) -> dict:
    return next(r for r in state["ledgers"] if r["name"] == name)


def _codes(snap: dict) -> set:
    return {w["code"] for w in snap["warnings"]}


def _env(tmp: Path) -> dict:
    return {"AGENT_STACK_TRIGGER_LEDGER": str(tmp / "trigger.jsonl"),
            "AGENT_STACK_A2A_PUSH_LEDGER": str(tmp / "push.jsonl")}


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg_dir = tmp / "config"
        cfg_dir.mkdir()
        store = TopicStore(tmp / "topics")

        # ── 阈值明示 + 不存在真零 ──
        check("阈值常量 10MiB/50000/窗口2000",
              SD.LEDGER_WARN_BYTES == 10 * 1024 * 1024
              and SD.LEDGER_WARN_LINES == 50000
              and SD.LEDGER_SCAN_WINDOW == 2000)
        state = SD.ledger_states(env=_env(tmp))
        check("阈值进报告（含轮转配置默认口径）",
              state["thresholds"]["warn_bytes"]
              == SD.LEDGER_WARN_BYTES
              and state["thresholds"]["warn_lines"]
              == SD.LEDGER_WARN_LINES
              and state["thresholds"]["scan_window"]
              == SD.LEDGER_SCAN_WINDOW
              and state["thresholds"]["rotation"] == {
                  "enabled": True, "max_lines": 10000,
                  "max_bytes": 8 * 1024 * 1024,
                  "keep_segments": 3, "error": ""})
        trig, push = _row(state, "trigger"), _row(state, "push")
        check("不存在：exists False/大小真零/行数真零/无归档",
              trig["exists"] is False and trig["size_bytes"] == 0
              and trig["total_lines"] == 0
              and trig["valid_rows"] == 0 and trig["bad_rows"] == 0
              and trig["rotation"]["archive_count"] == 0
              and trig["rotation"]["built_in_rotation"] is True
              and trig["rotation"]["enabled"] is True
              and trig["rotation"]["max_lines"] == 10000
              and trig["rotation"]["max_bytes"] == 8 * 1024 * 1024
              and trig["rotation"]["keep_segments"] == 3
              and trig["rotation"]["config_error"] is None
              and trig["segments"] == 0
              and trig["archive_segments"] == 0
              and push["exists"] is False)
        check("不存在零 issues 不误报",
              trig["issues"] == [] and push["issues"] == [])

        # ── 落账形状：大小/行数/坏行/归档探测 ──
        (tmp / "trigger.jsonl").write_text(
            json.dumps({"trigger": "a", "outcome": "accepted"}) + "\n"
            + json.dumps({"trigger": "b", "outcome": "filtered"}) + "\n"
            + "not json\n", encoding="utf-8")
        (tmp / "push.jsonl").write_text(
            json.dumps({"task_id": "t1", "state": "completed",
                        "final": True}) + "\n"
            + json.dumps({"no_task": 1}) + "\n", encoding="utf-8")
        (tmp / "trigger.jsonl.1").write_bytes(b"x" * 10)
        (tmp / "trigger.jsonl.2026-12-22.gz").write_bytes(b"y" * 5)
        (tmp / "trigger.jsonl.bak").write_bytes(b"z" * 7)
        (tmp / "push.jsonl.gz").write_bytes(b"p" * 3)
        state = SD.ledger_states(env=_env(tmp))
        trig, push = _row(state, "trigger"), _row(state, "push")
        check("trigger 大小/总行/有效/坏行真数",
              trig["size_bytes"] == (tmp / "trigger.jsonl").stat().st_size
              and trig["total_lines"] == 3 and trig["valid_rows"] == 2
              and trig["bad_rows"] == 1 and trig["truncated"] is False)
        check("push 大小/总行/有效/坏行真数",
              push["total_lines"] == 2 and push["valid_rows"] == 1
              and push["bad_rows"] == 1)
        check("归档探测认 .1/日期.gz 手工归档，无关 .bak 不算",
              trig["rotation"]["archive_count"] == 2
              and trig["rotation"]["archive_bytes"] == 15
              and trig["rotation"]["built_in_archive_count"] == 0
              and trig["rotation"]["manual_archive_count"] == 2
              and [a["name"] for a in trig["rotation"]["archives"]]
              == ["trigger.jsonl.1", "trigger.jsonl.2026-12-22.gz"]
              and not any(a["built_in"]
                          for a in trig["rotation"]["archives"])
              and push["rotation"]["archive_count"] == 1)
        check("坏行只记 info 不在本面造 warn",
              {i["code"] for i in trig["issues"]} == {"ledger_bad_rows"}
              and trig["issues"][0]["level"] == "info")

        # ── snapshot：阈值内无账本大小警告，坏行警告不重复 ──
        snap = SD.snapshot(store=store, env=_env(tmp), config_dir=cfg_dir)
        codes = _codes(snap)
        check("snapshot 含 ledgers 面且可 JSON 序列化",
              "ledgers" in snap and bool(json.dumps(snap)))
        check("阈值内无大小/行数警告",
              not any("over_threshold" in c for c in codes), str(codes))
        check("坏行警告各一份不重复",
              sum(c == "trigger_ledger_bad_rows" for c in codes) == 1
              and sum(c == "a2a_push_ledger_bad_rows"
                      for c in codes) == 1)

        # ── 超阈进 warnings（调小阈值钉逻辑，常量口径已钉）──
        old_bytes, old_lines = SD.LEDGER_WARN_BYTES, SD.LEDGER_WARN_LINES
        try:
            SD.LEDGER_WARN_BYTES = 10
            SD.LEDGER_WARN_LINES = 3
            snap = SD.snapshot(store=store, env=_env(tmp),
                               config_dir=cfg_dir)
            codes = _codes(snap)
            check("大小超阈两本账都 warn",
                  "ledger_size_over_threshold:trigger" in codes
                  and "ledger_size_over_threshold:push" in codes,
                  str(codes))
            check("行数达阈 warn（trigger 3 行），未达不报",
                  "ledger_lines_over_threshold:trigger" in codes
                  and "ledger_lines_over_threshold:push" not in codes)
            warn = next(w for w in snap["warnings"]
                        if w["code"]
                        == "ledger_size_over_threshold:trigger")
            check("警告带阈值与轮转未生效归因/remedy",
                  "10 字节" in warn["message"]
                  and "轮转字节阈值" in warn["message"]
                  and "不低于警告阈值" in warn["message"]
                  and "调小轮转字节阈值" in warn["remedy"])
            text = SD.render_text(snap)
            check("render 账本文件面带轮转配置/阈值/归档",
                  "账本文件" in text and "内置轮转开" in text
                  and "保留 3 段" in text
                  and "归档 2 个/15 字节" in text
                  and "内置段 0" in text
                  and "坏行 1" in text)
        finally:
            SD.LEDGER_WARN_BYTES, SD.LEDGER_WARN_LINES = \
                old_bytes, old_lines

        # ── 窗口截断明示 ──
        (tmp / "push.jsonl").write_text(
            "".join(json.dumps({"task_id": f"t{i}"}) + "\n"
                    for i in range(SD.LEDGER_SCAN_WINDOW + 5)),
            encoding="utf-8")
        push = _row(SD.ledger_states(env=_env(tmp)), "push")
        check("超窗口 truncated 且计数只覆盖窗口",
              push["truncated"] is True
              and push["total_lines"] == SD.LEDGER_SCAN_WINDOW + 5
              and push["valid_rows"] == SD.LEDGER_SCAN_WINDOW
              and "ledger_scan_truncated"
              in {i["code"] for i in push["issues"]})

        # ── 关闭态：历史大小照常报，计数 null ──
        home = tmp / "home"
        (home / "life").mkdir(parents=True)
        hist = home / "life" / "trigger-dispatch-events.jsonl"
        hist.write_text(json.dumps(
            {"trigger": "a", "outcome": "accepted"}) + "\n",
            encoding="utf-8")
        state = SD.ledger_states(env={
            "HOME": str(home), "AGENT_STACK_TRIGGER_LEDGER": "off",
            "AGENT_STACK_A2A_PUSH_LEDGER": str(tmp / "push.jsonl")})
        trig = _row(state, "trigger")
        check("关闭态 disabled 明示/历史大小真数/计数 null",
              trig["disabled"] is True and trig["exists"] is True
              and trig["size_bytes"] == hist.stat().st_size
              and trig["total_lines"] is None
              and "ledger_disabled"
              in {i["code"] for i in trig["issues"]})

        # ── 路径无从定位 null 不偷读；读不出大小 null ──
        state = SD.ledger_states(env={})
        check("注入 env 无 home 两本账全 null",
              all(r["path"] is None and r["size_bytes"] is None
                  and r["total_lines"] is None
                  and r["rotation"]["archive_count"] is None
                  for r in state["ledgers"]))
        (tmp / "dir-ledger").mkdir()
        state = SD.ledger_states(env={
            "AGENT_STACK_TRIGGER_LEDGER": str(tmp / "dir-ledger"),
            "AGENT_STACK_A2A_PUSH_LEDGER": str(tmp / "push.jsonl")})
        trig = _row(state, "trigger")
        check("账本是目录读不出：error 明示/大小 null 不冒充",
              bool(trig["error"]) and trig["size_bytes"] is None
              and trig["total_lines"] is None)

        # ── 内置轮转段探测（含 -序号形）+ 开关登记 ──
        rot_dir = tmp / "rot"
        rot_dir.mkdir()
        (rot_dir / "trigger.jsonl").write_text(
            json.dumps({"trigger": "a", "outcome": "accepted"}) + "\n",
            encoding="utf-8")
        (rot_dir / "trigger.jsonl.20261222010000.000001").write_text(
            json.dumps({"trigger": "old", "outcome": "accepted"})
            + "\n", encoding="utf-8")
        (rot_dir / "trigger.jsonl.20261222010000.000001-0001") \
            .write_text(
                json.dumps({"trigger": "older", "outcome": "filtered"})
                + "\n", encoding="utf-8")
        (rot_dir / "trigger.jsonl.1").write_bytes(b"x" * 10)
        renv = {"AGENT_STACK_TRIGGER_LEDGER":
                str(rot_dir / "trigger.jsonl"),
                "AGENT_STACK_A2A_PUSH_LEDGER":
                str(rot_dir / "push.jsonl")}
        trig = _row(SD.ledger_states(env=renv), "trigger")
        check("内置段认时间戳与 -序号形，与手工归档分开计数",
              trig["rotation"]["built_in_archive_count"] == 2
              and trig["rotation"]["manual_archive_count"] == 1
              and trig["rotation"]["archive_count"] == 3
              and trig["segments"] == 3
              and trig["archive_segments"] == 2
              and trig["total_lines"] == 3
              and trig["valid_rows"] == 3)
        sw = {s["name"]: s for s in SD.switch_states({})}
        check("开关清单登记 ledger_rotation 默认开带阈值",
              sw["ledger_rotation"]["effective"] is True
              and sw["ledger_rotation"]["default"] is True
              and "10000" in sw["ledger_rotation"]["note"]
              and "保留 3 段" in sw["ledger_rotation"]["note"])
        sw = {s["name"]: s for s in SD.switch_states(
            {"AGENT_STACK_LEDGER_ROTATION": "off",
             "AGENT_STACK_LEDGER_MAX_LINES": "5"})}
        check("轮转关开关面明示只追加",
              sw["ledger_rotation"]["effective"] is False
              and "已关闭" in sw["ledger_rotation"]["note"]
              and "AGENT_STACK_LEDGER_MAX_LINES=5"
              in sw["ledger_rotation"]["raw"])

        # ── 配置错误 warn + 超阈归因（关/配置错）──
        bad_env = {**renv, "AGENT_STACK_LEDGER_MAX_LINES": "abc"}
        snap = SD.snapshot(store=store, env=bad_env, config_dir=cfg_dir)
        check("轮转配置错误进 warnings 且开关面明示",
              "ledger_rotation_config_error" in _codes(snap)
              and {s["name"]: s for s in snap["switches"]}
              ["ledger_rotation"]["effective"] is False)
        trig = _row(snap["ledgers"], "trigger")
        check("配置错误账本面 rotation 明示不装已关",
              trig["rotation"]["built_in_rotation"] is True
              and trig["rotation"]["enabled"] is False
              and "AGENT_STACK_LEDGER_MAX_LINES"
              in trig["rotation"]["config_error"])
        old_bytes = SD.LEDGER_WARN_BYTES
        try:
            SD.LEDGER_WARN_BYTES = 10
            off_snap = SD.snapshot(
                store=store, config_dir=cfg_dir,
                env={**renv, "AGENT_STACK_LEDGER_ROTATION": "off"})
            warn = next(w for w in off_snap["warnings"]
                        if w["code"]
                        == "ledger_size_over_threshold:trigger")
            check("轮转被关超阈文案按因明说",
                  "轮转已被 AGENT_STACK_LEDGER_ROTATION 关闭"
                  in warn["message"]
                  and "恢复轮转" in warn["remedy"])
            bad_snap = SD.snapshot(store=store, env=bad_env,
                                   config_dir=cfg_dir)
            warn = next(w for w in bad_snap["warnings"]
                        if w["code"]
                        == "ledger_size_over_threshold:trigger")
            check("配置错误超阈文案按因明说",
                  "轮转配置错误未生效" in warn["message"]
                  and "修 AGENT_STACK_LEDGER_* env"
                  in warn["remedy"])
        finally:
            SD.LEDGER_WARN_BYTES = old_bytes

        # ── 只读不落文件 ──
        before = {p.name: p.read_bytes()
                  for p in tmp.iterdir() if p.is_file()}
        SD.snapshot(store=store, env=_env(tmp), config_dir=cfg_dir)
        after = {p.name: p.read_bytes()
                 for p in tmp.iterdir() if p.is_file()}
        check("只读不落文件不改账本", before == after)

    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    return 1 if _bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
