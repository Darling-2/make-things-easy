#!/usr/bin/env python3
"""live-proof 一键证明脚本测试（真实证明线批次3-C）。

只测真脚本的缺条件 fail-closed 行为与参数解析（子进程真跑
scripts/live-proof.py）：缺 --yes-live/任务集/二进制/agent/
模型/bwrap 版本不足一律退出 2 逐项报缺且落 result.json，
不假跑、不假绿；用法错误退出 64 与条件不足分开。overlay 在
bwrap ≥0.10 的机器上真跑三断言应退出 0，<0.10/无 bwrap 应
退出 2 报版本不足/缺失——按本机实测版本分支断言，不测替身。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "live-proof.py"

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def _run(argv: list[str], env_extra: dict | None = None,
         timeout: int = 60) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    # 隔离本机真条件：coordinator 身份/magpie key 不许串进缺条件用例。
    for key in ("ORCA_TERMINAL_HANDLE", "ORCA_CLI_COMMAND", "MAGPIE_KEY"):
        env.pop(key, None)
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, str(SCRIPT), *argv], cwd=str(ROOT), env=env,
        capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=timeout)


def _result(evidence: Path) -> dict:
    path = evidence / "result.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def parser_checks() -> None:
    print("[A] 参数解析")
    proc = _run(["--help"])
    check("--help 退出 0 且列四子命令",
          proc.returncode == 0
          and all(word in proc.stdout
                  for word in ("pilot", "orca", "magpie", "overlay")),
          f"rc={proc.returncode}")
    proc = _run(["nope"])
    check("未知子命令退出 64（与条件不足 2 分开）",
          proc.returncode == 64, f"rc={proc.returncode}")
    proc = _run(["pilot", "--tasks", "abc"])
    check("参数类型错误退出 64", proc.returncode == 64,
          f"rc={proc.returncode}")


def missing_checks(tmp: Path) -> None:
    print("[B] 缺条件 fail-closed（逐项报缺、落证据、不假跑）")

    ev = tmp / "pilot-no-yes"
    proc = _run(["pilot", "--evidence-dir", str(ev)])
    res = _result(ev)
    check("pilot 无 --yes-live 退出 2 报缺",
          proc.returncode == 2 and res.get("exit_code") == 2
          and any("--yes-live" in m for m in res.get("missing") or []),
          f"rc={proc.returncode} {res.get('missing')}")
    check("pilot 未确认时不产生账本（没假跑）",
          not (ev / "pilot.jsonl").exists())

    ev = tmp / "pilot-no-task"
    proc = _run(["pilot", "--yes-live", "--task", "eval/no-such.json",
                 "--evidence-dir", str(ev)])
    res = _result(ev)
    check("pilot 任务集缺失退出 2 报缺",
          proc.returncode == 2
          and any("任务集不存在" in m for m in res.get("missing") or []),
          f"rc={proc.returncode} {res.get('missing')}")

    ev = tmp / "pilot-bad-cap"
    proc = _run(["pilot", "--yes-live", "--budget-tokens", "-5",
                 "--evidence-dir", str(ev)])
    res = _result(ev)
    check("pilot 帽上限非正退出 2 报缺",
          proc.returncode == 2
          and any("帽上限须为正数" in m for m in res.get("missing") or []),
          f"rc={proc.returncode} {res.get('missing')}")

    ev = tmp / "orca-missing"
    proc = _run(["orca", "--command", "/nonexistent/orca-xyz",
                 "--evidence-dir", str(ev)])
    res = _result(ev)
    missing = res.get("missing") or []
    check("orca 缺条件退出 2 且逐项报全",
          proc.returncode == 2 and len(missing) >= 5
          and any("二进制缺失" in m for m in missing)
          and any("--agent" in m for m in missing)
          and any("ORCA_TERMINAL_HANDLE" in m for m in missing)
          and any("--cwd" in m for m in missing)
          and any("--yes-live" in m for m in missing),
          f"rc={proc.returncode} {missing}")

    ev = tmp / "magpie-no-model"
    proc = _run(["magpie", "--yes-live", "--evidence-dir", str(ev)])
    res = _result(ev)
    check("magpie 无 --model 退出 2 报缺",
          proc.returncode == 2
          and any("--model" in m for m in res.get("missing") or []),
          f"rc={proc.returncode} {res.get('missing')}")

    ev = tmp / "magpie-auto-model"
    proc = _run(["magpie", "--yes-live", "--model", "auto:executor",
                 "--evidence-dir", str(ev)])
    res = _result(ev)
    check("magpie auto:* 路由伪模型拒绝退出 2",
          proc.returncode == 2
          and any("伪模型" in m for m in res.get("missing") or []),
          f"rc={proc.returncode} {res.get('missing')}")

    ev = tmp / "magpie-down"
    proc = _run(["magpie", "--yes-live", "--model", "some-model",
                 "--base-url", "http://127.0.0.1:1/v1",
                 "--evidence-dir", str(ev)])
    res = _result(ev)
    check("magpie 不可达探活不过退出 2（条件不足非证明失败）",
          proc.returncode == 2
          and any("探活不过" in m for m in res.get("missing") or [])
          and (res.get("checks") or {}).get("probe_ok") is False,
          f"rc={proc.returncode} {res.get('missing')}")

    ev = tmp / "overlay-no-bwrap"
    proc = _run(["overlay", "--bwrap-bin", "/nonexistent/bwrap",
                 "--evidence-dir", str(ev)])
    res = _result(ev)
    check("overlay bwrap 缺失退出 2 报缺",
          proc.returncode == 2
          and any("bwrap" in m for m in res.get("missing") or []),
          f"rc={proc.returncode} {res.get('missing')}")


def overlay_real_check(tmp: Path) -> None:
    print("[C] overlay 本机真跑（按实测 bwrap 版本分支断言）")
    ev = tmp / "overlay-real"
    proc = _run(["overlay", "--evidence-dir", str(ev)], timeout=120)
    res = _result(ev)
    checks = res.get("checks") or {}
    binary = shutil.which("bwrap")
    version = None
    if binary and sys.platform.startswith("linux"):
        out = subprocess.run([binary, "--version"], capture_output=True,
                             text=True, timeout=10).stdout
        m = re.search(r"(\d+)\.(\d+)", out)
        version = (int(m.group(1)), int(m.group(2))) if m else None
    if version is not None and version >= (0, 10):
        check("bwrap ≥0.10：三断言真跑通过退出 0",
              proc.returncode == 0
              and checks.get("inside_write_ok") is True
              and checks.get("host_not_persisted") is True
              and checks.get("secret_hidden") is True,
              f"rc={proc.returncode} {checks} {proc.stdout[-300:]}")
    else:
        missing = res.get("missing") or []
        check("bwrap <0.10/缺失/非 Linux：fail-closed 退出 2 明说",
              proc.returncode == 2 and bool(missing)
              and any(("版本不足" in m or "缺失" in m or "Linux" in m)
                      for m in missing),
              f"rc={proc.returncode} version={version} {missing}")


def verdict_checks() -> None:
    print("[D] magpie 结局判读纯函数（拆分后行为钉住）")
    import importlib.util
    spec = importlib.util.spec_from_file_location("live_proof_script",
                                                   SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    code, notes = mod._magpie_outcome(200, "OK", True, {"verdict": "ok"})
    check("200+有 429 尝试 → 通过",
          code == mod.EXIT_PASS and any("429" in n for n in notes))
    code, _ = mod._magpie_outcome(200, "OK", False, None)
    check("200 无 429 尝试 → 未触发（非通过）",
          code == mod.EXIT_INCONCLUSIVE)
    code, _ = mod._magpie_outcome(429, "", False, {"verdict": "busy"})
    check("429 冒泡且判 busy → 未触发（非通过）",
          code == mod.EXIT_INCONCLUSIVE)
    code, notes = mod._magpie_outcome(500, "", False, {"verdict": "gone"})
    check("500 失败 → 证明失败",
          code == mod.EXIT_FAILED and any("gone" in n for n in notes))
    ns = type("Args", (), {"yes_live": True, "model": "auto:x"})()
    _, missing = mod._magpie_missing_args(ns)
    check("auto:* 伪模型参数闸仍拒绝", any("伪模型" in m for m in missing))
    missing = mod._magpie_probe_missing(
        {"ok": False, "error": "refused"}, "http://x", "m")
    check("探活不过给出缺条件", any("探活不过" in m for m in missing))
    missing = mod._magpie_probe_missing(
        {"ok": True, "models": ["a", "b"]}, "http://x", "c")
    check("模型不在清单给出缺条件", any("清单" in m for m in missing))


def magpie_flow_checks(tmp: Path) -> None:
    print("[E] magpie 主流程编排（真模块属性打桩，不联网）")
    import importlib.util
    from unittest.mock import patch
    spec = importlib.util.spec_from_file_location("live_proof_script",
                                                   SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    from agent_stack.gateways.model import external_gateway as EG
    from agent_stack.gateways.model import magpie as M
    ns = type("Args", (), {})()
    ns.yes_live, ns.model, ns.base_url = True, "m1", ""
    ns.timeout, ns.json = 5.0, False

    def run(ev: Path, tries: list) -> tuple[int, dict]:
        ns.evidence_dir = str(ev)
        with patch.object(EG, "resolve",
                          return_value={"base_url": "http://x/v1"}), \
                patch.object(EG, "probe",
                             return_value={"ok": True, "models": ["m1"],
                                           "key_env": "K",
                                           "key_present": True}), \
                patch.object(M, "session_id", return_value="sid"), \
                patch.object(M, "credentials", return_value=(None, "k")), \
                patch.object(M, "route", return_value={
                    "ok": True, "route": {"tries": tries}}), \
                patch.object(M, "rests",
                             return_value={"ok": True, "count": 0,
                                           "rests": []}), \
                patch.object(M, "failure_verdict",
                             return_value={"verdict": "ok"}), \
                patch.object(mod, "_magpie_request",
                             return_value=(200, {"usage": {"total": 3}},
                                           "", "OK")):
            rc = mod.cmd_magpie(ns)
        return rc, json.loads((ev / "result.json").read_text(
            encoding="utf-8"))

    ev = tmp / "magpie-pass"
    rc, res = run(ev, [{"model": "a", "status": 429},
                       {"model": "b", "status": 200}])
    check("200+route 含 429 尝试 → 退出 0 通过",
          rc == 0 and res.get("exit_code") == 0
          and (res.get("checks") or {}).get("saw_429_try") is True
          and "failure_verdict" in (res.get("checks") or {}),
          f"rc={rc} {res}")
    ev = tmp / "magpie-no-429"
    rc, res = run(ev, [{"model": "b", "status": 200}])
    check("200 但无 429 尝试 → 退出 4 未触发（非通过）",
          rc == 4 and res.get("exit_code") == 4
          and "failure_verdict" not in (res.get("checks") or {}),
          f"rc={rc} {res}")


def main() -> int:
    parser_checks()
    verdict_checks()
    with tempfile.TemporaryDirectory() as raw_tmp:
        tmp = Path(raw_tmp)
        missing_checks(tmp)
        magpie_flow_checks(tmp)
        overlay_real_check(tmp)
    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    if _bad:
        print("失败：", "、".join(_bad))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
