#!/usr/bin/env python3
"""swarm doctor 趋势导出周期轮转（第六十二批）测试。

钉住：rotate_trend_export 目录 opt-in 才创建、文件名
trend-export-<UTC时间戳>-<序号>.<fmt> 恒带序号保文件名
时间序、同名（含外来文件/符号链接占名）换序号永不覆盖、
落盘走原子写（内容与 render 逐字一致、0600、无临时
残留、报告只带文件名）；写成功后保留最近 keep 份，只删
同格式严格命名导出（外来文件/另一格式/符号链接永不删，
csv/jsonl 各留 keep 份）；keep 非法/格式非法/非 dict/
空目录在动文件系统前失败不建目录，目录是文件明确失败；
CLI --trend-export-dir/--trend-export-keep 须配 --trend 与
--trend-export、flag 目录与单文件冲突退出 2、env 目录配
格式触发轮转而显式单文件压过 env、env keep 非法退出 2
不落盘，落盘成功 stdout 空确认走 stderr，坏档/最新
error 时文件照常落退出仍 1。不碰真账本。
"""

from __future__ import annotations

import copy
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
    check("轮转 API 与 env 常量进 __all__",
          {"rotate_trend_export", "list_trend_exports",
           "EXPORT_DIR_ENV", "EXPORT_KEEP_ENV",
           "EXPORT_KEEP_DEFAULT"} <= set(SD.__all__)
          and SD.EXPORT_KEEP_DEFAULT == 20)
    script_text = SCRIPT.read_text("utf-8")
    check("薄入口放行 --trend-export-dir/--trend-export-keep",
          "--trend-export-dir" in script_text
          and "--trend-export-keep" in script_text)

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

        # opt-in 目录：不存在才创建（嵌套），命名带时间戳+序号
        out_dir = tmp / "exports" / "nested"
        r = SD.rotate_trend_export(trend, "csv", out_dir, now=_T0)
        name0 = "trend-export-20261225T020000.000000Z-0000.csv"
        target = out_dir / name0
        text = target.read_text("utf-8") if target.exists() else ""
        check("轮转落盘：建 opt-in 目录、命名/内容/0600",
              r["written"] is True and not r["errors"]
              and r["name"] == name0
              and text == SD.render_trend_export(trend, "csv")
              and (os.name != "posix" or stat.S_IMODE(target.stat().st_mode) == 0o600),
              str(r))
        check("报告只带文件名/保留计数、不带完整路径",
              r["kept"] == 1 and r["keep"] == 20
              and r["pruned"] == [] and r["rows"] == 3
              and str(out_dir) not in json.dumps(r), str(r))
        check("无临时文件残留",
              sorted(p.name for p in out_dir.iterdir()) == [name0])

        # 同时间戳再导：换序号不覆盖，文件名序即时间序
        r = SD.rotate_trend_export(trend, "csv", out_dir, now=_T0)
        check("同时间戳换序号永不覆盖",
              r["written"] is True
              and r["name"].endswith("-0001.csv")
              and target.read_text("utf-8") == text, str(r))
        check("list_trend_exports 按名定序",
              [p.name for p in SD.list_trend_exports(out_dir, "csv")]
              == [name0, r["name"]])

        # keep 轮转：只删同格式严格命名最旧，外来/异格式/链接不动
        rot = tmp / "rot"
        rot.mkdir()
        old_csv = []
        for i in range(3):
            p = rot / (f"trend-export-2026122{i}T000000."
                       f"000000Z-0000.csv")
            p.write_text(f"旧导出{i}\n", "utf-8")
            old_csv.append(p)
        old_jsonl = rot / ("trend-export-20261220T000000."
                           "000000Z-0000.jsonl")
        old_jsonl.write_text("旧 jsonl\n", "utf-8")
        foreign = rot / "notes.csv"
        foreign.write_text("外来\n", "utf-8")
        victim = rot / "victim.txt"
        victim.write_text("别碰我\n", "utf-8")
        link = rot / ("trend-export-20261219T000000."
                      "000000Z-0000.csv")
        try:
            link.symlink_to(victim)
        except OSError:
            link.write_text("占位\n", "utf-8")
        r = SD.rotate_trend_export(trend, "csv", rot, keep=2,
                                   now=_T0)
        remaining = sorted(p.name for p in rot.iterdir())
        # 3 旧 + 1 新 keep=2 应删最旧 2 份
        check("keep=2 只留最近两份同格式严格命名",
              r["written"] is True and r["kept"] == 2
              and r["pruned"] == [old_csv[0].name,
                                  old_csv[1].name]
              and [p.name for p in
                   SD.list_trend_exports(rot, "csv")]
              == [old_csv[2].name, r["name"]], str(r))
        check("轮转删最旧两份、留第三份与新份",
              not old_csv[0].exists() and not old_csv[1].exists()
              and old_csv[2].exists()
              and (rot / r["name"]).exists(), str(remaining))
        check("外来文件/另一格式/符号链接永不删",
              foreign.read_text("utf-8") == "外来\n"
              and old_jsonl.read_text("utf-8") == "旧 jsonl\n"
              and (link.is_symlink()
                   or link.read_text("utf-8") == "占位\n")
              and victim.read_text("utf-8") == "别碰我\n")
        check("list 按格式分开、链接不算导出",
              [p.name for p in SD.list_trend_exports(rot, "jsonl")]
              == [old_jsonl.name]
              and link.name not in
              [p.name for p in SD.list_trend_exports(rot)])

        # jsonl 独立保留：导 jsonl 不挤 csv
        rj = SD.rotate_trend_export(trend, "jsonl", rot, keep=1,
                                    now=_T0)
        check("jsonl keep=1 只删旧 jsonl、csv 不动",
              rj["written"] is True and rj["kept"] == 1
              and rj["pruned"] == [old_jsonl.name]
              and old_csv[2].exists()
              and len(SD.list_trend_exports(rot, "csv")) == 2,
              str(rj))

        # 占名换序号：seq0 被外来文件/链接占住也不覆盖
        occ = tmp / "occ"
        occ.mkdir()
        squatter = occ / name0
        squatter.write_text("占名哨兵\n", "utf-8")
        r = SD.rotate_trend_export(trend, "csv", occ, now=_T0)
        check("序号名被占换下一序号、哨兵原样",
              r["written"] is True
              and r["name"].endswith("-0001.csv")
              and squatter.read_text("utf-8") == "占名哨兵\n",
              str(r))

        # 动文件系统前失败：不建目录
        for label, args in (
                ("keep=0", (trend, "csv", tmp / "no1", 0)),
                ("keep 非整数", (trend, "csv", tmp / "no2", "x")),
                ("非法格式", (trend, "xml", tmp / "no3", 20)),
                ("非 dict trend", ([1], "csv", tmp / "no4", 20)),
                ("空目录", (trend, "csv", "  ", 20))):
            r = SD.rotate_trend_export(*args)
            check(f"{label}失败不建目录不落盘",
                  r["written"] is False and bool(r["errors"])
                  and not any((tmp / f"no{i}").exists()
                              for i in range(1, 5)), str(r))
        r = SD.rotate_trend_export(trend, "csv", foreign)
        check("导出目录是文件明确失败",
              r["written"] is False and bool(r["errors"])
              and foreign.read_text("utf-8") == "外来\n", str(r))
        check("list 不存在目录返回空、非法格式抛错",
              SD.list_trend_exports(tmp / "missing") == []
              and _raises(lambda: SD.list_trend_exports(
                  tmp, "xml")))

        # CLI flag 目录 + keep
        cli_dir = tmp / "cli-exports"
        r = _run(["--trend", "--archive-dir", str(good),
                  "--trend-export", "csv",
                  "--trend-export-dir", str(cli_dir),
                  "--trend-export-keep", "1"], tmp)
        files = sorted(p.name for p in cli_dir.iterdir()) \
            if cli_dir.exists() else []
        check("CLI 轮转退出 0、stdout 空、确认走 stderr",
              r.returncode == 0 and r.stdout == ""
              and "已轮转落文件" in r.stderr
              and "保留 1/1 份" in r.stderr
              and len(files) == 1
              and files[0].startswith("trend-export-")
              and files[0].endswith(".csv"),
              f"rc={r.returncode} err={r.stderr[:200]}")
        r = _run(["--trend", "--archive-dir", str(good),
                  "--trend-export", "csv",
                  "--trend-export-dir", str(cli_dir),
                  "--trend-export-keep", "1"], tmp)
        files2 = sorted(p.name for p in cli_dir.iterdir())
        check("CLI 再导 keep=1 轮转删上一份",
              r.returncode == 0 and len(files2) == 1
              and files2 != files
              and "轮转删 1 份" in r.stderr,
              f"rc={r.returncode} err={r.stderr[:200]}")

        # CLI env 目录/keep 触发；无格式不劫持；单文件压过 env
        env_dir = tmp / "env-exports"
        envs = {SD.EXPORT_DIR_ENV: str(env_dir),
                SD.EXPORT_KEEP_ENV: "5"}
        r = _run(["--trend", "--archive-dir", str(good)], tmp, envs)
        check("env 目录无 --trend-export 不触发不建目录",
              r.returncode == 0 and not env_dir.exists(),
              f"rc={r.returncode}")
        r = _run(["--trend", "--archive-dir", str(good),
                  "--trend-export", "jsonl"], tmp, envs)
        check("env 目录配格式触发轮转、env keep 生效",
              r.returncode == 0 and r.stdout == ""
              and "保留 1/5 份" in r.stderr
              and len(list(env_dir.iterdir())) == 1,
              f"rc={r.returncode} err={r.stderr[:200]}")
        single = tmp / "single.csv"
        env_dir2 = tmp / "env-exports2"
        r = _run(["--trend", "--archive-dir", str(good),
                  "--trend-export", "csv",
                  "--trend-export-file", str(single)], tmp,
                 {SD.EXPORT_DIR_ENV: str(env_dir2)})
        check("显式单文件压过 env 目录",
              r.returncode == 0 and single.exists()
              and not env_dir2.exists(),
              f"rc={r.returncode} err={r.stderr[:200]}")
        r = _run(["--trend", "--archive-dir", str(good),
                  "--trend-export", "csv"], tmp,
                 {SD.EXPORT_DIR_ENV: str(tmp / "env-bad"),
                  SD.EXPORT_KEEP_ENV: "0"})
        check("env keep 非法退出 2 不落盘",
              r.returncode == 2
              and not (tmp / "env-bad").exists(),
              f"rc={r.returncode} err={r.stderr[:200]}")

        # CLI 用法错
        for label, args in (
                ("flag 目录与单文件冲突",
                 ["--trend", "--archive-dir", str(good),
                  "--trend-export", "csv",
                  "--trend-export-dir", str(tmp / "c1"),
                  "--trend-export-file", str(tmp / "c1.csv")]),
                ("keep 无目录",
                 ["--trend", "--archive-dir", str(good),
                  "--trend-export", "csv",
                  "--trend-export-keep", "2"]),
                ("keep 非法",
                 ["--trend", "--archive-dir", str(good),
                  "--trend-export", "csv",
                  "--trend-export-dir", str(tmp / "c2"),
                  "--trend-export-keep", "0"]),
                ("目录缺格式",
                 ["--trend", "--archive-dir", str(good),
                  "--trend-export-dir", str(tmp / "c3")]),
                ("缺 --trend",
                 ["--trend-export", "csv",
                  "--trend-export-dir", str(tmp / "c4")]),
                ("目录空路径",
                 ["--trend", "--archive-dir", str(good),
                  "--trend-export", "csv",
                  "--trend-export-dir", "  "])):
            r = _run(args, tmp)
            check(f"CLI {label}退出 2 不落盘",
                  r.returncode == 2
                  and not any((tmp / f"c{i}").exists()
                              for i in range(1, 5)),
                  f"rc={r.returncode} err={r.stderr[:160]}")

        # CLI 坏档+最新 error：轮转文件照常落、退出仍 1
        bad_hist = tmp / "bad-hist"
        SD.archive_snapshot(
            _snap(base, "error", [("code_e", "error")]),
            bad_hist, keep=50, now=_T0)
        (bad_hist / "snapshot-20261225T020005.000000Z.json") \
            .write_text("{坏 json", "utf-8")
        bad_dir = tmp / "bad-exports"
        r = _run(["--trend", "--archive-dir", str(bad_hist),
                  "--trend-export", "jsonl",
                  "--trend-export-dir", str(bad_dir)], tmp)
        landed = list(bad_dir.iterdir()) if bad_dir.exists() else []
        check("CLI 坏档+最新 error 轮转照常落退出 1",
              r.returncode == 1 and r.stdout == ""
              and len(landed) == 1
              and '"skipped"' in landed[0].read_text("utf-8"),
              f"rc={r.returncode} err={r.stderr[:200]}")

    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    return 1 if _bad else 0


def _raises(fn) -> bool:
    try:
        fn()
    except ValueError:
        return True
    return False


if __name__ == "__main__":
    raise SystemExit(main())
