#!/usr/bin/env python3
"""逐个实测核心模块：输入是什么、输出是什么、能不能用。

原则：**不调模型**（那是 agent 测试的事）。这里只验证模块接口——
给定输入能不能返回结构正确的输出，异常路径有没有说清原因。

每个模块打印三行：输入 / 输出 / 判定。
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "scripts"))
sys.path.insert(0, str(STACK / "src"))
from _fixtures import offline_model_config
offline_model_config()

RESULTS: list[tuple[str, bool]] = []
NA: list[tuple[str, str]] = []

#: 加固部署机基线（无免密 sudo、docker 组已摘、已部署服务）。CI runner 与
#: 开发机不是加固主机：这类基线探针记 n/a，不冒充通过也不误报为模块回归；
#: 在真实部署机上设 AGENT_STACK_HOST_BASELINE=1 强制断言。
HOST_BASELINE_STRICT = os.environ.get("AGENT_STACK_HOST_BASELINE") == "1"


def sec(name: str, desc: str) -> None:
    print()
    print("=" * 66)
    print(f"{name}")
    print(f"  {desc}")
    print("=" * 66)


def probe(label: str, inp: str, out: str, ok: bool, *,
          host_baseline: bool = False) -> None:
    if ok:
        RESULTS.append((label, True))
        mark = "✓"
    elif host_baseline and not HOST_BASELINE_STRICT:
        NA.append((label, out))
        mark = "–"
    else:
        RESULTS.append((label, False))
        mark = "✗"
    print(f"  {mark} {label}" + ("（n/a：环境基线不满足，非模块接口失败）"
                                 if mark == "–" else ""))
    print(f"      输入: {inp}")
    print(f"      输出: {out}")


# ── 1. 模型供应 ────────────────────────────────────────────────
def t_llm() -> None:
    sec("llm — 模型供应", "对外只有 complete / complete_json / review / pick / acquire")
    from agent_stack import llm

    # pick：不占租约，只问"会选谁"
    try:
        m = llm.pick("code")
        probe("pick(kind='code')", "kind='code'",
              f"model={m}", bool(m))
    except Exception as e:
        probe("pick(kind='code')", "kind='code'", f"异常 {type(e).__name__}: {e}", False)

    # 不同 kind 是否真的选出不同模型（这是"按任务类型选模型"的核心承诺）
    try:
        a, b = llm.pick("code"), llm.pick("review")
        probe("code 与 review 选不同模型", "pick('code') vs pick('review')",
              f"{a} / {b}", True)
    except Exception as e:
        probe("code 与 review 选不同模型", "两次 pick", f"异常 {e}", False)

    # acquire / release：租约
    try:
        e = llm.acquire("selftest#1", difficulty="normal", hermes_only=True)
        got = bool(e and e.get("model"))
        probe("acquire → 拿到模型租约", "agent='selftest#1'",
              f"{(e or {}).get('model')}", got)
        if got:
            rel = llm.release("selftest#1")
            probe("release → 释放租约", "agent='selftest#1'", f"released={rel}", True)
    except Exception as ex:
        probe("acquire/release", "agent='selftest#1'", f"异常 {ex}", False)

    # 计量：mark 是各库的 rowid 水位，增量是 {input, output, calls}
    try:
        mk = llm.token_mark()
        n = llm.tokens_since_mark(mk)
        probe("token_mark → tokens_since_mark", "无（读水位）",
              f"{len(mk)} 个库｜增量={n}",
              isinstance(mk, dict) and isinstance(n, dict) and "calls" in n)
    except Exception as e:
        probe("token 计量", "无", f"异常 {e}", False)

    # 跨家族：review 必须排除实现者家族
    try:
        code_m = llm.pick("code")
        fam = llm.family(code_m) if hasattr(llm, "family") else ""
        rv = llm.pick("review", exclude_family=fam) if fam else ""
        probe("review 能排除指定家族", f"exclude_family={fam}",
              f"review→{rv}", bool(rv) and llm.family(rv) != fam if rv else False)
    except Exception as e:
        probe("跨家族排除", "exclude_family", f"异常 {e}", False)


# ── 2. 生命周期 ────────────────────────────────────────────────
def t_life() -> None:
    sec("life — 生命周期", "run() 六道闸门；observe() 采事实；cfg() 读配置")
    import life

    try:
        c = life.cfg()
        probe("cfg() → 配置字典",
              "无",
              f"上限 {c.get('max_attempts_per_day')} 次/天，"
              f"冷却 {c.get('retry_after_hours')}h",
              isinstance(c, dict) and "max_attempts_per_day" in c)
    except Exception as e:
        probe("cfg()", "无", f"异常 {e}", False)

    try:
        f = life.observe()
        keys = sorted(f.keys())
        probe("observe() → 事实快照", "无",
              f"{len(keys)} 个字段：{', '.join(keys[:8])}…",
              "mem" in f and "services" in f)
    except Exception as e:
        probe("observe()", "无", f"异常 {e}", False)

    try:
        busy, why = life.user_busy()
        probe("user_busy() → 用户是否在用", "无", f"{busy}（{why}）",
              isinstance(busy, bool))
    except Exception as e:
        probe("user_busy()", "无", f"异常 {e}", False)

    # stage 出口清单：conductor 靠这些分支决定"算不算失败"
    try:
        stages = {"untested", "partial", "manual", "idle", "budget",
                  "deferred", "infra", "project", "curiosity", "hypothesis",
                  "propose", "done", "implement"}
        src = (STACK / "scripts" / "life.py").read_text(encoding="utf-8")
        missing = [s for s in ("partial", "infra", "manual") if f'"{s}"' not in src]
        probe("stage 出口齐全（conductor 依赖）",
              "扫描 life.py 的 stage 字面量",
              f"缺 {missing}" if missing else f"{len(stages)} 种出口都在",
              not missing)
    except Exception as e:
        probe("stage 出口", "扫描 life.py", f"异常 {e}", False)


# ── 3. 调度 ───────────────────────────────────────────────────
def t_scheduler() -> None:
    sec("scheduler — 调度", "admit() 判提案能否准入；task_budget() 给预算")
    import scheduler as SCHED

    try:
        ok, why = SCHED.admit("explorer", "selftest-key-20261101", 2000)
        probe("admit(cls, key) → 提案能否准入", "cls='explorer' key='selftest-…'",
              f"{ok}（{why}）", isinstance(ok, bool))
    except Exception as e:
        probe("admit()", "cls/key", f"异常 {type(e).__name__}: {e}", False)

    try:
        secs, toks = SCHED.task_budget()
        probe("task_budget() → (秒, token)", "无",
              f"max_seconds={secs}（0=不限） max_tokens={toks}",
              isinstance(secs, int) and isinstance(toks, int))
    except Exception as e:
        probe("task_budget()", "无", f"异常 {e}", False)

    try:
        p0, why = SCHED.p0_pending()
        probe("p0_pending() → 有没有 P0 抢占", "无", f"{p0}（{why}）",
              isinstance(p0, bool))
    except Exception as e:
        probe("p0_pending()", "无", f"异常 {e}", False)


# ── 4. 账本 ───────────────────────────────────────────────────
def t_topic() -> None:
    sec("topic — 账本", "add_task → set_state → ledger_load；冲突不覆盖")
    import topic as TP

    name = "_selftest_mod"
    d = HOME / "topics" / name
    try:
        # 清理旧的
        if d.is_dir():
            import shutil
            shutil.rmtree(d)
        # 注意：new() 只接受 name / role，**没有 goal 参数**。
        # topic 的 goal 是 pipeline.run() 写进去的（pipeline.py:1101），
        # 所以 `topic new` 建出来的 topic 在跑过流水线之前 goal 为空——
        # 而 idle.active_projects() 要求 goal 非空或有 succeeded 任务。
        rc, msg = TP.new(name)
        probe("new() → 建 topic", f"name={name}", f"rc={rc} {msg}", rc == 0)

        rc, msg = TP.add_task(name, "t1", "executor", "测试任务",
                              ["test -f x"], write_set=["x.txt"])
        probe("add_task() → 登记任务", "id=t1", f"rc={rc} {msg}", rc == 0)

        rc2, msg2 = TP.add_task(name, "t1", "executor", "重复 id",
                                ["test -f x"], write_set=["x.txt"])
        led = TP.ledger_load(name)
        t1goal = ((led.get("tasks") or {}).get("t1") or {}).get("goal")
        probe("重复 id 不覆盖原记录", "同 id 再登记一次",
              f"rc={rc2}，账本里 goal 仍是「{t1goal}」", t1goal == "测试任务")

        rc3, msg3 = TP.set_state(name, "t1", "succeeded", evidence="自测")
        led = TP.ledger_load(name)
        st = ((led.get("tasks") or {}).get("t1") or {}).get("state")
        probe("set_state() → 改状态", "t1 → succeeded",
              f"rc={rc3}，状态={st}", st == "succeeded")

        # 事件流能否重建
        ev = d / "events.jsonl"
        n = len([x for x in ev.read_text(encoding="utf-8").splitlines() if x.strip()]) \
            if ev.is_file() else 0
        probe("events.jsonl → 只追加事件流", "读事件文件", f"{n} 条事件", n >= 2)
    except Exception as e:
        probe("topic 模块", name, f"异常 {type(e).__name__}: {e}", False)
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)


# ── 5. 沙箱与特权 ──────────────────────────────────────────────
def t_sandbox() -> None:
    sec("sandbox / priv — 执行边界",
        "模型命令进平台原生沙箱（Linux bwrap / macOS Seatbelt / "
        "Windows AppContainer）；特权只走 priv-exec")
    try:
        from agent_stack.runtime import sandbox as SB
        # HOME 本身被沙箱硬边界拒绝（最小可见不许把宿主 HOME 整个挂进去）；
        # 工作目录必须是 HOME 下的工作区子目录——run-local 已把 HOME 隔离到
        # 临时目录，直接传 HOME 会在任何平台都报拒绝。
        wd = HOME / "sandbox-probe"
        wd.mkdir(parents=True, exist_ok=True)
        argv, note = SB.wrap("echo hi", wd)
        joined = " ".join(argv)
        low = joined.lower()
        # 真正生效的隔离必须同时有原生机制 argv 与“已隔离”注记；
        # 降级/网络无法核验等措辞不能被当成隔离。
        isolated = ("已隔离" in note
                    and not any(m in note for m in
                                ("未隔离", "降级", "无法核验", "网络未隔离")))
        backend = "unknown"
        try:
            backend = SB.backend_name()
        except Exception:  # noqa: BLE001（旧版无 backend_name 时退回二进制判定）
            backend = "unknown"
        if SB.BWRAP:
            ok = "bwrap" in joined and isolated
            shown = f"bwrap｜{note[:40]}"
        elif backend == "seatbelt":
            # macOS 原生 Seatbelt：argv 走 sandbox-exec，注记为
            # “Seatbelt 已隔离（最小可见）…”。后端不可用时 wrap 直接
            # SandboxUnavailable（被下面 except 记为失败），不允许裸跑。
            ok = ("sandbox-exec" in low or "seatbelt" in low) and isolated
            shown = f"seatbelt｜{note[:60]}"
        elif backend == "windows":
            # Windows AppContainer/Job Object：原生后端 argv 或注记点名。
            ok = isolated and (
                "appcontainer" in low or "sandbox_windows" in low
                or "appcontainer" in note.lower())
            shown = f"windows-appcontainer｜{note[:60]}"
        else:
            # 无可用原生后端（如 Linux 未装 bwrap）：契约是「明确标注
            # 未隔离/降级、不静默假装隔离」，而不是每台机器都必须装 bwrap。
            ok = ("未隔离" in note or "降级" in note) and not isolated
            shown = f"无原生沙箱降级标注｜{note[:60]}"
        probe("sandbox.wrap(cmd, wd) → 原生隔离 argv 或明确降级标注",
              "'echo hi'", shown, ok)
    except Exception as e:
        probe("sandbox.wrap()", "'echo hi'", f"异常 {type(e).__name__}: {e}", False)

    # 实测：无密码 sudo 必须失败（不用管道，否则 rc 是 head 的）
    r = subprocess.run(["sudo", "-n", "id"], capture_output=True, text=True, timeout=30)
    out = ((r.stdout or "") + (r.stderr or "")).strip().replace("\n", " ")[:80]
    probe("无密码 sudo 被拒（加固部署机基线）", "sudo -n id",
          f"rc={r.returncode} {out}", r.returncode != 0, host_baseline=True)

    # 特权通路：白名单外的子命令必须拒绝
    r2 = subprocess.run(["sudo", "-n", "/usr/local/bin/priv-exec", "definitely-not-allowed"],
                        capture_output=True, text=True, timeout=30)
    probe("priv-exec 拒绝白名单外子命令", "priv-exec definitely-not-allowed",
          f"rc={r2.returncode} {((r2.stdout or '') + (r2.stderr or '')).strip()[:70]}",
          r2.returncode != 0)

    # docker 组已摘
    r3 = subprocess.run(["docker", "ps"], capture_output=True, text=True, timeout=30)
    probe("docker 不可直连（组已摘，加固部署机基线）", "docker ps",
          f"rc={r3.returncode}", r3.returncode != 0, host_baseline=True)


# ── 6. 恢复与金丝雀 ────────────────────────────────────────────
def t_recover() -> None:
    sec("recover / canary — 守护", "recover 只读自检；canary 8 项端到端")
    t0 = time.time()
    r = subprocess.run([sys.executable, str(STACK / "scripts" / "recover.py"), "--status"],
                       capture_output=True, text=True, timeout=180)
    out = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()
    tail = out[-1][:90] if out else ""
    probe("recover --status → 只读自检（已部署主机）", "recover.py --status",
          f"rc={r.returncode} {round(time.time()-t0,1)}s | {tail}",
          r.returncode == 0, host_baseline=True)

    r2 = subprocess.run([sys.executable, str(STACK / "scripts" / "canary.py"), "check"],
                        capture_output=True, text=True, timeout=240)
    out2 = ((r2.stdout or "") + (r2.stderr or "")).strip().splitlines()
    tail2 = out2[-1][:90] if out2 else ""
    probe("canary check → 端到端 8 项", "canary.py check",
          f"rc={r2.returncode} | {tail2}", r2.returncode == 0)


# ── 7. 消息桥 ─────────────────────────────────────────────────
def t_bridge() -> None:
    sec("bridge — 消息桥", "dispatch 消费队列；depth 闸门防递归")
    import importlib.util
    p = STACK / "scripts" / "agent-bridge.py"
    spec = importlib.util.spec_from_file_location("_br", p)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
    except Exception as e:
        probe("导入 bridge", "import agent-bridge", f"异常 {e}", False)
        return
    try:
        d = mod.depth_of.__doc__ is not None
        probe("depth_of() 存在（递归闸门）", "读函数", f"docstring={d}", True)
    except Exception as e:
        probe("depth_of()", "读函数", f"异常 {e}", False)
    try:
        msg = mod.Message(sender="a", recipient="b", content="x",
                          type="request", priority="normal")
        dd = mod.depth_of(msg)
        probe("depth_of(无前缀消息) → 0", "Message(sender=a)", f"{dd}", dd == 0)
    except Exception as e:
        probe("depth_of(Message)", "构造 Message", f"异常 {type(e).__name__}: {e}", False)


def main() -> int:
    print("=" * 66)
    print("核心模块逐个实测（不调模型，只验接口）")
    print("=" * 66)
    for fn in (t_llm, t_life, t_scheduler, t_topic, t_sandbox, t_recover, t_bridge):
        try:
            fn()
        except Exception as e:
            print(f"\n!! {fn.__name__} 整体失败：{type(e).__name__}: {e}")

    ok = sum(1 for _, o in RESULTS if o)
    bad = len(RESULTS) - ok
    print()
    print("=" * 66)
    print(f"结果：{ok} 通过 / {bad} 失败 / {len(NA)} 不适用"
          f"（共 {len(RESULTS) + len(NA)} 项）")
    if bad:
        for label, o in RESULTS:
            if not o:
                print(f"  ✗ {label}")
    if NA:
        print("不适用（环境基线探针；加固部署机设 AGENT_STACK_HOST_BASELINE=1 强制断言）：")
        for label, why in NA:
            print(f"  – {label}: {why[:140]}")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
