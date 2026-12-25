#!/usr/bin/env python3
"""swarm doctor CLI 参数面审计（第六十四批）测试。

钉住统一口径：参数表与 usage 单一事实源在模块
（CLI_BOOLEAN_FLAGS / CLI_VALUE_FLAGS / CLI_USAGE，薄入口
只引用不复制）；help/usage 覆盖全部参数；布尔开关重复
给出幂等（含 --diff 模式的 --json），带值参数重复给出
退出 2 不静默 last-wins；带值参数的下一项是已知参数词
判缺参数值，不把模式词当目录名劫持模式；--history-keep
显式给出却无存档目录退出 2 不静默忽略（env keep 无存档
仍不咨询）；trend 专属参数缺 --trend、自检专属参数配
--trend 明说模式不符；模块入口 main(["--help"]) 与薄
脚本同口径独立退出 0、同用其它参数退出 2；等号形与
`--` 终止符不支持、未知参数退出 2。全程子进程 + 临时
HOME，不碰真账本与真配置。
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT = ROOT / "scripts" / "swarm-doctor.py"
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_doctor as SD              # noqa: E402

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
                          cwd=tmp, timeout=60)


def main() -> int:
    script_text = SCRIPT.read_text(encoding="utf-8")
    help_doc = script_text.split('"""')[1]

    # ── 单一事实源：薄入口引用模块参数表/usage，不各存一份 ──
    check("薄入口引用模块参数表与 usage",
          "_USAGE = CLI_USAGE" in script_text
          and "_KNOWN = CLI_BOOLEAN_FLAGS + CLI_VALUE_FLAGS"
          in script_text
          and "args[i] in CLI_VALUE_FLAGS" in script_text)
    check("布尔/带值参数表不重叠且合计 15 个",
          not set(SD.CLI_BOOLEAN_FLAGS) & set(SD.CLI_VALUE_FLAGS)
          and len(SD.CLI_BOOLEAN_FLAGS)
          + len(SD.CLI_VALUE_FLAGS) == 15,
          f"{SD.CLI_BOOLEAN_FLAGS} {SD.CLI_VALUE_FLAGS}")
    usage_flags = set(re.findall(r"--[a-z][a-z-]*", SD.CLI_USAGE))
    check("usage 参数集 = 参数表 + --diff/--help",
          usage_flags == set(SD.CLI_BOOLEAN_FLAGS)
          | set(SD.CLI_VALUE_FLAGS) | {"--diff", "--help"},
          str(sorted(usage_flags)))
    check("help 说明覆盖全部参数与 -h",
          all(f in help_doc for f in SD.CLI_BOOLEAN_FLAGS
              + SD.CLI_VALUE_FLAGS + ("--diff", "--help", "-h")))

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        # ── help：独立退出 0，同用其它参数退出 2，两入口同口径 ──
        for flag in ("--help", "-h"):
            r = _run([flag], tmp)
            check(f"薄脚本 {flag} 独立退出 0 且带统一口径",
                  r.returncode == 0 and "重复给出" in r.stdout
                  and "缺参数值" in r.stdout,
                  f"rc={r.returncode}")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = SD.main([flag])
            check(f"模块 main({flag}) 独立退出 0 给 usage",
                  rc == 0 and SD.CLI_USAGE in out.getvalue())
        r = _run(["--json", "--help"], tmp)
        check("--help 同用其它参数退出 2",
              r.returncode == 2 and "用法" in r.stderr)
        with contextlib.redirect_stderr(io.StringIO()):
            rc = SD.main(["--json", "--help"])
        check("模块 main --help 同用其它参数退出 2", rc == 2)

        # ── 未知/等号形/终止符：退出 2 不静默 ──
        for args in (["--bogus"], ["--archive-dir=/tmp/x"],
                     ["--", "--json"], ["--trend", "--bogus"]):
            r = _run(args, tmp)
            check(f"未知形状 {args} 退出 2",
                  r.returncode == 2 and "用法" in r.stderr,
                  f"rc={r.returncode} err={r.stderr[:80]}")

        # ── 模式专属参数用错模式：明说模式不符 ──
        trend_only = [("--trend-limit", "5"), ("--trend-alert",),
                      ("--trend-alert-worsened", "2"),
                      ("--trend-alert-error-streak", "2"),
                      ("--trend-export", "csv"),
                      ("--trend-export-stdout",),
                      ("--trend-export-file", "x.csv"),
                      ("--trend-export-dir", "x"),
                      ("--trend-export-keep", "2")]
        for args in trend_only:
            r = _run(list(args), tmp)
            check(f"{args[0]} 缺 --trend 明说须配",
                  r.returncode == 2 and "须配 --trend" in r.stderr,
                  f"rc={r.returncode} err={r.stderr[:80]}")
        for args in (["--trend", "--no-archive"],
                     ["--trend", "--diff-latest"],
                     ["--trend", "--history-keep", "5"]):
            r = _run(args, tmp)
            check(f"{args[1]} 配 --trend 明说自检专属",
                  r.returncode == 2 and "自检模式参数" in r.stderr,
                  f"rc={r.returncode} err={r.stderr[:80]}")

        # ── 带值参数重复：退出 2，不静默 last-wins ──
        r = _run(["--archive-dir", str(tmp / "a"),
                  "--archive-dir", str(tmp / "b")], tmp)
        check("--archive-dir 重复退出 2 且两目录都不建",
              r.returncode == 2 and "重复给出" in r.stderr
              and not (tmp / "a").exists()
              and not (tmp / "b").exists(),
              f"rc={r.returncode} err={r.stderr[:80]}")
        for args in (["--archive-dir", str(tmp / "a"),
                      "--history-keep", "2", "--history-keep", "3"],
                     ["--trend", "--archive-dir", str(tmp / "a"),
                      "--trend-limit", "1", "--trend-limit", "2"],
                     ["--trend", "--archive-dir", str(tmp / "a"),
                      "--trend-export", "csv",
                      "--trend-export", "jsonl"]):
            r = _run(args, tmp)
            check(f"带值参数重复 {args[-2]} 退出 2",
                  r.returncode == 2 and "重复给出" in r.stderr,
                  f"rc={r.returncode} err={r.stderr[:80]}")

        # ── 布尔开关重复幂等（含 diff 模式 --json） ──
        r = _run(["--json", "--json"], tmp)
        check("--json 重复幂等退出 0", r.returncode == 0,
              f"rc={r.returncode}")
        snap_file = tmp / "snap.json"
        snap_file.write_text(r.stdout, encoding="utf-8")
        r = _run(["--diff", str(snap_file), str(snap_file),
                  "--json", "--json"], tmp)
        check("--diff 重复 --json 幂等退出 0",
              r.returncode == 0 and '"verdict"' in r.stdout,
              f"rc={r.returncode} err={r.stderr[:80]}")
        r = _run(["--trend", "--trend",
                  "--archive-dir", str(tmp / "empty")], tmp)
        check("--trend 重复幂等（无存档退出 1 非用法错）",
              r.returncode == 1 and "0 份可用" in r.stdout,
              f"rc={r.returncode} out={r.stdout[:80]}")

        # ── 值位是已知参数词：判缺参数值，不劫持模式 ──
        for args in (["--archive-dir", "--trend"],
                     ["--archive-dir", "--json"],
                     ["--trend", "--archive-dir", "--json"],
                     ["--trend", "--trend-export-file",
                      "--trend-export"]):
            r = _run(args, tmp)
            check(f"值位参数词 {args} 判缺参数值退出 2",
                  r.returncode == 2 and "缺参数值" in r.stderr
                  and "不是值" in r.stderr,
                  f"rc={r.returncode} err={r.stderr[:100]}")
        for args in (["--archive-dir"],
                     ["--trend", "--trend-limit"]):
            r = _run(args, tmp)
            check(f"末尾缺值 {args} 退出 2",
                  r.returncode == 2 and "缺参数值" in r.stderr)

        # ── --history-keep 无存档目的地：显式给报错，env 不咨询 ──
        for args in (["--history-keep", "5"],
                     ["--no-archive", "--history-keep", "5"]):
            r = _run(args, tmp)
            check(f"{args} 无存档 keep 退出 2 不静默",
                  r.returncode == 2
                  and "--history-keep 须配存档目录" in r.stderr,
                  f"rc={r.returncode} err={r.stderr[:80]}")
        hist = tmp / "hist"
        r = _run(["--history-keep", "5"], tmp,
                 {"AGENT_STACK_DOCTOR_HISTORY_DIR": str(hist)})
        check("keep 配 env 存档目录照常存档",
              r.returncode == 0
              and len(list(hist.glob("snapshot-*.json"))) == 1,
              f"rc={r.returncode} err={r.stderr[:80]}")
        r = _run([], tmp,
                 {"AGENT_STACK_DOCTOR_HISTORY_KEEP": "bogus"})
        check("env keep 非法但无存档不咨询、照常自检",
              r.returncode == 0, f"rc={r.returncode}")
        r = _run(["--archive-dir", str(tmp / "a2")], tmp,
                 {"AGENT_STACK_DOCTOR_HISTORY_KEEP": "bogus"})
        check("env keep 非法且真存档退出 2",
              r.returncode == 2
              and "AGENT_STACK_DOCTOR_HISTORY_KEEP" in r.stderr,
              f"rc={r.returncode} err={r.stderr[:80]}")

    print(f"\n通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项：" + ", ".join(_bad))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
