#!/usr/bin/env python3
"""swarm doctor JSON 契约版本化（第五十三批）测试。

钉住：snapshot 顶层带整数 schema_version=1 且自校验全过、
同版本加法（未知新键）不破校验、删键/改类型/坏 level/坏
warnings 形状/不可序列化逐项被 validate_snapshot 抓（负向
证明闸真红）、无版本遗留形状默认报错而 allow_legacy 只查
核心键、高于支持版本明确拒读、schema_compatibility 四态、
render 头带 schema 口径、CLI --json 子进程真输出带版本且
过校验、main --json 校验失败 stderr 明说退出 1 不静默。
全程临时目录 + 注入 env，不碰真账本。
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import subprocess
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


def _env(tmp: Path, **extra) -> dict:
    return {"AGENT_STACK_TRIGGER_LEDGER": str(tmp / "trigger.jsonl"),
            "AGENT_STACK_A2A_PUSH_LEDGER": str(tmp / "push.jsonl"),
            "AGENT_STACK_LIFE_DIR": str(tmp / "life"),
            "HOME": str(tmp / "home"),
            "PATH": str(tmp / "empty-bin"), **extra}


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg_dir = tmp / "config"
        cfg_dir.mkdir()
        store = TopicStore(tmp / "topics")
        snap = SD.snapshot(store=store, env=_env(tmp),
                           config_dir=cfg_dir)

        check("schema_version 是当前整数版本",
              snap.get("schema_version") == SD.SNAPSHOT_SCHEMA_VERSION
              == 1 and isinstance(snap["schema_version"], int)
              and not isinstance(snap["schema_version"], bool),
              str(snap.get("schema_version")))
        check("真 snapshot 自校验全过",
              SD.validate_snapshot(snap) == [],
              str(SD.validate_snapshot(snap)))
        check("兼容判定 current",
              SD.schema_compatibility(snap)["status"] == "current")
        check("JSON 往返后仍过校验",
              SD.validate_snapshot(
                  json.loads(json.dumps(snap))) == [])
        check("render 头带 schema 版本",
              SD.render_text(snap).splitlines()[0].endswith(
                  "（schema v1）"),
              SD.render_text(snap).splitlines()[0])

        grown = copy.deepcopy(snap)
        grown["future_face"] = {"anything": 1}
        grown["ledger"]["future_key"] = True
        check("同版本加法未知键不破校验",
              SD.validate_snapshot(grown) == [],
              str(SD.validate_snapshot(grown)))

        def broken(mutate) -> list:
            bad = copy.deepcopy(snap)
            mutate(bad)
            return SD.validate_snapshot(bad)

        check("删面被抓",
              any("model_gateway" in e
                  for e in broken(lambda b: b.pop("model_gateway"))))
        check("改类型被抓",
              any("switches" in e for e in broken(
                  lambda b: b.__setitem__("switches", {}))))
        check("坏 level 被抓",
              any("level" in e for e in broken(
                  lambda b: b.__setitem__("level", "fine"))))
        check("坏 warnings 形状被抓",
              any("warnings[0]" in e for e in broken(
                  lambda b: b.__setitem__(
                      "warnings", [{"code": "x"}]))))
        check("坏 warnings level 被抓",
              any("warnings[0].level" in e for e in broken(
                  lambda b: b.__setitem__("warnings", [{
                      "code": "x", "level": "info",
                      "message": "m", "remedy": "r"}]))))
        check("performance.faces 坏被抓",
              any("performance.faces" in e for e in broken(
                  lambda b: b["performance"].__setitem__(
                      "faces", {}))))
        check("不可序列化被抓",
              any("不可序列化" in e for e in broken(
                  lambda b: b.__setitem__("future", {1, 2}))))
        check("非 dict 被抓",
              SD.validate_snapshot(["x"]) != []
              and SD.schema_compatibility(
                  ["x"])["status"] == "invalid")

        legacy = copy.deepcopy(snap)
        legacy.pop("schema_version")
        check("遗留形状默认报错",
              any("schema_version" in e
                  for e in SD.validate_snapshot(legacy)))
        check("allow_legacy 只查核心键可过",
              SD.validate_snapshot(legacy, allow_legacy=True) == [])
        check("兼容判定 legacy_unversioned",
              SD.schema_compatibility(
                  legacy)["status"] == "legacy_unversioned")
        check("render 遗留形状明说未版本化",
              "未版本化" in SD.render_text(legacy).splitlines()[0])

        newer = copy.deepcopy(snap)
        newer["schema_version"] = SD.SNAPSHOT_SCHEMA_VERSION + 1
        check("高于支持版本拒读",
              any("高于" in e for e in SD.validate_snapshot(newer))
              and SD.schema_compatibility(
                  newer)["status"] == "newer")
        for bad_version in (True, "1", 0, -1, 1.5):
            bad = copy.deepcopy(snap)
            bad["schema_version"] = bad_version
            check(f"坏 schema_version {bad_version!r} 被抓",
                  SD.validate_snapshot(bad) != []
                  and SD.schema_compatibility(
                      bad)["status"] == "invalid")

        # CLI --json 子进程真输出：带版本且过公开校验。
        env = {"PATH": os.environ.get("PATH", ""),
               "HOME": str(tmp), "USERPROFILE": str(tmp),
               "AGENT_STACK_TOPICS": str(tmp / "cli-topics"),
               "AGENT_STACK_TRIGGER_LEDGER":
                   str(tmp / "cli-trigger.jsonl"),
               "AGENT_STACK_A2A_PUSH_LEDGER":
                   str(tmp / "cli-push.jsonl"),
               "AGENT_STACK_LIFE_DIR": str(tmp / "cli-life")}
        r = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "swarm-doctor.py"),
             "--json"], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env,
            timeout=60)
        try:
            cli_snap = json.loads(r.stdout)
        except ValueError:
            cli_snap = {}
        check("CLI --json 输出带 schema_version 且过校验",
              r.returncode in (0, 1)
              and cli_snap.get("schema_version")
              == SD.SNAPSHOT_SCHEMA_VERSION
              and SD.validate_snapshot(cli_snap) == [],
              f"rc={r.returncode} err={r.stderr[:160]}")

        # main --json 自校验负向：坏契约 stderr 明说 + 退出 1，
        # stdout 仍给 JSON 供诊断，不静默当正常报告。
        orig_snapshot = SD.snapshot
        SD.snapshot = lambda: {"schema_version": 1, "level": "ok"}
        try:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                rc = SD.main(["--json"])
        finally:
            SD.snapshot = orig_snapshot
        check("main --json 校验失败退出 1 并明说",
              rc == 1 and "契约校验失败" in err.getvalue()
              and json.loads(out.getvalue())["level"] == "ok",
              f"rc={rc} err={err.getvalue()[:160]}")

    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    return 1 if _bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
