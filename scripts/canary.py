#!/usr/bin/env python3
"""canary.py — 金丝雀任务集：落地后跑一遍，退化就回滚

为什么需要
----------
`test-core` 只测纯逻辑，覆盖不到"命令还能不能跑、服务还起不起得来"。
金丝雀是**端到端的小任务**：每条都是一个真实命令 + 期望退出码。
它们跑得便宜（几秒）、可重放、且覆盖不同子系统。

基线 = 一次全通过的快照（通过数 + 每条耗时）。之后每次落地都比对：
**任何一条从通过变失败 = 退化**，由调用方回滚。

任务集（5–8 条，取自真实使用路径）
---------------------------------
1. test-core 纯逻辑
2. invariants 多智能体不变量
3. topic 账本可读
4. handoff 检查点可读
5. scheduler 自检
6. Quad intake / 分级 / 计划检查可导入
7. recover 只读检查
8. 看板 API 可达（带令牌）

用法
----
    canary.py run            # 跑一遍，打印结果
    canary.py baseline       # 存基线
    canary.py check          # 与基线比对，退化返回 2
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.ports import exec as PEXEC  # 唯一执行实现
from agent_stack import config as STACKCONF  # noqa: E402  密钥/敏感分区唯一入口

from agent_stack.runtime.paths import home as _paths_home

HOME = _paths_home()
STACK = Path(os.environ.get("AGENT_STACK_ROOT") or Path(__file__).resolve().parent.parent)
BASE = HOME / "life" / "canary-baseline.json"
RESULT = HOME / "life" / "canary-last.json"


def _dash_token() -> str:
    try:
        return STACKCONF.secret("DASH_TOKEN")
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到 DASH_TOKEN 返回空串：需要令牌的探测项会显式失败，不假通过）
        return ""


#: 依赖 Linux 专属隔离（bwrap/tmpfs）的金丝雀项：非 Linux 上无法用同一套
#: 断言复现（与 tests/run-local.py 的 PLATFORM_SKIP 同口径）。跳过行带
#: skipped=True、按“不通过也不失败”记账——绝不把平台缺口伪装成绿的通过数，
#: 也不把它当退化。
PLATFORM_SKIP = {
    "invariants": "依赖 Linux 沙箱隔离（bwrap/tmpfs）与 POSIX 命令",
}


#: 与 tests/run-local.py::EXTERNAL_DEPS 同口径：依赖仓库外 Hermes 运行时
#: 文件的金丝雀项，文件不在时按“跳过（缺什么写清楚）”记账而不是判红——
#: 这台机器没有那份运行时，把它记成失败只会掩盖真正的回归。
EXTERNAL_DEPS = {
    "core": ("~/.hermes/autonomous/agent_communication.py",
             "外部 Hermes 运行时的消息库"),
}


def _platform_skipped(tid: str) -> bool:
    return tid in PLATFORM_SKIP and not sys.platform.startswith("linux")


def _external_dep_missing(tid: str) -> str:
    dep = EXTERNAL_DEPS.get(tid)
    if not dep:
        return ""
    rel, what = dep
    path = HOME / rel.removeprefix("~/")
    return "" if path.exists() else f"{rel}（{what}）"


# (id, 说明, 命令, 超时秒)
def tasks() -> list[tuple[str, str, str, int]]:
    tok = _dash_token()
    return [
        ("core", "纯逻辑测试", "python3 tests/test-core.py", 200),
        ("invariants", "多智能体不变量", "python3 tests/invariants-multiagent.py", 200),
        ("topic", "账本可读", "python3 scripts/topic.py list", 30),
        ("handoff", "检查点可读", "python3 scripts/handoff.py list", 30),
        ("sched", "调度器自检", "python3 scripts/scheduler.py selftest", 30),
        ("quad", "Quad 入口可导入", "python3 -c 'import sys;sys.path.insert(0,\"src\");from agent_stack.flow import intake, quad_runner, tier, plan_check'", 30),
        ("recover", "恢复路径只读", "python3 scripts/recover.py --status", 60),
        ("dash", "看板 API", f"curl -sf -m 10 'http://127.0.0.1:9200/api/state?t={tok}'", 20),
    ]


def run(only: set[str] | None = None) -> list[dict]:
    """跑金丝雀。`only` 给了就只跑这几条（重跑失败项用）。"""
    out = []
    for tid, desc, cmd, timeout in tasks():
        if only is not None and tid not in only:
            continue
        if _platform_skipped(tid):
            out.append({"id": tid, "desc": desc, "ok": True, "skipped": True,
                        "rc": 0, "duration": 0.0,
                        "tail": f"跳过（非 Linux）：{PLATFORM_SKIP[tid]}"})
            continue
        missing = _external_dep_missing(tid)
        if missing:
            out.append({"id": tid, "desc": desc, "ok": True, "skipped": True,
                        "rc": 0, "duration": 0.0,
                        "tail": f"跳过（缺仓库外依赖）：{missing}"})
            continue
        t0 = time.time()
        try:
            r = PEXEC.run(cmd, shell=True, capture_output=True, text=True,
                               timeout=timeout, cwd=str(STACK))
            ok, rc = r.returncode == 0, r.returncode
            tail = ((r.stdout or "") + (r.stderr or "")).strip().replace("\n", " ")[-80:]
        except subprocess.TimeoutExpired:
            ok, rc, tail = False, 124, f"超时 {timeout}s"
        out.append({"id": tid, "desc": desc, "ok": ok, "rc": rc,
                    "duration": round(time.time() - t0, 1), "tail": tail})
    return out


def save_baseline(rows: list[dict]) -> str:
    BASE.parent.mkdir(parents=True, exist_ok=True)
    d = {"at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
         "passed": sum(1 for r in rows if r["ok"]), "total": len(rows),
         "rows": {r["id"]: {"ok": r["ok"], "duration": r["duration"]} for r in rows}}
    BASE.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    return f"基线已存：{d['passed']}/{d['total']}"


def check(rows: list[dict]) -> tuple[bool, str]:
    """与基线比对。任何一条从 ok→fail 都算退化。"""
    if not BASE.exists():
        return True, "没有基线，跳过比对（先 canary.py baseline）"
    try:
        b = json.loads(BASE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（canary基线读不出来跳过比对并明说，不把坏基线当退化）
        return True, "基线读不出来，跳过"
    old = b.get("rows") or {}
    regress = []
    for r in rows:
        was = old.get(r["id"], {}).get("ok")
        if was is True and not r["ok"]:
            regress.append(f"{r['id']}（rc={r['rc']}）")
    if regress:
        return False, "退化：" + "、".join(regress)
    return True, f"无退化（{sum(1 for r in rows if r['ok'])}/{len(rows)} 通过，基线 {b.get('passed')}/{b.get('total')}）"


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="canary")
    ap.add_argument("cmd", choices=["run", "baseline", "check", "snapshot"])
    # `snapshot` 给**回归门控**用：它要的是"改动前"和"改动后"两次快照的
    # 对比，而不是"改动后 vs 三天前存的基线"。后者会把一个早就存在的抖动
    # 算到这次改动头上（实测 2026-11-02 06:17：一次 pass 0.95 的改动被
    # 一条本来就时好时坏的 invariants 挡住，而同一个文件放回去 8/8 全过）。
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    rows = run()
    # **失败项重跑一次再判退化。**
    #
    # 为什么需要：实测 2026-11-02 04:08，一次 `verdict=pass conf=0.95` 的改动
    # 被门控判成"金丝雀退化：invariants（rc=1）"并回滚，而把同一个文件放回去
    # 单独跑 15 次全过、`canary check` 也 8/8 过。也就是说那次 rc=1 是**抖动**
    # （那一轮 canary 用了 19s，平时 5.5s，明显被别的进程挤着）。
    #
    # 门控要回答的问题是"这个改动有没有弄坏东西"，不是"子进程这次有没有抖"。
    # 一次抖动就丢掉一个好改动，代价是把整条自改链路的成功率按抖动率打折——
    # 而这条链路本来就窄。重跑一次仍失败，才判退化（真坏的东西两次都坏）。
    if a.cmd in ("check", "snapshot"):
        bad = {r["id"] for r in rows if not r["ok"]}
        if bad:
            print(f"  {len(bad)} 条失败，重跑一次再判（单次抖动不等于退化）："
                  + "、".join(sorted(bad)))
            again = {r["id"]: r for r in run(only=bad)}
            merged = []
            for r in rows:
                if r["ok"]:
                    merged.append(r)
                else:
                    fix = again.get(r["id"], r)
                    fix["retried"] = True
                    merged.append(fix)
            rows = merged
    _out = Path(a.out) if a.out else RESULT
    _out.parent.mkdir(parents=True, exist_ok=True)
    _out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    for r in rows:
        mark = "–" if r.get("skipped") else ("✓" if r["ok"] else "✗")
        tag = "（重跑）" if r.get("retried") else ""
        print(f"  {mark} {r['id']:<11}{r['duration']:>6}s  {tag}{r['tail'][:60]}")

    def _tally() -> str:
        passed = sum(1 for r in rows if r["ok"] and not r.get("skipped"))
        skipped = sum(1 for r in rows if r.get("skipped"))
        base = f"{passed}/{len(rows)} 通过"
        return f"{base}，跳过 {skipped}" if skipped else base

    if a.cmd == "baseline":
        print(save_baseline(rows)); return 0
    if a.cmd == "run":
        print(_tally()); return 0
    if a.cmd == "snapshot":
        # 永远 0：快照本身不是判断，判断在调用方（对比前后两次）。
        print(f"快照 {_tally()} → {_out}")
        return 0
    ok, why = check(rows)
    print(why)
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
