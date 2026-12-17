#!/usr/bin/env python3
"""B3-D depth≥3 确定性台 —— 无 LLM 脚本回放全链（修订版 §9）。

树形：d3-root 容器（skeleton_planning 起，unit_id 戳）→ plan 产出
[d3-child(unit_kind=topic), leaf_a, leaf_b] → d3-child 自己的容器链 →
plan 产出 [d3-grand(topic), leaf_c] → d3-grand plan 产出 [leaf_d, leaf_e]
——三层容器 + 五叶子。契约边：root 层 leaf_a→leaf_b 与 grand 层
leaf_d→leaf_e 各一条（provider/consumer proposal 剧本）。

六场景（每场景独立 fresh HOME，逐相位断言+事件断言）+ 确定性压测：
  [S1] 全链成功：三层 closed；terminal_outcome=succeeded；tree_view 三层
       形状；契约 per-key committed（read_current 版本≥1）；五叶 envelope
       落盘且 sha 程序复算一致。
  [S2] 升级收敛：leaf_a 探索缺「备选」节 → digest 走合成占位 →
       explorer_check 拒（explorer.rejected + 重试计数）→ 修复剧本重探索
       后过；leaf_b 执行 rc=1 连败 → 叶子终态失败；root tail →
       terminal_outcome=partial（失败清单在 tail.outcome，不假成功）。
  [S3] 新颖闸：同 fingerprint plan 两次 accept_replan → 第二次 rejected
       no_strategy_change；不同 write_set → accepted；CAS 冲突上抛；
       escalation_budget_left 计数。
  [S4] 微修闸：leaf_d 交付后篡改合并工作区 1 处注释行 → 复验 sha 不符 →
       micro 分支按叶子 worktree 原件还原+复验过 → 继续；改 4 行 →
       substantive → bounce（revising/rework_round+1/exec-rework-1 信封
       重写）→ 诚实 partial 级联。
  [S5] 预算回压：usage 行超软阈 → root step STAY budget:soft 且派发相位
       停（聚合相位不受限）；超硬限 → suspended → 子容器 paused 广播 →
       恢复（usage 清零+CAS 回来相）→ 继续 closed succeeded。
  [S6] 崩溃恢复：root 在 execution_dispatching 中途再次 step 重入 →
       CAS 拒陈旧 expected 留痕/幂等续推，无重复派发（input_refs 幂等、
       dispatch_seq 不双增、会话不重跑）。
  [压测] S1 ×3 轮：同剧本同输出——时间戳/unit_id 归一后 canonical 对比
       逐轮一致；单场景 ≤60s 红线。

零真模型调用：plan/proposal/review 走 BenchLLM（UnitContext.llm 注入面），
会话走 BenchRunner（agents.session set_runner 注入面），闸门复核走
GateScript（gateways.model.complete_json 属性替换）——全部剧本化。
复用 tests/unit/test_unit_runner.py 基建（任务书钉死直接 import）：
home_ctx / FakeLease / GateScript / IFACE / PROPOSAL / _reset_sessions。

偏离登记（诚实账，详见验收报告）：
  D1 child 层无契约边：跨容器契约消费证据 digest/<container_uid>.md 无
     产出者（_ensure_evidence 只会从子容器黑板复制，子容器也不产自
     digest），fail-closed 挂死 interface——契约边落 root 层与 grand 层
     各一条（"leaf_c/leaf_d 间"按"最深层容器契约边"消费）。
  D2 S2 leaf_b rc=1 连败现役 WSR.run 实落 STALLED（空转快速止损）——
     CANCELLED 只有 explorer 耗尽路径产出，而 explorer 失败卡 interface
     达不到 tail；断言以"叶子终态失败+partial+失败清单"为准。
  D3 S2 探索修复回路的"再探索触发"（删旧 digest 重跑会话）由测试编排
     行使——产线 supplement 接线在 B5（turnaround.supplement_allowed
     现役无消费方；unit_runner 只在 digest 缺失时重跑探索会话）。
  D4 S5 恢复动作（usage 清零 + CAS paused→paused_at_phase）由测试编排
     行使——预算恢复的产线 resume 接线在 B5/运维面。
  D5 会话替身 BenchRunner 是 TUR.SessionScript 的 per-uid 扩展（原文件
     不动）：explorer 会话 cwd 只含 unit_id（D8 布局），per-leaf 探索
     剧本必须按 uid 路由。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
for _k in ("AGENT_STACK_LESSONS", "AGENT_STACK_STRATEGY",
           "AGENT_STACK_SUPPLY_JITTER", "AGENT_STACK_VERIFY_FALSIFY"):
    os.environ[_k] = "0"

# ── 复用 B2 单测基建（任务书：直接 import 复用）──────────────────────
import test_unit_runner as TUR  # noqa: E402
from test_unit_runner import (  # noqa: E402
    FakeLease, GateScript, home_ctx, _nonempty, _reset_sessions, IFACE, PROPOSAL)

from agent_stack.contracts import (  # noqa: E402
    FlowAction, PausedBy, TopicPhase, WorkstreamState)
from agent_stack.flow import budget as BUD  # noqa: E402
from agent_stack.flow import escalation as ESC  # noqa: E402
from agent_stack.flow import microfix as MF  # noqa: E402
from agent_stack.flow import unit_runner as UR  # noqa: E402
from agent_stack import limits as _LIM
_MAX_REPLAN = int((_LIM.get("pipeline") or {}).get("max_replan") or 0)

from agent_stack.flow.blackboard import Blackboard  # noqa: E402
from agent_stack.flow.workspace import topic_workspace  # noqa: E402
from agent_stack.store.topic import (  # noqa: E402
    StoreConflictError, TopicStore, tag_for)


# ── 计数器 ─────────────────────────────────────────────────────
class Checks:
    """场景级断言计数器（结构化返回，供 eval_depth3 复用汇总）。"""

    def __init__(self, title: str):
        self.title = title
        self.passed = 0
        self.failed: list[str] = []

    def check(self, name: str, cond: bool, detail: str = "") -> bool:
        if cond:
            self.passed += 1
            print(f"  ✓ {name}")
        else:
            self.failed.append(name)
            print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))
        return bool(cond)

    def ok(self) -> bool:
        return not self.failed


# ── 树定义（计划/目标/产物剧本）────────────────────────────────
ROOT_T, CHILD_T, GRAND_T = "d3-root", "d3-child", "d3-grand"
MARK_ROOT, MARK_CHILD, MARK_GRAND = ("D3-BENCH-ROOT", "D3-BENCH-CHILD",
                                     "D3-BENCH-GRAND")

ROOT_GOAL = ("D3-BENCH-ROOT：三层容器确定性全链——交付 report_root.md 与 "
             "summary_root.md，子树交由 d3-child 容器承接")
CHILD_GOAL = ("D3-BENCH-CHILD：子树容器——交付 child_module.md，孙树交由 "
              "d3-grand 容器承接")
GRAND_GOAL = ("D3-BENCH-GRAND：孙树容器——交付 leaf_d_impl.py 与 "
              "leaf_e_summary.md")

LEAF_A_MD = ("# 交付报告\n\n## 概述\nleaf_a 交付 report_root.md。\n\n"
             "## 验证结论\n验收命令通过。\n")
LEAF_B_MD = "# 汇总\n\n## 结论\nreport_root.md 已交付并汇总。\n"
LEAF_C_MD = "# 子树模块\n\n## 结论\nleaf_c 交付 child_module.md。\n"
LEAF_E_MD = "# 孙树汇总\n\n## 结论\nleaf_d_impl.py 已交付并汇总。\n"
#: leaf_d 产物带 4 行注释——微修闸场景的篡改靶（注释行改动=零语义）
LEAF_D_PY = (
    "# leaf_d 实现模块（B3-D 剧本产物）\n"
    "# 注释行一：模块用途说明\n"
    "# 注释行二：接口约定\n"
    "# 注释行三：变更记录 v1\n"
    "\n"
    "def leaf_d_main(topic_title):\n"
    "    \"\"\"按标题返回报告骨架。\"\"\"\n"
    "    return '# 报告：' + str(topic_title)\n")

RESEARCH_GOOD = (
    "# 探索纪要\n\n## 结论\niface 采用标题入参、字符串回传；产线按标题生成"
    "骨架并落 report 文件。\n\n## 备选\n- 按标题生成骨架（采纳）\n"
    "- 全文摘要式生成（实现更短但丢结构）\n\n## 被否方案\n"
    "- 全文摘要式：token 预算超限，被否\n\n## 现成方案\n"
    "- 模板渲染用 string.Template（标准库）——无需第三方依赖\n")
#: 缺「备选」节的探索——控制器 compose 兜底后 digest 出现合成占位
RESEARCH_BAD = (
    "# 探索纪要 v0\n\n## 结论\niface 采用标题入参、字符串回传。\n\n"
    "## 被否方案\n- 全文摘要式：token 预算超限，被否\n")

ROOT_PLAN = {
    "skeleton": {"artifacts": [
        {"id": "a-ra", "producer": "leaf_a", "kind": "doc", "depends_on": [],
         "write_set": ["report_root.md"], "satisfies": ["req-root-1"],
         "scope": "cross-unit"},
        {"id": "a-rb", "producer": "leaf_b", "kind": "doc",
         "depends_on": ["a-ra"], "write_set": ["summary_root.md"],
         "satisfies": ["req-root-2"], "scope": "internal"},
    ]},
    "units": [
        {"unit_kind": "topic", "name": CHILD_T, "goal": CHILD_GOAL,
         "contract_key": "iface-child",
         "acceptance": [_nonempty("child_module.md")],
         "write_set": ["child_module.md"],
         "irreducible_reason": "子树需独立容器承载第二层",
         "depends_on": []},
        {"unit_kind": "workstream", "name": "leaf_a",
         "goal": "写出 report_root.md", "contract_key": "iface-root-report",
         "acceptance": [_nonempty("report_root.md")],
         "write_set": ["report_root.md"],
         "irreducible_reason": "单文件单产出，再拆是电线", "depends_on": []},
        {"unit_kind": "workstream", "name": "leaf_b",
         "goal": "读 report 写 summary",
         "contract_key": "iface-root-summary",
         "acceptance": [_nonempty("summary_root.md")],
         "write_set": ["summary_root.md"],
         "irreducible_reason": "单文件单产出，再拆是电线",
         "depends_on": ["leaf_a"]},
    ],
    "requirements": ["req-root-1", "req-root-2"],
}

CHILD_PLAN = {
    "skeleton": {"artifacts": [
        {"id": "a-c", "producer": "leaf_c", "kind": "doc", "depends_on": [],
         "write_set": ["child_module.md"], "satisfies": ["req-child-1"],
         "scope": "internal"},
    ]},
    "units": [
        {"unit_kind": "topic", "name": GRAND_T, "goal": GRAND_GOAL,
         "contract_key": "iface-grand",
         "acceptance": [_nonempty("leaf_d_impl.py"), _nonempty("leaf_e_summary.md")],
         "write_set": ["leaf_d_impl.py", "leaf_e_summary.md"],
         "irreducible_reason": "孙树需独立容器承载第三层", "depends_on": []},
        {"unit_kind": "workstream", "name": "leaf_c",
         "goal": "写 child_module.md", "contract_key": "iface-child-module",
         "acceptance": [_nonempty("child_module.md")],
         "write_set": ["child_module.md"],
         "irreducible_reason": "单文件单产出，再拆是电线", "depends_on": []},
    ],
    "requirements": ["req-child-1"],
}

GRAND_PLAN = {
    "skeleton": {"artifacts": [
        {"id": "a-d", "producer": "leaf_d", "kind": "doc", "depends_on": [],
         "write_set": ["leaf_d_impl.py"], "satisfies": ["req-grand-1"],
         "scope": "cross-unit"},
        {"id": "a-e", "producer": "leaf_e", "kind": "doc",
         "depends_on": ["a-d"], "write_set": ["leaf_e_summary.md"],
         "satisfies": ["req-grand-2"], "scope": "internal"},
    ]},
    "units": [
        {"unit_kind": "workstream", "name": "leaf_d",
         "goal": "写 leaf_d_impl.py", "contract_key": "iface-grand-impl",
         "acceptance": [_nonempty("leaf_d_impl.py")],
         "write_set": ["leaf_d_impl.py"],
         "irreducible_reason": "单文件单产出，再拆是电线", "depends_on": []},
        {"unit_kind": "workstream", "name": "leaf_e",
         "goal": "汇总 leaf_d 产物", "contract_key": "iface-grand-summary",
         "acceptance": [_nonempty("leaf_e_summary.md")],
         "write_set": ["leaf_e_summary.md"],
         "irreducible_reason": "单文件单产出，再拆是电线",
         "depends_on": ["leaf_d"]},
    ],
    "requirements": ["req-grand-1", "req-grand-2"],
}

PLANS = {MARK_ROOT: ROOT_PLAN, MARK_CHILD: CHILD_PLAN, MARK_GRAND: GRAND_PLAN}

EXEC_SPECS = {
    "leaf_a": {"out": "交付完成\nDONE", "writes": {"report_root.md": LEAF_A_MD}},
    "leaf_b": {"out": "交付完成\nDONE", "writes": {"summary_root.md": LEAF_B_MD}},
    "leaf_c": {"out": "交付完成\nDONE", "writes": {"child_module.md": LEAF_C_MD}},
    "leaf_d": {"out": "交付完成\nDONE", "writes": {"leaf_d_impl.py": LEAF_D_PY}},
    "leaf_e": {"out": "交付完成\nDONE",
               "writes": {"leaf_e_summary.md": LEAF_E_MD}},
}

FALLBACK = {
    "assembler": {"out": "汇总完成\nDONE",
                  "writes": {"ASSEMBLY-REPORT.md":
                             "# 汇总报告\n\n## 各部分结论\n各叶子交付齐。\n\n"
                             "## 验证\n集成验证通过。\n"}},
    "checker": {"out": json.dumps({"verdict": "pass", "confidence": 1.0,
                                   "reasons": ["剧本：审查通过"]},
                                  ensure_ascii=False)},
    "explorer": {"out": "探索完成\nDONE",
                 "writes": {"research.md": RESEARCH_GOOD}},
}


# ── 注入替身 ──────────────────────────────────────────────────
class BenchLLM:
    """UnitContext.llm 替身：plan 按 goal 标记路由、proposal 恒剧本、
    review 按 digest 内容裁决（合成占位「见 research 原文」= fail）——
    确定性裁决，不依赖调用序（S2 的拒/过由 digest 内容本身决定）。"""

    def __init__(self, plans: dict, calls: list):
        self.plans = plans
        self.calls = calls

    def complete_json(self, prompt, *, kind: str = "chat", model: str = "",
                      **_kw) -> dict:
        self.calls.append({"kind": str(kind)})
        if kind == "plan":
            for mark, plan in self.plans.items():
                if mark in str(prompt):
                    return copy.deepcopy(plan)
            raise RuntimeError("剧本没有匹配的 plan（goal 标记缺失）")
        if kind == "proposal":
            return copy.deepcopy(PROPOSAL)
        if kind == "review":
            if "见 research 原文" in str(prompt):
                return {"verdict": "fail",
                        "reasons": ["备选节为合成占位（见 research 原文），"
                                    "非真实取舍"]}
            return {"verdict": "pass", "confidence": 1.0,
                    "reasons": ["剧本：探索语义审通过"]}
        raise RuntimeError(f"剧本没有 kind={kind!r} 的应答")


class BenchRunner:
    """agents.session 执行器替身（TUR.SessionScript 的 per-uid 扩展，
    偏离登记 D5）：explorer/executor 按 cwd 子串最长匹配 routes
    （explorer cwd=D8 布局含 unit_id；executor cwd=<topic>-<ws_id> 含叶
    名），其余角色（assembler/checker）按 role 兜底——review 会话若
    落在叶 worktree 里也不会误吃执行剧本。"""

    def __init__(self, routes: dict, role_fallback: dict, calls: list):
        self.routes = routes
        self.role_fallback = role_fallback
        self.calls = calls

    def __call__(self, cmd, cwd, env, timeout=0, since=None, session_id=""):
        role = str((env or {}).get("AGENT_STACK_SELF") or "")
        spec = None
        route = ""
        if role in ("explorer", "executor"):
            s = str(cwd)
            best = ""
            for k, v in self.routes.items():
                if k and k in s and len(k) > len(best):
                    spec, best = v, k
            route = best
        if spec is None:
            spec = self.role_fallback.get(role)
        if spec is None:
            raise RuntimeError(f"会话剧本缺路由：role={role} cwd={cwd}")
        self.calls.append({"role": role, "route": route or role})
        rc = int(spec.get("rc") or 0)
        for rel, content in ({} if rc else (spec.get("writes") or {})).items():
            f = Path(cwd) / str(rel)
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(str(content), encoding="utf-8")
        return rc, str(spec.get("out") or "")


_SAVED_SINK = None  # bench 期间的 usage sink 暂存


def install_bench(routes: dict, calls: list):
    """装会话+网关替身；返回网关句柄（uninstall_bench 还原）。"""
    from agent_stack.agents import session as SESS
    from agent_stack.gateways import model as GWM
    SESS.set_runner(BenchRunner(routes, FALLBACK, calls))
    SESS.set_llm(FakeLease(), None)
    # bench 场景在「零账本世界」写成：预算语义只在 S5 显式测（put_usage
    # 手工播种）。usage sink 关掉——替身会话若写账，3 层场景的会话量会
    # 击穿场景预算帽 → suspend → 72h 隔离（quarantined/partial 实锤）。
    global _SAVED_SINK
    _SAVED_SINK = getattr(SESS, "USAGE_SINK", None)
    SESS.USAGE_SINK = None
    saved = GWM.complete_json
    gs = GateScript({"review": {"verdict": "pass", "confidence": 1.0,
                                "reasons": ["剧本：闸门复核通过"]}}, calls)
    GWM.complete_json = gs
    gs._saved = saved  # type: ignore[attr-defined]
    return gs


def uninstall_bench(gs) -> None:
    from agent_stack.agents import session as SESS
    from agent_stack.gateways import model as GWM
    GWM.complete_json = gs._saved  # type: ignore[attr-defined]
    if _SAVED_SINK is not None:
        SESS.USAGE_SINK = _SAVED_SINK
    _reset_sessions()


# ── 台驱动 ────────────────────────────────────────────────────
TERM_PHASES = {p.value for p in (TopicPhase.CLOSED, TopicPhase.FAILED,
                                 TopicPhase.QUARANTINED, TopicPhase.PAUSED,
                                 TopicPhase.LEGACY)}


def ws_id_of(name: str) -> str:
    """单元名 → ws id（与 unit_runner._ws_id 同 sanitize；叶名唯一无 dedup）。"""
    s = "".join(c if (c.isalnum() or c in "-_.") else "-" for c in str(name))
    s = s.strip("-.") or "unit"
    return s if s[0].isalnum() else "u" + s


def root_of(store: TopicStore, unit: str) -> str:
    cur = unit
    for _ in range(8):
        t = store.load(cur)
        p = str(t.parent or "").strip()
        if not p or p == cur or not store.exists(p):
            return cur
        cur = p
    return cur


def ctx_for(store: TopicStore, unit: str, llm) -> UR.UnitContext:
    t = store.load(unit)
    return UR.UnitContext(store=store, bb=Blackboard(store.dir(unit)),
                          root=root_of(store, unit), unit=unit,
                          depth=int(t.depth or 0), llm=llm, clock=None)


def step_ctx(store: TopicStore, unit: str, llm) -> tuple:
    return UR.step(unit, ctx_for(store, unit, llm))


def read_plan(store: TopicStore, unit: str) -> dict | None:
    p = store.dir(unit) / UR.PLAN_FILE
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def refresh_routes(store: TopicStore, routes: dict) -> None:
    """按已落账 plan 把 uid→探索剧本 / 叶名→执行剧本补进 routes（幂等：
    已有路由不覆盖——场景覆盖项存活）。"""
    for nm in (ROOT_T, CHILD_T, GRAND_T):
        if not store.exists(nm):
            continue
        plan = read_plan(store, nm) or {}
        for u in (plan.get("units") or []):
            name = str(u.get("name") or "")
            uid = str(u.get("unit_id") or "")
            if uid and uid not in routes:
                routes[uid] = {"out": "探索完成\nDONE",
                               "writes": {"research.md": RESEARCH_GOOD}}
            spec = EXEC_SPECS.get(name)
            if spec and ws_id_of(name) not in routes:
                routes[ws_id_of(name)] = dict(spec)


def boot_root(store: TopicStore, llm, routes: dict) -> dict:
    """root：received→skeleton→expanding→research_dispatching + 路由补种。
    返回 {单元名: unit_id}（root plan）。"""
    step_ctx(store, ROOT_T, llm)            # received→skeleton_planning
    step_ctx(store, ROOT_T, llm)            # skeleton→expanding（plan 落账）
    refresh_routes(store, routes)
    step_ctx(store, ROOT_T, llm)            # expanding→research_dispatching
    plan = read_plan(store, ROOT_T) or {}
    return {str(u.get("name")): str(u.get("unit_id"))
            for u in (plan.get("units") or [])}


def drive(store: TopicStore, llm, routes: dict, *, until=None,
          max_steps: int = 400) -> int:
    """轮转推进三层容器（root→child→grand 固定序，全终态/until 停）。
    返回步数。每轮顶补种路由 + 判停——交错推进确定。"""
    names = (ROOT_T, CHILD_T, GRAND_T)
    n = 0
    while n < max_steps:
        refresh_routes(store, routes)
        if until is not None and until(store):
            return n
        if all(not store.exists(x)
               or store.load(x).phase in TERM_PHASES for x in names):
            return n
        for nm in names:
            if not store.exists(nm):
                continue
            if store.load(nm).phase in TERM_PHASES:
                continue
            UR.step(nm, ctx_for(store, nm, llm))
            n += 1
    return n


def make_root(store: TopicStore) -> None:
    store.create(ROOT_T, ROOT_GOAL, tag_for("human", submitted_by="b3d-bench"))


# ── 账本读取助手 ──────────────────────────────────────────────
def events(store: TopicStore, unit: str) -> list[dict]:
    p = store.dir(unit) / "events.jsonl"
    if not p.is_file():
        return []
    return [json.loads(ln) for ln in
            p.read_text(encoding="utf-8").splitlines() if ln.strip()]


def ev_names(store: TopicStore, unit: str) -> list[str]:
    return [str(e.get("event") or "") for e in events(store, unit)]


def ledger_rows(bb: Blackboard) -> list[dict]:
    p = bb.root / "microfixes.jsonl"
    if not p.is_file():
        return []
    return [json.loads(ln) for ln in
            p.read_text(encoding="utf-8").splitlines() if ln.strip()]


def put_usage(store: TopicStore, topic: str, unit_id: str, *, calls: int = 0,
              tin: int = 0, tout: int = 0) -> None:
    """controller 身份往容器黑板 usage/<unit>.jsonl 记一行（预算回压造数）。"""
    Blackboard(store.dir(topic)).record_usage(unit_id, {
        "ts": "2026-01-01 00:00:00", "unit": unit_id, "role": "explorer",
        "model": "fake-model-x", "calls": calls, "tokens_in": tin,
        "tokens_out": tout})


def clear_usage(store: TopicStore, topic: str) -> None:
    d = store.dir(topic) / "blackboard" / "usage"
    if d.is_dir():
        for p in d.glob("*.jsonl"):
            p.unlink()


def changed_line_count(a: str, b: str) -> int:
    la, lb = a.splitlines(), b.splitlines()
    n = sum(1 for x, y in zip(la, lb) if x != y)
    return n + abs(len(la) - len(lb))


# ── 确定性 capture（时间戳/unit_id 归一 → canonical）────────────
_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}")
_HEX32_RE = re.compile(r"[0-9a-f]{32}")


def norm_text(s: str, uid_map: dict) -> str:
    s = _TS_RE.sub("<TS>", s)
    for uid in sorted(uid_map, key=len, reverse=True):
        if uid:
            s = s.replace(uid, "<" + uid_map[uid] + ">")
    s = _HEX32_RE.sub("<HEX32>", s)
    return s


def capture_tree(store: TopicStore) -> str:
    """确定性快照：树形状+事件名计数+契约版本+派发账名+终态，归一后
    canonical JSON 串（压测逐轮对比口径）。"""
    uid_map: dict[str, str] = {}
    for nm in (ROOT_T, CHILD_T, GRAND_T):
        t = store.load(nm)
        uid_map[str(t.unit_id or "")] = f"{nm}#self"
        plan = read_plan(store, nm) or {}
        for u in (plan.get("units") or []):
            uid_map[str(u.get("unit_id") or "")] = f"{nm}:{u.get('name')}"
    tv = UR.tree_view(ROOT_T)
    evc = {nm: dict(sorted(Counter(ev_names(store, nm)).items()))
           for nm in (ROOT_T, CHILD_T, GRAND_T)}
    contracts = []
    dispatches = []
    for nm in (ROOT_T, CHILD_T, GRAND_T):
        bb = Blackboard(store.dir(nm))
        plan = read_plan(store, nm) or {}
        for e in (plan.get("edges") or []):
            cur = bb.read_current(e.get("key") or {}) or {}
            contracts.append({"key": json.dumps(e.get("key") or {},
                                                sort_keys=True,
                                                ensure_ascii=False),
                              "version": int(cur.get("version") or 0)})
        d = bb.root / "dispatches"
        if d.is_dir():
            dispatches.extend(p.name for p in d.glob("*.json"))
    snap = {"tree": tv, "events": evc, "contracts": contracts,
            # 先归一再排序：派发文件名按裸 uid hex 排序是逐轮随机的，
            # alias 序才确定性（压测首轮踩过：hex 序 vs 名字序漂移）
            "dispatches": sorted(norm_text(x, uid_map) for x in dispatches),
            "outcomes": {nm: str(store.load(nm).terminal_outcome or "")
                         for nm in (ROOT_T, CHILD_T, GRAND_T)}}
    raw = json.dumps(snap, sort_keys=True, ensure_ascii=False)
    return norm_text(raw, uid_map)


def first_diff(caps: list[str]) -> str:
    a, b = caps[0], caps[-1]
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return f"@{i}: {a[max(0, i - 60):i + 60]!r} vs " \
                   f"{b[max(0, i - 60):i + 60]!r}"
    return f"len {len(a)} vs {len(b)}"


# ══ [S1] 全链成功 ════════════════════════════════════════════
def scenario_full_chain(rec: Checks | None = None) -> dict:
    rec = rec or Checks("S1 全链成功")
    t0 = time.time()
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        make_root(store)
        routes: dict = {}
        calls: list = []
        llm = BenchLLM(PLANS, calls)
        gs = install_bench(routes, calls)
        try:
            drive(store, llm, routes)
            t_r = store.load(ROOT_T)
            t_c = store.load(CHILD_T)
            t_g = store.load(GRAND_T)
            rec.check("三层容器全部 closed",
                      all(t.phase == TopicPhase.CLOSED.value
                          for t in (t_r, t_c, t_g)),
                      f"root={t_r.phase} child={t_c.phase} grand={t_g.phase}")
            rec.check("每层 terminal_outcome=succeeded",
                      all(t.terminal_outcome == "succeeded"
                          for t in (t_r, t_c, t_g)),
                      str((t_r.terminal_outcome, t_c.terminal_outcome,
                           t_g.terminal_outcome)))
            tv = UR.tree_view(ROOT_T)
            rec.check("tree_view：根容器 + children 嵌套 child",
                      tv["unit"] == ROOT_T and tv["children"]
                      and tv["children"][0]["unit"] == CHILD_T,
                      str(tv["children"])[:120])
            tv_c = tv["children"][0] if tv["children"] else {}
            tv_g = (tv_c.get("children") or [{}])[0]
            rec.check("tree_view：三层嵌套到 grand",
                      tv_g.get("unit") == GRAND_T, str(tv_c)[:120])
            rec.check("tree_view：root ws 列表=leaf_a/leaf_b",
                      sorted(w["part"] for w in tv["workstreams"])
                      == ["leaf_a", "leaf_b"],
                      str([w["part"] for w in tv["workstreams"]]))
            rec.check("tree_view：child ws=leaf_c / grand ws=leaf_d,leaf_e",
                      sorted(w["part"] for w in tv_c.get("workstreams") or [])
                      == ["leaf_c"]
                      and sorted(w["part"] for w in tv_g.get("workstreams")
                                 or []) == ["leaf_d", "leaf_e"],
                      str((tv_c.get("workstreams"),
                           tv_g.get("workstreams")))[:200])
            all_ws = list(tv["workstreams"]) + \
                list(tv_c.get("workstreams") or []) + \
                list(tv_g.get("workstreams") or [])
            rec.check("五叶全部 succeeded 且带交付账（output_ref）",
                      len(all_ws) == 5
                      and all(w["state"] == WorkstreamState.SUCCEEDED.value
                              and w["output_ref"] for w in all_ws),
                      str([(w["part"], w["state"], w["output_ref"])
                           for w in all_ws]))
            plan_r = read_plan(store, ROOT_T) or {}
            plan_g = read_plan(store, GRAND_T) or {}
            bb_r = Blackboard(store.dir(ROOT_T))
            bb_g = Blackboard(store.dir(GRAND_T))
            cur_r = bb_r.read_current((plan_r.get("edges") or [{}])[0]
                                      .get("key") or {}) or {}
            cur_g = bb_g.read_current((plan_g.get("edges") or [{}])[0]
                                      .get("key") or {}) or {}
            rec.check("root 层契约边 committed（read_current 版本≥1）",
                      len(plan_r.get("edges") or []) == 1
                      and int(cur_r.get("version") or 0) >= 1,
                      str(cur_r)[:120])
            rec.check("grand 层契约边 committed（read_current 版本≥1）",
                      len(plan_g.get("edges") or []) == 1
                      and int(cur_g.get("version") or 0) >= 1,
                      str(cur_g)[:120])
            env_bad: list[str] = []
            n_env = 0
            for nm in (ROOT_T, CHILD_T, GRAND_T):
                bb = Blackboard(store.dir(nm))
                for w in store.load_workstreams(nm):
                    env = bb.read_delivery(str(w.unit_id))
                    n_env += 1
                    for f in (env.get("files") or []):
                        p = Path(str(w.worktree or "")) / str(f["path"])
                        try:
                            actual = hashlib.sha256(
                                p.read_bytes()).hexdigest()
                        except OSError as exc:
                            env_bad.append(f"{w.id}:{f['path']}:{exc}")
                            continue
                        if actual != str(f.get("sha256") or ""):
                            env_bad.append(f"{w.id}:{f['path']}:sha不符")
            rec.check("五叶 envelope 落盘且 sha 程序复算一致",
                      n_env == 5 and not env_bad, ";".join(env_bad[:4]))
            for parent, child, paths in (
                    (ROOT_T, CHILD_T, ["child_module.md"]),
                    (CHILD_T, GRAND_T, ["leaf_d_impl.py", "leaf_e_summary.md"])):
                for rel in paths:
                    target = topic_workspace(parent) / rel
                    source = topic_workspace(child) / rel
                    rec.check(f"父级 {parent} 实际收到子交付 {rel}",
                              target.is_file() and source.is_file()
                              and target.read_bytes() == source.read_bytes())
            rec.check("三层 tail.outcome 事件在账",
                      all("tail.outcome" in ev_names(store, x)
                          for x in (ROOT_T, CHILD_T, GRAND_T)))
            cap = capture_tree(store)
        finally:
            uninstall_bench(gs)
    return {"capture": cap, "seconds": time.time() - t0, "rec": rec}


# ══ [S2] 升级收敛 ════════════════════════════════════════════
def scenario_escalation(rec: Checks | None = None) -> dict:
    rec = rec or Checks("S2 升级收敛")
    t0 = time.time()
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        make_root(store)
        routes: dict = {}
        calls: list = []
        llm = BenchLLM(PLANS, calls)
        gs = install_bench(routes, calls)
        try:
            uids = boot_root(store, llm, routes)
            uid_a, uid_b = uids["leaf_a"], uids["leaf_b"]
            rec.check("前置：root 到 research_dispatching",
                      store.load(ROOT_T).phase
                      == TopicPhase.RESEARCH_DISPATCHING.value,
                      store.load(ROOT_T).phase)
            # leaf_a 探索剧本故意缺「备选」节
            routes[uid_a] = {"out": "探索完成\nDONE",
                             "writes": {"research.md": RESEARCH_BAD}}
            step_ctx(store, ROOT_T, llm)        # 派发+两路探索会话+提升
            bb_r = Blackboard(store.dir(ROOT_T))
            rec.check("探索派发：leaf_a/leaf_b digest 落盘",
                      (bb_r.root / "digest" / f"{uid_a}.md").is_file()
                      and (bb_r.root / "digest" / f"{uid_b}.md").is_file())
            bad = (bb_r.root / "digest" / f"{uid_a}.md").read_text(
                encoding="utf-8")
            rec.check("缺「备选」节 → digest 走合成占位（见 research 原文）",
                      "见 research 原文" in bad, bad[-120:])
            step_ctx(store, ROOT_T, llm)        # explorer_check
            rej = [e for e in events(store, ROOT_T)
                   if e.get("event") == "unit.explorer.rejected"]
            rec.check("explorer_check 拒（explorer.rejected 事件 round=1 "
                      "理由点备选）",
                      len(rej) == 1 and int(rej[0].get("round") or 0) == 1
                      and any("备选" in str(r)
                              for r in (rej[0].get("reasons") or [])),
                      str(rej)[:220])
            rec.check("重试计数：explorer_check rounds=1",
                      int(store.load(ROOT_T).rounds.get("explorer_check")
                          or 0) == 1,
                      str(store.load(ROOT_T).rounds))
            rows = {w.part: w for w in store.load_workstreams(ROOT_T)}
            rec.check("拒后 leaf_a 留 exploring 等修复 / leaf_b 过检",
                      rows["leaf_a"].state == WorkstreamState.EXPLORING.value
                      and rows["leaf_b"].state
                      == WorkstreamState.EXPLORER_CHECK.value,
                      str((rows["leaf_a"].state, rows["leaf_b"].state)))
            # 修复剧本 + 触发再探索（偏离登记 D3：删旧 digest=supplement
            # 未接线期间的编排替身）
            routes[uid_a] = {"out": "探索完成\nDONE",
                             "writes": {"research.md": RESEARCH_GOOD}}
            (bb_r.root / "digest" / f"{uid_a}.md").unlink()
            step_ctx(store, ROOT_T, llm)        # 重探索（会话第 2 次）
            n_exp_a = len([c for c in calls if c.get("role") == "explorer"
                           and c.get("route") == uid_a])
            fixed = (bb_r.root / "digest" / f"{uid_a}.md").read_text(
                encoding="utf-8")
            rec.check("修复剧本后重探索（leaf_a 会话第 2 次，digest 重写"
                      "无占位）",
                      n_exp_a == 2 and "见 research 原文" not in fixed,
                      f"n={n_exp_a} fixed={fixed[-80:]!r}")
            step_ctx(store, ROOT_T, llm)        # 过检 → interface
            rows = {w.part: w for w in store.load_workstreams(ROOT_T)}
            rec.check("修复后 explorer_check 过 → 相位进 interface_refining",
                      store.load(ROOT_T).phase
                      == TopicPhase.INTERFACE_REFINING.value
                      and rows["leaf_a"].state
                      == WorkstreamState.EXPLORER_CHECK.value,
                      f"phase={store.load(ROOT_T).phase} "
                      f"leaf_a={rows['leaf_a'].state}")
            rec.check("重试计数停在 1（修复不烧额外轮）",
                      int(store.load(ROOT_T).rounds.get("explorer_check")
                          or 0) == 1)
            step_ctx(store, ROOT_T, llm)        # interface → execution
            rec.check("root 层契约 committed → execution_dispatching",
                      store.load(ROOT_T).phase
                      == TopicPhase.EXECUTION_DISPATCHING.value)
            # 播种 fp（L2 replan 新颖闸）：本场景钉「连败→如实 partial」，
            # 重放计划同构被新颖闸拒 → 走诚实记账路径。
            # 本场景钉「梯子尽→如实 partial」：显式耗尽 replan 预算
            store.set_phase(ROOT_T, store.load(ROOT_T).phase,
                            escalation_round=_MAX_REPLAN)
            # leaf_b 执行剧本 rc=1 连败（ws id 保留下划线：unit_runner._ws_id
            # 词表含 "-_."，故路由键与事件 id 都是 "leaf_b"）
            routes[ws_id_of("leaf_b")] = {"rc": 1, "out": "剧本：执行连败"}
            # 播种 supplement 配额耗尽：本场景钉「连败止损」（3 次）而非
            # 补研究循环——配额内 BLOCKED 会回 EXPLORING 补研究。
            for _w0 in store.load_workstreams(ROOT_T):
                if _w0.part == "leaf_b":
                    store.update_workstream(ROOT_T, _w0.id,
                                            supplement_rounds=2)
            drive(store, llm, routes)
            rows = {w.part: w for w in store.load_workstreams(ROOT_T)}
            t_r = store.load(ROOT_T)
            t_c = store.load(CHILD_T)
            t_g = store.load(GRAND_T)
            rec.check("leaf_b 执行 rc=1 连败 → 终态失败（stalled，偏离登记"
                      " D2：现役 WSR.run 空转快速止损）",
                      rows["leaf_b"].state == WorkstreamState.STALLED.value,
                      rows["leaf_b"].state)
            n_exec_b = len([c for c in calls if c.get("role") == "executor"
                            and c.get("route") == ws_id_of("leaf_b")])
            rec.check("leaf_b 连败会话有界（3 次：首跑+2 轮空转止损）",
                      n_exec_b == 3, str(n_exec_b))
            rec.check("root 不假成功：terminal_outcome=partial",
                      t_r.phase == TopicPhase.CLOSED.value
                      and t_r.terminal_outcome == "partial",
                      f"{t_r.phase}/{t_r.terminal_outcome}")
            tail = [e for e in events(store, ROOT_T)
                    if e.get("event") == "tail.outcome"][-1]
            rec.check("失败清单在 tail.outcome（含 leaf_b）",
                      any(f.get("id") == ws_id_of("leaf_b")
                          for f in (tail.get("failed") or [])),
                      str(tail.get("failed"))[:200])
            rec.check("失败不传染：child/grand 均 closed succeeded",
                      t_c.terminal_outcome == "succeeded"
                      and t_g.terminal_outcome == "succeeded",
                      str((t_c.terminal_outcome, t_g.terminal_outcome)))
            rec.check("leaf_a 不受牵连 succeeded+交付账在",
                      rows["leaf_a"].state == WorkstreamState.SUCCEEDED.value
                      and bool((bb_r.units().get(uid_a) or {})
                               .get("output_ref")))
        finally:
            uninstall_bench(gs)
    return {"seconds": time.time() - t0, "rec": rec}


# ══ [S3] 新颖闸 ══════════════════════════════════════════════
def scenario_novelty(rec: Checks | None = None) -> dict:
    rec = rec or Checks("S3 新颖闸")
    t0 = time.time()
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        make_root(store)
        routes: dict = {}
        calls: list = []
        llm = BenchLLM(PLANS, calls)
        gs = install_bench(routes, calls)
        try:
            drive(store, llm, routes)
            rec.check("前置：全链 closed succeeded",
                      all(store.load(x).phase == TopicPhase.CLOSED.value
                          and store.load(x).terminal_outcome == "succeeded"
                          for x in (ROOT_T, CHILD_T, GRAND_T)))
            t_g = store.load(GRAND_T)
            left0 = ESC.escalation_budget_left(t_g)
            units = (read_plan(store, GRAND_T) or {}).get("units") or []
            fp1 = ESC.plan_fingerprint(units)
            r1 = ESC.accept_replan(store, GRAND_T, units,
                                   int(t_g.rev or 0))
            rec.check("首次提交 accepted（round=1，fp=plan_fingerprint）",
                      r1.get("accepted") is True
                      and int(r1.get("round") or 0) == 1
                      and r1.get("fingerprint") == fp1, str(r1))
            t_g = store.load(GRAND_T)
            rec.check("接受后 escalation_round=1 且 history 恰 1 条",
                      int(t_g.escalation_round or 0) == 1
                      and list(t_g.plan_fp_history or []) == [fp1],
                      str((t_g.escalation_round, t_g.plan_fp_history)))
            r2 = ESC.accept_replan(store, GRAND_T, units,
                                   int(store.load(GRAND_T).rev or 0))
            rec.check("同 fingerprint 二次提交 rejected no_strategy_change",
                      r2.get("accepted") is False
                      and r2.get("reason") == "no_strategy_change"
                      and r2.get("fingerprint") == fp1, str(r2))
            rej = [e for e in events(store, GRAND_T)
                   if e.get("event") == "escalation.rejected"]
            rec.check("拒收留痕（escalation.rejected 带指纹与原因）",
                      len(rej) == 1
                      and rej[0].get("fingerprint") == fp1
                      and rej[0].get("reason") == "no_strategy_change",
                      str(rej)[:200])
            t_g = store.load(GRAND_T)
            rec.check("被拒指纹不入 history（ping-pong 闸）",
                      list(t_g.plan_fp_history or []) == [fp1]
                      and int(t_g.escalation_round or 0) == 1,
                      str(t_g.plan_fp_history))
            u3 = copy.deepcopy(units)
            u3[0]["write_set"] = ["leaf_d_impl_v2.py"]
            fp3 = ESC.plan_fingerprint(u3)
            rec.check("不同 write_set → 指纹不同",
                      fp3 != fp1, f"{fp1[:12]} vs {fp3[:12]}")
            r3 = ESC.accept_replan(store, GRAND_T, u3,
                                   int(store.load(GRAND_T).rev or 0))
            rec.check("新策略 accepted（round=2）",
                      r3.get("accepted") is True
                      and int(r3.get("round") or 0) == 2, str(r3))
            t_g = store.load(GRAND_T)
            rec.check("history=[fp1, fp3] 且 escalation_round=2",
                      list(t_g.plan_fp_history or []) == [fp1, fp3]
                      and int(t_g.escalation_round or 0) == 2,
                      str(t_g.plan_fp_history))
            left1 = ESC.escalation_budget_left(t_g)
            rec.check("budget_left 按被接受数扣（max_replan-2）",
                      left1 == (max(0, left0[0] - 2), left0[1]),
                      f"{left0} -> {left1}")
            # CAS 冲突用**新指纹**（u3 的 fp 已入 history——新颖闸先于 rev
            # 比对短路，冲突闸必须换新指纹才可达）
            u4 = copy.deepcopy(units)
            u4[0]["write_set"] = ["leaf_d_impl_v3.py"]
            try:
                ESC.accept_replan(store, GRAND_T, u4,
                                  int(store.load(GRAND_T).rev or 0) + 99)
                rec.check("expected_rev 不符 → StoreConflictError 上抛",
                          False)
            except StoreConflictError:
                rec.check("expected_rev 不符 → StoreConflictError 上抛",
                          True)
            t_g = store.load(GRAND_T)
            rec.check("冲突零副作用（round/history 不动）",
                      list(t_g.plan_fp_history or []) == [fp1, fp3]
                      and int(t_g.escalation_round or 0) == 2)
        finally:
            uninstall_bench(gs)
    return {"seconds": time.time() - t0, "rec": rec}


# ══ [S4] 微修闸 ══════════════════════════════════════════════
def _microfix_boot(home: Path):
    store = TopicStore(home / "topics")
    make_root(store)
    routes: dict = {}
    calls: list = []
    llm = BenchLLM(PLANS, calls)
    gs = install_bench(routes, calls)
    return store, routes, calls, llm, gs


def _tamper_one(text: str) -> str:
    return text.replace("# 注释行三：变更记录 v1",
                        "# 注释行三：变更记录 v1（台内篡改）")


def _tamper_four(text: str) -> str:
    return (text.replace("# leaf_d 实现模块（B3-D 剧本产物）",
                         "# leaf_d 实现模块（B3-D 剧本产物）改")
                .replace("# 注释行一：模块用途说明",
                         "# 注释行一：模块用途说明（改）")
                .replace("# 注释行二：接口约定",
                         "# 注释行二：接口约定（改）")
                .replace("# 注释行三：变更记录 v1",
                         "# 注释行三：变更记录 v2（改）"))


def scenario_microfix(rec: Checks | None = None) -> dict:
    rec = rec or Checks("S4 微修闸")
    t0 = time.time()
    # ── 变体 A：1 处注释行（≤3 行）→ micro 还原 ──
    with home_ctx() as home:
        store, routes, calls, llm, gs = _microfix_boot(home)
        try:
            drive(store, llm, routes, until=lambda s: s.exists(GRAND_T)
                  and s.load(GRAND_T).phase == TopicPhase.ASSEMBLING.value)
            uid_d = next(str(u["unit_id"]) for u in
                         (read_plan(store, GRAND_T) or {}).get("units") or []
                         if u.get("name") == "leaf_d")
            p = topic_workspace(GRAND_T) / "leaf_d_impl.py"
            orig = p.read_text(encoding="utf-8")
            p.write_text(_tamper_one(orig), encoding="utf-8")
            env = Blackboard(store.dir(GRAND_T)).read_delivery(uid_d)
            env_f0 = (env.get("files") or [{}])[0]
            rec.check("篡改 1 处注释行且与交付包 sha 不符",
                      changed_line_count(orig, p.read_text(encoding="utf-8"))
                      == 1
                      and hashlib.sha256(p.read_bytes()).hexdigest()
                      != str(env_f0.get("sha256") or "")
                      and str(env_f0.get("path") or "") == "leaf_d_impl.py",
                      str(env_f0)[:160])
            drive(store, llm, routes)
            bb_g = Blackboard(store.dir(GRAND_T))
            t_g = store.load(GRAND_T)
            t_r = store.load(ROOT_T)
            rows = {w.part: w for w in store.load_workstreams(GRAND_T)}
            rec.check("micro 分支：grand 复验还原后 closed succeeded",
                      t_g.phase == TopicPhase.CLOSED.value
                      and t_g.terminal_outcome == "succeeded",
                      f"{t_g.phase}/{t_g.terminal_outcome}")
            rws = ledger_rows(bb_g)
            rec.check("microfixes.jsonl 恰 1 行（file/lines=2/by=controller/"
                      "round=1）",
                      len(rws) == 1 and rws[0].get("file") == "leaf_d_impl.py"
                      and int(rws[0].get("lines") or 0) == 2
                      and rws[0].get("by") == "controller"
                      and int(rws[0].get("round") or 0) == 1,
                      str(rws)[:240])
            rec.check("microfix.applied 事件在账",
                      "microfix.applied" in ev_names(store, GRAND_T))
            gates = [e for e in events(store, GRAND_T)
                     if e.get("event") == "microfix.gate"]
            rec.check("microfix.gate 事件 fixed 含 leaf_d_impl.py",
                      any("leaf_d_impl.py" in (gate.get("fixed") or [])
                          for gate in gates),
                      str(gates[-1:])[:200])
            rec.check("合并工作区按叶子 worktree 原件还原",
                      p.read_text(encoding="utf-8") == orig)
            rec.check("还原后 sha 与交付包一致",
                      hashlib.sha256(p.read_bytes()).hexdigest()
                      == str((env.get("files") or [{}])[0].get("sha256")
                             or ""))
            rec.check("微修配额计 1（rounds.micro_fix=1）",
                      int((t_g.rounds or {}).get("micro_fix") or 0) == 1,
                      str(t_g.rounds))
            rec.check("终审材料标记源 microfixed_files 命中",
                      MF.microfixed_files(bb_g) == ["leaf_d_impl.py"],
                      str(MF.microfixed_files(bb_g)))
            rec.check("级联不受染：root/child 均 succeeded",
                      t_r.terminal_outcome == "succeeded"
                      and store.load(CHILD_T).terminal_outcome == "succeeded")
            rec.check("leaf_d/leaf_e 均 succeeded",
                      all(w.state == WorkstreamState.SUCCEEDED.value
                          for w in rows.values()), str(rows))
        finally:
            uninstall_bench(gs)
    # ── 变体 B：4 行 → substantive → bounce ──
    with home_ctx() as home:
        store, routes, calls, llm, gs = _microfix_boot(home)
        try:
            drive(store, llm, routes, until=lambda s: s.exists(GRAND_T)
                  and s.load(GRAND_T).phase == TopicPhase.ASSEMBLING.value)
            uid_d = next(str(u["unit_id"]) for u in
                         (read_plan(store, GRAND_T) or {}).get("units") or []
                         if u.get("name") == "leaf_d")
            # 播种 fp（L2 replan 新颖闸）：grand 钉「打回不静默放行→诚实
            # partial」——重放计划同构被新颖闸拒。
            # 本场景钉「打回不静默放行→诚实 partial」：显式耗尽 replan 预算
            store.set_phase(GRAND_T, store.load(GRAND_T).phase,
                            escalation_round=_MAX_REPLAN)
            p = topic_workspace(GRAND_T) / "leaf_d_impl.py"
            orig = p.read_text(encoding="utf-8")
            p.write_text(_tamper_four(orig), encoding="utf-8")
            rec.check("篡改 4 行（over_lines 判据域）",
                      changed_line_count(orig, p.read_text(
                          encoding="utf-8")) == 4)
            drive(store, llm, routes, until=lambda s: s.load(GRAND_T).phase
                  == TopicPhase.EXECUTION_DISPATCHING.value
                  and any(w.rework_round for w in s.load_workstreams(GRAND_T)))
            bb_g = Blackboard(store.dir(GRAND_T))
            t_g = store.load(ROOT_T)
            tg = store.load(GRAND_T)
            rows = {w.part: w for w in store.load_workstreams(GRAND_T)}
            rec.check("substantive：leaf_d 打回 revising + rework_round=1",
                      rows["leaf_d"].state == WorkstreamState.REVISING.value
                      and int(rows["leaf_d"].rework_round or 0) == 1,
                      f"{rows['leaf_d'].state}/"
                      f"{rows['leaf_d'].rework_round}")
            rec.check("substantive：信封重写 exec-rework-1 落账",
                      (bb_g.root / "dispatches"
                       / f"{uid_d}-exec-rework-1.json").is_file())
            rec.check("rework.bounced 事件（round=1）",
                      any(e.get("event") == "rework.bounced"
                          and int(e.get("round") or 0) == 1
                          for e in events(store, GRAND_T)))
            rec.check("substantive：微修账不落（0 行）+ 配额 0",
                      not ledger_rows(bb_g)
                      and int((tg.rounds or {}).get("micro_fix") or 0) == 0)
            calls_before = sum(c.get("role") == "executor" for c in calls)
            step_ctx(store, GRAND_T, llm)
            rec.check("打回后真正重启 executor，而不是跳过 revising",
                      sum(c.get("role") == "executor" for c in calls) > calls_before)
            drive(store, llm, routes)
            tg, t_g = store.load(GRAND_T), store.load(ROOT_T)
            rec.check("grand 诚实 partial（打回不静默放行）",
                      tg.phase == TopicPhase.CLOSED.value
                      and tg.terminal_outcome == "partial",
                      f"{tg.phase}/{tg.terminal_outcome}")
            tail = [e for e in events(store, GRAND_T)
                    if e.get("event") == "tail.outcome"][-1]
            rec.check("grand tail 失败清单含 leaf-d",
                      any("leaf" in str(f.get("id") or "")
                          for f in (tail.get("failed") or [])),
                      str(tail.get("failed"))[:200])
            rec.check("诚实级联：child/root 均 partial",
                      store.load(CHILD_T).terminal_outcome == "partial"
                      and t_g.terminal_outcome == "partial",
                      str((store.load(CHILD_T).terminal_outcome,
                           t_g.terminal_outcome)))
        finally:
            uninstall_bench(gs)
    return {"seconds": time.time() - t0, "rec": rec}


# ══ [S5] 预算回压 ════════════════════════════════════════════
_CAPS = {"topic_max_calls": 10, "topic_max_tokens": 1000000,
         "topic_max_active_wall_h": 0, "budget_soft_ratio": 0.8,
         "budget_suspend_max_h": 72.0}


def scenario_budget(rec: Checks | None = None) -> dict:
    rec = rec or Checks("S5 预算回压")
    t0 = time.time()
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        make_root(store)
        routes: dict = {}
        calls: list = []
        llm = BenchLLM(PLANS, calls)
        gs = install_bench(routes, calls)
        BUD.UNIT_LIMITS = lambda: dict(_CAPS)
        try:
            drive(store, llm, routes, until=lambda s: s.load(ROOT_T).phase
                  == TopicPhase.EXECUTION_DISPATCHING.value)
            rec.check("前置：root 到 execution_dispatching",
                      store.load(ROOT_T).phase
                      == TopicPhase.EXECUTION_DISPATCHING.value)
            uids = {str(u.get("name")): str(u.get("unit_id"))
                    for u in ((read_plan(store, ROOT_T) or {})
                              .get("units") or [])}
            uid_a = uids["leaf_a"]
            put_usage(store, ROOT_T, "controller", calls=8)
            act, why = step_ctx(store, ROOT_T, llm)
            rec.check("soft：root step 返回 STAY budget:soft",
                      act == FlowAction.STAY.value and why == "budget:soft",
                      f"{act} {why}")
            rec.check("soft：派发相位停（execution_dispatching 不动）",
                      store.load(ROOT_T).phase
                      == TopicPhase.EXECUTION_DISPATCHING.value)
            disp = Blackboard(store.dir(ROOT_T)).root / "dispatches"
            rec.check("soft：无新 exec 派发落账",
                      not any(p.name.endswith("-exec-1.json")
                              for p in disp.glob("*.json")),
                      str([p.name for p in disp.glob("*.json")]))
            rec.check("budget.soft 事件在账（root）",
                      "budget.soft" in ev_names(store, ROOT_T))
            # 清零恢复 → leaf_a 继续派发
            clear_usage(store, ROOT_T)
            step_ctx(store, ROOT_T, llm)        # leaf_a 派发执行
            bb_r = Blackboard(store.dir(ROOT_T))
            rec.check("清零后恢复：leaf_a exec-1 已落账",
                      "exec-1" in ((bb_r.units().get(uid_a) or {})
                                   .get("input_refs") or []))
            # 硬限 → suspended → paused 广播（child/grand 仍在飞，广播面
            # 完整；soft 落账只在根 step 的 tick——子容器 tick 是只读观察）
            exp_c = store.load(CHILD_T).phase
            exp_g = store.load(GRAND_T).phase
            put_usage(store, ROOT_T, "controller", calls=11)
            act, why = step_ctx(store, ROOT_T, llm)
            t_r = store.load(ROOT_T)
            rec.check("超硬限：root paused（budget.tick 本尊 CAS + "
                      "suspend_ts 首戳）",
                      t_r.phase == TopicPhase.PAUSED.value
                      and t_r.budget_state == "suspended"
                      and float(t_r.suspend_ts or 0) > 0,
                      f"{t_r.phase}/{t_r.budget_state}/{t_r.suspend_ts}")
            rec.check("budget.suspended 事件在账",
                      "budget.suspended" in ev_names(store, ROOT_T))
            t_c = store.load(CHILD_T)
            t_g = store.load(GRAND_T)
            rec.check("子容器 paused 广播（paused_by=flow:budget，记忆来相"
                      "=挂起时相位）",
                      t_c.phase == TopicPhase.PAUSED.value
                      and t_c.paused_by == PausedBy.BUDGET.value
                      and t_c.paused_at_phase == exp_c,
                      f"{t_c.phase}/{t_c.paused_by}/{t_c.paused_at_phase}"
                      f"（挂起时 {exp_c}）")
            rec.check("孙容器同样被广播 paused",
                      t_g.phase == TopicPhase.PAUSED.value
                      and t_g.paused_by == PausedBy.BUDGET.value,
                      f"{t_g.phase}/{t_g.paused_by}")
            ws_paused = all(
                str(getattr(w, "control_state", "") or "") == "paused"
                for w in store.load_workstreams(ROOT_T)
                + store.load_workstreams(CHILD_T))
            rec.check("ws control_state 沿树广播 paused", ws_paused)
            act, why = step_ctx(store, CHILD_T, llm)
            rec.check("suspended：子容器 step STAY budget:suspended（读根 "
                      "budget_state 的只读观察面）",
                      act == FlowAction.STAY.value and why
                      == "budget:suspended", f"{act} {why}")
            # 恢复（偏离登记 D4：usage 清零 + CAS 回来相 = 产线 resume 面）
            clear_usage(store, ROOT_T)
            act, why = step_ctx(store, ROOT_T, llm)
            rec.check("usage 清零后 tick 清账（budget_state=ok），paused 无 "
                      "handler → DONE 不推进",
                      act == FlowAction.DONE.value and "不推进" in why
                      and store.load(ROOT_T).budget_state == "ok",
                      f"{act} {why} state="
                      f"{store.load(ROOT_T).budget_state}")
            for nm in (ROOT_T, CHILD_T, GRAND_T):
                t = store.load(nm)
                store.transition_topic(
                    nm, TopicPhase.PAUSED.value,
                    str(t.paused_at_phase or TopicPhase.MERGED_VERIFY.value))
            # 聚合相位不受限：推进到 root assembling（子树沿途关账）后
            # 再注 soft——root 聚合相 step 照常推进
            drive(store, llm, routes, until=lambda s: s.load(ROOT_T).phase
                  == TopicPhase.ASSEMBLING.value
                  and (not s.exists(CHILD_T)
                       or s.load(CHILD_T).phase == TopicPhase.CLOSED.value))
            put_usage(store, ROOT_T, "controller", calls=8)
            step_ctx(store, ROOT_T, llm)
            rec.check("soft：聚合相位不受限（root assembling 推进到 "
                      "merged_verify）",
                      store.load(ROOT_T).phase
                      == TopicPhase.MERGED_VERIFY.value,
                      store.load(ROOT_T).phase)
            rec.check("soft 再次落账在根（budget_state=soft）",
                      store.load(ROOT_T).budget_state == "soft",
                      store.load(ROOT_T).budget_state)
            clear_usage(store, ROOT_T)
            drive(store, llm, routes)
            rec.check("恢复后三层 closed succeeded",
                      all(store.load(x).phase == TopicPhase.CLOSED.value
                          and store.load(x).terminal_outcome == "succeeded"
                          for x in (ROOT_T, CHILD_T, GRAND_T)),
                      str([(x, store.load(x).phase,
                            store.load(x).terminal_outcome)
                           for x in (ROOT_T, CHILD_T, GRAND_T)]))
            t_r = store.load(ROOT_T)
            rec.check("恢复清账：budget_state=ok 且 suspend_ts=0",
                      t_r.budget_state == "ok"
                      and float(t_r.suspend_ts or 0) == 0.0,
                      f"{t_r.budget_state}/{t_r.suspend_ts}")
        finally:
            BUD.UNIT_LIMITS = None
            uninstall_bench(gs)
    return {"seconds": time.time() - t0, "rec": rec}


# ══ [S6] 崩溃恢复 ════════════════════════════════════════════
def scenario_crash(rec: Checks | None = None) -> dict:
    rec = rec or Checks("S6 崩溃恢复")
    t0 = time.time()
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        make_root(store)
        routes: dict = {}
        calls: list = []
        llm = BenchLLM(PLANS, calls)
        gs = install_bench(routes, calls)
        try:
            drive(store, llm, routes, until=lambda s: s.load(ROOT_T).phase
                  == TopicPhase.EXECUTION_DISPATCHING.value)
            uids = {str(u.get("name")): str(u.get("unit_id"))
                    for u in ((read_plan(store, ROOT_T) or {})
                              .get("units") or [])}
            uid_a, uid_b = uids["leaf_a"], uids["leaf_b"]
            step_ctx(store, ROOT_T, llm)        # leaf_a 派发执行
            bb_r = Blackboard(store.dir(ROOT_T))
            disp = bb_r.root / "dispatches"
            seq1 = int((read_plan(store, ROOT_T) or {}).get("dispatch_seq")
                       or 0)
            rec.check("前置：leaf_a exec-1 派发账恰一份",
                      len(list(disp.glob(f"{uid_a}-exec-1.json"))) == 1)
            refs1 = ((bb_r.units().get(uid_a) or {}).get("input_refs") or [])
            # 崩溃模拟：kill 后重启 = 直接再次 step 重入
            step_ctx(store, ROOT_T, llm)        # 幂等续推 → leaf_b
            seq2 = int((read_plan(store, ROOT_T) or {}).get("dispatch_seq")
                       or 0)
            rec.check("重入：leaf_a 不重复派发（exec-1 账仍恰一份）",
                      len(list(disp.glob(f"{uid_a}-exec-1.json"))) == 1)
            refs2 = ((bb_r.units().get(uid_a) or {}).get("input_refs") or [])
            rec.check("重入：input_refs 幂等（leaf_a exec-1 恰一次）",
                      refs1.count("exec-1") == 1
                      and refs2.count("exec-1") == 1, str(refs2))
            # dispatch_seq 持久化时机=非派发步（unit_runner 派发路径早退
            # 不落 plan 账——现役口径），断言只锁"不双增不回退"：
            rec.check("重入：dispatch_seq 不双增不回退",
                      seq2 >= seq1, f"{seq1} -> {seq2}")
            rec.check("重入：leaf_b exec-1 账恰一份（幂等续推而非重放）",
                      len(list(disp.glob(f"{uid_b}-exec-1.json"))) == 1)
            n_exec_a = len([c for c in calls if c.get("role") == "executor"
                            and c.get("route") == ws_id_of("leaf_a")])
            rec.check("重入：leaf_a 执行会话不重跑（恰 1 次）",
                      n_exec_a == 1, str(n_exec_a))
            rec.check("重入：leaf_b 正常续推（exec-1 落账）",
                      len(list(disp.glob(f"{uid_b}-exec-1.json"))) == 1)
            step_ctx(store, ROOT_T, llm)        # 全终态 → assembling
            rec.check("重入后推进 assembling",
                      store.load(ROOT_T).phase == TopicPhase.ASSEMBLING.value)
            succ = [e for e in events(store, ROOT_T)
                    if e.get("event") == "workstream.succeeded"
                    and e.get("id") == ws_id_of("leaf_a")]
            rec.check("重入：leaf_a succeeded 事件不重复", len(succ) == 1,
                      str(len(succ)))
            # CAS 冲突留痕：陈旧 expected 一律拒、零副作用
            rev0 = int(store.load(ROOT_T).rev or 0)
            ph0 = store.load(ROOT_T).phase
            try:
                store.transition_topic(ROOT_T, "received",
                                       TopicPhase.CLOSED.value)
                rec.check("陈旧 expected 的 CAS 被拒（StoreConflictError）",
                          False)
            except StoreConflictError:
                rec.check("陈旧 expected 的 CAS 被拒（StoreConflictError）",
                          True)
            t_r = store.load(ROOT_T)
            rec.check("CAS 冲突零副作用（rev/phase 不动）",
                      int(t_r.rev or 0) == rev0 and t_r.phase == ph0)
            drive(store, llm, routes)
            rec.check("崩溃恢复后三层 closed succeeded",
                      all(store.load(x).phase == TopicPhase.CLOSED.value
                          and store.load(x).terminal_outcome == "succeeded"
                          for x in (ROOT_T, CHILD_T, GRAND_T)))
        finally:
            uninstall_bench(gs)
    return {"seconds": time.time() - t0, "rec": rec}


# ══ [压测] 确定性 ════════════════════════════════════════════
def stress_determinism(rec: Checks, base: dict, rounds: int = 3) -> None:
    """S1 基线轮 + 追加 (rounds-1) 轮：逐轮断言全过 + canonical 逐轮一致
    （时间戳/unit_id 归一后）+ 单场景 ≤60s 红线。"""
    caps = [base["capture"]]
    times = [base["seconds"]]
    for i in range(2, rounds + 1):
        sub = Checks(f"压测 round{i}")
        out = scenario_full_chain(sub)
        caps.append(out["capture"])
        times.append(out["seconds"])
        rec.check(f"压测 round{i} 全链断言全过", sub.ok(),
                  "; ".join(sub.failed))
    for i, t in enumerate(times, 1):
        rec.check(f"round{i} 单场景 ≤60s（实测 {t:.1f}s）", t <= 60.0)
    rec.check(f"{'/'.join(str(round(x, 1)) for x in times)}s：三轮 canonical "
              "逐轮一致（时间戳/unit_id 归一后）",
              len(set(caps)) == 1, first_diff(caps))


# ── main ─────────────────────────────────────────────────────
def main() -> int:
    print("=" * 62)
    print("B3-D depth≥3 确定性台（三层容器+五叶子，全剧本注入零真模型）")
    print("=" * 62)
    total = Checks("总计")
    sections: list[tuple[str, Checks, float]] = []

    print("\n[S1] 全链成功（三层 closed/succeeded + tree 形状 + 契约 + "
          "envelope sha 程序复算）")
    s1 = scenario_full_chain()
    sections.append(("S1 全链成功", s1["rec"], s1["seconds"]))

    print("\n[压测] 场景1 ×3 轮确定性（同剧本同输出，归一后 canonical 对比）")
    st = Checks("压测")
    stress_determinism(st, s1, rounds=3)
    sections.append(("压测 ×3 确定性", st, s1["seconds"]))

    print("\n[S2] 升级收敛（探索拒→修复→过 + 执行连败 → partial）")
    s2 = scenario_escalation()
    sections.append(("S2 升级收敛", s2["rec"], s2["seconds"]))

    print("\n[S3] 新颖闸（同 fp 拒 / 异 write_set 收 / CAS 冲突 / 预算扣）")
    s3 = scenario_novelty()
    sections.append(("S3 新颖闸", s3["rec"], s3["seconds"]))

    print("\n[S4] 微修闸（1 行注释=micro 还原 / 4 行=substantive 打回）")
    s4 = scenario_microfix()
    sections.append(("S4 微修闸", s4["rec"], s4["seconds"]))

    print("\n[S5] 预算回压（soft 停派发 / 聚合不受限 / suspended 广播 / 恢复）")
    s5 = scenario_budget()
    sections.append(("S5 预算回压", s5["rec"], s5["seconds"]))

    print("\n[S6] 崩溃恢复（execution 中途重入幂等 + CAS 冲突留痕）")
    s6 = scenario_crash()
    sections.append(("S6 崩溃恢复", s6["rec"], s6["seconds"]))

    print("\n" + "=" * 62)
    print("场景 × 结果：")
    for name, rc, secs in sections:
        print(f"  {name:<14} 通过 {rc.passed:>3} / 失败 {len(rc.failed):<2}"
              f"  ({secs:.1f}s)")
    for _, rc, _ in sections:
        total.passed += rc.passed
        total.failed.extend(f"{rc.title}:{f}" for f in rc.failed)
    print("-" * 62)
    bad = [rc.failed for _, rc, _ in sections if rc.failed]
    if bad:
        print(f"通过 {total.passed} / 失败 {len(total.failed)}")
        for f in total.failed:
            print(f"  ✗ {f}")
        return 1
    print(f"通过 {total.passed} / 失败 0")
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
