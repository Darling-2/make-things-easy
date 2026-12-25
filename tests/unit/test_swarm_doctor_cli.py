#!/usr/bin/env python3
"""swarm doctor 命令面薄入口测试（scripts/swarm-doctor.py）。

钉住：bin/agent-stack 在冻结区不接 --swarm，薄脚本转调
apps.swarm_doctor.main；文本/JSON 两形态、--help、未知参数
退出 2 不静默、level=error 退出 1。全程子进程 + 临时
AGENT_STACK_TOPICS + 干净 env，不碰真账本与真配置开关。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT = ROOT / "scripts" / "swarm-doctor.py"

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
                          timeout=60)


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        r = _run([], tmp)
        check("文本报告退出 0", r.returncode == 0, r.stderr)
        check("文本报告含四面标题",
              all(s in r.stdout for s in
                  ("swarm doctor:", "开关:", "配置:", "可选依赖:",
                   "账本隔离:")), r.stdout[:200])

        r = _run(["--json"], tmp)
        check("JSON 报告退出 0", r.returncode == 0, r.stderr)
        try:
            snap = json.loads(r.stdout)
        except ValueError:
            snap = {}
        check("JSON 含四面与 level",
              all(k in snap for k in ("level", "switches", "configs",
                                      "dependencies", "ledger",
                                      "warnings")), str(list(snap)))

        r = _run(["--help"], tmp)
        check("--help 退出 0 且说明冻结区取舍",
              r.returncode == 0 and "冻结区" in r.stdout, r.stdout[:200])

        r = _run(["--swarm"], tmp)
        check("未知参数退出 2 不静默",
              r.returncode == 2 and "用法" in r.stderr,
              f"rc={r.returncode} err={r.stderr[:120]}")

        bad_cfg = tmp / "triggers.json"
        bad_cfg.write_text("{坏 json", encoding="utf-8")
        r = _run(["--json"], tmp,
                 {"AGENT_STACK_TRIGGERS_CONFIG": str(bad_cfg)})
        snap = json.loads(r.stdout) if r.stdout.strip() else {}
        check("坏配置 level=error 退出 1",
              r.returncode == 1 and snap.get("level") == "error",
              f"rc={r.returncode} level={snap.get('level')}")

        check("只读不落文件", not (tmp / "topics").exists())

    print(f"\n通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项：" + ", ".join(_bad))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
