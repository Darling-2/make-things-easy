#!/usr/bin/env python3
"""swarm doctor 趋势告警（第五十八批）测试。

钉住：连续 worsened 步数（相邻存档逐份升档、坏档间隔断开、
error 饱和归零、阈值 >2 永不触发明说）、新 error code 持续
份数（首次 error 后连续相邻在场、窗口首份已 error 不算新、
warn 升级算新、间断/已消失不触发、limit 截断时新旧未知且
持续份数只是下限）、告警常算进 history_trend 与 render、
CLI 退出码可选闸（--trend-alert/阈值参数开启、只加严不
放松、未开启只报告）、阈值非法用法错。全程临时目录 +
注入 env，不碰真账本与真配置。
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


def _run(args: list[str], tmp: Path):
    env = {"PATH": os.environ.get("PATH", ""),
           "HOME": str(tmp), "USERPROFILE": str(tmp),
           "AGENT_STACK_TOPICS": str(tmp / "topics")}
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env,
                          timeout=60)


_T0 = datetime(2026, 12, 25, 3, 0, 0, tzinfo=timezone.utc)


def _snap(base: dict, level: str, warnings: list) -> dict:
    snap = copy.deepcopy(base)
    snap["level"] = level
    snap["warnings"] = [
        {"code": code, "level": lv, "message": f"{code} 发生了",
         "remedy": "修"} for code, lv in warnings]
    return snap


def _hist(tmp: Path, name: str, base: dict, specs: list) -> Path:
    hist = tmp / name
    for i, (level, warnings) in enumerate(specs):
        r = SD.archive_snapshot(_snap(base, level, warnings), hist,
                                keep=50,
                                now=_T0 + timedelta(seconds=i * 10))
        assert r["archived"], r
    return hist


def _rule(alerts: dict, rule: str) -> dict:
    return next(r for r in alerts["rules"] if r["rule"] == rule)


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg_dir = tmp / "config"
        cfg_dir.mkdir()
        base = SD.snapshot(store=TopicStore(tmp / "topics"),
                           env=_env(tmp), config_dir=cfg_dir)
        check("真 snapshot 过契约校验",
              SD.validate_snapshot(base) == [])

        # 规则一：连续 worsened
        hist_a = _hist(tmp, "a", base,
                       [("ok", []), ("warn", [("code_a", "warn")])])
        trend_a = SD.history_trend(hist_a)
        alerts_a = trend_a["alerts"]
        check("ok→warn 连续 worsened 1 步默认触发",
              alerts_a["triggered"]
              and _rule(alerts_a, "consecutive_worsened")
              ["observed_steps"] == 1
              and "连续 worsened 1 步" in alerts_a["reasons"][0],
              str(alerts_a))
        check("告警常算且 JSON 可序列化",
              bool(json.dumps(trend_a, ensure_ascii=False))
              and alerts_a["thresholds"]
              == {"worsened_steps": 1, "error_code_streak": 3})
        trend_a2 = SD.history_trend(hist_a, alert_worsened_steps=2)
        check("worsened 阈值调到 2 则 1 步不触发",
              not trend_a2["alerts"]["triggered"])

        hist_b = _hist(tmp, "b", base, [
            ("ok", []), ("warn", [("code_a", "warn")]),
            ("error", [("code_a", "error")])])
        alerts_b = SD.history_trend(
            hist_b, alert_worsened_steps=2)["alerts"]
        check("ok→warn→error 连续 2 步达阈值 2 触发",
              _rule(alerts_b, "consecutive_worsened")
              ["observed_steps"] == 2 and alerts_b["triggered"]
              and [s["to_level"] for s in _rule(
                  alerts_b, "consecutive_worsened")["steps"]]
              == ["warn", "error"], str(alerts_b))

        hist_c = _hist(tmp, "c", base, [
            ("warn", [("code_a", "warn")]),
            ("error", [("code_a", "error")]),
            ("error", [("code_a", "error")])])
        alerts_c = SD.history_trend(hist_c)["alerts"]
        check("error 饱和持续不算 worsened（步数归零）",
              _rule(alerts_c, "consecutive_worsened")
              ["observed_steps"] == 0
              and not _rule(alerts_c, "consecutive_worsened")
              ["triggered"], str(alerts_c))

        hist_d = _hist(tmp, "d", base,
                       [("ok", []), ("warn", [("code_a", "warn")])])
        # 坏档时间戳夹在两份之间：index 不相邻，连续性断开
        (hist_d / "snapshot-20261225T030005.000000Z.json").write_text(
            "{坏 json", "utf-8")
        alerts_d = SD.history_trend(hist_d)["alerts"]
        check("升档步跨坏存档断开不算连续并明说",
              _rule(alerts_d, "consecutive_worsened")
              ["observed_steps"] == 0
              and _rule(alerts_d, "consecutive_worsened")
              ["broken_by_skipped"] is True
              and not alerts_d["triggered"], str(alerts_d))

        # 规则二：新 error code 持续
        hist_e = _hist(tmp, "e", base, [
            ("ok", []),
            ("error", [("code_e", "error")]),
            ("error", [("code_e", "error")]),
            ("error", [("code_e", "error"),
                       ("code_e", "error")])])
        alerts_e = SD.history_trend(hist_e)["alerts"]
        row_e = _rule(alerts_e, "new_error_code_persistent")[
            "codes"][0]
        check("新 error code 持续 3 份默认触发",
              alerts_e["triggered"] and row_e["code"] == "code_e"
              and row_e["streak"] == 3 and row_e["is_new_error"]
              and row_e["latest_count"] == 2
              and any("code_e" in r for r in alerts_e["reasons"]),
              str(alerts_e))
        check("error 持续阈值调到 4 则不触发",
              not SD.history_trend(
                  hist_e, alert_error_streak=4)["alerts"]
              ["triggered"])

        hist_f = _hist(tmp, "f", base, [
            ("error", [("code_e", "error")])] * 3)
        alerts_f = SD.history_trend(hist_f)["alerts"]
        row_f = _rule(alerts_f, "new_error_code_persistent")[
            "codes"][0]
        check("窗口首份已 error 不算新、持续再久不触发",
              row_f["streak"] == 3 and not row_f["is_new_error"]
              and not alerts_f["triggered"], str(alerts_f))

        hist_g = _hist(tmp, "g", base, [
            ("warn", [("code_e", "warn")]),
            ("error", [("code_e", "error")]),
            ("error", [("code_e", "error")]),
            ("error", [("code_e", "error")])])
        row_g = _rule(SD.history_trend(hist_g)["alerts"],
                      "new_error_code_persistent")["codes"][0]
        check("warn 升级为 error 算新 error 并触发",
              row_g["is_new_error"]
              and row_g["previously_seen_as_warn"]
              and row_g["triggered"], str(row_g))

        hist_h = _hist(tmp, "h", base, [
            ("ok", []), ("error", [("code_e", "error")]),
            ("ok", []), ("error", [("code_e", "error")]),
            ("error", [("code_e", "error")])])
        alerts_h = SD.history_trend(hist_h)["alerts"]
        row_h = _rule(alerts_h, "new_error_code_persistent")[
            "codes"][0]
        check("error code 间断后持续只数尾段 2 份不触发",
              row_h["streak"] == 2 and not alerts_h["triggered"],
              str(alerts_h))

        hist_i = _hist(tmp, "i", base, [
            ("ok", []), ("error", [("code_e", "error")]),
            ("error", [("code_e", "error")]),
            ("error", [("code_e", "error")]), ("ok", [])])
        alerts_i = SD.history_trend(hist_i)["alerts"]
        check("error code 已消失不进候选不触发",
              _rule(alerts_i, "new_error_code_persistent")
              ["codes"] == [] and not alerts_i["triggered"],
              str(alerts_i))

        # limit 截断：窗口首份已 error，新旧未知、份数下限
        trend_j = SD.history_trend(hist_e, limit=3)
        row_j = _rule(trend_j["alerts"],
                      "new_error_code_persistent")["codes"][0]
        check("截断窗口首份 error 新旧未知且份数只是下限",
              trend_j["omitted_older"] == 1
              and row_j["new_unknown_due_truncation"]
              and row_j["streak_is_lower_bound"]
              and not trend_j["alerts"]["triggered"], str(row_j))

        # 阈值非法 / 形状非法
        bad = SD.trend_alerts([], worsened_steps=0)
        check("阈值非法进 errors 不触发",
              bad["errors"] and not bad["triggered"])
        bad2 = SD.history_trend(hist_a, alert_error_streak=True)
        check("history_trend 阈值非法（bool）进 errors 不读",
              bad2["errors"] and bad2["included"] == 0)
        malformed = SD.trend_alerts([{"level": "bogus"}])
        check("points 形状非法告警不可判明说",
              malformed["errors"] and not malformed["triggered"])
        over = SD.trend_alerts(trend_a["points"], worsened_steps=3)
        check("worsened 阈值 >2 明说永不触发",
              not over["triggered"] and "永不触发" in _rule(
                  over, "consecutive_worsened")["note"])
        empty = SD.history_trend(tmp / "missing")
        check("无存档告警不触发（不可判归既有退出码口径）",
              not empty["alerts"]["triggered"]
              and empty["included"] == 0)

        # render
        text_a = SD.render_trend_text(trend_a)
        check("render 触发明说原因",
              "趋势告警 触发：连续 worsened 1 步" in text_a, text_a)
        text_f = SD.render_trend_text(SD.history_trend(hist_f))
        check("render 未触发明说两规则进度",
              "趋势告警 未触发（连续 worsened 0/1 步" in text_f
              and "新 error code 持续最长 0/3 份" in text_f, text_f)
        legacy_trend = {k: v for k, v in trend_a.items()
                        if k != "alerts"}
        check("旧形状 trend 无 alerts render 明说未知不崩",
              "趋势告警 未知" in SD.render_trend_text(legacy_trend))

        # CLI 退出码可选闸：ok→warn 最新非 error、无坏档
        r = _run(["--trend", "--archive-dir", str(hist_a)], tmp)
        check("CLI 闸未开启告警只报告退出 0",
              r.returncode == 0 and "趋势告警 触发" in r.stdout
              and "趋势告警闸 未开启" in r.stdout,
              f"rc={r.returncode} {r.stdout[:300]}")
        r = _run(["--trend", "--archive-dir", str(hist_a),
                  "--trend-alert"], tmp)
        check("CLI --trend-alert 开启触发退出 1",
              r.returncode == 1 and "趋势告警闸 已开启：触发"
              in r.stdout, f"rc={r.returncode} {r.stdout[:300]}")
        r = _run(["--trend", "--archive-dir", str(hist_a),
                  "--trend-alert-worsened", "2"], tmp)
        check("CLI 阈值参数开启闸但未达阈值退出 0",
              r.returncode == 0 and "已开启：未触发" in r.stdout,
              f"rc={r.returncode} {r.stdout[:300]}")
        r = _run(["--trend", "--archive-dir", str(hist_a),
                  "--trend-alert-error-streak", "5"], tmp)
        check("CLI 任一阈值参数即开启闸（worsened 触发退出 1）",
              r.returncode == 1, f"rc={r.returncode}")
        r = _run(["--trend", "--archive-dir", str(hist_a),
                  "--trend-alert", "--json"], tmp)
        payload = json.loads(r.stdout)
        check("CLI --json 带 alerts 与 alert_gate",
              r.returncode == 1 and payload["alerts"]["triggered"]
              and payload["alert_gate"]["enabled"] is True
              and payload["alert_gate"]["triggered"] is True)
        r = _run(["--trend", "--archive-dir", str(hist_a),
                  "--json"], tmp)
        payload = json.loads(r.stdout)
        check("CLI --json 闸未开启明说只报告",
              r.returncode == 0
              and payload["alert_gate"]["enabled"] is False
              and payload["alerts"]["triggered"])
        # 只加严不放松：单份 error 未达持续阈值仍退出 1
        hist_k = _hist(tmp, "k", base, [
            ("ok", []), ("error", [("code_e", "error")])])
        r = _run(["--trend", "--archive-dir", str(hist_k),
                  "--trend-alert", "--trend-alert-worsened", "2",
                  "--trend-alert-error-streak", "3"], tmp)
        check("闸开启不放松最新 error 退出 1（告警未触发）",
              r.returncode == 1 and "已开启：未触发" in r.stdout,
              f"rc={r.returncode} {r.stdout[:300]}")
        r = _run(["--trend", "--archive-dir", str(hist_a),
                  "--trend-alert-worsened", "0"], tmp)
        check("CLI 阈值非法退出 2", r.returncode == 2)
        r = _run(["--trend", "--archive-dir", str(hist_a),
                  "--trend-alert-worsened"], tmp)
        check("CLI 阈值缺值退出 2", r.returncode == 2)
        r = _run(["--trend-alert"], tmp)
        check("CLI --trend-alert 无 --trend 退出 2",
              r.returncode == 2)
        r = _run(["--help"], tmp)
        check("CLI --help 同步告警闸口径",
              r.returncode == 0 and "--trend-alert" in r.stdout)

    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    return 1 if _bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
