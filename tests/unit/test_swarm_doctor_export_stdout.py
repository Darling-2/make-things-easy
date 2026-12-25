#!/usr/bin/env python3
"""swarm doctor 趋势导出显式 stdout 开关（第六十三批）测试。

钉住：--trend-export-stdout 须配 --trend 与 --trend-export
csv|jsonl 明示格式；压过 env AGENT_STACK_DOCTOR_EXPORT_DIR
轮转目录（不建目录、不落文件、不轮转删已有导出、env keep
非法也不咨询，stderr 明说压过口径不污染导出流）；与显式
落盘目的地 --trend-export-file/--trend-export-dir、只对
轮转有意义的 --trend-export-keep、以及 --json 同用都是
用法错退出 2 不导出；无 env 目录时与默认 stdout 导出同
口径，坏存档/最新 error/告警闸触发退出码不变（导出照发
stdout）。不碰真账本。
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


def _snap(base: dict, level: str, warnings: list) -> dict:
    snap = copy.deepcopy(base)
    snap["level"] = level
    snap["warnings"] = [
        {"code": code, "level": lv, "message": f"{code} 发生了",
         "remedy": "修"} for code, lv in warnings]
    return snap


def main() -> int:
    script_text = SCRIPT.read_text("utf-8")
    check("薄入口放行 --trend-export-stdout 且 --help 明说",
          "--trend-export-stdout" in script_text
          and "压过 env 轮转目录" in script_text)
    r = _run(["--help"], Path(tempfile.gettempdir()))
    check("--help 含显式 stdout 冲突口径",
          r.returncode == 0
          and "--trend-export-stdout" in r.stdout
          and "--trend-export-keep/--json" in r.stdout)

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg_dir = tmp / "config"
        cfg_dir.mkdir()
        store = TopicStore(tmp / "topics")
        base = SD.snapshot(store=store, env=_env(tmp),
                           config_dir=cfg_dir)
        good = tmp / "good"
        SD.archive_snapshot(
            _snap(base, "warn", [("code_x", "warn")]),
            good, keep=50, now=_T0)
        SD.archive_snapshot(
            _snap(base, "ok", []),
            good, keep=50, now=_T0 + timedelta(seconds=10))
        trend = SD.history_trend(good)
        base_args = ["--trend", "--archive-dir", str(good)]

        # env 轮转目录在场：显式 stdout 压过，不建目录
        env_dir = tmp / "env-exports"
        envs = {SD.EXPORT_DIR_ENV: str(env_dir),
                SD.EXPORT_KEEP_ENV: "5"}
        r = _run([*base_args, "--trend-export", "csv",
                  "--trend-export-stdout"], tmp, envs)
        check("env 目录在场显式 stdout 打导出退出 0",
              r.returncode == 0
              and r.stdout == SD.render_trend_export(trend, "csv"),
              f"rc={r.returncode} err={r.stderr[:200]}")
        check("压过 env 不建轮转目录、stderr 明说不污染流",
              not env_dir.exists()
              and "压过 env" in r.stderr
              and SD.EXPORT_DIR_ENV in r.stderr
              and "不建目录、不落文件、不轮转" in r.stderr,
              r.stderr[:200])

        # env 目录已有导出：不落新文件、不轮转删旧文件
        env_dir.mkdir()
        old = env_dir / ("trend-export-20261220T000000."
                         "000000Z-0000.jsonl")
        old.write_text("旧导出哨兵\n", "utf-8")
        r = _run([*base_args, "--trend-export-stdout",
                  "--trend-export", "jsonl"], tmp,
                 {SD.EXPORT_DIR_ENV: str(env_dir),
                  SD.EXPORT_KEEP_ENV: "1"})
        rows = [json.loads(line)
                for line in r.stdout.splitlines() if line]
        check("已有 env 导出原样、stdout jsonl 照发",
              r.returncode == 0 and len(rows) == 3
              and rows[0]["kind"] == "summary"
              and old.read_text("utf-8") == "旧导出哨兵\n"
              and sorted(p.name for p in env_dir.iterdir())
              == [old.name],
              f"rc={r.returncode} err={r.stderr[:200]}")

        # env keep 非法：stdout 压过轮转即不咨询 keep
        env_dir2 = tmp / "env-exports2"
        r = _run([*base_args, "--trend-export", "csv",
                  "--trend-export-stdout"], tmp,
                 {SD.EXPORT_DIR_ENV: str(env_dir2),
                  SD.EXPORT_KEEP_ENV: "0"})
        check("env keep 非法被 stdout 压过不报错不建目录",
              r.returncode == 0 and r.stdout.startswith(
                  "export_schema_version,kind,")
              and not env_dir2.exists(),
              f"rc={r.returncode} err={r.stderr[:200]}")

        # 无 env：与默认 stdout 同口径，无压过注；重复开关幂等
        r = _run([*base_args, "--trend-export", "csv",
                  "--trend-export-stdout",
                  "--trend-export-stdout"], tmp)
        check("无 env 显式 stdout 同默认口径、重复开关幂等",
              r.returncode == 0
              and r.stdout == SD.render_trend_export(trend, "csv")
              and "压过 env" not in r.stderr,
              f"rc={r.returncode} err={r.stderr[:200]}")

        # 冲突口径：全部退出 2、stdout 空、不落盘不建目录
        conflicts = (
            ("与单文件冲突",
             [*base_args, "--trend-export", "csv",
              "--trend-export-stdout",
              "--trend-export-file", str(tmp / "c.csv")], None),
            ("与 flag 轮转目录冲突",
             [*base_args, "--trend-export", "csv",
              "--trend-export-stdout",
              "--trend-export-dir", str(tmp / "c-dir")], None),
            ("与 keep 冲突",
             [*base_args, "--trend-export", "csv",
              "--trend-export-stdout",
              "--trend-export-keep", "2"],
             {SD.EXPORT_DIR_ENV: str(tmp / "c-env")}),
            ("与 --json 冲突",
             [*base_args, "--trend-export", "csv",
              "--trend-export-stdout", "--json"], None),
            ("缺格式不猜",
             [*base_args, "--trend-export-stdout"], None),
            ("缺 --trend",
             ["--trend-export", "csv",
              "--trend-export-stdout"], None),
            ("只有开关",
             ["--trend-export-stdout"], None),
        )
        for label, args, extra in conflicts:
            r = _run(args, tmp, extra)
            check(f"CLI {label}退出 2 不导出",
                  r.returncode == 2 and r.stdout == ""
                  and "--trend-export-stdout" in r.stderr,
                  f"rc={r.returncode} err={r.stderr[:160]}")
        check("冲突全程不落盘不建目录",
              not (tmp / "c.csv").exists()
              and not (tmp / "c-dir").exists()
              and not (tmp / "c-env").exists())

        # 坏档+最新 error：stdout 照发、退出仍 1、env 不触发
        bad_hist = tmp / "bad-hist"
        SD.archive_snapshot(
            _snap(base, "error", [("code_e", "error")]),
            bad_hist, keep=50, now=_T0)
        (bad_hist / "snapshot-20261225T020005.000000Z.json") \
            .write_text("{坏 json", "utf-8")
        bad_env_dir = tmp / "bad-env-exports"
        r = _run(["--trend", "--archive-dir", str(bad_hist),
                  "--trend-export", "jsonl",
                  "--trend-export-stdout"], tmp,
                 {SD.EXPORT_DIR_ENV: str(bad_env_dir)})
        check("坏档+最新 error stdout 照发退出 1 不轮转",
              r.returncode == 1 and '"skipped"' in r.stdout
              and not bad_env_dir.exists(),
              f"rc={r.returncode} err={r.stderr[:200]}")

        # 告警闸触发：stdout 照发、退出 1、env 不触发
        alert_hist = tmp / "alert-hist"
        SD.archive_snapshot(
            _snap(base, "ok", []),
            alert_hist, keep=50, now=_T0)
        SD.archive_snapshot(
            _snap(base, "warn", [("code_x", "warn")]),
            alert_hist, keep=50,
            now=_T0 + timedelta(seconds=10))
        alert_env_dir = tmp / "alert-env-exports"
        r = _run(["--trend", "--archive-dir", str(alert_hist),
                  "--trend-alert",
                  "--trend-export", "csv",
                  "--trend-export-stdout"], tmp,
                 {SD.EXPORT_DIR_ENV: str(alert_env_dir)})
        check("告警闸触发 stdout 照发退出 1 不轮转",
              r.returncode == 1
              and r.stdout.startswith("export_schema_version,kind,")
              and "触发，退出 1" in r.stderr
              and not alert_env_dir.exists(),
              f"rc={r.returncode} err={r.stderr[:200]}")

    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    return 1 if _bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
