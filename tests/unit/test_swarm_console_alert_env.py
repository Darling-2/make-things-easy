#!/usr/bin/env python3
"""overview 告警阈值 env 透传（第六十一批）回归。

钉住：doctor_history 告警阈值逐项按参数 > env
AGENT_STACK_CONSOLE_ALERT_WORSENED_STEPS /
AGENT_STACK_CONSOLE_ALERT_ERROR_STREAK > doctor 默认解析，
env 与 dependencies_env 同包经 swarm_overview 透传（注入
保 hermetic，未注入读 os.environ）；来源随摘要明说（纯
参数/纯 env/纯默认/混合逐项标）。env 写错（非整数/<1）
同参数非法口径：告警 status=unknown、triggered=null 带
errors 明说 env 名与原值，其余面照常，不静默回默认
冒充判定；参数给定时同名 env 不咨询（写错不毒化）；
env 空白视为未设。真存档文件 + 真 history_trend 对照，
不启 HTTP。
"""
from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VIEWS = ROOT / "src" / "agent_stack" / "apps" / "swarm" / "views.py"
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_doctor as SD              # noqa: E402
from agent_stack.apps import swarm_views as SV               # noqa: E402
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


_T0 = datetime(2026, 12, 25, 2, 0, 0)
W_ENV = "AGENT_STACK_CONSOLE_ALERT_WORSENED_STEPS"
E_ENV = "AGENT_STACK_CONSOLE_ALERT_ERROR_STREAK"


def _name(sec: int) -> str:
    stamp = (_T0 + timedelta(seconds=sec)).strftime(
        "%Y%m%dT%H%M%S.000000Z")
    return f"snapshot-{stamp}.json"


def write(hist: Path, sec: int, snap) -> None:
    hist.mkdir(parents=True, exist_ok=True)
    (hist / _name(sec)).write_text(json.dumps(snap),
                                   encoding="utf-8")


def valid(level: str, warnings: list | None = None) -> dict:
    """契约合法 current snapshot（面齐）。"""
    return {"schema_version": 1, "level": level,
            "switches": [], "configs": [], "dependencies": [],
            "ledger": {}, "a2a": {}, "triggers": {},
            "ledgers": {}, "session_items": {},
            "model_gateway": {}, "performance": {"faces": []},
            "warnings": warnings or []}


def warn(code: str, level: str = "error") -> dict:
    return {"code": code, "level": level,
            "message": "m", "remedy": "r"}


# 实现已拆至 views_doctor/views_overview/views_contract，接线锚点读四文件拼接
views_text = "".join((VIEWS.parent / _n).read_text(encoding="utf-8")
                 for _n in ("views.py", "views_doctor.py",
                            "views_overview.py", "views_contract.py"))
print("[A] 接线：env 名/解析入口/overview 同包透传")
check("env 常量名钉住",
      SV.ALERT_WORSENED_ENV == W_ENV
      and SV.ALERT_ERROR_STREAK_ENV == E_ENV)
check("阈值解析收口 _alert_threshold_config",
      "_alert_threshold_config(" in views_text
      and W_ENV in views_text and E_ENV in views_text)

with tempfile.TemporaryDirectory(prefix="swarm-alert-env-") as td:
    base = Path(td)
    # ok→warn：默认 worsened ≥1 触发，阈值 2 不触发。
    hist = base / "worsened"
    write(hist, 0, valid("ok"))
    write(hist, 1, valid("warn", [warn("w1", "warn")]))
    # warn→error×3 同 code：新 error 持续 3 份。
    hist2 = base / "persistent"
    write(hist2, 0, valid("warn", [warn("boom", "warn")]))
    for sec in (1, 2, 3):
        write(hist2, sec, valid("error", [warn("boom")]))

    print("[B] env 单项：改判定 + 混合来源明说")
    face = SV.doctor_history_view(
        history_dir=hist, env={W_ENV: "2"})
    alerts = face["alerts"]
    trend = SD.history_trend(hist, limit=20,
                             alert_worsened_steps=2)
    check("env worsened=2：未触发且与 history_trend 同账",
          alerts["status"] == "not_triggered"
          and alerts["triggered"] is False
          and trend["alerts"]["triggered"] is False
          and alerts["worsened"]["observed_steps"] == 1
          and alerts["worsened"]["threshold"] == 2,
          str(alerts))
    check("阈值/混合来源/note 明说",
          alerts["thresholds"] == {"worsened_steps": 2,
                                   "error_code_streak": 3}
          and alerts["threshold_source"] == "env+doctor 默认阈值"
          and "≥2 步" in alerts["note"]
          and "env+doctor 默认阈值" in alerts["note"],
          str(alerts))
    face = SV.doctor_history_view(
        history_dir=hist, env={W_ENV: " 2 "})
    check("env 带空白可解析",
          face["alerts"]["thresholds"]["worsened_steps"] == 2
          and face["alerts"]["status"] == "not_triggered",
          str(face["alerts"]))

    print("[C] env 双项：纯 env 来源 + error 持续阈值生效")
    face = SV.doctor_history_view(
        history_dir=hist2, env={W_ENV: "2", E_ENV: "3"})
    alerts = face["alerts"]
    check("双 env：持续 3/3 触发、来源 env 阈值",
          alerts["status"] == "triggered"
          and alerts["thresholds"] == {"worsened_steps": 2,
                                       "error_code_streak": 3}
          and alerts["threshold_source"] == "env 阈值"
          and alerts["new_error_codes"]["longest_new_streak"] == 3,
          str(alerts))
    face = SV.doctor_history_view(
        history_dir=hist2, env={W_ENV: "2", E_ENV: "4"})
    alerts = face["alerts"]
    check("env error=4：持续 3/4 未触发",
          alerts["status"] == "not_triggered"
          and alerts["new_error_codes"]["threshold"] == 4
          and alerts["new_error_codes"]["longest_new_streak"] == 3,
          str(alerts))

    print("[D] 优先级：参数 > env，混合来源逐项标")
    face = SV.doctor_history_view(
        history_dir=hist, env={W_ENV: "1"},
        alert_worsened_steps=2)
    check("参数压 env：按参数 2 未触发",
          face["alerts"]["status"] == "not_triggered"
          and face["alerts"]["thresholds"]["worsened_steps"] == 2
          and face["alerts"]["threshold_source"]
          == "参数+doctor 默认阈值", str(face["alerts"]))
    face = SV.doctor_history_view(
        history_dir=hist2, env={E_ENV: "4"},
        alert_worsened_steps=2)
    check("参数+env 混合：阈值 2/4 未触发、来源逐项标",
          face["alerts"]["status"] == "not_triggered"
          and face["alerts"]["thresholds"]
          == {"worsened_steps": 2, "error_code_streak": 4}
          and face["alerts"]["threshold_source"] == "参数+env 阈值",
          str(face["alerts"]))

    print("[E] env 非法：告警未知带 errors，不回默认冒充")
    for raw in ("abc", "0", "-1", "1.5", "1_0", "true"):
        face = SV.doctor_history_view(
            history_dir=hist, env={W_ENV: raw})
        alerts = face["alerts"]
        check(f"env worsened={raw!r} 非法写未知、其余面照常",
              face["count"] == 2
              and face["latest"]["level"] == "warn"
              and alerts["status"] == "unknown"
              and alerts["triggered"] is None
              and alerts["worsened"]["observed_steps"] is None
              and any(W_ENV in e and repr(raw) in e
                      for e in alerts["errors"]),
              str(alerts))
    face = SV.doctor_history_view(
        history_dir=hist2, env={E_ENV: "x"})
    check("env error 非法原值照报进 thresholds",
          face["alerts"]["status"] == "unknown"
          and face["alerts"]["thresholds"]["error_code_streak"]
          == "x"
          and any(E_ENV in e for e in face["alerts"]["errors"]),
          str(face["alerts"]))
    face = SV.doctor_history_view(
        history_dir=hist, env={W_ENV: "abc"},
        alert_worsened_steps=2)
    check("参数覆盖时同名 env 写错不毒化",
          face["alerts"]["status"] == "not_triggered"
          and face["alerts"]["errors"] == []
          and face["alerts"]["thresholds"]["worsened_steps"] == 2,
          str(face["alerts"]))
    face = SV.doctor_history_view(
        history_dir=hist2, env={E_ENV: "3"},
        alert_error_streak=0)
    check("参数非法压过合法 env：仍未知带参数 errors",
          face["alerts"]["status"] == "unknown"
          and face["alerts"]["triggered"] is None
          and any("error_code_streak" in e and "参数" in e
                  for e in face["alerts"]["errors"]),
          str(face["alerts"]))

    print("[F] env 空白=未设，回 doctor 默认口径")
    face = SV.doctor_history_view(
        history_dir=hist, env={W_ENV: "  ", E_ENV: ""})
    check("空白 env 不算配置：默认阈值触发、来源默认",
          face["alerts"]["status"] == "triggered"
          and face["alerts"]["thresholds"]
          == {"worsened_steps": 1, "error_code_streak": 3}
          and face["alerts"]["threshold_source"]
          == "doctor 默认阈值", str(face["alerts"]))

    print("[G] overview 透传：dependencies_env 同包")
    life = base / "life"
    life.mkdir()
    ov = SV.swarm_overview(
        TopicStore(base / "topics"), life=life,
        a2a_push_path=base / "no-push.jsonl",
        session_db_path=base / "no-session.db",
        dependencies_env={
            "ORCA_CLI_COMMAND": "definitely-not-orca",
            "AGENT_STACK_DOCTOR_HISTORY_DIR": str(hist),
            W_ENV: "2"})
    alerts = ov["doctor_history"]["alerts"]
    check("overview env 阈值生效且契约过校验",
          ov["doctor_history"]["count"] == 2
          and alerts["status"] == "not_triggered"
          and alerts["thresholds"]["worsened_steps"] == 2
          and alerts["threshold_source"] == "env+doctor 默认阈值"
          and SV.validate_overview(ov) == [], str(alerts))
    ov = SV.swarm_overview(
        TopicStore(base / "topics"), life=life,
        a2a_push_path=base / "no-push.jsonl",
        session_db_path=base / "no-session.db",
        dependencies_env={
            "ORCA_CLI_COMMAND": "definitely-not-orca",
            "AGENT_STACK_DOCTOR_HISTORY_DIR": str(hist),
            W_ENV: "abc"})
    alerts = ov["doctor_history"]["alerts"]
    check("overview env 写错：告警未知、整页其余面照常",
          alerts["status"] == "unknown"
          and alerts["triggered"] is None
          and any(W_ENV in e for e in alerts["errors"])
          and ov["meta"]["failed_faces"] == []
          and SV.validate_overview(ov) == [], str(alerts))

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
