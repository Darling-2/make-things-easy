#!/usr/bin/env python3
"""manager.py — 系统级管理者的 IO 层：采集全局快照、起审查会话、落决策。

它和 `scheduler.py` 的分工
--------------------------
    scheduler  确定性策略：优先级 / 9:1 配额 / 并发 / 抢占 / 准入
    manager    需要**判断**的全局问题：这次改动会不会碰到别人、共享接口、
               服务启动路径、恢复路径；验证是否配得上风险。

原来只有 scheduler，没有任何角色会"抬头看整个系统"。结果是一个任务可以
在单文件上全部通过，却悄悄改坏另一条 topic 依赖的接口。

审查不是每次都做：`ops/manager.triggers()` 用**结构判据**（共享路径、
跨 topic 写冲突、系统动作、计划内写冲突）决定要不要花这次模型调用。
触发了就 **fail-closed**：拿不到裁决 = block，不合并。

用法
----
    manager.py snapshot
    manager.py review-plan --topic <t>
    manager.py review-task --topic <t> --task <tid> [--worktree <dir>]
    manager.py review-proposal --attempt <aid>
    manager.py decisions [--topic <t>]
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parent
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_HERE))

import liveness as LIVE  # noqa: E402
import scheduler as SCHED  # noqa: E402
import topic as TOPIC  # noqa: E402
from agent_stack import llm as LLM  # noqa: E402
from agent_stack.core import capabilities as CAP  # noqa: E402
from agent_stack.core import token_budget as _TB  # noqa: E402
from agent_stack.ops import manager as MGR  # noqa: E402
from agent_stack.runtime.sandbox import secret_partition_paths  # noqa: E402
from agent_stack.runtime.sandbox import wrap_overlay_session  # noqa: E402


# v2「全局影响复核」岗位的提示词，**冻结副本**（2026-11-04 从 roles/manager.md
# 原文迁入）。roles/manager.md 现在是 v4 体检岗位（agents/manager.py 用）的
# 提示词——两个岗位不同、话术不同，不再互相读取。legacy 引擎仍在这里跑
# 复核会话，所以这份副本必须跟着 v2 的预期行为走，不跟 md 漂移。
MANAGER_REVIEW_SYS = """你是"全局影响复核者"。

> 你不是执行者，也不是"再跑一遍检查者"。
> 检查者判**这一份产物对不对**；你判**这次改动放进整个系统会不会坏事**。
> 触发你的不是关键词，是结构：共享路径、跨 topic 写集冲突、系统动作、
> 需要回滚的高风险改动、跨多目录的宽计划（见 `src/agent_stack/ops/manager.py`）。

## 你拿到什么

- **全局快照**：服务状态、HALTED、资源、调度器、所有 topic 的在飞任务、
  各 profile 的活跃会话、life 状态、冻结区、git HEAD/脏文件/worktree。
- **待审内容**：计划 / 任务改动（含 worktree diff）/ 自主改动提案。
- **触发原因**：为什么这次要你看（每条都能指到具体文件或任务）。

快照由控制面采集，**字段都可核对**；不要假设快照里没有的东西存在。

## 你只回答四件事

1. **整体影响**：会不会改变别的 topic、共享接口、服务启动路径、资源预算、
   冻结区语义？指到具体文件/字段。写"可能有影响"等于没答。
2. **并发放大**：与快照里其他在飞任务/会话会不会互相覆盖、重复劳动、
   争同一份额度（内存、并发槽、模型额度）？
3. **验证配不配得上风险**：现有验证命令能否证明关键行为？
   有没有测了不相关的东西、恒真命令、只测 happy path？
4. **回滚与下一步**：失败后怎么退；下一回合最该先做哪一件事。

## 裁决口径

| verdict | 含义 | 后果 |
|---|---|---|
| `approve` | 没有未缓解的全局风险 | 继续（建议写进 risks，不拖住能上线的改动） |
| `rework` | 必须改完再继续 | `required_changes` 要能直接执行 |
| `block` | 需要人决策，或会破坏自保/恢复路径 | 停止自动流程 |

- **证据不足就 rework/block，不要猜。** 放行一个全局改动，比拦下来贵得多。
- 不要为了显得严格而挑刺：影响面确实局限在单文件时，就 approve。
- `rework` 的修改项必须具体到「改哪个文件 / 补哪条命令 / 换成什么做法」，
  不要写"建议再完善"。

## 硬性规则

1. **只读。** 你的工具集刻意不含 terminal / code_execution / delegation
   （见 `capabilities.REVIEW_TOOLSETS`）——不是提示词约束，是能力边界。
   你能读文件、查网页、检索；仓库在你的沙箱里是 overlay，
   就算写了也不落盘。**不许要求别人替你改**，只给判断与修改项。
2. 证据要落到 `file:line` 或命令输出；`evidence` 里的每一条都要是你亲自核对过的。
3. 你看不到提出改动的一方的对话与推理——这是刻意的，按材料判。
4. 快照里显示其他 topic 正在改同一文件时，这本身就是冲突证据，
   不要因为"它可能快做完了"而 approve。

## 输出

**只输出 JSON，第一个字符必须是 `{`**，字段见调用方提示词。至少包含：

```json
{"verdict":"approve|rework|block",
 "impact":["带文件/字段的具体影响"],
 "cross_topic":["与其他 topic/任务的冲突，没有就空数组"],
 "verification_gap":["验证覆盖不到的关键行为"],
 "required_changes":["rework 时必须给出"],
 "risks":["残余风险"],
 "evidence":[{"file":"路径","line":0,"what":"核对到的事实"}],
 "next_step":"一句话",
 "reasons":["为什么这样判"]}
```
"""
from agent_stack.ops import engine as EN  # noqa: E402  当前该由哪个推进器开车
from agent_stack.ports import exec as PEXEC  # noqa: E402  唯一执行实现
from agent_stack.ports import gitcmd as GITCMD  # noqa: E402  宿主 git 硬化入口
from agent_stack.ports import filelock as FILELOCK  # noqa: E402  跨平台文件锁
from agent_stack.ports import process as PPROC  # noqa: E402  跨平台负载读数
from agent_stack.ports import state as PSTATE  # noqa: E402  唯一状态读写实现
from agent_stack.runtime import shutdown as SHUTDOWN  # noqa: E402  进程级停止旗

from agent_stack.runtime.paths import home as _paths_home

HOME = _paths_home()
STACK = Path(os.environ.get("AGENT_STACK_ROOT") or _REPO)
HERMES = HOME / ".hermes"
TOPICS = HOME / "topics"
LIFE = HOME / "life"
MANAGER_PROFILE = "manager"
# **控制面响应上限，不是会话死活判据。**
# 管理者是流水线的同步闸门：它要是一直不返回，任务也一直不走。
# 这里只约束"这次复核最多让流水线等多久"；超时后 `_session` 退回单次
# 无工具审查（180s 请求超时），裁决仍然要出。会话本身是否结束/卡死
# 仍由 liveness 读 state.db 判定，这里没有第二个秒表。
MANAGER_REVIEW_CAP_S = int(os.environ.get(
    "AGENT_STACK_MANAGER_REVIEW_CAP_S", "900") or 900)

# 同一时刻只允许一个管理者。用**阻塞 flock** 排队，不用"名额满了就拒绝"：
# 管理者是被流水线同步等待的闸门，拒绝会让并行任务被误判成"管理者阻断"，
# 而它们只是排在另一次复核后面。进程被 kill 时内核自动释放锁，不会泄漏。
REVIEW_LOCK = HOME / ".hermes" / "state" / "manager.lock"


@contextlib.contextmanager
def _review_lock():
    REVIEW_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with REVIEW_LOCK.open("a+") as fh:
        try:
            FILELOCK.lock(fh, exclusive=True)
        except OSError as exc:
            # 拿不到串行锁不能装作拿到了：并发复核会交错写决策目录。
            # 不拒绝复核（重试/权限问题不该让流水线永久卡住），但要留痕。
            print(f"[manager] 警告：复核串行锁不可用（{exc}）", file=sys.stderr)
        try:
            yield
        finally:
            try:
                FILELOCK.unlock(fh)
            except OSError:  # noqa: swallow（进程退出时内核也会释放；放锁失败不影响裁决）
                pass

#: 常驻服务里**不含推进器**：那是两个引擎二选一，写死一个就等于"Manager
#: 眼里的世界停在切换之前"。推进器由 `_services()` 从 ops.engine 现算。
SERVICES = (
    "agent-supervisor.service",
    "agent-bridge.service",
    "agent-dashboard.service",
    "hermes-dashboard.service",
    "hermes-gateway.service",
)
IN_FLIGHT = {"pending", "claimed", "running", "verifying"}


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _run(cmd: list[str], timeout: float = 8) -> tuple[int, str]:
    """只读查询的通用执行口。走 ExecPort：超时杀整组、永不抛异常。

    服务状态请走 agent_stack.ops.services（S3b），不要用本函数拼 systemctl。
    """
    r = PEXEC.run(cmd, timeout=timeout)
    return r.rc, r.all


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


def _git_tuple(args: list[str], cwd, timeout: float = 8) -> tuple[int, str]:
    """只读 git 查询的 _run 形态。仓库是 agent 可写的，status/diff
    也能触发 fsmonitor/textconv，必须走 gitcmd 硬化；危险配置被拒
    时 rc=127，调用方原有 rc 判定口径不变。"""
    r = _gitrun(args, cwd=cwd, timeout=timeout)
    return r.rc, r.all


def _json(p: Path, default):
    """读一份 JSON。走 StatePort：文件缺失/坏 JSON 返回默认值，不抛异常。"""
    return PSTATE.JsonState(p.parent).read(p.name, default)


def _services() -> dict:
    out = {}
    # 两个推进器**都列**，另外标一格"该谁开"。只列当前那个的话，
    # 双跑（最贵的那种故障）在这份快照里长得和正常状态一模一样：
    # 老引擎 inactive 是不可见的，而它其实应该既不跑也不被期待跑。
    want = EN.loop_unit()
    # S3b：逐个走统一服务层；问不到显式 unknown（旧实现空输出也归 unknown）。
    try:
        from agent_stack.ops import services
        from agent_stack.ops.loopd import service_state_text
    except Exception:  # noqa: BLE001  # noqa: swallow（服务层未就绪：全部 unknown）
        services = None
        service_state_text = None
    for unit in (*EN.LOOP_UNITS, *SERVICES):
        if services is None:
            out[unit] = "unknown"
            continue
        try:
            out[unit] = service_state_text(services.status(unit))
        except Exception:  # noqa: BLE001  # noqa: swallow（单单元异常=unknown）
            out[unit] = "unknown"
    out["loop_expected"] = want
    out["HALTED"] = (LIFE / "HALTED").exists()
    return out


def _resources() -> dict:
    la = PPROC.loadavg()
    out: dict = {"load": list(la) if la else None, "cpu": os.cpu_count()}
    try:
        from agent_stack.runtime.platform_resources import memory_status
        reading = memory_status()
        if reading.known:
            out["mem_total_mb"] = reading.total_mb
            out["mem_available_mb"] = int(reading)
    except Exception:  # noqa: BLE001  # noqa: swallow（内存遥测读不到时快照少两个字段，不影响裁决）
        pass
    try:
        du = shutil.disk_usage(HOME)
        out["disk_free_gb"] = round(du.free / 1e9, 1)
        out["disk_total_gb"] = round(du.total / 1e9, 1)
    except OSError:  # noqa: swallow（磁盘用量读不出时快照少两个字段：管理者按剩余字段裁决，不编一个数）
        pass
    return out


def _topic_inflight(tasks: dict) -> list[dict]:
    """收集处于 IN_FLIGHT 状态的任务摘要，最多 10 条。"""
    inflight: list[dict] = []
    for tid, t in tasks.items():
        st = str((t or {}).get("state") or "")
        if st not in IN_FLIGHT:
            continue
        inflight.append({
            "id": tid, "state": st, "role": t.get("role"),
            "goal": str(t.get("goal") or "")[:160],
            "write_set": [str(x) for x in (t.get("write_set") or [])][:12],
        })
        if len(inflight) >= 10:
            break
    return inflight


def _queue_pending(tdir: Path) -> int:
    """统计 topic 队列里的消息文件数；目录不可读时为 0。"""
    try:
        return sum(1 for _ in (tdir / "queue").glob("*/*.json"))
    except OSError:
        return 0


def _topics(limit: int = 30) -> list[dict]:
    out: list[dict] = []
    if not TOPICS.is_dir():
        return out
    for tdir in sorted(TOPICS.iterdir()):
        if not tdir.is_dir() or not (tdir / "meta.json").exists():
            continue
        meta = _json(tdir / "meta.json", {}) or {}
        led = _json(tdir / "ledger.json", {}) or {}
        tasks = led.get("tasks") or {}
        out.append({
            "name": tdir.name,
            "paused": bool(meta.get("paused")),
            "pause_reason": str(meta.get("pause_reason") or "")[:120],
            "pending": _queue_pending(tdir),
            "in_flight": _topic_inflight(tasks),
        })
        if len(out) >= limit:
            break
    return out


def _sessions() -> list[dict]:
    out: list[dict] = []
    for profile in ("worker", "life", MANAGER_PROFILE):
        try:
            out += LIVE.open_sessions(profile, 12)
        except Exception as exc:  # noqa: BLE001
            # 不能让管理者把"读不到"当成"没有会话"：放一条显式错误进快照。
            out.append({"profile": profile,
                        "error": f"{type(exc).__name__}: {exc}"})
    return out[:30]


def _git() -> dict:
    out: dict = {}
    rc, head = _git_tuple(["rev-parse", "--short", "HEAD"], STACK, 5)
    out["head"] = head if rc == 0 else ""
    rc, st = _git_tuple(["status", "--porcelain"], STACK, 8)
    out["dirty_files"] = len([x for x in st.splitlines() if x.strip()]) if rc == 0 else -1
    rc, lg = _git_tuple(["log", "-5", "--oneline"], STACK, 5)
    out["recent"] = lg.splitlines() if rc == 0 else []
    rc, wt = _git_tuple(["worktree", "list", "--porcelain"], STACK, 5)
    out["worktrees"] = [x[len("worktree "):] for x in wt.splitlines()
                        if x.startswith("worktree ")] if rc == 0 else []
    return out


def _life() -> dict:
    st = _json(LIFE / "state.json", {}) or {}
    out = {
        "cycles": st.get("cycles"),
        "last_run": st.get("last_run"),
        "integrated_today": len([x for x in (st.get("integrated") or [])
                                 if isinstance(x, dict)
                                 and x.get("date") == datetime.now().date().isoformat()]),
        "halted": (LIFE / "HALTED").exists(),
    }
    # 累计账按**当前该开车的引擎**读：写死 conductor.json 的话，切到 v3 之后
    # 管理者看到的 done/fails 还是 v2 那本旧账，而它会照着这数字汇报进度。
    _eng = EN.resolve()["engine"]
    lp = _json(EN.state_file(_eng), {}) or {}
    out.update({"loop_engine": _eng, "loop_done": lp.get("done"),
                "loop_fails": lp.get("fails"), "loop_stage": lp.get("stage")})
    try:
        lines = (LIFE / "needs-human.jsonl").read_text(
            encoding="utf-8", errors="replace").splitlines()[-3:]
        out["needs_human"] = [x[:240] for x in lines if x.strip()]
    except OSError:
        out["needs_human"] = []
    return out


def snapshot() -> dict:
    """全局只读快照。字段都可回到具体文件/命令，不放"估计"。"""
    sched: dict = {}
    try:
        st = SCHED.status()
        sched = {k: st.get(k) for k in
                 ("ratio", "next_class", "can_start", "can_start_why",
                  "instances", "mem_mb", "p0")}
    except Exception as exc:  # noqa: BLE001
        sched = {"error": f"{type(exc).__name__}: {exc}"}
    frozen = _json(STACK / "config" / "frozen.json", {}).get("frozen") or []
    return {
        "at": now(),
        "stack": str(STACK),
        "services": _services(),
        "resources": _resources(),
        "scheduler": sched,
        "topics": _topics(),
        "sessions": _sessions(),
        "life": _life(),
        "frozen": frozen,
        "git": _git(),
    }


# ── 审查会话 ────────────────────────────────────────────────────


def _ensure_profile() -> Path:
    """manager 自己的 profile：配置每次从 worker 复制，状态库保留。

    为什么不直接用 worker profile：manager 审查会读 worker 的历史会话
    （其中可能有执行者的推理），而且它自己的会话不该污染执行者记忆。
    为什么不全新临时目录：`liveness` 要在**宿主路径**上读 state.db 判活，
    临时目录在宿主编号之外。
    每次复制 config 是防篡改：上一轮它就算改了自己的配置，这一轮也会被
    覆盖回受管版本（真正的全局配置在 `~/.hermes` overlay 里，它碰不到）。
    """
    pdir = HERMES / "profiles" / MANAGER_PROFILE
    pdir.mkdir(parents=True, exist_ok=True)
    src = HERMES / "profiles" / "worker" / "config.yaml"
    if not src.exists():
        src = HERMES / "config.yaml"
    if src.exists():
        tmp = pdir / "config.yaml.sync"
        try:
            shutil.copy2(src, tmp)
            os.replace(tmp, pdir / "config.yaml")
        except OSError:
            # 复制失败不阻断：保留上一版配置，hermes 仍可能起得来。
            tmp.unlink(missing_ok=True)
    return pdir


def _sandbox(pdir: Path, inner: list[str],
             env: dict[str, str] | None = None) -> list[str]:
    """manager 审查会话的最小可见包装（见 sandbox.wrap_overlay_session）。

    显式可见面只有：系统必需 + hermes 工具链闭包 + `~/.hermes` 与
    仓库 overlay（读主配置/代码，改了不落盘）+ manager 自己的
    profile 真实可写（存会话状态）。仓库密钥分区与其它 profile
    在树内遮掉——审查者读不到执行者的会话库，也改不了代码；
    没点名的宿主路径（~/.ssh、其它项目）不存在。没装 bwrap 或
    `AGENT_STACK_MANAGER_SANDBOX=0` 时明确降级（stderr + obslog
    事件），不静默裸跑、更不回退全盘只读。
    """
    hide = list(secret_partition_paths(STACK))
    try:
        hide += [p for p in (HERMES / "profiles").iterdir()
                 if p.name != MANAGER_PROFILE]
    except OSError:  # noqa: swallow（profiles 还不存在就没有别的会话库可遮）
        pass
    # env 是显式声明清单（模型出口密钥）：沙箱 --clearenv 后只带
    # 安全白名单 + 声明项，宿主其它密钥不进审查会话。
    argv, note = wrap_overlay_session(
        inner, wd=STACK,
        overlay_paths=(HERMES, STACK),
        writable_paths=(pdir,),
        hide_paths=tuple(hide),
        env=env or {},
        enabled=os.environ.get("AGENT_STACK_MANAGER_SANDBOX") != "0",
        # pydeps 按 manager 会话隔离，旧共享 ~/life/pydeps 不挂入。
        pydeps=True, pydeps_key="manager",
        label="manager")
    if "降级" in note or "未隔离" in note:
        print(f"  ! manager 会话沙箱{note}", file=sys.stderr)
    return argv

def _acquire_manager_model(exclude_family: str, log_fn) -> tuple[str, bool]:
    """选 manager hermes 模型；跨家族候选为空时降级同家族并留痕。

    取模型本身抛错时退化为 profile 默认（model 为空），不阻断会话。
    """
    model = ""
    degraded = False
    try:
        picked = LLM.acquire("manager", hermes_only=True,
                             exclude_family=exclude_family)
        if not picked and exclude_family:
            degraded = True
            log_fn(f"  ! 管理者没有 {exclude_family} 之外的 hermes 模型，"
                   f"降级为同家族复核（记录里标 degraded）")
            picked = LLM.acquire("manager", hermes_only=True)
        model = str((picked or {}).get("model") or "")
    except Exception as exc:  # noqa: BLE001
        log_fn(f"  ! manager 取模型失败，用 profile 默认：{type(exc).__name__}")
    return model, degraded


def _build_manager_command(model: str, prompt: str):
    """组装 hermes 命令与两套环境：全量 env 给 wait_session，provider_env 给沙箱。"""
    inner = [str(HOME / ".local" / "bin" / "hermes"),
             "--profile", MANAGER_PROFILE,
             "-t", CAP.role_toolsets("manager"),
             "-z", prompt]
    if model:
        inner += ["-m", model]
        try:
            prov = LLM.providers.hermes_provider_of(model)
            if prov:
                inner += ["--provider", prov]
        except Exception:  # noqa: BLE001  # noqa: swallow（解析不出 provider 就用 profile 默认）
            pass
    env = {**os.environ, "AGENT_STACK_DEPTH": "1",
           "AGENT_STACK_SELF": "manager"}
    provider_env: dict[str, str] = {}
    try:
        provider_env = {str(k): str(v) for k, v in
                        (LLM.providers.hermes_env() or {}).items()}
        env.update(provider_env)
    except Exception:  # noqa: BLE001  # noqa: swallow（拿不到 provider 环境变量时用已有 env）
        pass
    return inner, env, provider_env


def _run_manager_session(argv, env: dict, log_fn) -> tuple[int, str]:
    """跑 manager 会话并在结束时释放模型槽位；会话异常归一为 rc=1。"""
    t0 = time.time()
    try:
        rc, out = LIVE.wait_session(
            argv, STACK, env=env, profile=MANAGER_PROFILE,
            since=t0, session_cwd=str(STACK),
            operator_timeout=float(MANAGER_REVIEW_CAP_S),
            log_fn=log_fn)
    except Exception as exc:  # noqa: BLE001
        rc, out = 1, f"{type(exc).__name__}: {exc}"
    finally:
        try:
            LLM.release("manager")
        except Exception:  # noqa: BLE001  # noqa: swallow（槽位回收失败由下一次调用重新计算）
            pass
    return rc, out


def _direct_review(prompt: str, exclude_family: str,
                   degraded: bool) -> tuple[str, str, bool]:
    """会话不可用且未停机时的单次直连 JSON 审查兜底；调用失败返回 block JSON。"""
    try:
        d = LLM.complete_json(
            prompt, kind="review", agent="manager",
            exclude_family=exclude_family,
            system=MANAGER_REVIEW_SYS,
            max_tokens=_TB.MANAGER_TOKENS, timeout=180) or {}
    except Exception as exc:  # noqa: BLE001
        return (f'{{"verdict":"block","reasons":["manager 调用失败：'
                f'{type(exc).__name__}"]}}',
                "unavailable", degraded)
    return json.dumps(d, ensure_ascii=False), "direct", degraded


def _session(prompt: str, log_fn=print,
             exclude_family: str = "") -> tuple[str, str, bool]:
    """起一个带工具的 manager 会话，返回 (输出, 模型, 是否降级)。

    `exclude_family`：**复核也要跨家族**。管理者看的是全局影响，但仍然
    可能是同一个底座在给自己判分；能排除就先排除。排到没有任何候选时
    **降级并留痕**，而不是直接阻断——管理者超时/无模型已经会让流水线停摆，
    再因为"找不到第二个家族"把正常改动全部 block，代价大于收益。

    收工期间**会话和单次直连调用都不发**：这条函数的兜底分支会走
    `LLM.complete_json`，只在 `wait_session` 设闸等于把"别起会话"变成
    "改花一次直连 HTTP"，最坏等满 `MANAGER_REVIEW_CAP_S`——那正是把
    优雅停止拖过 `TimeoutStopSec` 的东西。返回的第二个位置用 `"stopped"`
    当模型名，调用方据此知道"这一版没审过"，而不是"审了但没通过"。
    """
    if SHUTDOWN.requested():
        return (f"停止中：管理者复核未跑（{SHUTDOWN.reason()}）", "stopped",
                False)
    pdir = _ensure_profile()
    model, degraded = _acquire_manager_model(exclude_family, log_fn)
    inner, env, provider_env = _build_manager_command(model, prompt)
    # 沙箱内只声明出口密钥；wait_session 的 env 供降级裸跑路径用。
    argv = _sandbox(pdir, inner, env=provider_env)
    rc, out = _run_manager_session(argv, env, log_fn)

    if rc == 0 and (out or "").strip():
        return out, model or "profile-default", degraded

    # **收工期间不许退到"单次直连审查"。** 入口那道闸门只挡住"还没开工"的
    # 那一半；信号落在 `wait_session` 里面时 rc=-15，而下面这条兜底会真的
    # 发一次 180 秒的 HTTP——正好睡过 `TimeoutStopUSec`。模型网关自己也查
    # 旗（`gateways/model/gateway.py:Gateway.chat`），但那只会把返回变成
    # `__ERROR__ STOPPED`，调用方读成"审了，审出个错误"；这里要的是
    # **"这一版压根没审过"**，所以按旗改判，而不是等网关给字符串。
    if SHUTDOWN.requested():
        log_fn(f"  ⇢ 停止中：管理者复核不退回单次审查（{SHUTDOWN.reason()}；"
               f"会话 rc={rc}）")
        return (f"停止中：管理者复核未跑成（{SHUTDOWN.reason()}）", "stopped",
                degraded)

    tail = " ".join((out or "").split())
    log_fn(f"  ! manager 会话不可用（rc={rc}），退回单次审查"
           + (f"；最后输出：{tail[-600:]}" if tail else ""))
    return _direct_review(prompt, exclude_family, degraded)


def review(scope: str, payload: dict, *, topic: str = "", diff: str = "",
           ident: str = "", cls: str = "P1", exclude_family: str = "",
           log_fn=print) -> dict:
    """审查一次；返回带 verdict 的字典。触发后**任何失败都按 block**。"""
    # 快照必须在拿到锁**之后**采集：排队等另一次复核时系统会变，
    # 拿排队前的快照判"当前全局影响"等于用旧地图找新路。
    with _review_lock():
        snap = snapshot()
        reasons = MGR.triggers(scope, payload, snap, topic)
        head = {"scope": scope, "topic": topic, "at": now(),
                "triggered": bool(reasons), "trigger_reasons": reasons}
        if not reasons:
            log_fn(f"  · 管理者免审（{scope}）：无全局影响触发条件")
            return {**head, "verdict": "approve", "skipped": True,
                    "reasons": ["无全局影响触发条件"]}

        log_fn(f"  · 管理者审查（{scope}）：{reasons[0]}")
        key = (f"manager-{scope}-{topic or 'life'}-"
               f"{os.getpid()}-{int(time.time())}")
        # **控制面名额**：不占总并发。否则满并发时管理者永远起不来，
        # 所有需要全局审核的改动会被自己的资源策略永久堵死。
        ok, why = SCHED.register_control("manager", key, cls=cls)
        if not ok:
            v = {**head, "verdict": "block", "skipped": False,
                 "reasons": [f"管理者名额不可用（fail-closed）：{why}"]}
            _record(topic, scope, ident, v)
            return v
        try:
            prompt = MGR.build_prompt(scope, payload, snap, reasons,
                                      diff=diff, topic=topic)
            raw, used, _degraded = _session(
                prompt, log_fn=log_fn, exclude_family=exclude_family)
            if used == "stopped":
                # 收工：这一版**根本没审过**。记 approve 等于"没验证当验证
                # 通过"，记 block 等于把一次计划内的重启写成管理者的结论，
                # 还会在复核记录里留一条假判决。所以给 stopped、**不写记录**，
                # 账本由调用方在收尾时一并保持原状
                # （收工时不作结论，与任务线同一口径）。
                return {**head, "verdict": "stopped", "skipped": True,
                        "model": used,
                        "reasons": [f"停止中：管理者复核未跑"
                                    f"（{SHUTDOWN.reason()}）"]}
            v = MGR.parse_verdict(raw)
            if v.get("parse_error"):
                # 解析失败必须留证据：否则运维只看到"block"，不知道是模型
                # 没按 schema 回、还是会话根本没产出。尾部进记录，方便复查。
                tail = " ".join((raw or "").split())[-1500:]
                v["raw_tail"] = tail
                log_fn("  ! 管理者输出无法解析为 JSON；原始输出尾部："
                       + (tail[-500:] or "（空）"))
        finally:
            try:
                SCHED.unregister(key)
            except Exception as exc:  # noqa: BLE001
                # 控制面槽位没释放会让后续复核排队变慢，不能静默。
                print(f"[manager] 警告：复核槽位回收失败（{exc}）", file=sys.stderr)
        v.update(head)
        v["model"] = used
        # 复核到底跨没跨家族——和盲审一样写进记录，事后能复查。
        # `direct` / `profile-default` 拿不到确切模型名，只能记 None。
        _mf = ("" if used in ("direct", "profile-default", "unavailable")
               else LLM.family(used))
        v["producer_family"] = exclude_family
        v["model_family"] = _mf
        v["cross_family"] = (None if not exclude_family or not _mf
                             else _mf != exclude_family)
        # 要求了排除、却拿不到"确证跨了"（None）也要标 degraded——
        # "没验证"不能当成"验证通过"。
        v["degraded"] = bool(
            _degraded or (bool(exclude_family) and v["cross_family"] is not True))
        v["snapshot_at"] = snap.get("at")
        _record(topic, scope, ident, v)
        log_fn(f"    → {v.get('verdict')}｜"
               f"{str((v.get('reasons') or [''])[0])[:100]}")
        return v


def _record(topic: str, scope: str, ident: str, v: dict) -> str:
    root = (TOPICS / topic) if topic else LIFE
    return MGR.write_record(root, scope, ident or topic or scope, v)


def review_plan(topic: str, goal: str, tasks: list[dict], *,
                cls: str = "P1", log_fn=print) -> dict:
    payload = {
        "goal": goal,
        "tasks": [{
            "id": t.get("id"), "role": t.get("role") or "executor",
            "goal": str(t.get("goal") or "")[:500],
            "write_set": [str(x) for x in (t.get("write_set") or [])][:20],
            "verify_commands": [str(x) for x in (t.get("verify_commands") or [])][:6],
            "depends_on": t.get("depends_on") or [],
        } for t in tasks],
    }
    return review("plan", payload, topic=topic, ident=topic, cls=cls,
                  log_fn=log_fn)


def review_task(topic: str, task: dict, changed: list[str], *,
                diff: str = "", evidence: str = "", cls: str = "P1",
                producer_model: str = "", log_fn=print) -> dict:
    # 生产者家族由调用方给（任务自己的执行模型）。拿不到就空 = 不排除，
    # 但记录里 cross_family 会是 None，不会被误读成"已经跨了"。
    _fam = ""
    if producer_model:
        try:
            _fam = LLM.family(producer_model)
        except Exception:  # noqa: BLE001  # noqa: swallow（生产者家族判不出记空串不排除候选，记录里cross_family为None）
            _fam = ""
    payload = {
        "id": task.get("id"), "role": task.get("role"),
        "goal": str(task.get("goal") or "")[:800],
        "write_set": [str(x) for x in (task.get("write_set") or [])][:20],
        "changed": [str(x) for x in (changed or [])][:30],
        "verify_commands": [str(x) for x in (task.get("verify_commands") or [])][:8],
        "verify_evidence": str(evidence or "")[:2000],
    }
    return review("task", payload, topic=topic,
                  diff=diff, ident=f"{topic}-{task.get('id')}", cls=cls,
                  exclude_family=_fam, log_fn=log_fn)


def review_proposal(aid: str, proposal: dict, verdict: dict, *,
                    cls: str = "P1", log_fn=print) -> dict:
    payload = {
        "aid": aid,
        "kind": proposal.get("kind"),
        "problem": str(proposal.get("problem") or "")[:500],
        "action": str(proposal.get("action") or "")[:1500],
        "targets": proposal.get("targets") or [],
        "acceptance": proposal.get("acceptance") or [],
        "risk": proposal.get("risk"),
        "rollback": str(proposal.get("rollback") or "")[:800],
        "verify_commands": proposal.get("verify_commands") or [],
        "audit_verdict": {k: verdict.get(k) for k in
                          ("verdict", "confidence", "defects", "reasons")},
        "attempt_dir": str(LIFE / "attempts" / aid),
    }
    return review("proposal", payload, topic="", ident=aid, cls=cls,
                  log_fn=log_fn)


# ── CLI ─────────────────────────────────────────────────────────
def diff_text(wd: Path, paths: list[str], limit: int = 8000) -> str:
    """真实改动：已跟踪文件给 `git diff`，未跟踪的新文件给内容。

    不要拿"整份文件"冒充 diff——审查者要判断的是**这次改了什么**，
    整份文件会让它把既有代码也算成这次的风险。
    """
    paths = [str(x) for x in (paths or []) if str(x).strip()]
    if not paths:
        return ""
    rc, out = _git_tuple(["diff", "HEAD", "--no-color",
                          "--", *paths[:20]], wd, 10)
    body = out if rc in (0, 1) else ""
    for rel in paths[:20]:
        if f" b/{rel}" in body or f"diff --git a/{rel} b/{rel}" in body:
            continue
        p = wd / rel
        try:
            if p.is_file() and p.stat().st_size <= 200_000:
                body += (f"\n### 新文件 {rel}\n"
                         f"{p.read_text(encoding='utf-8', errors='replace')}\n")
        except OSError:  # noqa: swallow（单个新文件读不到就跳过，diff 主体仍在）
            continue
    return body[:limit] + ("\n…（已截断）" if len(body) > limit else "")


def _diff(wd: Path, paths: list[str]) -> str:
    return diff_text(wd, paths)


def _cmd_snapshot() -> int:
    print(json.dumps(snapshot(), ensure_ascii=False, indent=1, default=str))
    return 0


def _cmd_review_plan(a: argparse.Namespace) -> int:
    plan = _json(TOPICS / a.topic / "plan.json", {}) or {}
    v = review_plan(a.topic, str(plan.get("goal") or ""),
                    plan.get("tasks") or [])
    print(json.dumps(v, ensure_ascii=False, indent=1, default=str))
    return 0 if v.get("verdict") == "approve" else 1


def _cmd_review_task(a: argparse.Namespace) -> int:
    led = TOPIC.ledger_load(a.topic)
    task = (led.get("tasks") or {}).get(a.task)
    if not task:
        sys.exit(f"账本里没有任务 {a.topic}/{a.task}")
    wd = Path(a.worktree) if a.worktree else Path("")
    changed = []
    if a.worktree:
        _rc, out = _git_tuple(["status", "--porcelain"], wd, 8)
        changed = [x[3:].strip() for x in out.splitlines() if x.strip()]
    v = review_task(a.topic, task, changed,
                    diff=_diff(wd, changed) if a.worktree else "")
    print(json.dumps(v, ensure_ascii=False, indent=1, default=str))
    return 0 if v.get("verdict") == "approve" else 1


def _cmd_review_proposal(a: argparse.Namespace) -> int:
    d = LIFE / "attempts" / a.attempt
    prop = _json(d / "proposal.json", {}) or {}
    ver = _json(d / "verdict.json", {}) or {}
    if not prop:
        sys.exit(f"没有提案：{d / 'proposal.json'}")
    v = review_proposal(a.attempt, prop, ver)
    print(json.dumps(v, ensure_ascii=False, indent=1, default=str))
    return 0 if v.get("verdict") == "approve" else 1


def _cmd_decisions(a: argparse.Namespace) -> int:
    root = (TOPICS / a.topic) if a.topic else LIFE
    files = sorted((root / "manager").glob("*.json"))[-10:]
    for f in files:
        d = _json(f, {}) or {}
        print(f"{f.name}  {d.get('verdict')}  "
              f"{str((d.get('reasons') or [''])[0])[:80]}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(prog="manager")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("snapshot")
    p1 = sub.add_parser("review-plan"); p1.add_argument("--topic", required=True)
    p2 = sub.add_parser("review-task"); p2.add_argument("--topic", required=True)
    p2.add_argument("--task", required=True); p2.add_argument("--worktree", default="")
    p3 = sub.add_parser("review-proposal"); p3.add_argument("--attempt", required=True)
    p4 = sub.add_parser("decisions"); p4.add_argument("--topic", default="")
    a = ap.parse_args()

    if a.cmd == "snapshot":
        return _cmd_snapshot()
    if a.cmd == "review-plan":
        return _cmd_review_plan(a)
    if a.cmd == "review-task":
        return _cmd_review_task(a)
    if a.cmd == "review-proposal":
        return _cmd_review_proposal(a)
    if a.cmd == "decisions":
        return _cmd_decisions(a)
    return 1


if __name__ == "__main__":
    sys.exit(main())
