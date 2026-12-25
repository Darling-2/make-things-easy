#!/usr/bin/env python3
"""swarm doctor 趋势导出原子落文件（第六十一批）测试。

钉住：write_trend_export_file 同目录临时文件 0600 写满
fsync 后 link 到终名（内容与 render_trend_export 逐字
一致、无临时残留、报告只带文件名）、终名已存在绝不覆盖
（普通文件哨兵原样、目录、符号链接不跟随、断链也算
存在）、父目录不存在不创建、父路径是文件明确失败、
非法格式/非 dict/空路径在动文件系统前失败不留文件；
CLI --trend-export-file 须配 --trend 与 --trend-export
明示格式（不按后缀猜、缺值退出 2、与 --json 同用退出
2 且不落文件），落盘成功 stdout 空、确认与闸注走
stderr，落盘失败退出 1 且不回退打 stdout，坏存档/最新
error 时文件照常落退出仍 1。不碰真账本。
"""

from __future__ import annotations

import copy
import csv
import io
import json
import os
import stat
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


_T0 = datetime(2026, 12, 25, 2, 0, 0, tzinfo=timezone.utc)


def _snap(base: dict, level: str, warnings: list) -> dict:
    snap = copy.deepcopy(base)
    snap["level"] = level
    snap["warnings"] = [
        {"code": code, "level": lv, "message": f"{code} 发生了",
         "remedy": "修"} for code, lv in warnings]
    return snap


def main() -> int:
    check("导出落文件 API 进 __all__",
          "write_trend_export_file" in SD.__all__)
    check("薄入口放行 --trend-export-file",
          "--trend-export-file" in SCRIPT.read_text("utf-8"))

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

        out_dir = tmp / "out"
        out_dir.mkdir()
        target = out_dir / "trend.csv"
        r = SD.write_trend_export_file(trend, "csv", target)
        text = target.read_text("utf-8") if target.exists() else ""
        check("落文件成功：内容与 render 逐字一致",
              r["written"] is True and not r["errors"]
              and text == SD.render_trend_export(trend, "csv"),
              str(r))
        check("报告只带文件名/格式/行数/字节数",
              r["name"] == "trend.csv" and r["format"] == "csv"
              and r["rows"] == 3
              and r["bytes"] == len(text.encode("utf-8"))
              and str(out_dir) not in json.dumps(r), str(r))
        check("文件权限 0600",
              (os.name != "posix" or stat.S_IMODE(target.stat().st_mode) == 0o600),
              oct(stat.S_IMODE(target.stat().st_mode)))
        check("无临时文件残留",
              sorted(p.name for p in out_dir.iterdir())
              == ["trend.csv"])

        target2 = out_dir / "trend.jsonl"
        r = SD.write_trend_export_file(trend, "jsonl", target2)
        jrows = [json.loads(line) for line in
                 target2.read_text("utf-8").splitlines()]
        check("jsonl 落文件逐行 JSON、0600",
              r["written"] is True and len(jrows) == 3
              and jrows[0]["kind"] == "summary"
              and (os.name != "posix" or stat.S_IMODE(target2.stat().st_mode) == 0o600))

        # 不覆盖：哨兵原样
        sentinel = out_dir / "keep.csv"
        sentinel.write_text("哨兵\n", "utf-8")
        r = SD.write_trend_export_file(trend, "csv", sentinel)
        check("终名已存在明确失败、哨兵原样不覆盖",
              r["written"] is False
              and any("已存在，不覆盖" in e for e in r["errors"])
              and sentinel.read_text("utf-8") == "哨兵\n", str(r))
        r = SD.write_trend_export_file(trend, "csv", target)
        check("重复落同一终名失败、原导出不变",
              r["written"] is False
              and target.read_text("utf-8") == text)

        # 目录 / 符号链接 / 断链
        r = SD.write_trend_export_file(trend, "csv", out_dir)
        check("终名是目录明确失败",
              r["written"] is False and bool(r["errors"]))
        victim = out_dir / "victim.txt"
        victim.write_text("别碰我\n", "utf-8")
        link = out_dir / "link.csv"
        broken = out_dir / "broken.csv"
        try:
            link.symlink_to(victim)
            broken.symlink_to(out_dir / "不存在的目标")
        except OSError:
            print("  – 无建链权限，跳过符号链接/断链判定")
        else:
            r = SD.write_trend_export_file(trend, "csv", link)
            check("终名是符号链接不跟随、指向文件原样",
                  r["written"] is False
                  and victim.read_text("utf-8") == "别碰我\n"
                  and link.is_symlink())
            r = SD.write_trend_export_file(trend, "csv", broken)
            check("终名是断链也算已存在不覆盖",
                  r["written"] is False and broken.is_symlink()
                  and not (out_dir / "不存在的目标").exists())

        # 父目录口径
        missing_parent = tmp / "nope" / "trend.csv"
        r = SD.write_trend_export_file(trend, "csv",
                                       missing_parent)
        check("父目录不存在明确失败且不创建",
              r["written"] is False
              and any("父目录不存在" in e for e in r["errors"])
              and not (tmp / "nope").exists(), str(r))
        r = SD.write_trend_export_file(
            trend, "csv", sentinel / "trend.csv")
        check("父路径是文件明确失败",
              r["written"] is False and bool(r["errors"]))

        # 动文件系统前失败
        for label, bad_trend, fmt, path in (
                ("非法格式", trend, "xml", out_dir / "bad.xml"),
                ("非 dict trend", [1], "csv", out_dir / "bad.csv"),
                ("空路径", trend, "csv", "  ")):
            r = SD.write_trend_export_file(bad_trend, fmt, path)
            check(f"{label}失败不留文件",
                  r["written"] is False and bool(r["errors"])
                  and not (out_dir / "bad.xml").exists()
                  and not (out_dir / "bad.csv").exists(), str(r))
        check("失败路径无临时残留",
              not [p for p in out_dir.iterdir()
                   if p.name.endswith(".tmp")])

        # CLI 成功：stdout 空、确认走 stderr
        cli_target = out_dir / "cli.csv"
        r = _run(["--trend", "--archive-dir", str(good),
                  "--trend-export", "csv",
                  "--trend-export-file", str(cli_target)], tmp)
        crows = list(csv.DictReader(io.StringIO(
            cli_target.read_text("utf-8")))) \
            if cli_target.exists() else []
        check("CLI 落文件退出 0、stdout 空、确认与闸注 stderr",
              r.returncode == 0 and r.stdout == ""
              and "已原子落文件 cli.csv" in r.stderr
              and "趋势告警闸" in r.stderr
              and len(crows) == 3
              and crows[0]["direction"] == "improved",
              f"rc={r.returncode} out={r.stdout[:120]} "
              f"err={r.stderr[:200]}")
        check("CLI 落文件 0600",
              (os.name != "posix" or stat.S_IMODE(cli_target.stat().st_mode) == 0o600))

        # CLI 已存在：退出 1、不回退 stdout、哨兵原样
        r = _run(["--trend", "--archive-dir", str(good),
                  "--trend-export", "csv",
                  "--trend-export-file", str(sentinel)], tmp)
        check("CLI 终名已存在退出 1、stdout 不回退导出",
              r.returncode == 1 and r.stdout == ""
              and "已存在，不覆盖" in r.stderr
              and sentinel.read_text("utf-8") == "哨兵\n",
              f"rc={r.returncode} out={r.stdout[:120]}")

        # CLI 父目录缺失：退出 1、不创建、不回退
        r = _run(["--trend", "--archive-dir", str(good),
                  "--trend-export", "jsonl",
                  "--trend-export-file",
                  str(tmp / "nope2" / "t.jsonl")], tmp)
        check("CLI 父目录缺失退出 1 不创建不回退",
              r.returncode == 1 and r.stdout == ""
              and not (tmp / "nope2").exists())

        # CLI 坏档+最新 error：文件照常落、退出仍 1
        bad_hist = tmp / "bad-hist"
        SD.archive_snapshot(
            _snap(base, "error", [("code_e", "error")]),
            bad_hist, keep=50, now=_T0)
        (bad_hist / "snapshot-20261225T020005.000000Z.json") \
            .write_text("{坏 json", "utf-8")
        bad_target = out_dir / "bad.jsonl"
        r = _run(["--trend", "--archive-dir", str(bad_hist),
                  "--trend-export", "jsonl",
                  "--trend-export-file", str(bad_target)], tmp)
        check("CLI 坏档+最新 error 文件照常落退出 1",
              r.returncode == 1 and r.stdout == ""
              and bad_target.exists()
              and '"skipped"' in bad_target.read_text("utf-8"),
              f"rc={r.returncode}")

        # CLI 用法错
        no_fmt = out_dir / "no-fmt.csv"
        r = _run(["--trend", "--archive-dir", str(good),
                  "--trend-export-file", str(no_fmt)], tmp)
        check("CLI 缺 --trend-export 退出 2 不按后缀猜不落文件",
              r.returncode == 2 and "明示格式" in r.stderr
              and not no_fmt.exists())
        r = _run(["--trend-export-file", str(no_fmt),
                  "--archive-dir", str(good)], tmp)
        check("CLI 缺 --trend 退出 2",
              r.returncode == 2 and "须配 --trend" in r.stderr
              and not no_fmt.exists())
        r = _run(["--trend", "--archive-dir", str(good),
                  "--trend-export", "csv",
                  "--trend-export-file"], tmp)
        check("CLI --trend-export-file 缺值退出 2",
              r.returncode == 2)
        json_target = out_dir / "with-json.csv"
        r = _run(["--trend", "--archive-dir", str(good),
                  "--trend-export", "csv",
                  "--trend-export-file", str(json_target),
                  "--json"], tmp)
        check("CLI --json 同用退出 2 不落文件",
              r.returncode == 2 and not json_target.exists())
        r = _run(["--trend", "--archive-dir", str(good),
                  "--trend-export", "csv",
                  "--trend-export-file", "  "], tmp)
        check("CLI 空路径退出 2", r.returncode == 2)

    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    return 1 if _bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
