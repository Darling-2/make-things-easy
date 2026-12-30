#!/usr/bin/env python3
"""swarm doctor 趋势导出（第五十九批）测试。

钉住：trend_export_rows 同列摘要行（summary 首行 + point/
skipped 按存档名定序、坏存档占行不丢）、CSV/JSONL 同行同列
（CSV 表头/null 空/bool true-false，JSONL null 保留未知）、
脱敏（存档目录路径不进导出、密钥形状打码、绝对路径只留
末段、清单封顶省略明说）、CSV 公式注入防护（JSONL 不改
值）、旧形状无 alerts 时告警触发写未知、legacy 慢面未知
不写 0、空历史只有 summary 行、非法格式/非 dict 抛错、
CLI --trend-export csv|jsonl（stdout 纯导出、闸注走
stderr、退出码同 --trend、与 --json 同用/缺 --trend/坏值
退出 2、只读不写盘）。假密钥动态构造，不碰真账本。
"""

from __future__ import annotations

import copy
import csv
import io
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
    check("导出 API 进 __all__ 且格式词表固定",
          "trend_export_rows" in SD.__all__
          and "render_trend_export" in SD.__all__
          and SD.TREND_EXPORT_FORMATS == ("csv", "jsonl")
          and SD.TREND_EXPORT_SCHEMA_VERSION == 1)
    check("薄入口放行 --trend-export",
          "--trend-export" in SCRIPT.read_text("utf-8"))

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg_dir = tmp / "config"
        cfg_dir.mkdir()
        store = TopicStore(tmp / "topics")
        base = SD.snapshot(store=store, env=_env(tmp),
                           config_dir=cfg_dir)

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
        for i, (level, warnings, faces, total) in enumerate(specs):
            r = SD.archive_snapshot(
                _snap(base, level, warnings, faces, total), hist,
                keep=50, now=_T0 + timedelta(seconds=i * 10))
            assert r["archived"], r
        (hist / "snapshot-20261225T020005.000000Z.json").write_text(
            "{坏 json", "utf-8")
        trend = SD.history_trend(hist)
        rows = SD.trend_export_rows(trend)

        check("行数 summary+4 point+1 skipped 且定序合并",
              [r["kind"] for r in rows]
              == ["summary", "point", "skipped", "point",
                  "point", "point"],
              str([r["kind"] for r in rows]))
        check("每行同列同序且带导出版本",
              all(list(r) == list(rows[0]) for r in rows)
              and rows[0]["export_schema_version"] == 1
              and list(rows[0])[:3]
              == ["export_schema_version", "kind", "index"])
        summary = rows[0]
        check("summary 行计数/走向/最新/告警触发",
              summary["archives_total"] == 5
              and summary["included"] == 4
              and summary["skipped_count"] == 1
              and summary["omitted_older"] == 0
              and summary["direction"] == "worsened"
              and summary["latest_level"] == "error"
              and summary["alerts_triggered"] is True
              and "连续 worsened" in summary["alert_reasons"]
              and summary["errors"] == ""
              and summary["level"] is None, str(summary))
        latest = rows[-1]
        check("point 行 level/warnings/code 清单/慢面/总耗时",
              latest["level"] == "error"
              and latest["warnings_total"] == 2
              and latest["warnings_warn"] == 0
              and latest["warnings_error"] == 2
              and latest["warning_codes"] == "code_a;code_d"
              and latest["error_codes"] == "code_a;code_d"
              and latest["slow_faces"] == "ledgers"
              and latest["slowest_face"] == "ledgers"
              and latest["total_ms"] == 2600
              and latest["warn_threshold_ms"] == 1000
              and latest["compatibility"] == "current",
              str(latest))
        skipped = rows[2]
        check("skipped 行占行带 code/原因、计数未知写 null",
              skipped["skipped_code"] == "bad_json"
              and "不是合法 JSON" in skipped["skipped_reason"]
              and skipped["level"] is None
              and skipped["index"] is None
              and skipped["warnings_total"] is None
              and skipped["timestamp"]
              == "2026-12-25T02:00:05.000000Z", str(skipped))

        csv_text = SD.render_trend_export(trend, "csv")
        parsed = list(csv.DictReader(io.StringIO(csv_text)))
        check("CSV 表头同列、行数与 rows 一致",
              csv_text.splitlines()[0]
              == ",".join(rows[0])
              and len(parsed) == len(rows))
        check("CSV bool 写 true、null 写空",
              parsed[0]["alerts_triggered"] == "true"
              and parsed[0]["level"] == ""
              and parsed[2]["warnings_total"] == ""
              and parsed[2]["skipped_code"] == "bad_json")
        jsonl_text = SD.render_trend_export(trend, "jsonl")
        jrows = [json.loads(line)
                 for line in jsonl_text.splitlines()]
        check("JSONL 与 rows 逐行相同、null/bool 保留原值",
              jrows == rows
              and jrows[2]["warnings_total"] is None
              and jrows[0]["alerts_triggered"] is True)
        check("存档目录路径不进导出",
              str(hist) not in csv_text
              and str(hist) not in jsonl_text)

        # legacy：慢面未知不写 0
        legacy = copy.deepcopy(base)
        legacy.pop("schema_version", None)
        legacy.pop("performance", None)
        legacy["level"] = "warn"
        legacy["warnings"] = [
            {"code": "old_code", "level": "warn",
             "message": "旧", "remedy": "修"}]
        hist2 = tmp / "legacy"
        hist2.mkdir()
        (hist2 / "snapshot-20261225T020000.000000Z.json").write_text(
            json.dumps(legacy, ensure_ascii=False), "utf-8")
        lrows = SD.trend_export_rows(SD.history_trend(hist2))
        check("legacy point 慢面/版本未知写 null 不写 0",
              lrows[1]["compatibility"] == "legacy_unversioned"
              and lrows[1]["schema_version"] is None
              and lrows[1]["slow_faces"] is None
              and lrows[1]["total_ms"] is None
              and lrows[0]["legacy_count"] == 1, str(lrows))

        # 旧形状无 alerts / 告警不可判：触发写未知
        old = copy.deepcopy(trend)
        old.pop("alerts")
        orows = SD.trend_export_rows(old)
        check("旧形状无 alerts 告警触发写未知不冒充未触发",
              orows[0]["alerts_triggered"] is None
              and orows[0]["alert_reasons"] is None)
        bad_alert = copy.deepcopy(trend)
        bad_alert["alerts"] = {"triggered": False,
                               "errors": ["阈值非法"],
                               "reasons": []}
        check("告警不可判触发写未知",
              SD.trend_export_rows(bad_alert)[0]
              ["alerts_triggered"] is None)

        # 脱敏 + 公式注入（手工 trend，假密钥动态构造）
        fake_secret = "sk-" + "a" * 24
        evil_codes = ["=2+2", "@SUM(A1)", "-cmd", "+cmd",
                      "|cmd", "%cmd", "\t=cmd", fake_secret,
                      "/home/user/private-dir/code_x"]
        evil = {
            "archives_total": len(evil_codes),
            "included": len(evil_codes), "omitted_older": 0,
            "legacy_count": 0, "errors": [
                f"读 /home/user/private-dir/x.json 失败 "
                f"token={fake_secret}"],
            "level": {"direction": "same_level",
                      "latest": "warn"},
            "alerts": {"triggered": False, "errors": [],
                       "reasons": []},
            "points": [{
                "index": i,
                "name": f"snapshot-20261225T0200{i:02d}."
                        "000000Z.json",
                "timestamp": "2026-12-25T02:00:00.000000Z",
                "schema_version": 1, "compatibility": "current",
                "level": "warn",
                "warnings": {"total": 1, "warn": 1, "error": 0,
                             "malformed": 0,
                             "codes": {code: {"count": 1,
                                              "levels": ["warn"]}}},
                "performance": None}
                for i, code in enumerate(evil_codes)],
            "skipped": [{
                "name": "snapshot-20261225T030000.000000Z.json",
                "timestamp": "2026-12-25T03:00:00.000000Z",
                "code": "bad_shape", "schema_version": None,
                "reason": f"level 非法 /home/user/pw.txt "
                          f"{fake_secret}"}]}
        erows = SD.trend_export_rows(evil)
        ecsv = SD.render_trend_export(evil, "csv")
        ejsonl = SD.render_trend_export(evil, "jsonl")
        check("密钥形状与完整路径不进导出（两形态）",
              fake_secret not in ecsv and fake_secret not in ejsonl
              and "/home/user/private-dir" not in ecsv
              and "/home/user/private-dir" not in ejsonl
              and "…/code_x" in ejsonl
              and "[REDACTED]" in ejsonl)
        eparsed = list(csv.DictReader(io.StringIO(ecsv)))
        formula_cells = [r["warning_codes"] for r in eparsed
                         if r["kind"] == "point"]
        check("CSV 公式起头单元格加单引号前缀",
              all(c.startswith("'") for c in formula_cells[:7]),
              str(formula_cells))
        check("JSONL 公式值不改（只脱敏）",
              [json.loads(line)["warning_codes"]
               for line in ejsonl.splitlines()
               if json.loads(line)["kind"] == "point"][:3]
              == ["=2+2", "@SUM(A1)", "-cmd"])
        check("skipped 原因脱敏后保留可读尾段",
              "pw.txt" in erows[-1]["skipped_reason"]
              and "/home/user" not in erows[-1]["skipped_reason"]
              and fake_secret not in erows[-1]["skipped_reason"])

        # 清单封顶
        many = copy.deepcopy(evil)
        many["points"] = [dict(evil["points"][0], warnings={
            "total": 55, "warn": 55, "error": 0, "malformed": 0,
            "codes": {f"code_{i:02d}": {"count": 1,
                                        "levels": ["warn"]}
                      for i in range(55)}})]
        many["skipped"] = []
        cell = SD.trend_export_rows(many)[1]["warning_codes"]
        check("code 清单封顶 50 省略明说",
              cell.count(";") == 50
              and cell.endswith("…(+5 omitted)"), cell[-60:])

        # 空历史：只有 summary
        empty = tmp / "empty"
        empty.mkdir()
        etrend = SD.history_trend(empty)
        erows2 = SD.trend_export_rows(etrend)
        check("空历史只有 summary 行、未触发写 false",
              len(erows2) == 1 and erows2[0]["included"] == 0
              and erows2[0]["alerts_triggered"] is False
              and erows2[0]["direction"] == "insufficient_data")
        check("空历史 CSV 表头+summary、JSONL 一行",
              len(SD.render_trend_export(etrend, "csv")
                  .splitlines()) == 2
              and len(SD.render_trend_export(etrend, "jsonl")
                      .splitlines()) == 1)

        for bad_fmt in ("xml", "", None):
            try:
                SD.render_trend_export(trend, bad_fmt)
                check(f"非法格式 {bad_fmt!r} 抛错", False)
            except ValueError:
                check(f"非法格式 {bad_fmt!r} 抛错", True)
        try:
            SD.trend_export_rows([1, 2])
            check("非 dict trend 抛错", False)
        except ValueError:
            check("非 dict trend 抛错", True)

        # CLI
        good = tmp / "good"
        SD.archive_snapshot(
            _snap(base, "warn", [("code_x", "warn")],
                  {"dependencies": 10}, 20),
            good, keep=50, now=_T0)
        SD.archive_snapshot(
            _snap(base, "ok", [], {"dependencies": 10}, 20),
            good, keep=50, now=_T0 + timedelta(seconds=10))
        before = sorted(p.name for p in good.iterdir())
        r = _run(["--trend", "--archive-dir", str(good),
                  "--trend-export", "csv"], tmp)
        crows = list(csv.DictReader(io.StringIO(r.stdout)))
        check("CLI csv 导出退出 0、stdout 纯 CSV、闸注走 stderr",
              r.returncode == 0 and len(crows) == 3
              and crows[0]["kind"] == "summary"
              and crows[0]["direction"] == "improved"
              and "趋势告警闸" not in r.stdout
              and "趋势告警闸" in r.stderr,
              f"rc={r.returncode} {r.stdout[:200]} {r.stderr[:200]}")
        r = _run(["--trend", "--archive-dir", str(good),
                  "--trend-export", "jsonl"], tmp)
        jlines = [json.loads(line)
                  for line in r.stdout.splitlines()]
        check("CLI jsonl 导出逐行 JSON",
              r.returncode == 0 and len(jlines) == 3
              and jlines[-1]["level"] == "ok")
        check("CLI 导出只读不写盘",
              sorted(p.name for p in good.iterdir()) == before)
        r = _run(["--trend", "--trend-export", "csv"], tmp,
                 {SD.HISTORY_DIR_ENV: str(good)})
        check("CLI env 历史目录导出", r.returncode == 0
              and r.stdout.startswith("export_schema_version,"))
        r = _run(["--trend", "--archive-dir", str(hist),
                  "--trend-export", "jsonl"], tmp)
        check("CLI 坏档+最新 error 导出照发退出 1",
              r.returncode == 1
              and len(r.stdout.splitlines()) == 6
              and '"skipped"' in r.stdout,
              f"rc={r.returncode}")
        r = _run(["--trend", "--archive-dir", str(hist),
                  "--trend-export", "csv", "--trend-alert"], tmp)
        check("CLI 告警闸开启触发退出 1、闸注 stderr",
              r.returncode == 1 and "已开启：触发" in r.stderr
              and "趋势告警闸" not in r.stdout)
        r = _run(["--trend", "--archive-dir", str(good),
                  "--trend-export", "csv", "--json"], tmp)
        check("CLI --json 与 --trend-export 同用退出 2",
              r.returncode == 2 and "不能同用" in r.stderr)
        r = _run(["--trend-export", "csv",
                  "--archive-dir", str(good)], tmp)
        check("CLI 缺 --trend 退出 2",
              r.returncode == 2 and "须配 --trend" in r.stderr)
        r = _run(["--trend", "--archive-dir", str(good),
                  "--trend-export", "xml"], tmp)
        check("CLI 坏导出格式退出 2", r.returncode == 2)
        r = _run(["--trend", "--archive-dir", str(good),
                  "--trend-export"], tmp)
        check("CLI --trend-export 缺值退出 2", r.returncode == 2)
        r = _run(["--trend", "--archive-dir", str(empty),
                  "--trend-export", "jsonl"], tmp)
        check("CLI 空历史导出 summary 行退出 1",
              r.returncode == 1
              and len(r.stdout.splitlines()) == 1
              and json.loads(r.stdout)["included"] == 0)

    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    return 1 if _bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
