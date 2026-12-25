#!/usr/bin/env python3
"""swarm doctor 历史趋势（第五十七批）测试。

钉住：多份存档 level 分布/走向/变化步/最新连续段、warnings
按 code 出现频次/首末见/最新新增/已消失/全程持续、慢面频次
与逐面耗时中位/最大/最新、坏存档（坏 JSON/newer/契约不过）
逐份明说跳过不进统计、legacy 遗留形状尽力读且慢面未知不写
0、limit 截断省略明说、空/不存在目录不建目录、只读不写盘、
CLI --trend 文本/JSON/env 目录与退出码（最新 error/含坏存档/
无可用 1、用法错 2、正常 0）。全程临时目录 + 注入 env，
不碰真账本与真配置。
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT = ROOT / "scripts" / "swarm-doctor.py"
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


def _env(tmp: Path) -> dict:
    return {"AGENT_STACK_TRIGGER_LEDGER": str(tmp / "trigger.jsonl"),
            "AGENT_STACK_A2A_PUSH_LEDGER": str(tmp / "push.jsonl"),
            "AGENT_STACK_LIFE_DIR": str(tmp / "life"),
            "HOME": str(tmp / "home"),
            "PATH": str(tmp / "empty-bin")}


def _run(args: list[str], tmp: Path, extra_env: dict | None = None):
    env = {"PATH": os.environ.get("PATH", ""),
           "HOME": str(tmp), "USERPROFILE": str(tmp),
           "AGENT_STACK_TOPICS": str(tmp / "topics")}
    for _k in ("SYSTEMROOT", "COMSPEC", "PATHEXT", "TEMP", "TMP"):
        if _k in os.environ:
            env[_k] = os.environ[_k]
    env.update(extra_env or {})
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env,
                          timeout=60)


_T0 = datetime(2026, 12, 25, 2, 0, 0, tzinfo=timezone.utc)


def _snap(base: dict, level: str, warnings: list,
          faces: dict, total_ms: float) -> dict:
    snap = copy.deepcopy(base)
    snap["level"] = level
    snap["warnings"] = [
        {"code": code, "level": lv, "message": f"{code} 发生了",
         "remedy": "修"} for code, lv in warnings]
    rows = [{"name": name, "label": name, "elapsed_ms": elapsed,
             "slow": elapsed > 1000}
            for name, elapsed in faces.items()]
    slowest = max(rows, key=lambda r: r["elapsed_ms"])
    snap["performance"] = {
        "faces": rows, "total_ms": total_ms,
        "faces_total_ms": sum(r["elapsed_ms"] for r in rows),
        "slowest_face": slowest["name"],
        "slowest_ms": slowest["elapsed_ms"],
        "warn_threshold_ms": 1000, "threshold_source": "default",
        "threshold_error": None,
        "slow_faces": [r["name"] for r in rows if r["slow"]],
        "note": "test"}
    return snap


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg_dir = tmp / "config"
        cfg_dir.mkdir()
        store = TopicStore(tmp / "topics")
        base = SD.snapshot(store=store, env=_env(tmp),
                           config_dir=cfg_dir)
        check("真 snapshot 过契约校验",
              SD.validate_snapshot(base) == [])

        # 主场景：ok →（坏档）→ warn → warn → error
        hist = tmp / "history"
        specs = [
            ("ok", [], {"dependencies": 100, "ledgers": 50}, 200),
            ("warn", [("code_a", "warn"), ("code_b", "warn")],
             {"dependencies": 1500, "ledgers": 60}, 1700),
            ("warn", [("code_a", "warn"), ("code_a", "warn"),
                      ("code_c", "warn")],
             {"dependencies": 1200, "ledgers": 2000}, 3400),
            ("error", [("code_a", "error"), ("code_d", "error")],
             {"dependencies": 300, "ledgers": 2100}, 2600),
        ]
        names = []
        for i, (level, warnings, faces, total) in enumerate(specs):
            r = SD.archive_snapshot(
                _snap(base, level, warnings, faces, total), hist,
                keep=50, now=_T0 + timedelta(seconds=i * 10))
            assert r["archived"], r
            names.append(r["name"])
        (hist / "snapshot-20261225T020005.000000Z.json").write_text(
            "{坏 json", "utf-8")
        before_files = sorted(p.name for p in hist.iterdir())

        trend = SD.history_trend(hist)
        check("趋势形状版本与计数（4 可用/5 存档/跳过 1）",
              trend["trend_schema_version"] == 1
              and trend["archives_total"] == 5
              and trend["included"] == 4
              and len(trend["skipped"]) == 1
              and trend["errors"] == [], str(trend)[:400])
        check("坏 JSON 明说跳过且不进统计",
              "不是合法 JSON" in trend["skipped"][0]["reason"]
              and trend["level"]["counts"]
              == {"ok": 1, "warn": 2, "error": 1},
              str(trend["skipped"]))
        check("只读不写盘（文件清单不变）",
              sorted(p.name for p in hist.iterdir()) == before_files)
        check("趋势 JSON 可序列化",
              bool(json.dumps(trend, ensure_ascii=False)))
        check("样本点时间戳自文件名解析",
              trend["points"][0]["timestamp"]
              == "2026-12-25T02:00:00.000000Z"
              and trend["range"]["latest"]["name"] == names[-1],
              str(trend["range"]))
        level = trend["level"]
        check("level 走向 worsened/最新步/连续段/最差",
              level["first"] == "ok" and level["latest"] == "error"
              and level["direction"] == "worsened"
              and level["latest_step"] == "worsened"
              and level["latest_streak"] == 1
              and level["worst"] == "error", str(level))
        check("level 变化步带跳过坏档数明说",
              [(t["from_level"], t["to_level"],
                t["skipped_between"]) for t in level["transitions"]]
              == [("ok", "warn", 1), ("warn", "error", 0)],
              str(level["transitions"]))

        codes = {r["code"]: r for r in trend["warnings"]["codes"]}
        check("warnings code 频次/首末见/等级/最新计数",
              codes["code_a"]["appearances"] == 3
              and codes["code_a"]["occurrences"] == 4
              and codes["code_a"]["max_count"] == 2
              and codes["code_a"]["latest_count"] == 1
              and codes["code_a"]["levels"] == ["error", "warn"]
              and codes["code_a"]["first_seen"]["name"] == names[1]
              and codes["code_a"]["last_seen"]["name"] == names[-1],
              str(codes.get("code_a")))
        check("warnings 最新新增/已消失/持续口径",
              trend["warnings"]["new_in_latest"] == ["code_d"]
              and trend["warnings"]["resolved"]
              == ["code_b", "code_c"]
              and trend["warnings"]["active_latest"]
              == ["code_a", "code_d"]
              and trend["warnings"]["persistent_all"] == [],
              str(trend["warnings"]))

        slow = {r["face"]: r
                for r in trend["slow_faces"]["faces"]}
        check("慢面频次/中位/最大/最新（dependencies）",
              slow["dependencies"]["slow_count"] == 2
              and slow["dependencies"]["samples"] == 4
              and slow["dependencies"]["slow_rate"] == 0.5
              and slow["dependencies"]["median_elapsed_ms"] == 750
              and slow["dependencies"]["max_elapsed_ms"] == 1500
              and slow["dependencies"]["latest_elapsed_ms"] == 300
              and slow["dependencies"]["latest_slow"] is False,
              str(slow.get("dependencies")))
        check("慢面最新仍慢（ledgers）与总耗时趋势",
              slow["ledgers"]["slow_count"] == 2
              and slow["ledgers"]["latest_slow"] is True
              and trend["slow_faces"]["median_total_ms"] == 2150
              and trend["slow_faces"]["max_total_ms"] == 3400
              and trend["slow_faces"]["latest_total_ms"] == 2600
              and trend["slow_faces"]["warn_thresholds_ms"] == [1000],
              str(trend["slow_faces"]))
        text = SD.render_trend_text(trend)
        check("render 明说跳过/走向/慢面",
              "跳过 1 份坏存档" in text and "worsened" in text
              and "慢面" in text and "code_d" in text, text)

        limited = SD.history_trend(hist, limit=2)
        check("limit 截断省略更早明说",
              limited["considered"] == 2
              and limited["omitted_older"] == 3
              and limited["included"] == 2
              and any("未纳入" in n for n in limited["notes"]),
              str(limited)[:300])
        bad_limit = SD.history_trend(hist, limit=0)
        check("limit 非法明说错误不读",
              bad_limit["errors"] and bad_limit["included"] == 0)

        # 坏档/legacy 场景：newer 与契约不过跳过，legacy 尽力读
        hist2 = tmp / "history2"
        SD.archive_snapshot(
            _snap(base, "warn", [("code_x", "warn")],
                  {"dependencies": 10}, 20),
            hist2, keep=50, now=_T0)
        legacy = _snap(base, "warn", [("code_x", "warn")],
                       {"dependencies": 10}, 20)
        del legacy["schema_version"]
        del legacy["performance"]
        legacy["warnings"] = legacy["warnings"] + [
            {"code": 123, "level": "warn"}, "junk"]
        (hist2 / "snapshot-20261225T020010.000000Z.json").write_text(
            json.dumps(legacy, ensure_ascii=False), "utf-8")
        newer = _snap(base, "ok", [], {"dependencies": 10}, 20)
        newer["schema_version"] = 99
        (hist2 / "snapshot-20261225T020020.000000Z.json").write_text(
            json.dumps(newer, ensure_ascii=False), "utf-8")
        broken = _snap(base, "ok", [], {"dependencies": 10}, 20)
        del broken["warnings"]
        (hist2 / "snapshot-20261225T020030.000000Z.json").write_text(
            json.dumps(broken, ensure_ascii=False), "utf-8")
        SD.archive_snapshot(
            _snap(base, "warn",
                  [("code_x", "warn"), ("code_y", "warn")],
                  {"dependencies": 10}, 20),
            hist2, keep=50, now=_T0 + timedelta(seconds=40))
        trend2 = SD.history_trend(hist2)
        reasons = " ".join(s["reason"] for s in trend2["skipped"])
        check("newer/契约不过逐份跳过明说",
              trend2["included"] == 3
              and len(trend2["skipped"]) == 2
              and "newer" in reasons and "契约校验失败" in reasons,
              str(trend2["skipped"]))
        legacy_point = trend2["points"][1]
        check("legacy 尽力读/慢面未知/坏 warning 行计数",
              trend2["legacy_count"] == 1
              and legacy_point["compatibility"]
              == "legacy_unversioned"
              and legacy_point["performance"] is None
              and legacy_point["warnings"]["malformed"] == 2
              and legacy_point["warnings"]["total"] == 1,
              str(legacy_point))
        check("全程持续 code 与最新新增",
              trend2["warnings"]["persistent_all"] == ["code_x"]
              and trend2["warnings"]["new_in_latest"] == ["code_y"]
              and trend2["level"]["direction"] == "same_level"
              and trend2["level"]["latest_streak"] == 1,
              str(trend2["warnings"]))

        # code 明细封顶
        hist3 = tmp / "history3"
        many = [(f"code_{i:02d}", "warn") for i in range(55)]
        SD.archive_snapshot(
            _snap(base, "warn", many, {"dependencies": 10}, 20),
            hist3, keep=50, now=_T0)
        trend3 = SD.history_trend(hist3)
        check("单份样本走向 insufficient_data",
              trend3["level"]["direction"] == "insufficient_data"
              and trend3["level"]["latest_streak"] == 1)
        check("warnings code 明细封顶省略明说",
              trend3["warnings"]["codes_total"] == 55
              and len(trend3["warnings"]["codes"]) == 50
              and trend3["warnings"]["codes_omitted"] == 5)

        # 空/不存在/文件冒充目录
        empty = tmp / "empty"
        empty.mkdir()
        t_empty = SD.history_trend(empty)
        check("空目录无可用存档明说",
              t_empty["included"] == 0
              and t_empty["level"]["direction"]
              == "insufficient_data"
              and "无可用存档" in SD.render_trend_text(t_empty))
        missing = tmp / "missing"
        t_missing = SD.history_trend(missing)
        check("不存在目录不建目录",
              t_missing["included"] == 0 and not missing.exists())
        a_file = tmp / "a-file"
        a_file.write_text("x", "utf-8")
        t_file = SD.history_trend(a_file)
        check("目录是文件进 errors 不冒充空历史",
              bool(t_file["errors"]) and t_file["included"] == 0,
              str(t_file["errors"]))

        # CLI
        r = _run(["--trend", "--archive-dir", str(hist)], tmp)
        check("CLI --trend 文本最新 error+坏档退出 1",
              r.returncode == 1 and "swarm doctor trend" in r.stdout
              and "跳过坏存档" in r.stdout,
              f"rc={r.returncode} {r.stdout[:200]} {r.stderr[:200]}")
        r = _run(["--trend", "--archive-dir", str(hist), "--json"],
                 tmp)
        payload = json.loads(r.stdout)
        check("CLI --trend --json 形状",
              r.returncode == 1 and payload["included"] == 4
              and payload["trend_schema_version"] == 1)
        r = _run(["--trend", "--archive-dir", str(hist),
                  "--trend-limit", "2", "--json"], tmp)
        payload = json.loads(r.stdout)
        check("CLI --trend-limit 限读最近 N 份",
              payload["considered"] == 2
              and payload["omitted_older"] == 3)
        good = tmp / "good"
        SD.archive_snapshot(
            _snap(base, "warn", [("code_x", "warn")],
                  {"dependencies": 10}, 20),
            good, keep=50, now=_T0)
        SD.archive_snapshot(
            _snap(base, "ok", [], {"dependencies": 10}, 20),
            good, keep=50, now=_T0 + timedelta(seconds=10))
        r = _run(["--trend"], tmp,
                 {SD.HISTORY_DIR_ENV: str(good)})
        check("CLI env 历史目录趋势正常退出 0（improved）",
              r.returncode == 0 and "improved" in r.stdout,
              f"rc={r.returncode} {r.stdout[:200]} {r.stderr[:200]}")
        r = _run(["--trend"], tmp)
        check("CLI --trend 无目录用法错退出 2",
              r.returncode == 2 and "需要存档目录" in r.stderr)
        r = _run(["--trend", "--archive-dir", str(empty)], tmp)
        check("CLI --trend 无可用存档退出 1",
              r.returncode == 1 and "无可用存档" in r.stdout)
        r = _run(["--trend", "--bogus"], tmp)
        check("CLI --trend 未知参数退出 2", r.returncode == 2)
        r = _run(["--trend", "--diff", "a.json", "b.json"], tmp)
        check("CLI --trend 与 --diff 同用退出 2",
              r.returncode == 2)
        r = _run(["--trend", "--archive-dir", str(good),
                  "--trend-limit", "0"], tmp)
        check("CLI --trend-limit 非法退出 2", r.returncode == 2)

    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    return 1 if _bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
