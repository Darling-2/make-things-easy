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

# 仓库根：优先 env；否则**按本文件定位**。写死 `~/agent-stack` 会让
# "仓库不在默认位置"的部署（开发机、测试夹具、迁移目录）把所有维护任务
# 指向一个不存在或过期的旧副本——任务照样"成功"派出，只是跑的不是本仓库。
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

# 顺序 = 优先级。同一天同时到期时，先做便宜的、影响面小的。
TASKS: dict[str, dict] = {
    # 备份排第一：它最便宜（6 秒 / 22MB），而**丢了就找不回来**。
    # 排在维护后面意味着"维护跑太久 → 备份被推迟 → 恰恰在最需要它的时候没有"。
    "backup": {
        "every_h": 24,
        "cmd": [PY, str(STACK / "scripts" / "backup.py")],
        "timeout": 600,
        "why": "状态备份（git bundle 已校验 + life/topics 归档），保留最近 7 份",
    },
    # 夜间汇总：纯事实底稿（合并了什么/失败几件/检查者各触发几次/提交了哪些）。
    # 模型自己写的"阶段小结"也追加到同一个文件，两者互补——
    # 模型会漏会美化，这份不会。
    "nightly_report": {
        "every_h": 12,
        "cmd": [PY, str(STACK / "scripts" / "nightly-report.py"),
                "--hours", "12"],
        "timeout": 300,
        "why": "夜间汇总（纯事实底稿 + 推送），追加到 ~/life/reports/nightly-<日期>.md",
    },
    # 交付质量基线（2026-11-13）：零额度只读账本出 first_pass/中位耗时/
    # 闸门命中账。此前**没有任何自动调用点**（闸门存在但没人开门的又一例）
    # ——baseline 断了夜，console 质量卡就停在旧文件上（实测 11-13 读到的
    # 还是 11-12 的档），最近 7 天口径（closed_recent 等）也没有分母。
    # 长期记忆库管理（2026-11-14）：INDEX/陈旧引用每周一刷；状态卡每日刷新
    # （flow 启动也会刷——双保险防"其他 agent 读到过时信息"）。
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
    # 长期卫生周检（2026-11-15）：放任迭代的项目有五类典型失控——样式不复用/
    # 硬编码泛滥/重复逻辑/冗余残留/文档过期。增长有闸（lint 的 dup-logic、
    # docscheck 的 docs-stale-path、reuse-search 写前搜），存量没人看——
    # 本任务是那个"每周看一眼"的侦察口：死代码候选/小重复/魔法数字/
    # 前端样式重合。报告型（退出码恒 0），不拦门，发现项落
    # ~/life/hygiene/report-<日期>.json。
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
    # 投递≠生效：仓库里的 config/systemd/skill 与设备上的那份是否还一致。
    # `install.sh --check` 是**只读**的（实测：跑完之后 ~/.hermes/config.yaml 的 md5
    # 和两个常驻单元的 active 状态一字不变），1.65 秒，所以可以跑得勤。
    # 为什么排这么前：这个项目反复踩的坑都是"改了文件但没投递"——doctor 只看仓库，
    # 单元文件写的是 Install 段的目标，两边都好看起来是对的。
    # 而这条**原来没有任何自动调用点**（只有人手动 `agent-stack install` 和开发机测试），
    # 也就是说"闸门存在但没人开门"，2026-11-04 逐条查出来的。
    "drift_check": {
        "every_h": 12,
        "cmd": ["/usr/bin/bash", str(STACK / "install.sh"), "--check"],
        "timeout": 180,
        "why": "投递≠生效：config/单元/skill 与设备实际是否一致（install.sh --check，只读）",
    },
    # 队列清理：**没有任何定时器/任务在调它**，只能人手动跑。
    # 实测 2026-11-02：`human` 队列积了 16 条 response——它们不触发执行，
    # 但会一直躺着，直到有人想起来跑一次 gc。这类"只增不减"的目录
    # 不接进周期任务，迟早会把磁盘和可读性一起吃掉。
    "queue_gc": {
        "every_h": 24,
        "cmd": [PY, str(STACK / "scripts" / "queue-gc.py"), "--days", "1"],
        "timeout": 120,
        "why": "清理过期/孤儿队列消息（response 回执、从没被认领的 request）",
    },
    # 目录整洁（2026-11-12）：每个实体一个文件夹是设计，垃圾在周边——
    # 闭环/隔离 topic 的陈旧 worktree 检出、life 根下零引用死残留、
    # /tmp 回归临时目录。tidy.py 默认只报告，--gc 才动手；允许清单里的
    # 文件逐个 grep 过零引用，归档不删除；在飞相位的 worktree 永不碰。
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
    # 管理者巡检（2026-11-07）：确认每个工作流正常且符合预期，错误时调整。
    # 第一段纯程序扫描（零模型成本），有异常才起管理者会话做决策，
    # 程序执行白名单动作（retry/intervene/escalate，各类每轮 ≤2）。
    # 为什么 every_h=2：审计发现 failed topic 的陪葬 pending 平均 27h 无人管；
    # 2h 是"引擎犯错到管理者纠偏"的最长窗口，模型成本只在有异常时发生。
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
    # 供给自学习：从 calls.jsonl 学限速节奏/按 kind 质量/供应商突发，
    # 写 config/model-supply.json 供 policy 排序消费（读端按签名缓存，
    # 学完即生效）。只读账本+原子写，任何时候跑都安全。
    # skill 资产盘点：只读。Curator 管"新鲜度"（stale/归档），这里管
    # "漂移/缺元数据/幽灵提及"——profile 副本落后于全局库时 agent 用的
    # 还是旧版，这类问题只有盘点头才看得见。
    "skills_audit": {
        "every_h": 168,
        "cmd": [PY, str(STACK / "scripts" / "skills-audit.py"), "--json"],
        "timeout": 300,
        "why": "393 个 skill 分散在全局库与 3 个 profile 副本里，"
               "漂移与缺元数据只有盘点才发现",
    },
    # `hermes sessions optimize`（FTS 段合并 + VACUUM）**不排期**，只手工做。
    # 原来这条注册在表里，注释写着"state.db 被占用时它自己会拒，下轮再来"——
    # 那个前提是错的：它拒完就返回 rc=1，而这套系统 7×24 有活写者，"下轮再来"
    # 就是永远不来。实测 2026-11-06 两次都是 2 秒 rc=1，`due.json` 上留着一个
    # 永远修不好的红：一个恒红的闸门不是"提醒"，是训练人去忽略 rc=1。
    # 而它能省的空间也量过了：主库 freelist 103 页 ≈ 0.4MB；worker 库 11 天
    # 679 会话共 94MB（≈8.5MB/天），盘上还有 399G 空闲——按这个速率几十年
    # 都轮不到"空间不够"。真要做要在**停掉 gateway/dashboard 的窗口**里跑：
    #     ~/.local/bin/hermes sessions optimize
    # （`--force` 会在有写者时重写存储，上游明说这会让所有 agent 拒绝接活。）
    # 供应链漏洞扫描（OSV.dev，只读查询 + 本地清单比对）。
    # 执行体是 `scripts/security-audit.py` 而不是直接调 hermes：hermes 的
    # 退出码表达的是"发现了漏洞"，和 due 的"任务跑砸了"撞在同一个字段上，
    # 于是 doctor 把一次成功的扫描报成维护失败，而真正要人看的 CRITICAL
    # 清单没人接。原因与接法写在那个文件的 docstring 里。
    # v6.5.2 全自愈（用户口径 2026-11-13）：扫描+自愈一体——CRITICAL
    # 自动升级（代际回滚兜底）+验证链；失败×3 才升级 needs-human；
    # 上游阻塞转 upstream-watch 盯梢台账，解锁即自动走全流程。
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
    # 全量供给重建：网关 DB 里新增/下线模型、上游改了 RPM/RPD、榜单变了，
    # 都只有重读 DB 才知道。它不探活（不花额度），只做三件事：
    # 把 728 个启用模型全部纳入 rank、生成逐模型限额、按 kind 重排。
    "supply_sync": {
        "every_h": 24,
        "cmd": [PY, str(STACK / "scripts" / "model-supply-sync.py")],
        "timeout": 600,
        "why": "静态 rank 会把 700+ 免费模型锁成 67 个 alive；"
               "逐模型限额与按任务类型排行必须从上游 DB 重建",
    },
    # 确定性回归套件（`tests/run-local.py`：81 个文件、约 2600 条 check，
    # 离线、不调模型、不花额度）。
    #
    # 为什么必须由这里跑：这套闸门原来**没有任何自动调用点**——
    # `systemd/*.service` 里没有一处执行 tests/，只有 agent 自觉手跑时才绿。
    # "有测试"和"测试在守"是两件事：2026-11-06 把整条交付线卡死在终审的
    # 浅评审判据（读错会话库、执行工具名对不上）就是带着零覆盖合进 main 的，
    # 而它红的第一信号本该是这里的 rc。
    #
    # 排最后：它最贵（实测 7 分钟）。红了会落在 `due.json` 与
    # `agent-stack doctor` 的"最近一次维护失败"行里，不需要再发明一套报警。
    # `tests/unit/*` 里有一处问 systemd 要入口路径，靠推进器环境里的用户总线
    # （实测 XDG_RUNTIME_DIR / DBUS_SESSION_BUS_ADDRESS 都在）；从没有总线的
    # shell 里手跑会得到一条与本仓库无关的红。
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
        # 本机专属脚本（如 probe-all.py，发布副本刻意排除）在新克隆上
        # 不存在：跳过派发而不是每周期必失败一次。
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
        # 先筛选再排序，否则未达门槛的队首会饿死后面已满足条件的任务。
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
            # 超期多久（小时）。`None` = 从来没跑过，比任何数字都严重。
            # doctor 拿它判红：到期本身可能是"推进器刚起来还没轮到"，
            # 而**超过一个整周期**只有一种解释——没有人调用 due。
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
            # 给 doctor 那一类"要按字段判"的消费者用。打印人看的表格没法判红黄，
            # 而靠 grep 表头迟早和列宽一起漂移——同一个坑在 providers-status 踩过。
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
        # `--reason`：推进器派发时要把**为什么**带进账本，否则 due.json 里
        # 全是"手动"——事后看"这一轮备份是谁做的"就只有一个错的答案。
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
