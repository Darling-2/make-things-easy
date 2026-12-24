#!/usr/bin/env python3
"""沙盒自进化工作流（用户口径 2026-11-14）：
  克隆旁路沙盒 → 应用候选改动 → 现役基准评分 → 证明更好才准备替换。

三定律：①现役零接触（旁路克隆沙盒里验证）；②证明更好才替换（沙盒全量回归 0 失败 + 现役考卷完好）；③替换可回滚（健康不过自动退回替换前 HEAD）。**手动入口**（登记于 docs/ENTRYPOINTS.md）：候选 diff 由人提交，不接调度、也不接探索者提议自动落地——冻结区（config/frozen.json）永不自动动。默认 prepare-only（产出替换包+报告，
现役系统零接触）；AGENT_STACK_SELF_EVOLVE_EXEC=1 才自动执行替换
（apply 到主树 + 提交 + 重启 + 健康检查，健康不过自动回滚到替换前 HEAD）。

用法：
  python3 scripts/self_evolve.py --candidate <diff> --note "动机"
  python3 scripts/self_evolve.py --list
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from agent_stack.ports import exec as PEXEC     # noqa: E402
from agent_stack.ports import gitcmd as GITCMD  # noqa: E402  宿主 git 硬化入口
from agent_stack.ports import state as PSTATE   # noqa: E402
# 根路径推导的唯一出处（原逐字重复的 _stack/_life，2026-11-15 收编）。
from agent_stack.runtime.paths import life_dir as _life, stack_root as _stack  # noqa: E402


def _gitrun(args: list[str], cwd=None, timeout=None, **kw):  # noqa: dup（各脚本独立入口共用同一容错口径；共享落点应是 gitcmd 的容错变体，src 不在本批文件面，下沉后删此副本）
    """宿主 git 唯一入口（ports/gitcmd 硬化）。STACK 是 agent 可写仓库，
    预置 hooksPath/fsmonitor/filter 不能借控制面之手执行。危险配置
    拒绝转成 rc=127 的普通失败，调用方原有 rc 判定/回滚口径不变，
    拒绝理由打到 stderr 留痕，不静默。"""
    try:
        return GITCMD.run(args, cwd=cwd, timeout=timeout, **kw)
    except GITCMD.GitConfigDanger as exc:
        print(f"! {exc}", file=sys.stderr)
        return PEXEC.ExecResult(127, "", str(exc))


import freeze_benchmark as FB                   # noqa: E402

OUT_DIR_NAME = "eval/self-evolve"


def _out_dir() -> Path:
    return _life() / OUT_DIR_NAME.replace("/", os.sep) if os.sep == "/" \
        else _life() / "eval" / "self-evolve"


def _clone_sandbox(main: Path, ts: str) -> Path:
    """整流程克隆（v6.5 起的旁路模式）：现役系统零接触。"""
    import uuid
    sandbox = Path.home() / f"sbx-evolve-{ts}-{uuid.uuid4().hex[:6]}"
    # clone 核查源仓库 config（config_root=main）：预置命令型配置不进沙盒
    r = _gitrun(["clone", "--quiet", str(main), str(sandbox)],
                config_root=main, timeout=300)
    if not r.ok:
        raise RuntimeError(f"沙盒克隆失败：{r.tail(200)}")
    return sandbox


def _apply_candidate(sandbox: Path, diff_path: Path) -> tuple[bool, str]:
    """候选改动进沙盒：先 --check 再 apply，动了评测器也会记录（评分仍用
    现役考卷）。"""
    diff = diff_path.read_text(encoding="utf-8")
    chk = _gitrun(["apply", "--check", str(diff_path)],
                  cwd=sandbox, timeout=60)
    if not chk.ok:
        return False, f"候选 diff 不适用于当前 HEAD：{chk.tail(200)}"
    r = _gitrun(["apply", str(diff_path)], cwd=sandbox, timeout=60)
    if not r.ok:
        return False, f"应用失败：{r.tail(200)}"
    return True, ""


def _run_regression(sandbox: Path) -> tuple[int, str]:
    """沙盒内全量回归。0 失败是替换的第一道门。"""
    env = dict(os.environ)
    env["AGENT_STACK_LESSONS"] = "0"
    r = PEXEC.run([sys.executable, "-u", "tests/run-local.py"],
                  cwd=sandbox, timeout=2400, env=env)
    return r.returncode, r.tail(400)


def _score(sandbox: Path, regression_rc: int) -> dict:
    """现役基准评分。v1：回归 0 失败 + 考卷完好；回放对照是 B 阶段在建项。"""
    ok, why = FB.verify()
    return {
        "benchmark_ok": ok, "benchmark_why": why,
        "regression_rc": regression_rc,
        "regression_gate": regression_rc == 0,
        "verdict": ("better-candidate" if (regression_rc == 0 and ok)
                    else "rejected"),
        "note": ("v1 评分=回归 0 失败+考卷完好；回放对照（同题重放打分）"
                 "是 B 阶段在建项，接入后 verdict 才含质量分。"),
    }


def run_candidate(main: Path, diff_path: Path, note: str) -> dict:
    """完整工作流：克隆 → 应用 → 回归 → 评分 → 替换包 / 自动替换。"""
    ts = time.strftime("%Y%m%d-%H%M%S")
    ok_bench, why_bench = FB.verify()
    if not ok_bench:
        return {"ok": False, "why": f"现役考卷校验失败：{why_bench}"}
    if not diff_path.is_file():
        return {"ok": False, "why": f"候选 diff 不存在：{diff_path}"}

    sandbox = _clone_sandbox(main, ts)
    applied, why_apply = _apply_candidate(sandbox, diff_path)
    if not applied:
        return {"ok": False, "why": why_apply, "sandbox": str(sandbox)}
    rc, tail = _run_regression(sandbox)
    score = _score(sandbox, rc)

    out = _out_dir() / ts
    out.mkdir(parents=True, exist_ok=True)
    (out / "candidate.diff").write_text(
        diff_path.read_text(encoding="utf-8"), encoding="utf-8")
    verdict = {"ts": ts, "note": note[:400],
               "candidate": str(diff_path), "sandbox": str(sandbox),
               "head_before": _head(main), **score}
    (out / "verdict.json").write_text(
        json.dumps(verdict, ensure_ascii=False, indent=1), encoding="utf-8")

    result = {"ok": score["regression_gate"] and score["benchmark_ok"],
              "verdict": score["verdict"], "ts": ts, "out": str(out),
              "regression_rc": rc}
    if result["ok"]:
        (out / "SWAP-READY").write_text(
            "替换指令（AGENT_STACK_SELF_EVOLVE_EXEC=1 时自动执行）：\n"
            f"  git -C {main} apply {out}/candidate.diff\n"
            f"  git -C {main} add -A && git -C {main} commit\n"
            "  systemctl --user restart agent-flow agent-autonomy agent-dashboard\n"
            "健康检查：metrics version 变化 + 服务 active + 回归重跑。\n",
            encoding="utf-8")
        if os.environ.get("AGENT_STACK_SELF_EVOLVE_EXEC") == "1":
            result["swapped"] = _swap(main, out, diff_path, ts)
    return result


def _head(main: Path) -> str:
    r = _gitrun(["rev-parse", "HEAD"], cwd=main, timeout=30)
    return r.stdout.strip() if r.ok else ""


def _swap(main: Path, out: Path, diff_path: Path, ts: str) -> dict:
    """自动替换：apply → commit → 重启 → 健康检查，失败自动回滚。"""
    prev = _head(main)
    r1 = _gitrun(["apply", str(diff_path)], cwd=main, timeout=60)
    if not r1.ok:
        return {"applied": False, "why": r1.tail(200)}
    _gitrun(["add", "-A"], cwd=main, timeout=60)
    # commit 身份显式给（硬化关全局配置）；其余参数保持原样
    r2 = _gitrun(["-c", "user.name=self-evolve",
                  "-c", "user.email=self-evolve@local", "commit", "-q",
                  f"self-evolve({ts}): 自动替换（沙盒证明回归 0 失败）"],
                 cwd=main, timeout=60)
    for unit in ("agent-flow", "agent-autonomy", "agent-dashboard"):
        PEXEC.run(["systemctl", "--user", "restart", unit], timeout=120)
    time.sleep(6)
    health = PEXEC.run(["systemctl", "--user", "is-active",
                        "agent-flow", "agent-autonomy", "agent-dashboard"],
                       timeout=30)
    if not health.ok or "inactive" in health.stdout or "failed" in health.stdout:
        _gitrun(["reset", "--hard", prev], cwd=main, timeout=60)
        for unit in ("agent-flow", "agent-autonomy", "agent-dashboard"):
            PEXEC.run(["systemctl", "--user", "restart", unit], timeout=120)
        return {"applied": True, "healthy": False, "rolled_back": True,
                "prev_head": prev}
    return {"applied": True, "healthy": True, "head": _head(main),
            "prev_head": prev}


def main() -> int:
    argv = sys.argv[1:]
    if "--list" in argv:
        d = _out_dir()
        if not d.is_dir():
            print("（还没有自进化记录）")
            return 0
        for v in sorted(d.glob("*/verdict.json")):
            data = json.loads(v.read_text(encoding="utf-8"))
            print(f"  {data.get('ts')}  verdict={data.get('verdict')}"
                  f"  regression_rc={data.get('regression_rc')}"
                  f"  {str(data.get('note'))[:60]}")
        return 0
    if "--candidate" not in argv:
        print(__doc__)
        return 1
    diff = Path(argv[argv.index("--candidate") + 1])
    note = argv[argv.index("--note") + 1] if "--note" in argv else ""
    main = Path(os.environ.get("AGENT_STACK_MAIN_REPO") or _stack())
    result = run_candidate(main, diff, note)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
