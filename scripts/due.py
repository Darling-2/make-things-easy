#!/usr/bin/env python3
"""due.py — 到期任务：把"定时器"换成"条件触发"。

为什么不要定时器
----------------
定时器只认日历，不认系统状态：
  · 任务正跑到一半，它照样 fork 一个进程去抢内存/额度；
  · 用户在用机器，它照样调模型；
  · 系统刚重启，它按老日历再跑一遍；
  · 每次都是一次性进程，上一轮看到的东西这一轮全丢。

这里改成"到期条件 + 空闲时才做"：
    推进器每轮先干活，**只有当它说"没活"时**才问一句"有没有到期的维护任务"，
    然后把这一件交给一个独立的 transient 单元（`agent-due`）去跑，自己不陪着等。
这样维护永远不会和真实工作抢资源，不会因为日历而空转；而推进器在维护跑着的时候仍然
每轮看一次 topic，人插话照样抢得动（就地阻塞跑的旧写法做不到这一点：TASKS 的超时最长 3600s）。

调用点只有一份实现：`agent_stack.ops.loopd.idle_maintenance()`，v2（conductor）和
v3（flow）都调它。切到 v3 那天这一句被漏抄了，结果是备份/日审/队列 GC 静默停了两三天
而推进器心跳一切正常——所以两边不再各抄一遍，见 `tests/unit/test_due_dispatch.py`。

任务清单
--------
**以下面的 `TASKS` 为准，`due.py status` 读的也是它**——这里原来另抄了一份表格，
写着"五个任务"，而 TASKS 早就不止那五项（`nightly_report`、`queue_gc` 加进来时没人回头改文档）。
一份会漂移的第二事实源比没有文档更坏：读的人会以为清单就是那五项。

新加任务时注意两件事：
  · 顺序 = 优先级（同时到期时先做便宜的、影响面小的），`backup` 排最前因为它
    最便宜（6 秒 / 22MB）而**丢了就找不回来**；
  · `cmd` 必须是**只读或幂等**的：这条路径会在任何空闲时刻跑，包括人正在用机器时。

状态写在 `~/life/due.json`：`{任务名: {last_run: iso, last_rc: int, last_s: 秒, reason}}`。
坏文件不会让系统停摆——读不到就当作"从来没跑过"，跑一次后会重建。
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
from agent_stack.ports import state as PSTATE  # 唯一状态实现
from agent_stack.runtime.paths import home as _paths_home, life_dir

HOME = _paths_home()
STACK = Path(os.environ.get("AGENT_STACK_ROOT")
             or Path(__file__).resolve().parents[1])
LIFE = life_dir()
STATE = LIFE / "due.json"
EVENTS = LIFE / "events"

PY = sys.executable or "/usr/bin/python3"


def _scale() -> float:
    """周期节律乘数（面板 `due.scale`）：<1 更勤，>1 更懒。读不到面板就按 1.0。

    这套 cadence 原来是源码里的常数（24/12/24/20/168/168/168 小时）。168 的
    真实含义是"模型清单一周才刷新一次"——免费上游的可用性一天变好几回，
    排期表过期一周，模型选择质量就跟着过期一周。「多久醒一次做维护」应该由
    运行时决定：网页端那个"不限量"预设管住了主循环，管不到这里的常数。
    """
    try:
        from agent_stack import limits as _L
        v = float(_L.overlay_due())
        return v if 0.05 <= v <= 10.0 else 1.0
    except Exception:  # noqa: BLE001  面板坏了按原节律跑，不能把维护全停掉  # noqa: swallow（due节律面板坏了按1.0倍原节律跑，维护任务不停摆）
        return 1.0

TASKS: dict[str, dict] = {
    "backup": {
        "every_h": 24,
        "cmd": [PY, str(STACK / "scripts" / "backup.py")],
        "timeout": 600,
        "why": "状态备份（git bundle 已校验 + life/topics 归档），保留最近 7 份",
    },
    "nightly_report": {
        "every_h": 12,
        "cmd": [PY, str(STACK / "scripts" / "nightly-report.py"),
                "--hours", "12"],
        "timeout": 300,
        "why": "夜间汇总（纯事实底稿 + 推送），追加到 ~/life/reports/nightly-<日期>.md",
    },
    "memory_manager": {
        "every_h": 168,
        "cmd": [PY, str(STACK / "scripts" / "memory_manager.py"), "--index"],
        "timeout": 300,
        "why": "长期记忆库 INDEX 周更（knowledge/ 条目标题+字数倒序）",
    },
    "memory_stale": {
        "every_h": 168,
        "cmd": [PY, str(STACK / "scripts" / "memory_manager.py"), "--stale"],
        "timeout": 300,
        "why": "记忆条目里引用的脚本/测试已不存在的陈旧检测",
    },
    "hygiene": {
        "every_h": 168,
        "cmd": [PY, str(STACK / "scripts" / "hygiene.py")],
        "timeout": 300,
        "why": "长期卫生周检（报告型）：死代码候选/小重复/魔法数字/样式重合的存量侦察",
    },
    "system_status": {
        "every_h": 24,
        "cmd": [PY, str(STACK / "scripts" / "system_status.py")],
        "timeout": 120,
        "why": "系统状态卡（life/SYSTEM-STATUS.md）：版本/指标/最近交付，"
               "让自主探索与外部 agent 读到「现在」",
    },
    "eval_baseline": {
        "every_h": 24,
        "cmd": [PY, str(STACK / "scripts" / "eval_baseline.py")],
        "timeout": 300,
        "why": "交付质量基线（只读账本零额度）：first_pass/中位/闸门命中账，落 ~/life/eval/baseline-<日期>.json",
    },
    "drift_check": {
        "every_h": 12,
        "cmd": ["/usr/bin/bash", str(STACK / "install.sh"), "--check"],
        "timeout": 180,
        "why": "投递≠生效：config/单元/skill 与设备实际是否一致（install.sh --check，只读）",
    },
    "queue_gc": {
        "every_h": 24,
        "cmd": [PY, str(STACK / "scripts" / "queue-gc.py"), "--days", "1"],
        "timeout": 120,
        "why": "清理过期/孤儿队列消息（response 回执、从没被认领的 request）",
    },
    "deliverables": {
        "every_h": 24,
        "cmd": [PY, str(STACK / "scripts" / "collect_deliverables.py")],
        "timeout": 300,
        "why": "交付物集中：补收钩子遗漏的已交付 topic + 重建 INDEX/index",
    },
    "tidy": {
        "every_h": 72,
        "cmd": [PY, str(STACK / "scripts" / "tidy.py"), "--gc"],
        "timeout": 300,
        "why": "目录整洁：陈旧 worktree 回收 + life 死残留归档 + /tmp 临时目录",
    },
    "manager_patrol": {
        "every_h": 2,
        "cmd": [PY, str(STACK / "scripts" / "manager_patrol.py")],
        "timeout": 900,
        "why": "管理者巡检：工作流收敛性/参与缺岗/烧尽/失联 → 决策与调整（留痕）",
    },
    "checker_calibration": {
        "every_h": 6,
        "cmd": [PY, str(STACK / "scripts" / "eval_checker.py"), "--absorb"],
        "timeout": 450,
        "why": "可核免费余量吸收：检查者合成fixture标定，无余量或P0-P2时零调用",
    },
    "daily_review": {
        "every_h": 20,
        "cmd": [PY, str(STACK / "scripts" / "daily_review.py"), "run"],
        "timeout": 1200,
        "why": "昨天的改动有没有把系统搞坏",
    },
    "maintenance": {
        "every_h": 96,
        "cmd": [PY, str(STACK / "scripts" / "maintenance.py")],
        "timeout": 1800,
        "why": "技能维护 / 会话库瘦身 / 供应链扫描 / worktree 回收",
    },
    "model_refresh": {
        "every_h": 48,
        "cmd": [PY, str(STACK / "scripts" / "refresh-models.py"), "--probe"],
        "timeout": 2400,
        "why": "免费模型可用性会变，写死的顺序两周就过期",
    },
    "model_sweep": {
        "every_h": 72,
        "cmd": [PY, str(STACK / "scripts" / "probe-all.py"), "--max-age-h", "24"],
        "timeout": 3600,
        "why": "全量存活测试，把 busy 的模型重新捡回来",
    },
    "skills_audit": {
        "every_h": 168,
        "cmd": [PY, str(STACK / "scripts" / "skills-audit.py"), "--json"],
        "timeout": 300,
        "why": "393 个 skill 分散在全局库与 3 个 profile 副本里，"
               "漂移与缺元数据只有盘点才发现",
    },
    "security_audit": {
        "every_h": 168,
        "cmd": [PY, str(STACK / "scripts" / "patch-selfheal.py")],
        "timeout": 2400,
        "why": "扫描+自愈一体：CRITICAL 自动升级+验证+失败回滚；只收自愈失败",
    },
    "supply_watch": {
        "every_h": 24,
        "cmd": [PY, str(STACK / "scripts" / "patch-selfheal.py"), "watch"],
        "timeout": 2400,
        "why": "被上游 pin 阻塞的包每日查解锁，解锁即自动自愈",
    },
    "supply_learn": {
        "every_h": 6,
        "cmd": [PY, str(STACK / "scripts" / "model-learn.py")],
        "timeout": 300,
        "why": "免费上游的限速节奏要从自己的 429 经验里学——"
               "policy 排序消费这份经验（间距/供应商分散/按 kind 质量）",
    },
    "supply_sync": {
        "every_h": 24,
        "cmd": [PY, str(STACK / "scripts" / "model-supply-sync.py")],
        "timeout": 600,
        "why": "静态 rank 会把 700+ 免费模型锁成 67 个 alive；"
               "逐模型限额与按任务类型排行必须从上游 DB 重建",
    },
    "regression_suite": {
        "every_h": 24,
        "cmd": [PY, str(STACK / "tests" / "run-local.py")],
        "timeout": 1200,
        "why": "确定性闸门只有被定时跑才算闸门——离线不花钱，没有理由不跑",
    },
}


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _sp():
    return PSTATE.JsonState(STATE.parent)


def _load() -> dict:
    d = _sp().read(STATE.name, None)
    return d if isinstance(d, dict) else {}


def _save(d: dict) -> None:
    _sp().write(STATE.name, d)


def _age_h(name: str, st: dict) -> float:
    rec = st.get(name) or {}
    ts = str(rec.get("last_run") or "")
    if not ts:
        return float("inf")
    try:
        return (time.time() - datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").timestamp()) / 3600
    except ValueError:
        return float("inf")


def _event_due() -> set[str]:
    """业务事件可以把某个任务提前：模型全挂时不该等一周。"""
    out: set[str] = set()
    try:
        for f in EVENTS.glob("*.json"):
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001  # noqa: swallow（事件文件写到一半（崩在写的途中）就当没发生：这次不提前触发模型重排，下个周期按时间照判）
                continue
            ev = str(d.get("event") or d.get("kind") or "")
            if ev in ("model-exhausted", "models-down"):
                out.update({"model_refresh", "model_sweep"})
    except OSError:  # noqa: BLE001  # noqa: swallow（目录读不了 = 没有事件）
        pass
    return out


def next_due(*, eligible=None) -> dict | None:
    """最早到期且满足派发条件的任务。"""
    st = _load()
    forced = _event_due()
    best = None
    best_over = -1.0
    scale = _scale()
    for name, spec in TASKS.items():
        _script = (spec.get("cmd") or [None, None])[1]
        if _script and str(_script).endswith(".py") \
                and not Path(str(_script)).exists():
            continue
        age = _age_h(name, st)
        need = float(spec["every_h"]) * scale
        if name not in forced and age < need:
            continue
        task = {"name": name,
                "reason": "从未跑过" if age == float("inf") else f"距上次 {age:.0f}h",
                "age_h": 1e9 if age == float("inf") else age,
                "need_h": need, **spec}
        if name in forced:
            task.update(reason="事件触发（模型全挂）", age_h=1e9, need_h=0.0)
        if eligible is not None and not eligible(task):
            continue
        if name in forced:
            return task
        over = 1e9 if age == float("inf") else age - need
        if best is None or over > best_over:
            best, best_over = task, over
    return best


def run(task: dict) -> dict:
    """执行一个到期任务，记状态，写事件。**不抛异常**（维护失败不该停主循环）。"""
    name = str(task.get("name") or "?")
    cmd = list(task.get("cmd") or [])
    t0 = time.time()
    rc, out = 1, "没有命令"
    if len(cmd) > 1 and str(cmd[1]).endswith(".py") \
            and not Path(str(cmd[1])).exists():
        rc, out = 0, (f"跳过：{Path(str(cmd[1])).name} 不在发布树"
                      "（本机诊断脚本缺席，clean-skip 不抛子进程缺失错误）")
    else:
        try:
            r = PEXEC.run(cmd, capture_output=True, text=True,
                          timeout=int(task.get("timeout") or 1800),
                          cwd=str(STACK))
            rc = r.returncode
            out = ((r.stdout or "") + (r.stderr or "")).strip()
        except subprocess.TimeoutExpired:
            rc, out = 124, f"超时（{task.get('timeout')}s）"
        except Exception as exc:  # noqa: BLE001
            rc, out = 1, f"{type(exc).__name__}: {exc}"
    dur = round(time.time() - t0, 1)

    st = _load()
    st[name] = {"last_run": now(), "last_rc": rc, "last_s": dur,
                "reason": task.get("reason") or ""}
    _save(st)
    try:
        EVENTS.mkdir(parents=True, exist_ok=True)
        (EVENTS / f"due-{name}.json").write_text(
            json.dumps({"event": "due-task-done", "task": name, "rc": rc,
                        "at": now(), "s": dur}, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001  # noqa: swallow（事件写不下不影响任务本身）
        pass
    return {"name": name, "rc": rc, "s": dur, "out": out[-800:],
            "reason": task.get("reason") or ""}


def status() -> list[dict]:
    st = _load()
    rows = []
    sc = _scale()
    for name, spec in TASKS.items():
        age = _age_h(name, st)
        rec = st.get(name) or {}
        need = float(spec["every_h"]) * sc
        rows.append({
            "name": name,
            "every_h": round(need, 1),
            "base_every_h": spec["every_h"],
            "scale": sc,
            "age_h": None if age == float("inf") else round(age, 1),
            "due": age >= need,
            "overdue_h": None if age == float("inf")
            else round(max(0.0, age - need), 1),
            "last_run": rec.get("last_run") or "",
            "last_rc": rec.get("last_rc"),
            "why": spec["why"],
        })
    return rows


def main() -> int:
    argv = sys.argv[1:]
    cmd = argv[0] if argv else "status"
    if cmd == "status":
        if "--json" in argv:
            print(json.dumps(status(), ensure_ascii=False))
            return 0
        for r in status():
            flag = "到期" if r["due"] else "  -"
            age = "从未" if r["age_h"] is None else f"{r['age_h']}h"
            print(f"  {r['name']:<14} {flag}  周期 {r['every_h']}h  已过 {age:<7} "
                  f"rc={r['last_rc']}  {r['why']}")
        return 0
    if cmd == "run":
        t = next_due()
        if not t:
            print("没有到期的任务")
            return 0
        print(f"执行 {t['name']}（{t['reason']}）…")
        r = run(t)
        print(f"  rc={r['rc']} 耗时 {r['s']}s")
        print("  " + (r["out"] or "").replace("\n", "\n  ")[:1200])
        return 0 if r["rc"] == 0 else 1
    if cmd == "force" and len(argv) > 1:
        name = argv[1]
        if name not in TASKS:
            print(f"没有这个任务：{name}")
            return 1
        reason = (argv[argv.index("--reason") + 1]
                  if "--reason" in argv and argv.index("--reason") + 1 < len(argv)
                  else "手动")
        r = run({"name": name, "reason": reason, **TASKS[name]})
        print(f"  rc={r['rc']} 耗时 {r['s']}s\n  " + (r["out"] or "")[:1200])
        return 0 if r["rc"] == 0 else 1
    print("用法：due.py [status [--json]|run|force <name> [--reason 文本]]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
