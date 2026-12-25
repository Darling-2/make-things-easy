#!/usr/bin/env python3
"""swarm doctor snapshot 历史存档（第五十六批）测试。

钉住：默认不写盘、显式 opt-in（--archive-dir / env）才存档、
--no-archive 压过 env、存档名 UTC 时间戳定序/0600/原子无
覆盖/内容为 snapshot 原文、轮转保留 N 份只删严格命名存档
（外来文件不碰）、keep 非法与坏契约不存档、--diff-latest
首次存基线/可比才存档/变差留痕/上一份坏 JSON 或不可比不
存档不埋坏证据、CLI 退出码（用法错 2、变差/坏存档 1）与
--json stdout 纯净（存档结果走 stderr）。全程临时目录 +
注入 env，不碰真账本与真配置。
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

        hist = tmp / "history"
        check("目录不存在 list_history 空且不建目录",
              SD.list_history(hist) == [] and not hist.exists())

        r = SD.archive_snapshot(base, hist, keep=20, now=_T0)
        check("存档成功且名带 UTC 时间戳",
              r["archived"] and r["name"]
              == "snapshot-20261225T020000.000000Z.json"
              and r["kept"] == 1 and r["errors"] == [], str(r))
        saved = json.loads((hist / r["name"]).read_text("utf-8"))
        check("存档内容为 snapshot 原文且过校验",
              saved == base and SD.validate_snapshot(saved) == [])
        if os.name == "posix":
            mode = stat.S_IMODE((hist / r["name"]).stat().st_mode)
            check("存档文件 0600", mode == 0o600, oct(mode))

        r2 = SD.archive_snapshot(base, hist, keep=20, now=_T0)
        check("同时间戳撞名换序号不覆盖",
              r2["archived"] and r2["name"].endswith("-0001.json")
              and len(SD.list_history(hist)) == 2, str(r2))

        # 轮转：keep=2 再存两份，只留最近两份，外来文件不碰
        (hist / "notes.txt").write_text("keep me", "utf-8")
        (hist / "snapshot-manual.json").write_text("{}", "utf-8")
        SD.archive_snapshot(base, hist, keep=2,
                            now=_T0 + timedelta(seconds=1))
        r4 = SD.archive_snapshot(base, hist, keep=2,
                                 now=_T0 + timedelta(seconds=2))
        names = [p.name for p in SD.list_history(hist)]
        check("轮转保留最近 2 份并报 pruned",
              len(names) == 2 and r4["kept"] == 2
              and len(r4["pruned"]) == 1
              and names[-1] == r4["name"], str(names))
        check("外来文件与非严格命名不删不计",
              (hist / "notes.txt").exists()
              and (hist / "snapshot-manual.json").exists())

        bad_keep = SD.archive_snapshot(base, tmp / "h2", keep=0)
        check("keep=0 明说错误不存档不建目录",
              not bad_keep["archived"] and bad_keep["errors"]
              and not (tmp / "h2").exists(), str(bad_keep))
        bad_snap = copy.deepcopy(base)
        del bad_snap["warnings"]
        r_bad = SD.archive_snapshot(bad_snap, tmp / "h3")
        check("坏契约 snapshot 不进历史",
              not r_bad["archived"] and "契约校验失败"
              in r_bad["errors"][0] and not (tmp / "h3").exists(),
              str(r_bad))

        # diff-latest：首次基线 → 同状态可比存档 → 变差留痕
        hist2 = tmp / "history2"
        first = SD.diff_latest(base, hist2, keep=5, now=_T0)
        check("diff-latest 首次无上一份明说并存基线",
              first["diff"] is None and first["history"]["first"]
              and first["history"]["archived"]
              and first["history"]["errors"] == [], str(first))
        second = SD.diff_latest(
            base, hist2, keep=5, now=_T0 + timedelta(seconds=10))
        check("diff-latest 同状态 unchanged 且存档",
              second["diff"]["summary"]["verdict"] == "unchanged"
              and second["history"]["archived"]
              and second["history"]["previous"]
              == first["history"]["name"], str(second["history"]))
        worse = copy.deepcopy(base)
        worse["level"] = "error"
        worse["warnings"] = list(worse["warnings"]) + [{
            "code": "history_test_error", "level": "error",
            "message": "测试变差", "remedy": "无"}]
        third = SD.diff_latest(
            worse, hist2, keep=5, now=_T0 + timedelta(seconds=20))
        check("diff-latest 变差 verdict=worsened 且照常存档留痕",
              third["diff"]["summary"]["verdict"] == "worsened"
              and third["history"]["archived"], str(third["history"]))

        # 上一份坏 JSON：不存档、不埋坏证据
        hist3 = tmp / "history3"
        hist3.mkdir()
        (hist3 / "snapshot-20261225T010000.000000Z.json").write_text(
            "{坏 json", "utf-8")
        corrupt = SD.diff_latest(base, hist3, keep=5, now=_T0)
        check("上一份坏 JSON 不存档明说",
              corrupt["diff"] is None
              and not corrupt["history"]["archived"]
              and corrupt["history"]["errors"]
              and len(SD.list_history(hist3)) == 1, str(corrupt))

        # 上一份 newer 不可比：不存档
        hist4 = tmp / "history4"
        hist4.mkdir()
        newer = copy.deepcopy(base)
        newer["schema_version"] = SD.SNAPSHOT_SCHEMA_VERSION + 1
        (hist4 / "snapshot-20261225T010000.000000Z.json").write_text(
            json.dumps(newer), "utf-8")
        incomp = SD.diff_latest(base, hist4, keep=5, now=_T0)
        check("上一份 newer 不可比不存档",
              incomp["diff"] is not None
              and not incomp["diff"]["comparable"]
              and not incomp["history"]["archived"]
              and len(SD.list_history(hist4)) == 1, str(incomp))

        # CLI：默认不写盘 / opt-in / env / --no-archive
        cli_hist = tmp / "cli-history"
        r = _run([], tmp)
        check("CLI 默认不建存档目录",
              r.returncode == 0 and not cli_hist.exists(), r.stderr)
        r = _run(["--archive-dir", str(cli_hist)], tmp)
        check("CLI --archive-dir 存档并明说",
              r.returncode == 0 and len(SD.list_history(cli_hist)) == 1
              and "历史存档：已存档" in r.stdout, r.stdout[-300:])
        r = _run([], tmp, {SD.HISTORY_DIR_ENV: str(cli_hist)})
        check("CLI env opt-in 存档",
              r.returncode == 0 and len(SD.list_history(cli_hist)) == 2,
              r.stderr)
        r = _run(["--no-archive"], tmp,
                 {SD.HISTORY_DIR_ENV: str(cli_hist)})
        check("CLI --no-archive 压过 env",
              r.returncode == 0 and len(SD.list_history(cli_hist)) == 2,
              r.stderr)
        r = _run(["--json", "--archive-dir", str(cli_hist)], tmp)
        try:
            payload = json.loads(r.stdout)
            json_ok = SD.validate_snapshot(payload) == []
        except ValueError:
            json_ok = False
        check("CLI --json stdout 纯 snapshot、存档结果走 stderr",
              r.returncode == 0 and json_ok
              and "历史存档：已存档" in r.stderr
              and len(SD.list_history(cli_hist)) == 3, r.stderr[-300:])

        # CLI diff-latest：首次基线、再次可比、用法错
        dl_hist = tmp / "dl-history"
        r = _run(["--diff-latest", "--archive-dir", str(dl_hist)], tmp)
        check("CLI diff-latest 首次存基线退出 0",
              r.returncode == 0 and "无上一份" in r.stdout
              and len(SD.list_history(dl_hist)) == 1, r.stdout[-300:])
        r = _run(["--diff-latest", "--archive-dir", str(dl_hist),
                  "--json"], tmp)
        try:
            payload = json.loads(r.stdout)
            dl_ok = (payload["comparable"]
                     and payload["history"]["archived"]
                     and payload["history"]["previous"])
        except (ValueError, KeyError, TypeError):
            dl_ok = False
        check("CLI diff-latest JSON 带 history 且存档",
              r.returncode == 0 and dl_ok
              and len(SD.list_history(dl_hist)) == 2, r.stdout[-300:])
        r = _run(["--diff-latest"], tmp)
        check("CLI diff-latest 无存档目录退出 2",
              r.returncode == 2 and "需要存档目录" in r.stderr,
              r.stderr)
        r = _run(["--archive-dir", str(dl_hist),
                  "--history-keep", "0"], tmp)
        check("CLI keep=0 退出 2 不存档",
              r.returncode == 2
              and len(SD.list_history(dl_hist)) == 2, r.stderr)
        r = _run(["--bogus"], tmp)
        check("CLI 未知参数退出 2", r.returncode == 2, r.stderr)
        r = _run(["--archive-dir"], tmp)
        check("CLI 缺参数值退出 2", r.returncode == 2, r.stderr)

        # CLI 上一份坏存档：退出 1 且不存档新一份
        (dl_hist / "snapshot-29990101T000000.000000Z.json").write_text(
            "{坏", "utf-8")
        before_count = len(SD.list_history(dl_hist))
        r = _run(["--diff-latest", "--archive-dir", str(dl_hist)], tmp)
        check("CLI 上一份坏存档退出 1 不存档",
              r.returncode == 1
              and len(SD.list_history(dl_hist)) == before_count
              and "历史存档错误" in r.stdout, r.stdout[-300:])

    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    return 1 if _bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
