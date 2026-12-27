#!/usr/bin/env python3
"""F3 统一事件信封（双写 + 投影读，低风险版）。

钉住四件事：
  · 双写：topic 级 / unit 级 append_event 写完 legacy 行后，同目录多一行
    events.envelope.jsonl 信封（schema_version/seq/ts/topic/unit/kind/actor/
    from/to/refs/outcome/reason_code/payload），legacy 行内容一字不改；
  · 信封失败不连累 legacy：sidecar 目录不可写时 append_event 不抛、legacy 行仍在；
  · 投影读：有 sidecar 读 sidecar（seq 连续）；无 sidecar 回退 legacy 归一化
    （缺字段 → None、partial=true、seq 按行序补）；两者都无 → source=missing；
  · diagnose：lag / in_sync / seq_ok 如实反映 sidecar 是否落后或被截断。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.store import event_envelope as ENV  # noqa: E402
from agent_stack.store.quad import QuadStore  # noqa: E402
from agent_stack.store.topic import TopicStore  # noqa: E402


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{name} {detail}".strip() or name)


def main() -> int:
    try:
        with tempfile.TemporaryDirectory() as raw:
            topics = TopicStore(Path(raw) / "topics")
            name = "topic-env-test"
            topics.append_event(name, {"event": "topic.created", "origin": "human"})
            topics.append_event(name, {"event": "topic.phase", "from": "received",
                                       "to": "running", "outcome": "ok",
                                       "reason_code": "intake"})
            legacy_path = topics.dir(name) / "events.jsonl"
            env_path = ENV.envelope_path(legacy_path)
            check("sidecar 与 legacy 同目录且文件名固定",
                  env_path == topics.dir(name) / "events.envelope.jsonl"
                  and env_path.exists())

            legacy_lines = legacy_path.read_text(encoding="utf-8").splitlines()
            check("legacy 行原样保留（一字不改）",
                  len(legacy_lines) == 2
                  and json.loads(legacy_lines[0])["event"] == "topic.created"
                  and "schema_version" not in json.loads(legacy_lines[0]))

            env_lines = [json.loads(x) for x in
                         env_path.read_text(encoding="utf-8").splitlines()]
            check("双写条数 == legacy 条数", len(env_lines) == 2, str(len(env_lines)))
            first, second = env_lines
            check("信封字段齐全",
                  all(k in first for k in ENV.ENVELOPE_FIELDS)
                  and first["schema_version"] == ENV.SCHEMA_VERSION == 1)
            check("seq 从 1 连续递增",
                  [first["seq"], second["seq"]] == [1, 2], str([first["seq"], second["seq"]]))
            check("kind 取旧行 event", first["kind"] == "topic.created", str(first))
            check("topic 由写入点带上", first["topic"] == name, str(first))
            check("自由字段进 payload",
                  first["payload"].get("origin") == "human", str(first["payload"]))
            check("from/to/outcome/reason_code 映射到位",
                  second["from"] == "received" and second["to"] == "running"
                  and second["outcome"] == "ok"
                  and second["reason_code"] == "intake", str(second))
            check("新写的信封不缺字段（partial=False）",
                  first["partial"] is False and second["partial"] is False)
            check("actor 旧行没有就是 None（不编造）", first["actor"] is None)

            # unit 级双写：带 unit 归属；actor 从旧行 by 映射
            qs = QuadStore(topics, name)
            uid = "unit-1"
            qs.append_event(uid, {"event": "unit.phase", "to": "EXPLORING"})
            qs.append_event(uid, {"event": "unit.step", "by": "executor",
                                  "outcome": "ok"})
            u_path = qs.root / uid / "events.jsonl"
            u_env = ENV.envelope_path(u_path)
            check("unit sidecar 写出", u_env.exists())
            u_rows = [json.loads(x) for x in
                      u_env.read_text(encoding="utf-8").splitlines()]
            check("unit 信封带 unit 归属", all(r["unit"] == uid for r in u_rows))
            check("actor 取旧行 by", u_rows[1]["actor"] == "executor", str(u_rows[1]))
            check("unit seq 独立从 1 起", [r["seq"] for r in u_rows] == [1, 2],
                  str([r["seq"] for r in u_rows]))

            # 投影读：有 sidecar → 读 sidecar
            read = ENV.read_events(legacy_path, topic=name)
            check("投影读走 envelope", read["source"] == "envelope" and read["count"] == 2,
                  str((read["source"], read["count"])))
            check("投影读不 partial", read["partial"] is False)

            # 投影读：无 sidecar 的旧目录 → 回退 legacy 归一化，partial=True、seq 补
            old_dir = Path(raw) / "old-topic"
            old_dir.mkdir()
            old_events = old_dir / "events.jsonl"
            old_events.write_text(
                json.dumps({"ts": "2026-01-01 00:00:00", "event": "legacy.one", "x": 1}) + "\n"
                + json.dumps({"ts": "2026-01-01 00:00:01", "to": "done"}) + "\n"  # 无 event
                + "not-json\n",
                encoding="utf-8")
            old_read = ENV.read_events(old_events, unit="u-old")
            check("旧目录回退 legacy", old_read["source"] == "legacy", str(old_read["source"]))
            check("旧行整体标 partial", old_read["partial"] is True)
            check("旧行缺 seq 按行序补", [e["seq"] for e in old_read["events"]] == [1, 2],
                  str([e["seq"] for e in old_read["events"]]))
            check("缺 kind 的行单独 partial",
                  old_read["events"][0]["partial"] is False
                  and old_read["events"][1]["partial"] is True)
            check("旧行缺 actor/outcome 填 None",
                  old_read["events"][0]["actor"] is None
                  and old_read["events"][0]["outcome"] is None)
            check("坏行计数不吞", old_read["malformed_lines"] == 1,
                  str(old_read["malformed_lines"]))
            check("旧行自由字段进 payload",
                  old_read["events"][0]["payload"].get("x") == 1)

            # 两者都没有 → missing 空投影（不抛）
            miss = ENV.read_events(Path(raw) / "nope" / "events.jsonl")
            check("无账本 → source=missing 空投影",
                  miss["source"] == "missing" and miss["count"] == 0
                  and miss["events"] == [])

            # diagnose：同步 / 落后 / 截断 seq
            dg = ENV.diagnose(legacy_path)
            check("diagnose 同步账本 in_sync",
                  dg["legacy_lines"] == 2 and dg["envelope_lines"] == 2
                  and dg["lag"] == 0 and dg["in_sync"] and dg["seq_ok"], str(dg))
            # 模拟 sidecar 落后（只留第一行）：lag=1、in_sync=False
            env_path.write_text(json.dumps(first, ensure_ascii=False) + "\n",
                                encoding="utf-8")
            dg2 = ENV.diagnose(legacy_path)
            check("diagnose 落后检出 lag=1",
                  dg2["lag"] == 1 and dg2["in_sync"] is False, str(dg2))
            check("diagnose 旧目录（无 sidecar）如实标 envelope_exists=False",
                  ENV.diagnose(old_events)["envelope_exists"] is False)
            # 模拟 seq 破坏（两行同 seq）：seq_ok=False
            env_path.write_text(
                json.dumps(first, ensure_ascii=False) + "\n"
                + json.dumps({**second, "seq": 1}, ensure_ascii=False) + "\n",
                encoding="utf-8")
            dg3 = ENV.diagnose(legacy_path)
            check("diagnose 检出 seq 破坏", dg3["seq_ok"] is False, str(dg3))
            # 读侧对 seq 破坏的信封也不丢：count 仍 2，seq 原样呈现
            r_bad = ENV.read_events(legacy_path, topic=name)
            check("读侧不因 seq 重复丢事件",
                  r_bad["count"] == 2 and [e["seq"] for e in r_bad["events"]] == [1, 1],
                  str([e["seq"] for e in r_bad["events"]]))

            # 信封失败不连累 legacy：把 sidecar 占成目录 → dual_write 抛 OSError，
            # store.append_event 仍不抛、legacy 行照常追加
            good_sidecar = (json.dumps(first, ensure_ascii=False) + "\n"
                            + json.dumps(second, ensure_ascii=False) + "\n")
            env_path.unlink()
            env_path.mkdir()
            topics.append_event(name, {"event": "topic.after_sidecar_broken"})
            after = legacy_path.read_text(encoding="utf-8").splitlines()
            check("sidecar 坏掉时 legacy 仍追加成功",
                  len(after) == 3
                  and json.loads(after[-1])["event"] == "topic.after_sidecar_broken")
            env_path.rmdir()

            # 恢复成 2 条好信封后再写一条：diagnose 如实报 lag（legacy=4 / env=3 之前先看）
            env_path.write_text(good_sidecar, encoding="utf-8")
            lag = ENV.diagnose(legacy_path)
            check("sidecar 缺一条时 diagnose lag=1",
                  lag["legacy_lines"] == 3 and lag["envelope_lines"] == 2
                  and lag["lag"] == 1 and lag["in_sync"] is False, str(lag))
            topics.append_event(name, {"event": "topic.resumed"})
            rows = [json.loads(x) for x in
                    env_path.read_text(encoding="utf-8").splitlines()]
            check("恢复后 seq 从既有最后一条续（不重号）",
                  [r["seq"] for r in rows] == [1, 2, 3],
                  str([r["seq"] for r in rows]))
    except AssertionError as exc:
        print(f"\n✗ 断言失败: {exc}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())