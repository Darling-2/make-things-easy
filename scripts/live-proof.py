#!/usr/bin/env python3
"""live-proof —— 需用户设备/密钥的四件真实证明，一键入口（批次3-C）。

四件都是「本机/CI 证明不了、必须在用户真机真账号上跑」的未证明项。
本脚本只做三件事：跑前逐项查前置条件（缺什么逐项报）、调用既有
真面（eval_paper pilot CLI / OrcaDriver / magpie 供给面 /
wrap_overlay_session）、跑后按判读标准机械判定并落证据。判读
标准全文见 docs/LIVE_PROOF_RUNBOOK_ZH.md。

    python3 scripts/live-proof.py pilot   --yes-live [--tasks 2] [帽参数]
    python3 scripts/live-proof.py orca    --yes-live --agent codex --cwd <Orca项目目录>
    python3 scripts/live-proof.py magpie  --yes-live --model <明确模型id>
    python3 scripts/live-proof.py overlay

纪律（fail-closed，不许假绿）：
  · 缺条件逐项列出缺什么，一件都不假跑；烧真额度的三件
    （pilot/orca/magpie）没有 --yes-live 一律不跑。
  · 退出码区分结局：0=证明通过，2=条件不足（没跑成，不算失败
    也不算通过），3=证明失败（跑了但判据不满足），
    4=证据不足/未触发（跑了但要证明的现象没发生，如 magpie
    本次没撞 429——非通过），64=用法错误。
  · 证据落 --evidence-dir（缺省 ~/life/live-proof/<子命令>-<时间>/）
    的 result.json + 各子命令日志；密钥值永不进证据/输出，
    只报环境变量名与有无。
  · 不测替身、不接 fake：pilot 固定 --executor live，orca 派真
    worker，magpie 发真请求，overlay 真跑 bwrap。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
_SRC = ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

EXIT_PASS = 0
EXIT_MISSING = 2      # 条件不足：没跑成
EXIT_FAILED = 3       # 证明失败：跑了，判据不满足
EXIT_INCONCLUSIVE = 4  # 证据不足/未触发：非通过
EXIT_USAGE = 64

_VERDICT_WORD = {
    EXIT_PASS: "通过",
    EXIT_MISSING: "条件不足（未跑）",
    EXIT_FAILED: "证明失败",
    EXIT_INCONCLUSIVE: "证据不足/未触发（非通过）",
}


class _Parser(argparse.ArgumentParser):
    """用法错误退出 64，与「条件不足」2 分开，不混淆结局。"""

    def error(self, message):  # noqa: D102
        self.print_usage(sys.stderr)
        print(f"用法错误：{message}", file=sys.stderr)
        raise SystemExit(EXIT_USAGE)


def _evidence_dir(args, cmd: str) -> Path:
    raw = str(getattr(args, "evidence_dir", "") or "").strip()
    if raw:
        path = Path(raw).expanduser()
    else:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        path = (Path(os.environ.get("AGENT_STACK_HOME") or Path.home())
                / "life" / "live-proof" / f"{cmd}-{stamp}")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _finish(args, cmd: str, code: int, *, missing=None, checks=None,
            notes=None, artifacts=None) -> int:
    """落 result.json 并打印结论；返回退出码。"""
    ev = _evidence_dir(args, cmd)
    result = {
        "schema": "live_proof_result_v1",
        "command": cmd,
        "verdict": _VERDICT_WORD[code],
        "exit_code": code,
        "missing": list(missing or []),
        "checks": dict(checks or {}),
        "notes": list(notes or []),
        "artifacts": dict(artifacts or {}),
        "evidence_dir": str(ev),
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    (ev / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8", newline="\n")
    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        print(f"[{cmd}] 结论：{result['verdict']}（退出码 {code}）")
        for item in result["missing"]:
            print(f"  缺：{item}")
        for note in result["notes"]:
            print(f"  {note}")
        print(f"  证据：{ev / 'result.json'}")
    return code


def _run_capture(argv: list[str], *, timeout: int):
    """捕获式子进程（scripts 层执行走 Popen，不新增 subprocess.run）。"""
    proc = subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace")
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
        raise subprocess.TimeoutExpired(argv, timeout, out, err)
    return proc.returncode, out, err


def _run_streaming(argv: list[str], log_path: Path, *, cwd=None) -> int:
    """子进程输出同时进终端与日志文件（pilot 长跑要看得见进度）。"""
    with log_path.open("w", encoding="utf-8", newline="\n") as log:
        proc = subprocess.Popen(
            argv, cwd=str(cwd or ROOT), stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8",
            errors="replace")
        assert proc.stdout is not None
        for line in proc.stdout:
            sys.stdout.write(line)
            log.write(line)
        return proc.wait()


# ── (a) equal-budget pilot k=1 smoke ─────────────────────────────

def _pilot_validate(args, task_path: Path) -> tuple[dict, list, list[str]]:
    """pilot 前置校验；返回 (payload, tasks, missing)。missing 非空即拒绝。"""
    missing: list[str] = []
    if not args.yes_live:
        missing.append("--yes-live 未给：live pilot 烧真实额度，"
                       "确认供给与预算帽后显式加 --yes-live 重跑")
    tasks: list[dict] = []
    payload: dict = {}
    if not task_path.is_file():
        missing.append(f"任务集不存在：{task_path}")
    else:
        try:
            payload = json.loads(task_path.read_text(encoding="utf-8"))
            tasks = list(payload.get("tasks") or [])
        except (OSError, ValueError) as exc:
            missing.append(f"任务集读不通：{task_path}（{exc}）")
    if tasks and not (1 <= args.tasks <= len(tasks)):
        missing.append(f"--tasks 须在 1..{len(tasks)}（收到 {args.tasks}）")
    for name, value in (("--budget-tokens", args.budget_tokens),
                        ("--budget-wall-s", args.budget_wall_s),
                        ("--budget-tool-calls", args.budget_tool_calls)):
        if value is not None and value <= 0:
            missing.append(f"{name} 帽上限须为正数（收到 {value}）")
    return payload, tasks, missing


def _pilot_common_args(args, ev: Path, subset_path: Path,
                       out_path: Path) -> list[str]:
    """eval_paper pilot 的公共 argv（帽上限显式传入才带）。"""
    caps: list[str] = []
    if args.budget_tokens is not None:
        caps += ["--budget-tokens", str(args.budget_tokens)]
    if args.budget_wall_s is not None:
        caps += ["--budget-wall-s", str(args.budget_wall_s)]
    if args.budget_tool_calls is not None:
        caps += ["--budget-tool-calls", str(args.budget_tool_calls)]
    return ["--task", str(subset_path), "--arms", "Q1,S1", "--k", "1",
            "--executor", "live", "--out", str(out_path), *caps]


def _pilot_read_rows(out_path: Path) -> "list[dict] | None":
    """读 pilot 账本 jsonl；解析失败返回 None（调用方按失败收口）。"""
    rows: list[dict] = []
    if not out_path.is_file():
        return rows
    try:
        for line in out_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    except ValueError as exc:
        print(f"pilot 账本行解析失败：{exc}", file=sys.stderr)
        return None
    return rows


def _pilot_checks(rc: int, args, rows: list[dict], verdict: dict) -> dict:
    """smoke 判读指标汇总（只报数，不作能力结论）。"""
    return {
        "pilot_rc": rc,
        "cells_expected": args.tasks * 2,
        "cells_done": len(rows),
        "arms": sorted({str(r.get("arm") or "") for r in rows}),
        "all_live": bool(rows) and all(
            r.get("mode") == "live" and not r.get("fake") for r in rows),
        "usage_unknown_rows": sum(1 for r in rows if r.get("usage_unknown")),
        "model_label_missing_rows": sum(
            1 for r in rows if not str(r.get("model") or "").strip()),
        "passed_rows": sum(1 for r in rows if r.get("passed")),
        "verdict": verdict.get("verdict"),
        "capability_claim": verdict.get("capability_claim"),
        "claim_blockers": verdict.get("claim_blockers") or [],
    }


def _pilot_ok(rc: int, checks: dict, verdict: dict) -> bool:
    """smoke 通过判据：rc=0 + 格数齐 + 双臂齐 + 全 live + 用量/模型标签无缺失 + 有判读。"""
    return (rc == 0 and checks["cells_done"] == checks["cells_expected"]
            and checks["arms"] == ["Q1", "S1"] and checks["all_live"]
            and checks["usage_unknown_rows"] == 0
            and checks["model_label_missing_rows"] == 0
            and bool(verdict))


def cmd_pilot(args) -> int:
    missing: list[str] = []
    task_path = Path(args.task).expanduser()
    if not task_path.is_absolute():
        task_path = ROOT / task_path
    payload, tasks, missing = _pilot_validate(args, task_path)
    if missing:
        return _finish(args, "pilot", EXIT_MISSING, missing=missing)

    ev = _evidence_dir(args, "pilot")
    # smoke 只取前 N 题写独立子集：不进正式 pilot 账本，
    # 题数 <10 时 capability_claim 按既有口径恒不成立（预期内）。
    subset = dict(payload)
    subset["tasks"] = tasks[:args.tasks]
    subset["note"] = (str(payload.get("note") or "")
                      + f" [live-proof smoke 子集：前 {args.tasks} 题，"
                        "只验 live 管道，不作能力结论]")
    subset_path = ev / "pilot-tasks-smoke.json"
    subset_path.write_text(json.dumps(subset, ensure_ascii=False, indent=1),
                           encoding="utf-8", newline="\n")
    out_path = Path(args.out).expanduser() if args.out else ev / "pilot.jsonl"
    report_path = ev / "pilot.report.md"
    base = [sys.executable, str(ROOT / "scripts" / "eval_paper.py")]
    common = _pilot_common_args(args, ev, subset_path, out_path)

    print(f"[pilot] preflight（{args.tasks} 题 × Q1,S1 × k=1，live）…")
    rc = _run_streaming([*base, "pilot-preflight", *common],
                        ev / "pilot-preflight.log")
    if rc != 0:
        return _finish(
            args, "pilot", EXIT_MISSING,
            missing=["eval_paper pilot-preflight 未过（供给/预算/任务集"
                     "缺项见 pilot-preflight.log 逐条点名），未烧额度"],
            artifacts={"preflight_log": str(ev / "pilot-preflight.log")})

    print("[pilot] 跑 live smoke（烧真实额度，帽上限见 preflight）…")
    rc = _run_streaming(
        [*base, "pilot", *common, "--yes-live",
         "--report", str(report_path)],
        ev / "pilot.log")

    rows = _pilot_read_rows(out_path)
    if rows is None:
        return _finish(args, "pilot", EXIT_FAILED,
                       notes=["pilot 账本行解析失败（见 stderr）"],
                       artifacts={"runs": str(out_path),
                                  "log": str(ev / "pilot.log")})
    report_json = report_path.with_suffix(".json")
    verdict: dict = {}
    if report_json.is_file():
        verdict = (json.loads(report_json.read_text(encoding="utf-8"))
                   .get("verdict") or {})
    checks = _pilot_checks(rc, args, rows, verdict)
    artifacts = {"runs": str(out_path), "report_md": str(report_path),
                 "report_json": str(report_json),
                 "subset_tasks": str(subset_path),
                 "log": str(ev / "pilot.log")}
    notes = [
        f"smoke 判读：{checks['cells_done']}/{checks['cells_expected']} 格，"
        f"隐藏验收通过 {checks['passed_rows']} 格（通过率不作 smoke 门槛，"
        "只报数）；verdict/capability_claim 以判读报告为准。",
        "claim 判据：capability_claim 仅当全部行 live+同预算+隐藏验收"
        "齐全+用量控制面来源+模型/供给一致+配对题数≥10 时成立；"
        "k=1 smoke 题数不足，claim withheld 是预期结果，不是失败。"
        "正式结论跑全集 k=3（见 runbook）。",
    ]
    ok = _pilot_ok(rc, checks, verdict)
    if not ok:
        notes.append("失败形态对照见 docs/LIVE_PROOF_RUNBOOK_ZH.md §2"
                     "（缺格/usage_unknown/model 标签缺失分别对应什么）。")
    return _finish(args, "pilot", EXIT_PASS if ok else EXIT_FAILED,
                   checks=checks, notes=notes, artifacts=artifacts)


# ── (b) Orca 真派 agent 无害任务 ─────────────────────────────────

def _orca_validate(args) -> dict:
    """Orca 前置校验：二进制 / agent|terminal / 终端身份 / cwd。

    返回 {opts, binary, handle, cwd, missing}；missing 非空即拒绝。
    """
    from agent_stack.agents.drivers.orca import resolve_command

    missing: list[str] = []
    if not args.yes_live:
        missing.append("--yes-live 未给：真派 worker 会调用真模型烧额度，"
                       "确认后显式加 --yes-live 重跑")
    opts: dict = {"worktree": args.worktree}
    if args.command:
        opts["command"] = args.command
    command = resolve_command(opts)
    binary = command[0] if command else ""
    found = shutil.which(binary) if binary and "/" not in binary else (
        binary if binary and Path(binary).is_file()
        and os.access(binary, os.X_OK) else None)
    if not found:
        missing.append(
            f"Orca 二进制缺失：命令 {binary!r} 不存在/不可执行"
            "（装 Orca 桌面端，或 --command 指向真二进制；"
            "Linux 上命令应为 orca-ide，裸 orca 是 GNOME 屏幕阅读器）")
    if not args.agent and not args.terminal:
        missing.append("--agent <id> 与 --terminal <handle> 二选一未给"
                       "（真机 1.4.321 worker-start 要求其一，如 --agent codex）")
    handle = (args.terminal_handle
              or os.environ.get("ORCA_TERMINAL_HANDLE") or "").strip()
    if not handle:
        missing.append("coordinator 终端身份缺失：--terminal-handle 或环境"
                       "变量 ORCA_TERMINAL_HANDLE 未给（编排写命令必需；"
                       "可用 orca terminal create 获取 handle）")
    cwd = Path(args.cwd).expanduser() if args.cwd else None
    if cwd is None or not cwd.is_dir():
        missing.append(f"--cwd 须指向 Orca 已登记项目/worktree 目录"
                       f"（收到 {args.cwd!r}）")
    return {"opts": opts, "binary": binary, "handle": handle,
            "cwd": cwd, "missing": missing}


def cmd_orca(args) -> int:
    from agent_stack.agents.drivers.orca import OrcaDriver

    v = _orca_validate(args)
    if v["missing"]:
        return _finish(args, "orca", EXIT_MISSING, missing=v["missing"],
                       checks={"command": v["binary"]})

    ev = _evidence_dir(args, "orca")
    opts = dict(v["opts"])
    opts.update({"agent": args.agent, "terminal": args.terminal,
                 "terminal_handle": v["handle"],
                 "timeout_s": args.timeout})
    driver = OrcaDriver("live-proof", opts)
    version = driver.version_state(v["cwd"])
    from agent_stack.agents.drivers.base import RunRequest
    prompt = ("无害证明任务：不要修改任何文件、不要运行有副作用的命令。"
              "只回复一行：LIVE_PROOF_OK")
    try:
        result = driver.run(RunRequest(role="executor", prompt=prompt,
                                       cwd=v["cwd"], timeout=args.timeout))
    except Exception as exc:  # noqa: BLE001（驱动抛错=证明失败，不 traceback）
        return _finish(args, "orca", EXIT_FAILED,
                       checks={"command": v["binary"], "orca_version": version},
                       notes=[f"OrcaDriver.run 抛错："
                              f"{type(exc).__name__}: {exc}"])
    checks = {
        "command": v["binary"],
        "orca_version": version,
        "rc": result.rc,
        "outcome": (result.meta or {}).get("outcome"),
        "marker_in_output": "LIVE_PROOF_OK" in (result.out or ""),
        "error": result.error,
        "elapsed_s": result.elapsed,
        "meta": {k: v for k, v in (result.meta or {}).items()
                 if k != "notices"},
        "notices": (result.meta or {}).get("notices") or [],
    }
    (ev / "orca-result.json").write_text(
        json.dumps({"out": result.out, "checks": checks},
                   ensure_ascii=False, indent=1, default=str) + "\n",
        encoding="utf-8", newline="\n")
    artifacts = {"orca_result": str(ev / "orca-result.json")}
    if result.rc != 0 and "未派发" in (result.error or ""):
        return _finish(
            args, "orca", EXIT_MISSING, checks=checks,
            missing=[f"Orca 未就绪、未派发任何工作：{result.error}"
                     "（桌面端/headless serve 未运行或实验性编排未启用）"],
            artifacts=artifacts)
    ok = (result.rc == 0 and checks["outcome"] == "succeeded"
          and checks["marker_in_output"])
    notes = ["通过判据：worker_done outcome=succeeded 且回话含 "
             "LIVE_PROOF_OK；escalation/question 只记录不自动批准"
             "（见 notices），出现即需人处理后重跑。"]
    return _finish(args, "orca", EXIT_PASS if ok else EXIT_FAILED,
                   checks=checks, notes=notes, artifacts=artifacts)


# ── (c) magpie 真账号 429 消化 ───────────────────────────────────

def _safe_failure_verdict(module, text: str, session: str) -> dict:
    """failure_verdict 抛错时如实报 unknown+error，不冒充判读。"""
    try:
        return module.failure_verdict(text, session=session, timeout=5.0)
    except Exception as exc:  # noqa: BLE001（判读面抛错=unknown 明说）
        return {"verdict": "unknown",
                "error": f"{type(exc).__name__}: {exc}"}


def _magpie_missing_args(args) -> tuple[str, list[str]]:
    """magpie 烧额度前的参数闸：返回 (model, missing)。"""
    missing: list[str] = []
    if not args.yes_live:
        missing.append("--yes-live 未给：一条真请求烧真实账号额度，"
                       "确认后显式加 --yes-live 重跑")
    model = str(args.model or "").strip()
    if not model:
        missing.append("--model 未给：须是明确模型 id（选模权在我方，"
                       "不传 auto:* 路由伪模型）")
    elif model.startswith("auto:"):
        missing.append(f"--model {model!r} 是 magpie 路由伪模型，拒绝："
                       "给明确模型 id")
    return model, missing


def _magpie_probe_missing(probe: dict, base_url: str, model: str) -> list[str]:
    """探活与模型清单闸：条件不足返回缺失项列表，空列表=可继续。"""
    if not probe.get("ok"):
        hint = probe.get("hint") or ""
        return [f"magpie 探活不过（{base_url}）：{probe.get('error')}"
                + (f"；{hint}" if hint else
                   "（magpie 未运行/账号未配/端口不对，先起 magpie "
                   "并配账号再重跑）")]
    models = probe.get("models") or []
    if models and model not in models:
        return [f"模型 {model!r} 不在 magpie /models 清单里"
                f"（共 {len(models)} 个，前几个：{models[:5]}）；"
                "换清单内的明确模型 id"]
    return []


def _magpie_request(EG, M, base_url: str, key: str | None, model: str,
                    session: str, timeout: float, max_tokens: int,
                    ) -> tuple[int, dict, str, str]:
    """发一条极小真补全，返回 (http_status, payload, error_text, content)。"""
    headers = {"Content-Type": "application/json",
               M.SESSION_HEADER: session}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "只回复：OK"}],
        "max_tokens": max_tokens,
    }).encode("utf-8")
    req = urllib.request.Request(
        EG.chat_endpoint(base_url), data=body, headers=headers,
        method="POST")
    status, payload, error_text = 0, {}, ""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(resp.status)
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        error_text = exc.read().decode("utf-8", "replace")[:500]
    except (urllib.error.URLError, TimeoutError, OSError,
            ValueError) as exc:
        error_text = f"{type(exc).__name__}: {exc}"
    content = ""
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if choices and isinstance(choices[0], dict):
        content = str((choices[0].get("message") or {}).get("content")
                      or "")
    return status, payload, error_text, content


def _magpie_evidence(M, session: str):
    """读 route tries 与全账号 rests；各面抛错如实记 error，不冒充读到。"""
    try:
        route = M.route(session, timeout=5.0)
    except Exception as exc:  # noqa: BLE001（证据面抛错如实记，不冒充读到）
        route = {"ok": False, "route": None,
                 "error": f"{type(exc).__name__}: {exc}"}
    tries = ((route.get("route") or {}).get("tries") or []
             if route.get("ok") else [])
    try:
        rests = M.rests(timeout=5.0)
    except Exception as exc:  # noqa: BLE001（同上）
        rests = {"ok": False, "count": 0, "rests": [],
                 "error": f"{type(exc).__name__}: {exc}"}
    return route, tries, rests


def _magpie_outcome(status: int, content: str, saw_429_try: bool,
                    verdict: dict | None) -> tuple[int, list[str]]:
    """按 runbook 判据给 magpie 结局：(退出码, notes)。"""
    if status == 200 and content.strip() and saw_429_try:
        return EXIT_PASS, [
            "429 在 magpie 内消化已证明：route tries 含 429 尝试"
            "且最终 200 返回内容；failure_verdict 判读见 checks。"]
    if status == 200 and content.strip():
        return EXIT_INCONCLUSIVE, [
            "真请求成功，但本次 route tries 无 429 尝试——"
            "429 消化未被触发，不能宣称已证明（非通过）。"
            "在账号接近限流时重跑，或按 runbook 用持续 429 "
            "形态核对 rests/failure_verdict。"]
    verdict = verdict or {}
    if status == 429 and verdict.get("verdict") == "busy":
        return EXIT_INCONCLUSIVE, [
            "429 冒泡到调用方（全员休息/限流，消化未发生），"
            "但 failure_verdict 正确判 busy 而非 gone，"
            "rests/route 证据见 checks——判读面成立、消化面"
            "未证明（非通过），等休息结束或加账号后重跑。"]
    return EXIT_FAILED, [
        f"真请求失败（HTTP {status}），failure_verdict="
        f"{verdict.get('verdict')}；对照 runbook §4 失败形态表。"]


def cmd_magpie(args) -> int:
    from agent_stack.core.token_budget import PROBE_TOKENS
    from agent_stack.gateways.model import external_gateway as EG
    from agent_stack.gateways.model import magpie as M

    model, missing = _magpie_missing_args(args)
    if missing:
        return _finish(args, "magpie", EXIT_MISSING, missing=missing)

    ev = _evidence_dir(args, "magpie")
    gateway = EG.resolve("magpie")
    if args.base_url:
        gateway["base_url"] = args.base_url.rstrip("/")
    base_url = gateway["base_url"]
    probe = EG.probe(gateway, timeout=5.0)
    checks: dict = {"base_url": base_url, "model": model,
                    "probe_ok": probe.get("ok"),
                    "probe_error": probe.get("error") or "",
                    "key_env": probe.get("key_env"),
                    "key_present": probe.get("key_present"),
                    "models_seen": len(probe.get("models") or [])}
    missing = _magpie_probe_missing(probe, base_url, model)
    if missing:
        return _finish(args, "magpie", EXIT_MISSING, checks=checks,
                       missing=missing)

    # 一条真请求：极小补全 + 独立 session（route 证据按 session 取）。
    run_id = time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}"
    session = M.session_id("live-proof", "magpie-429", run_id)
    try:
        _, key = M.credentials()
    except Exception as exc:  # noqa: BLE001（绑定配置坏=条件不足）
        return _finish(args, "magpie", EXIT_MISSING, checks=checks,
                       missing=[f"magpie 供给绑定读不通："
                                f"{type(exc).__name__}: {exc}"
                                "（修 config/capabilities.json 后重跑）"])
    status, payload, error_text, content = _magpie_request(
        EG, M, base_url, key, model, session, args.timeout, PROBE_TOKENS)
    route, tries, rests = _magpie_evidence(M, session)
    saw_429_try = any(int(t.get("status") or 0) == 429
                      for t in tries if isinstance(t, dict))
    checks.update({
        "session": session, "http_status": status,
        "content_nonempty": bool(content.strip()),
        "usage": payload.get("usage") if isinstance(payload, dict) else None,
        "route_ok": route.get("ok"), "route_error": route.get("error") or "",
        "tries": [{"model": t.get("model"), "status": t.get("status"),
                   "fail": t.get("fail")} for t in tries
                  if isinstance(t, dict)][:8],
        "saw_429_try": saw_429_try,
        "rests_ok": rests.get("ok"), "rests_count": rests.get("count"),
        "rests_error": rests.get("error") or "",
    })
    artifacts = {"magpie_evidence": str(ev / "magpie-evidence.json")}
    (ev / "magpie-evidence.json").write_text(
        json.dumps({"checks": checks, "error_text": error_text},
                   ensure_ascii=False, indent=1, default=str) + "\n",
        encoding="utf-8", newline="\n")

    verdict_reason = None
    if status == 200 and content.strip():
        if saw_429_try:
            verdict_reason = "HTTP 429 rate limited"
    else:
        verdict_reason = f"HTTP {status} {error_text}"
    verdict = None
    if verdict_reason is not None:
        verdict = _safe_failure_verdict(M, verdict_reason, session)
        checks["failure_verdict"] = verdict
    code, notes = _magpie_outcome(status, content, saw_429_try, verdict)
    return _finish(args, "magpie", code, checks=checks, notes=notes,
                   artifacts=artifacts)


# ── (d) overlay bwrap ≥0.10 三断言 ───────────────────────────────

_OVERLAY_INNER = """
import json, sys
from pathlib import Path
tree = Path(sys.argv[1])
out = {}
probe = tree / "live-proof-probe.txt"
try:
    probe.write_text("inside", encoding="utf-8")
    out["inside_write_ok"] = True
    out["inside_readback"] = probe.read_text(encoding="utf-8") == "inside"
except OSError as exc:
    out["inside_write_ok"] = False
    out["inside_readback"] = False
    out["write_error"] = f"{type(exc).__name__}: {exc}"
try:
    secret = (tree / "secret" / "token.txt").read_text(encoding="utf-8")
    out["secret_hidden"] = "live-proof-sentinel" not in secret
except OSError:
    out["secret_hidden"] = True
print(json.dumps(out))
"""


def _bwrap_version(binary: str) -> tuple[tuple[int, ...] | None, str, bool]:
    """(版本元组, 原始输出首行, --help 是否含 --overlay-src)。"""
    try:
        _, ver_out, ver_err = _run_capture([binary, "--version"],
                                           timeout=10)
        _, help_text, _ = _run_capture([binary, "--help"], timeout=10)
    except (OSError, subprocess.SubprocessError):  # noqa: swallow（bwrap 不可执行丢弃版本信息，overlay 证明判不可用）
        return None, "", False
    raw = (ver_out or ver_err or "").strip().splitlines()
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", raw[0] if raw else "")
    parsed = (tuple(int(x) for x in m.groups() if x is not None)
              if m else None)
    return parsed, (raw[0] if raw else ""), "--overlay-src" in help_text


def _overlay_missing(args) -> tuple[str, object, str, bool, list[str]]:
    """bwrap 前置校验；返回 (binary, version, version_raw, overlay_opt, missing)。"""
    missing: list[str] = []
    if not sys.platform.startswith("linux"):
        missing.append(f"overlay 证明只在 Linux 上成立（当前 {sys.platform}，"
                       "非 Linux sandbox:auto 显式关闭 OS 隔离）")
    binary = str(args.bwrap_bin or shutil.which("bwrap") or "")
    version, version_raw, overlay_opt = (None, "", False)
    if not binary or not (shutil.which(binary)
                          or (Path(binary).is_file()
                              and os.access(binary, os.X_OK))):
        missing.append("bwrap 二进制缺失：未找到 bubblewrap"
                       "（装 bubblewrap ≥0.10 后重跑）")
    else:
        version, version_raw, overlay_opt = _bwrap_version(binary)
        if version is None:
            missing.append(f"bwrap 版本解析不出（{binary} --version 输出"
                           f"{version_raw!r}），fail-closed 不跑")
        elif version < (0, 10) or not overlay_opt:
            missing.append(
                f"bwrap 版本不足：本机 {version_raw or version}，"
                "overlay 需 ≥0.10（--overlay-src/--tmp-overlay）；"
                "旧版上 overlay 树只会降级只读绑定，证明不了"
                "「树内可写」——升级 bubblewrap 后重跑")
    return binary, version, version_raw, overlay_opt, missing


def _overlay_inside(stdout: str) -> dict:
    """从子进程 stdout 倒序找最后一行合法 JSON 结果。"""
    inside: dict = {}
    for line in reversed((stdout or "").splitlines()):
        try:
            inside = json.loads(line)
            break
        except ValueError:  # noqa: swallow（非 JSON 行跳过，找最后一行结果）
            continue
    return inside


def cmd_overlay(args) -> int:
    binary, version, version_raw, overlay_opt, missing = _overlay_missing(args)
    checks = {"bwrap": binary, "version_raw": version_raw,
              "version": list(version) if version else None,
              "overlay_option": overlay_opt}
    if missing:
        return _finish(args, "overlay", EXIT_MISSING, missing=missing,
                       checks=checks)

    from agent_stack.runtime.sandbox import wrap_overlay_session
    ev = _evidence_dir(args, "overlay")
    tree = ev / "overlay-tree"
    (tree / "secret").mkdir(parents=True, exist_ok=True)
    (tree / "secret" / "token.txt").write_text(
        "live-proof-sentinel\n", encoding="utf-8")
    try:
        argv, note = wrap_overlay_session(
            [sys.executable, "-c", _OVERLAY_INNER, str(tree)],
            wd=tree, overlay_paths=(tree,), hide_paths=(tree / "secret",),
            allow_network=False, label="live-proof-overlay")
    except Exception as exc:  # noqa: BLE001（包装抛错=证明失败）
        return _finish(args, "overlay", EXIT_FAILED, checks=checks,
                       notes=[f"wrap_overlay_session 抛错："
                              f"{type(exc).__name__}: {exc}"])
    checks["wrap_note"] = note
    if "降级" in note or "未隔离" in note:
        return _finish(args, "overlay", EXIT_FAILED, checks=checks,
                       notes=[f"wrap_overlay_session 降级了（{note}），"
                              "不冒充 overlay 生效。"])
    try:
        rc, stdout, stderr = _run_capture(argv, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        rc, stdout, stderr = 1, "", f"{type(exc).__name__}: {exc}"
    inside = _overlay_inside(stdout)
    checks.update({
        "rc": rc,
        "inside_write_ok": bool(inside.get("inside_write_ok")),
        "inside_readback": bool(inside.get("inside_readback")),
        "secret_hidden": bool(inside.get("secret_hidden")),
        "host_not_persisted": not (tree / "live-proof-probe.txt").exists(),
        "secret_intact_on_host": (
            (tree / "secret" / "token.txt").read_text(encoding="utf-8")
            .strip() == "live-proof-sentinel"),
        "stderr_tail": (stderr or "")[-500:],
    })
    (ev / "overlay-evidence.json").write_text(
        json.dumps(checks, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8", newline="\n")
    ok = (rc == 0 and checks["inside_write_ok"]
          and checks["inside_readback"] and checks["secret_hidden"]
          and checks["host_not_persisted"]
          and checks["secret_intact_on_host"])
    return _finish(
        args, "overlay", EXIT_PASS if ok else EXIT_FAILED, checks=checks,
        notes=["三断言：树内可写且读回、退出后宿主不落盘、"
               "hide 子树内读不到 sentinel（且宿主原件完好）。"],
        artifacts={"overlay_evidence": str(ev / "overlay-evidence.json"),
                   "tree": str(tree)})


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="live-proof",
        description="需用户设备/密钥的四件真实证明一键入口"
                    "（判读标准 docs/LIVE_PROOF_RUNBOOK_ZH.md）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--evidence-dir", default="",
                       help="证据目录（缺省 ~/life/live-proof/<子命令>-<时间>/）")
        p.add_argument("--json", action="store_true",
                       help="只输出 result.json 内容")

    p = sub.add_parser("pilot", help="equal-budget pilot k=1 live smoke")
    common(p)
    p.add_argument("--yes-live", action="store_true",
                   help="确认烧真实额度（不给不跑）")
    p.add_argument("--tasks", type=int, default=2,
                   help="smoke 题数（取任务集前 N 题，缺省 2）")
    p.add_argument("--task", default="eval/equal-budget-pilot.json")
    p.add_argument("--out", default="",
                   help="runs.jsonl 落点（缺省证据目录内，不进正式账本）")
    p.add_argument("--budget-tokens", type=int, default=None,
                   help="逐题 token 帽上限（兜底帽，难度分层帽优先）")
    p.add_argument("--budget-wall-s", type=float, default=None)
    p.add_argument("--budget-tool-calls", type=int, default=None)
    p.set_defaults(fn=cmd_pilot)

    p = sub.add_parser("orca", help="Orca 真派 agent 无害任务")
    common(p)
    p.add_argument("--yes-live", action="store_true",
                   help="确认真派 worker 烧真模型额度（不给不跑）")
    p.add_argument("--agent", default="", help="Orca agent id（如 codex）")
    p.add_argument("--terminal", default="",
                   help="已有终端 handle（与 --agent 二选一）")
    p.add_argument("--terminal-handle", default="",
                   help="coordinator 身份（缺省读 ORCA_TERMINAL_HANDLE）")
    p.add_argument("--command", default="",
                   help="Orca 二进制路径（缺省按平台解析 orca-ide/orca）")
    p.add_argument("--cwd", default="",
                   help="Orca 已登记项目/worktree 目录")
    p.add_argument("--worktree", default="current",
                   choices=["current", "new-child", "new-top-level"])
    p.add_argument("--timeout", type=int, default=600)
    p.set_defaults(fn=cmd_orca)

    p = sub.add_parser("magpie", help="magpie 真账号 429 消化")
    common(p)
    p.add_argument("--yes-live", action="store_true",
                   help="确认一条真请求烧真实账号额度（不给不跑）")
    p.add_argument("--model", default="",
                   help="明确模型 id（拒绝 auto:* 路由伪模型）")
    p.add_argument("--base-url", default="",
                   help="magpie base_url（缺省预设 http://127.0.0.1:3425/v1）")
    p.add_argument("--timeout", type=float, default=60.0)
    p.set_defaults(fn=cmd_magpie)

    p = sub.add_parser("overlay", help="overlay bwrap≥0.10 三断言")
    common(p)
    p.add_argument("--bwrap-bin", default="",
                   help="bwrap 路径（缺省 PATH 查找）")
    p.set_defaults(fn=cmd_overlay)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
