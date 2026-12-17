#!/usr/bin/env python3
"""B2/R2-A unit_runner 容器编排单测 —— FakeLLM 剧本驱动，零真模型调用。

钉住的行为（任务书 r2 §R2-A 相位契约 / 设计附录 D4-D8）：
  [A] 模块形状：CONTAINER_HANDLERS 相位覆盖 / UnitContext 字段逐字 /
      未知相位不推进留痕 / 经典 runner.HANDLERS 未被接线（红线）
  [B] received：CAS 推进 + B0b 字段首戳（unit_id/unit_kind/depth/
      root_topic_id/budget）+ rev 递增 + 重复 CAS 冲突（StoreConflictError）
  [C] skeleton_planning 过闸主路径：骨架落黑板 + 子单元落 store + 名册 +
      契约边派生 + plan 账
  [D] 结构闸四类负例（环/写集相交/覆盖缺失/内聚违规）+ 轮数耗尽 quarantined
      （degraded=["skeleton_gate"]）+ max_total_units 闸 + 出厂预算 40
      + D5 链路收口：越界写集（../）→ U2 write_set.path_escape 经
      cohesion_check 在 gate_skeleton 带出（拒+plan_rounds 计数）
  [E] expanding 幂等空转推进
  [F] research_dispatching：生产与 TEST 同路径（B2.1 接线，无 env 闸）——
      explorer 会话（注入面剧本）真实起跑 → 材料/Digest 提升（R2-B 预检
      兼容格式）→ explorer_check 过 → explorer_check 态 → 全过推进；
      D8 目录 <worktrees>/<root>/main/<unit> 落位；explorer.run_failed
      有界重试负例（连败耗尽 → 明示取消）
  [G] interface_refining：提案 → compat 空违规 → commit_contract（B1 事务真跑，
      read_current 有版本）；负例提案程序拒收留痕（不进 arbiter）
  [H] execution_dispatching：exec 派发（contract_pins 冻结 key→version）+
      叶子委托 WSR.run → envelope 代登记（D4，sha 程序实算）；quiescent
      注入拦截；生产模式同路径起会话（替手被真实调用）
  [I] 装配尾部链主链：assembling → merged_verify（合并验收+envelope sha
      复验）→ final_review → tail_planning → closed（terminal_outcome=succeeded）
      （任务书 tail 四词 verifying/checking 无枚举值，映射见报告偏离 R2-A-D2）
  [J] tail 三态：partial（必附失败清单）/ failed
  [K] tree_view 形状（bb.units() ∪ store 状态）
  [L] 幂等：名册 unit_id 重复幂等；research 重入不重复派发；dispatch_seq
      不双增
  [M] run_once 全链驱动（缺省上下文工厂 + 注入面接管）→ outcome=succeeded

fresh tempfile HOME + FakeClock + FakeLLM 剧本；对齐 tests/_fixtures.py 的
offline_model_config 与 scripts/eval_scripted.py 的注入面
（gateways.model.complete_json 整属性替换 + agents.session set_runner/set_llm）。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
for _k in ("AGENT_STACK_LESSONS", "AGENT_STACK_STRATEGY",
           "AGENT_STACK_SUPPLY_JITTER", "AGENT_STACK_VERIFY_FALSIFY"):
    os.environ[_k] = "0"

from _fixtures import FakeClock, offline_model_config  # noqa: E402


def _nonempty(rel: str) -> str:
    """验收命令：文件存在且非空（跨平台）。

    原夹具直接写 `test -s report.md`：POSIX 没问题，但 cmd.exe 里没有
    `test`，验收恒挂 → 叶子被判 stalled，[H]/[J] 以及 import 本文件的
    验收链/交付链测试全部连带红。这里按平台给等价命令，测的还是同一条
    "验收不过不让过"的链路，不引入替身。
    """
    if os.name != "nt":
        return f"test -s {rel}"
    # 不用 `sys.executable` 的绝对路径：它有空格时会被 cmd.exe 的引号规则
    # 撕碎（实测报 '"C:\\…\\python.exe"' is not recognized）。`python` 在
    # Windows 的 PATH 上，且 `workspace.verify` 已不再把它改写成 python3。
    return ("python -c \"import os,sys;sys.exit(0 if "
            f"os.path.isfile(r'{rel}') and os.path.getsize(r'{rel}')>0 else 1)\"")


# 离线模型配置 + 终审要「另一个高 rank 检查者」：往离线 rank 副本插一个
# 必过的裁判条目与一个仅供家族解析的生产者条目（口径同 eval_scripted
# 的回放专用副本）。全程零真模型调用——只是让"选人"逻辑离线可判定。
_cfg = offline_model_config()
_rank = json.loads((_cfg / "model-rank.json").read_text(encoding="utf-8"))
_ents = [e for e in (_rank.get("entries") or [])]
if not any(e.get("model") == "ur-auditor" for e in _ents):
    _ents.insert(0, {"model": "ur-auditor", "provider": "gateway",
                     "group": "uraud", "score": 99.0, "score_src": "unit",
                     "family": "ur-aud", "tier": "strong", "free": True,
                     "alive": True, "state": "ok", "source": "unit-test",
                     "note": "unit_runner 单测固定裁判"})
    _ents.insert(1, {"model": "fake-model-x", "provider": "gateway",
                     "group": "fakemodelx", "score": 20.0,
                     "score_src": "unit", "family": "fake-producer",
                     "tier": "light", "free": True, "alive": True,
                     "state": "ok", "source": "unit-test",
                     "note": "unit_runner 单测固定生产者（仅供家族解析）"})
    _rank["entries"] = _ents
    (_cfg / "model-rank.json").write_text(json.dumps(_rank, ensure_ascii=False),
                                         encoding="utf-8")

from agent_stack import wiring  # noqa: E402
from agent_stack.contracts import FlowAction, TopicPhase, WorkstreamState  # noqa: E402
from agent_stack.contracts import ag_contract as AG  # noqa: E402
from agent_stack.flow import runner as CLASSIC  # noqa: E402
from agent_stack.flow import unit_runner as UR  # noqa: E402
from agent_stack import limits as _LIM
_MAX_REPLAN = int((_LIM.get("pipeline") or {}).get("max_replan") or 0)

from agent_stack.flow.blackboard import Blackboard  # noqa: E402
from agent_stack.store.topic import StoreConflictError, TopicStore, tag_for  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))
    return bool(cond)


def summary() -> int:
    print("\n" + "=" * 50)
    print(f"通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项：" + ", ".join(_bad))
        sys.exit(1)
    print("全部通过")
    return 0


# ── 环境与注入面 ─────────────────────────────────────────────
_ENV_KEYS = ("HOME", "AGENT_STACK_HOME", "AGENT_STACK_ROOT",
             "AGENT_STACK_TOPICS", "AGENT_STACK_LIFE_DIR",
             "AGENT_STACK_QUEUE", "AGENT_STACK_HANDOFF_DIR",
             "AGENT_STACK_PROFILE", "AGENT_STACK_TEST",
             "AGENT_STACK_WORKTREES")


@contextmanager
def home_ctx():
    """fresh tempfile HOME + TEST 闸 + FakeClock + 隔离 worktrees 根。"""
    home = Path(tempfile.mkdtemp(prefix="ur-home-"))
    saved = {k: os.environ.get(k) for k in _ENV_KEYS}
    os.environ["HOME"] = str(home)
    os.environ["AGENT_STACK_HOME"] = str(home)
    os.environ["AGENT_STACK_ROOT"] = str(home / "agent-stack")
    os.environ["AGENT_STACK_TOPICS"] = str(home / "topics")
    os.environ["AGENT_STACK_LIFE_DIR"] = str(home / "life")
    q = home / ".hermes" / "autonomous" / "message_queue"
    os.environ["AGENT_STACK_QUEUE"] = str(q)
    os.environ["AGENT_STACK_HANDOFF_DIR"] = str(home / "life" / "handoffs")
    os.environ["AGENT_STACK_PROFILE"] = "test"
    os.environ["AGENT_STACK_TEST"] = "1"
    os.environ["AGENT_STACK_WORKTREES"] = str(home / "worktrees")
    for d in (home / "topics", q, home / "life" / "handoffs"):
        d.mkdir(parents=True, exist_ok=True)
    clock = FakeClock()
    wiring.install("test", home=home, clock_port=clock)
    # 注入式执行器不写 Hermes state.db；测试夹具显式关闭 OS 沙箱，
    # 与 Windows/macOS 上的降级路径一致。沙箱本身由 test_quad_sandbox 独立验证。
    from agent_stack.core import execution as EXEC
    _prev_exec_cache = EXEC._CACHE
    EXEC._CACHE = {"engine": "hermes", "sandbox": "off",
                   "session_id_regex": ""}
    try:
        yield home
    finally:
        EXEC._CACHE = _prev_exec_cache
        UR.SESSION_QUIESCENT = None
        _reset_sessions()
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        wiring.install("prod")
        shutil.rmtree(home, ignore_errors=True)


class ScriptLLM:
    """UnitContext.llm 注入替身：按 kind 应答剧本并记账（调用序可断言）。"""

    def __init__(self, script: dict, calls: list):
        self.script = script
        self.calls = calls

    def complete_json(self, prompt, *, kind: str = "chat", model: str = "",
                      **_kw) -> dict:
        self.calls.append({"kind": str(kind), "agent": str(_kw.get("agent") or "")})
        if kind not in self.script:
            raise RuntimeError(f"剧本没有 kind={kind!r} 的应答")
        return copy.deepcopy(self.script[kind])


class FakeLease:
    """session.set_llm 的最小模型策略：acquire 恒返固定生产者名。"""

    def acquire(self, hold_key, **_kw) -> dict:
        return {"model": "fake-model-x"}

    def renew(self, _hold_key) -> bool:
        return True

    def report_failure(self, model, provider, reason) -> None:
        print(f"  (unit-test) report_failure {model}: {reason[:60]}")


class SessionScript:
    """agents.session 执行器替身：按角色（executor 叶子再按工作区名分派）
    写产物文件并回 rc=0——执行者的产出是文件，会话文本只是收尾约定。
    剧本 spec 可带 ``rc``：非 0 = 会话失败（不写产物），供 explorer
    run_failed 有界重试负例使用。"""

    def __init__(self, sessions: dict, calls: list):
        self.sessions = sessions
        self.calls = calls

    def __call__(self, cmd, cwd, env, timeout=0, since=None, session_id=""):
        role = str((env or {}).get("AGENT_STACK_SELF") or "")
        spec = self.sessions.get(role)
        if spec is None:
            raise RuntimeError(f"剧本没有角色 {role!r} 的会话脚本")
        self.calls.append({"role": role, "cwd": str(cwd)})
        s = str(cwd)
        writes = spec.get("writes") or {}
        if role == "executor":
            writes = spec.get("per_unit") or {}
            for key, w in (spec.get("by_cwd") or {}).items():
                name = Path(s).name
                if name == key or name.endswith("-" + key):
                    writes = w
                    break
        rc = int(spec.get("rc") or 0)
        for rel, content in ({} if rc else writes).items():
            f = Path(cwd) / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(str(content), encoding="utf-8")
        return rc, str(spec.get("out") or "")


def _reset_sessions():
    from agent_stack.agents import session as SESS
    SESS.set_runner(None)
    SESS.set_llm(None)


class GateScript:
    """gateways.model.complete_json 属性替身：三道闸的裁判复核按 kind 应答。"""

    def __init__(self, script: dict, calls: list):
        self.script = script
        self.calls = calls

    def __call__(self, prompt, **kw) -> dict:
        kind = str(kw.get("kind") or "")
        self.calls.append({"kind": kind, "agent": str(kw.get("agent") or "")})
        if kind not in self.script:
            raise RuntimeError(f"网关剧本没有 kind={kind!r} 的应答")
        return copy.deepcopy(self.script[kind])


def install_injections(sessions: dict, calls: list) -> GateScript:
    """装会话与网关剧本，返回 complete_json 替身（调用方负责 home_ctx 收尾，
    home_ctx 统一还原会话注入；网关属性由本函数返回的句柄 restore）。"""
    from agent_stack.agents import session as SESS
    from agent_stack.gateways import model as GWM
    SESS.set_runner(SessionScript(sessions, calls))
    SESS.set_llm(FakeLease(), None)
    saved = GWM.complete_json
    gs = GateScript({"review": {"verdict": "pass", "confidence": 1.0,
                                "reasons": ["剧本：闸门复核通过"]}}, calls)
    GWM.complete_json = gs
    gs._saved = saved  # type: ignore[attr-defined]
    _GW_SAVED.append(gs)
    return gs


_GW_SAVED: list = []


def restore_gateway():
    from agent_stack.gateways import model as GWM
    while _GW_SAVED:
        gs = _GW_SAVED.pop()
        GWM.complete_json = gs._saved


# ── 剧本数据 ─────────────────────────────────────────────────
IFACE = {"name": "iface-report",
         "params": [{"name": "topic_title", "type": "string",
                     "required": True}],
         "returns": "string"}  # returns 是类型表达式（parse_type 口径）

GOOD_PLAN = {
    "skeleton": {"artifacts": [
        {"id": "a1", "producer": "u1", "kind": "doc", "depends_on": [],
         "write_set": ["report.md"], "satisfies": ["req-1"],
         "scope": "cross-unit"},
        {"id": "a2", "producer": "u2", "kind": "doc", "depends_on": ["a1"],
         "write_set": ["summary.md"], "satisfies": ["req-2"],
         "scope": "internal"},
    ]},
    "units": [
        {"unit_kind": "workstream", "name": "u1", "goal": "写出 report.md",
         "contract_key": "iface-report",
         "acceptance": [_nonempty("report.md")],
         "write_set": ["report.md"],
         "irreducible_reason": "单文件单产出，再拆是电线",
         "depends_on": []},
        {"unit_kind": "workstream", "name": "u2", "goal": "读 report 写 summary",
         "contract_key": "iface-summary",
         "acceptance": [_nonempty("summary.md")],
         "write_set": ["summary.md"],
         "irreducible_reason": "单文件单产出，再拆是电线",
         "depends_on": ["u1"]},
    ],
    "requirements": ["req-1", "req-2"],
}

RESEARCH_MD = (
    "# u 探索纪要\n\n## 结论\niface-report 需要标题入参与字符串回传，\n"
    "产线建议按标题生成报告骨架。\n\n## 备选\n- 按标题生成骨架（采纳）\n"
    "- 全文摘要式生成\n\n## 被否方案\n- 全文摘要式：token 预算超限，被否\n")

PROPOSAL = {"assumes": [IFACE], "guarantees": [IFACE], "checks": []}

#: 单 explorer 计划（消费端=容器自身）：explorer_run 是 topic 级轮数账，
#: 单探索对象让"连败 3 次 → 取消"的计数逐 tick 确定（多探索对象共享计数）。
ONE_EXPLORER_PLAN = {
    "skeleton": {"artifacts": [
        {"id": "a1", "producer": "u1", "kind": "doc", "depends_on": [],
         "write_set": ["report.md"], "satisfies": ["req-1"],
         "scope": "cross-unit"},
    ]},
    "units": [
        {"unit_kind": "workstream", "name": "u1", "goal": "写出 report.md",
         "contract_key": "iface-report",
         "acceptance": [_nonempty("report.md")],
         "write_set": ["report.md"],
         "irreducible_reason": "单文件单产出，再拆是电线",
         "depends_on": []},
    ],
    "requirements": ["req-1"],
}

SESSIONS = {
    "explorer": {"out": "探索完成\nDONE",
                 "writes": {"research.md": RESEARCH_MD}},
    "executor": {"out": "交付完成\nDONE",
                 "by_cwd": {
                     "u1": {"report.md":
                            "# 交付报告\n\n## 概述\nu1 交付。\n\n"
                            "## 验证结论\n验收命令通过。\n"},
                     "u2": {"summary.md":
                            "# 汇总\n\n## 结论\nreport 已交付并汇总。\n"},
                 }},
    "assembler": {"out": "汇总完成\nDONE",
                  "writes": {"ASSEMBLY-REPORT.md":
                             "# 汇总报告\n\n## 各部分结论\n两个叶子交付。\n\n"
                             "## 验证\n集成验证通过。\n"}},
    "checker": {"out": json.dumps({"verdict": "pass", "confidence": 1.0,
                                   "reasons": ["剧本：审查通过"]},
                                  ensure_ascii=False)},
}


def new_container(store: TopicStore, name="urx-main",
                  goal="交付报告与汇总两份文档") -> str:
    store.create(name, goal, tag_for("human", submitted_by="r2a-test"))
    return name


def ctx_of(unit: str, llm) -> UR.UnitContext:
    store = TopicStore()
    return UR.UnitContext(store=store, bb=Blackboard(store.dir(unit)),
                          root=unit, unit=unit, depth=0, llm=llm,
                          clock=FakeClock())


def ev_types(store: TopicStore, unit: str) -> list[str]:
    p = store.dir(unit) / "events.jsonl"
    if not p.is_file():
        return []
    out = []
    for ln in p.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            out.append(str(json.loads(ln).get("event") or ""))
    return out


def with_gateway(fn):
    """装饰器：进出场配对 install/restore 网关属性替身。"""
    def wrap(*a, **kw):
        install_injections(SESSIONS, [])
        try:
            return fn(*a, **kw)
        finally:
            restore_gateway()
    return wrap


# ══ [A] 模块形状 ═════════════════════════════════════════════
def sect_a():
    print("[A] 模块形状与红线")
    want = {p.value for p in (TopicPhase.RECEIVED, TopicPhase.SKELETON_PLANNING,
                              TopicPhase.EXPANDING, TopicPhase.RESEARCH_DISPATCHING,
                              TopicPhase.INTERFACE_REFINING,
                              TopicPhase.EXECUTION_DISPATCHING,
                              TopicPhase.ASSEMBLING, TopicPhase.MERGED_VERIFY,
                              TopicPhase.FINAL_REVIEW,
                              TopicPhase.TAIL_PLANNING, TopicPhase.CLOSED)}
    check("CONTAINER_HANDLERS 覆盖 11 个容器相位（任务书 verifying/checking"
          " 映射 merged_verify+final_review，枚举无独立值）",
          set(UR.CONTAINER_HANDLERS) == want,
          f"缺：{sorted(want - set(UR.CONTAINER_HANDLERS))} 多："
          f"{sorted(set(UR.CONTAINER_HANDLERS) - want)}")
    check("UnitContext 字段=任务书逐字",
          [f.name for f in UR.UnitContext.__dataclass_fields__.values()]
          == ["store", "bb", "root", "unit", "depth", "llm", "clock"])
    check("经典机已拆除（HANDLERS 不存在）——单元相位链是唯一链",
          not hasattr(CLASSIC, "HANDLERS"),
          str(hasattr(CLASSIC, "HANDLERS")))
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        store.transition_topic(name, "received", "tagged")
        act, why = UR.step(name, ctx_of(name, ScriptLLM({}, [])))
        check("非容器相位（经典 tagged）不推进留痕",
              act == FlowAction.DONE.value and "不推进" in why, why)
        t = store.load(name)
        check("不推进后相位保持", t.phase == "tagged")
        store.transition_topic(name, "tagged", "paused")
        act, _ = UR.step(name)
        check("paused 同款不推进", act == FlowAction.DONE.value)
    from agent_stack.limits import SAFE_FALLBACK
    _units = UR.unit_limits().get("max_total_units")
    check("unit_limits 预算：出厂值 >0；面板 0 = 动态预算（不是未配置）",
          int((SAFE_FALLBACK.get("unit") or {}).get("max_total_units") or 0) > 0
          and isinstance(_units, int) and not isinstance(_units, bool)
          and _units >= 0, f"value={_units!r}")


# ══ [B] received CAS 与首戳 ══════════════════════════════════
def sect_b():
    print("[B] received：CAS 推进 + B0b 字段首戳")
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        act, why = UR.step(name, ctx_of(name, ScriptLLM({}, [])))
        t = store.load(name)
        check("received → skeleton_planning（ADVANCE）",
              act == FlowAction.ADVANCE.value
              and t.phase == TopicPhase.SKELETON_PLANNING.value, why)
        check("unit_id = uuid4().hex（32 位）",
              len(t.unit_id) == 32 and all(c in "0123456789abcdef"
                                           for c in t.unit_id), t.unit_id)
        check("unit_kind=container / depth=0 / root_topic_id=自身",
              t.unit_kind == "container" and t.depth == 0
              and t.root_topic_id == t.unit_id)
        check("根容器预算账落 meta（budget 四键）",
              set((t.budget or {}).keys()) >= {"max_calls", "max_tokens",
                                               "max_active_wall_h",
                                               "max_total_units"})
        check("rev 随 CAS 递增到 1", int(t.rev or 0) == 1)
        try:
            store.transition_topic(name, "received", "skeleton_planning")
            check("同 expected 重复 CAS 拒（StoreConflictError）", False)
        except StoreConflictError:
            check("同 expected 重复 CAS 拒（StoreConflictError）", True)
        t = store.load(name)
        check("冲突后 rev 不再递增", int(t.rev or 0) == 1)
        check("unit.phase 审计事件在账",
              ev_types(store, name).count("unit.phase") == 1)


# ══ [C] skeleton 过闸主路径 ══════════════════════════════════
def sect_c():
    print("[C] skeleton_planning 过闸：骨架+子单元+名册+边派生")
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        UR.step(name, ctx_of(name, ScriptLLM({}, [])))  # received→skeleton
        calls: list = []
        llm = ScriptLLM({"plan": GOOD_PLAN}, calls)
        act, why = UR.step(name, ctx_of(name, llm))
        t = store.load(name)
        check("skeleton_planning → expanding（ADVANCE）",
              act == FlowAction.ADVANCE.value
              and t.phase == TopicPhase.EXPANDING.value, why)
        bb = Blackboard(store.dir(name))
        sk = bb.read_skeleton()
        check("骨架落黑板 v1 且 2 工件",
              sk and sk.get("version") == 1 and len(sk["spec"]["artifacts"]) == 2)
        check("meta 记 skeleton_version/total_units",
              t.skeleton_version == 1 and t.total_units == 2)
        rows = store.load_workstreams(name)
        check("两个 workstream 行落 store", len(rows) == 2)
        u1 = next((w for w in rows if w.part == "u1"), None)
        u2 = next((w for w in rows if w.part == "u2"), None)
        check("行带 unit_id/role_phase=explorer/写集/验收命令",
              u1 and u2 and u1.unit_id and u2.unit_id
              and u1.role_phase == "explorer" and u2.role_phase == "explorer"
              and u1.write_set == ["report.md"]
              and u1.verify_commands == [_nonempty("report.md")]
              and u2.depends_on == ["u1"],
              f"u1={u1 and (u1.unit_id, u1.role_phase, u1.write_set, u1.verify_commands)} "
              f"u2={u2 and (u2.unit_id, u2.role_phase, u2.write_set, u2.depends_on)}")
        join = store.roster_join_set(name)
        check("名册 2 条 required_for_join、order_key 波次稳定",
              len(join) == 2 and all(r["required_for_join"] for r in join)
              and [r["order_key"] for r in join] == ["w00", "w01"],
              str(join))
        plan = json.loads((store.dir(name) / UR.PLAN_FILE)
                          .read_text(encoding="utf-8"))
        check("契约边派生：provider u1 → consumer u2，iface-report",
              len(plan.get("edges")) == 1
              and plan["edges"][0]["provider"] == "u1"
              and plan["edges"][0]["consumer"] == "u2"
              and plan["edges"][0]["interface_name"] == "iface-report")
        check("探索对象=边两端（u1,u2）",
              plan.get("explorers") == ["u1", "u2"])
        check("plan.kind 调用恰好 1 次",
              [c["kind"] for c in calls] == ["plan"], str(calls))
        check("unit.phase 事件记录 expanding 推进",
              "unit.phase" in ev_types(store, name))


# ══ [D] 结构闸负例 ═══════════════════════════════════════════
def _variant(mutate) -> dict:
    p = copy.deepcopy(GOOD_PLAN)
    mutate(p)
    return p


def _reject_case(h, store, name, llm, code_frag, label):
    act, why = UR.step(name, ctx_of(name, llm))
    t = store.load(name)
    evs = [json.loads(x) for x in
           (store.dir(name) / "events.jsonl").read_text(
               encoding="utf-8").splitlines() if x.strip()]
    rej = [e for e in evs if e.get("event") == "unit.skeleton.gate.rejected"]
    ok = (t.phase == TopicPhase.SKELETON_PLANNING.value and rej
          and any(code_frag in str(v) for v in rej[-1]["violations"]))
    h(label, ok,
      f"phase={t.phase} evs={[e.get('event') for e in evs[-3:]]} why={why}")


def sect_d():
    print("[D] 结构闸四类负例 + 耗尽隔离 + 预算闸")
    with home_ctx() as home:
        store = TopicStore(home / "topics")

        def fresh(name):
            new_container(store, name)
            UR.step(name, ctx_of(name, ScriptLLM({}, [])))
            return name

        def cyc(p):
            p["skeleton"]["artifacts"][0]["depends_on"] = ["a2"]
            p["skeleton"]["artifacts"][1]["depends_on"] = ["a1"]

        n1 = fresh("urx-cyc")
        _reject_case(check, store, n1, ScriptLLM({"plan": _variant(cyc)}, []),
                     "skeleton.dag_cycle", "D1 环：DAG 有环拒")

        def overlap(p):
            p["units"][1]["write_set"] = ["report.md"]

        n2 = fresh("urx-ovl")
        _reject_case(check, store, n2, ScriptLLM({"plan": _variant(overlap)}, []),
                     "skeleton.write_set_overlap", "D2 写集相交拒")

        def uncover(p):
            p["requirements"] = ["req-1", "req-2", "req-3"]

        n3 = fresh("urx-cov")
        _reject_case(check, store, n3, ScriptLLM({"plan": _variant(uncover)}, []),
                     "skeleton.requirement_uncovered", "D3 覆盖缺失拒")

        def nocoh(p):
            del p["units"][0]["contract_key"]

        n4 = fresh("urx-coh")
        _reject_case(check, store, n4, ScriptLLM({"plan": _variant(nocoh)}, []),
                     "skeleton.cohesion.u1.missing.contract_key",
                     "D4 内聚违规拒（U2 缺 contract_key）")

        def escape(p):
            p["units"][0]["write_set"] = ["../escape.py"]

        n6 = fresh("urx-esc")
        _reject_case(check, store, n6, ScriptLLM({"plan": _variant(escape)}, []),
                     "path_escape",
                     "D5 链路收口：越界写集（../）在结构闸被拒"
                     "（U2 path_escape 经 cohesion_check 带出）")
        gd = UR.gate_skeleton(_variant(escape), 40)
        check("D5 gate_skeleton 纯函数直证：码含 path_escape、"
              "非 overlap 兜底（norm_rel 不解析 ..，原绕过面已关）",
              any("path_escape" in v for v in gd)
              and not any("write_set_overlap" in v for v in gd),
              str(gd)[:240])
        t6 = store.load(n6)
        evs6 = [json.loads(x) for x in
                (store.dir(n6) / "events.jsonl").read_text(
                    encoding="utf-8").splitlines() if x.strip()]
        rej6 = [e for e in evs6
                if e.get("event") == "unit.skeleton.gate.rejected"][-1]
        check("D5 plan_rounds 计数路径（拒一轮计 1）+ 自身与兄弟越界同被带出",
              t6.rounds.get("plan_rounds") == 1
              and sum(1 for v in rej6["violations"]
                      if "path_escape" in v) >= 2
              and not any("write_set_overlap" in v
                          for v in rej6["violations"]),
              f"rounds={t6.rounds} violations={rej6['violations']}")

        n5 = fresh("urx-quar")
        llm = ScriptLLM({"plan": _variant(cyc)}, [])
        for _ in range(3):
            UR.step(n5, ctx_of(n5, llm))
        t = store.load(n5)
        check("连续拒 3 轮 → quarantined（degraded=[skeleton_gate]）",
              t.phase == TopicPhase.QUARANTINED.value
              and t.degraded == ["skeleton_gate"]
              and t.rounds.get("plan_rounds") == 3,
              f"phase={t.phase} degraded={t.degraded} "
              f"rounds={t.rounds}")
        check("quarantine_reason 留痕", bool(t.quarantine_reason))
        act, _ = UR.step(n5, ctx_of(n5, llm))
        check("quarantined 为终态不推进", act == FlowAction.DONE.value)

        bad = UR.gate_skeleton(_variant(lambda p: None), 1)
        check("max_total_units 闸（cap=1 两个单元）",
              any(v.startswith("skeleton.max_total_units.2.1") for v in bad),
              str(bad))
        check("gate_skeleton 空计划拒绝",
              "skeleton.empty" in UR.gate_skeleton({}, 40))


# ══ [E] expanding ════════════════════════════════════════════
def sect_e():
    print("[E] expanding 幂等空转")
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        UR.step(name, ctx_of(name, ScriptLLM({}, [])))
        UR.step(name, ctx_of(name, ScriptLLM({"plan": GOOD_PLAN}, [])))
        act, _ = UR.step(name, ctx_of(name, ScriptLLM({}, [])))
        t = store.load(name)
        check("expanding → research_dispatching",
              act == FlowAction.ADVANCE.value
              and t.phase == TopicPhase.RESEARCH_DISPATCHING.value)


# ══ [F] research_dispatching ═════════════════════════════════
def _to_research(store, name, llm):
    """received→skeleton→expanding→research_dispatching（3 步）。"""
    UR.step(name, ctx_of(name, llm))                      # received→skeleton
    UR.step(name, ctx_of(name, llm))                      # skeleton→expanding
    UR.step(name, ctx_of(name, llm))                      # expanding→research


def sect_f():
    print("[F] research_dispatching：生产同路径起会话 / TEST 全链 / 有界重试")
    # 生产模式（无 AGENT_STACK_TEST=1）：与 TEST 同路径（B2.1 接线）——
    # 注入替手被真实调用，材料/digest 落盘，无 production_hold 分叉。
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        llm = ScriptLLM({"plan": GOOD_PLAN, "review":
                         {"verdict": "pass", "reasons": []}}, [])
        _to_research(store, name, llm)
        check("前置：已到 research_dispatching",
              store.load(name).phase ==
              TopicPhase.RESEARCH_DISPATCHING.value)
        saved_test = os.environ.pop("AGENT_STACK_TEST", None)
        sess_calls: list = []
        try:
            install_injections(SESSIONS, sess_calls)
            act, why = UR.step(name, ctx_of(name, llm))
        finally:
            restore_gateway()
            if saved_test is not None:
                os.environ["AGENT_STACK_TEST"] = saved_test
        t = store.load(name)
        plan = json.loads((store.dir(name) / UR.PLAN_FILE)
                          .read_text(encoding="utf-8"))
        uid1 = next(u["unit_id"] for u in plan["units"] if u["name"] == "u1")
        uid2 = next(u["unit_id"] for u in plan["units"] if u["name"] == "u2")
        bb = Blackboard(store.dir(name))
        rec = bb.read_dispatch(uid1, "explore-1")
        check("生产模式：explorer 派工信封已落账（root_goal 逐字）",
              rec.get("role") == "explorer"
              and rec.get("root_goal") == store.load(name).goal
              and rec.get("permissions") == "explorer")
        check("生产模式：explorer 会话真实起跑（2 次，替手被调用）",
              len([c for c in sess_calls if c["role"] == "explorer"]) == 2,
              str(sess_calls))
        check("生产模式：research.md/digest 落盘（材料提升到黑板）",
              (bb.root / "research" / uid1 / "research.md").is_file()
              and (bb.root / "digest" / f"{uid1}.md").is_file()
              and (bb.root / "digest" / f"{uid2}.md").is_file())
        rows = {w.part: w for w in store.load_workstreams(name)}
        check("生产模式：叶子 exploring（材料已提升等检查）+ 相位停留",
              rows["u1"].state == WorkstreamState.EXPLORING.value
              and rows["u2"].state == WorkstreamState.EXPLORING.value
              and t.phase == TopicPhase.RESEARCH_DISPATCHING.value
              and act == FlowAction.STAY.value,
              f"u1={rows['u1'].state} u2={rows['u2'].state} {act} {why}")
        check("生产模式：chain_digest_refs 空（根无 digest，D7 缺省）",
              rec.get("chain_digest_refs") == [])
        wt8 = Path(os.environ["AGENT_STACK_WORKTREES"]) / name / "main" / uid1
        check("D8 目录落位：<worktrees>/<root>/main/<unit>",
              wt8.is_dir(), str(wt8))
        # 生产模式第二步：explorer_check 过 → explorer_check 态 → 相位推进
        saved_test = os.environ.pop("AGENT_STACK_TEST", None)
        try:
            install_injections(SESSIONS, sess_calls)
            act2, why2 = UR.step(name, ctx_of(name, llm))
        finally:
            restore_gateway()
            if saved_test is not None:
                os.environ["AGENT_STACK_TEST"] = saved_test
        t = store.load(name)
        rows = {w.part: w for w in store.load_workstreams(name)}
        check("生产模式：explorer_check 过 → explorer_check 态 → 相位推进",
              t.phase == TopicPhase.INTERFACE_REFINING.value
              and rows["u1"].state == WorkstreamState.EXPLORER_CHECK.value
              and rows["u2"].state == WorkstreamState.EXPLORER_CHECK.value
              and act2 == FlowAction.ADVANCE.value, f"{act2} {why2}")

    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        llm = ScriptLLM({"plan": GOOD_PLAN, "review":
                         {"verdict": "pass", "reasons": []}}, [])
        _to_research(store, name, llm)
        sess_calls: list = []
        install_injections(SESSIONS, sess_calls)
        try:
            act1, why1 = UR.step(name, ctx_of(name, llm))
            t = store.load(name)
            check("TEST：首步派发+会话+材料提升，停留等检",
                  t.phase == TopicPhase.RESEARCH_DISPATCHING.value
                  and act1 == FlowAction.STAY.value, f"{act1} {why1}")
            check("TEST：explorer 会话真实跑过（2 次）",
                  len([c for c in sess_calls if c["role"] == "explorer"]) == 2,
                  str(sess_calls))
            plan = json.loads((store.dir(name) / UR.PLAN_FILE)
                              .read_text(encoding="utf-8"))
            uid1 = next(u["unit_id"] for u in plan["units"]
                        if u["name"] == "u1")
            uid2 = next(u["unit_id"] for u in plan["units"]
                        if u["name"] == "u2")
            wt8 = Path(os.environ["AGENT_STACK_WORKTREES"]) / name / "main" \
                / uid1
            check("D8 目录落位：<worktrees>/<root>/main/<unit>",
                  wt8.is_dir(), str(wt8))
            bb = Blackboard(store.dir(name))
            check("research/<uid>/research.md 提升到黑板",
                  (bb.root / "research" / uid1 / "research.md").is_file())
            digest = (bb.root / "digest" / f"{uid1}.md").read_text(
                encoding="utf-8")
            sha = hashlib.sha256(
                (bb.root / "research" / uid1 / "research.md")
                .read_bytes()).hexdigest()
            check("digest 含必备三节 + R2-B 引用行（sha256: 冒号格式）",
                  all(m in digest for m in ("结论", "备选", "被否方案"))
                  and f"sha256:{sha}" in digest)
            from agent_stack.flow import turnaround as TA
            check("R2-B explorer_precheck 程序预检通过（材料兼容）",
                  TA.explorer_precheck(bb, uid1) == [],
                  str(TA.explorer_precheck(bb, uid1)))
            act2, why2 = UR.step(name, ctx_of(name, llm))
            t = store.load(name)
            rows = {w.part: w for w in store.load_workstreams(name)}
            check("TEST：explorer_check 过 → explorer_check 态 → 相位推进",
                  t.phase == TopicPhase.INTERFACE_REFINING.value
                  and rows["u1"].state == WorkstreamState.EXPLORER_CHECK.value
                  and rows["u2"].state == WorkstreamState.EXPLORER_CHECK.value
                  and act2 == FlowAction.ADVANCE.value, f"{act2} {why2}")
            check("TEST：explorer_check 走 ctx.llm（kind=review ×2）",
                  len([c for c in llm.calls if c["kind"] == "review"]) == 2,
                  str(llm.calls))
            check("digest_ref 落行", bool(rows["u1"].digest_ref))
            # 重入幂等：再走一步 research 已不在相位；直接再验派发账唯一
            dispatches = sorted(p.name for p in
                                (bb.root / "dispatches").glob("*.json"))
            check("派发账每单元恰一份 explore-1",
                  dispatches == sorted([f"{uid1}-explore-1.json",
                                        f"{uid2}-explore-1.json"]),
                  f"actual={dispatches} expected={sorted([f'{uid1}-explore-1.json', f'{uid2}-explore-1.json'])} plan_units={[(u.get('name'), u.get('unit_id')) for u in plan.get('units') or []]}")
        finally:
            restore_gateway()

    # 负例：explorer 会话连败 → explorer.run_failed 有界重试 → 耗尽明示取消
    # （镜像 explorer_check 耗尽路径；瞬态故障下一 tick 重试，耗尽诚实取消）
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        llm = ScriptLLM({"plan": ONE_EXPLORER_PLAN}, [])
        _to_research(store, name, llm)
        calls: list = []
        from agent_stack.agents import session as SESS
        SESS.set_runner(SessionScript(
            {"explorer": {"rc": 1, "out": "explorer 剧本：连败"}}, calls))
        SESS.set_llm(FakeLease(), None)
        try:
            for _ in range(3):
                UR.step(name, ctx_of(name, llm))
        finally:
            _reset_sessions()
        t = store.load(name)
        rows = {w.part: w for w in store.load_workstreams(name)}
        plan = json.loads((store.dir(name) / UR.PLAN_FILE)
                          .read_text(encoding="utf-8"))
        uid1 = next(u["unit_id"] for u in plan["units"] if u["name"] == "u1")
        evs = [json.loads(x) for x in
               (store.dir(name) / "events.jsonl").read_text(
                   encoding="utf-8").splitlines() if x.strip()]
        fails = [e for e in evs
                 if e.get("event") == "unit.explorer.run_failed"]
        check("连败 3 次：run_failed 有界重试（rc=1/round 递增记账）",
              len(fails) == 3
              and all(int(e.get("rc") or 0) == 1 for e in fails)
              and all(e.get("type") == "session" for e in fails)
              and [int(e.get("round") or 0) for e in fails] == [1, 2, 3]
              and int(t.rounds.get("explorer_run") or 0) == 3,
              f"fails={[(e.get('rc'), e.get('round')) for e in fails]} "
              f"rounds={t.rounds}")
        check("耗尽 → EXPLORING→CANCELLED 明示取消（evidence 留痕）",
              rows["u1"].state == WorkstreamState.CANCELLED.value
              and "explorer 会话连续失败" in str(rows["u1"].evidence or "")
              and "unit.explorer.cancelled" in ev_types(store, name),
              f"state={rows['u1'].state} evidence={rows['u1'].evidence}")
        check("负例：会话恰 3 次且零 digest（失败不假装有材料）",
              len([c for c in calls if c["role"] == "explorer"]) == 3
              and not (Blackboard(store.dir(name)).root / "digest"
                       / f"{uid1}.md").is_file(),
              str(calls))
        act, why = UR.step(name, ctx_of(name, llm))
        check("取消后不阻塞相位推进（镜像 explorer_check 耗尽口径）",
              store.load(name).phase ==
              TopicPhase.INTERFACE_REFINING.value
              and act == FlowAction.ADVANCE.value, f"{act} {why}")


# ══ [G] interface_refining ═══════════════════════════════════
def _to_interface(store, name, llm):
    """推进到 interface_refining：研究两步（派发+探索 / 检查+推进）。"""
    _to_research(store, name, llm)
    UR.step(name, ctx_of(name, llm))   # 派发 + explorer 会话 + 材料提升
    UR.step(name, ctx_of(name, llm))   # explorer_check 过 → interface_refining


@contextmanager
def injected(calls=None):
    """会话+网关剧本注入的上下文管理器（进出场配对，异常也还原）。"""
    gs = install_injections(SESSIONS, calls if calls is not None else [])
    try:
        yield gs
    finally:
        restore_gateway()


# ══ [G] interface_refining ═══════════════════════════════════
def _to_interface(store, name, llm):
    """推进到 interface_refining：研究两步（派发+探索 / 检查+推进）。"""
    _to_research(store, name, llm)
    UR.step(name, ctx_of(name, llm))   # 派发 + explorer 会话 + 材料提升
    UR.step(name, ctx_of(name, llm))   # explorer_check 过 → interface_refining


WAVE_PLAN = {
    "skeleton": {"artifacts": [
        {"id": "a1", "producer": "u1", "kind": "doc", "depends_on": [],
         "write_set": ["report.md"], "satisfies": ["req-1"],
         "scope": "cross-unit"},
        {"id": "a2", "producer": "u2", "kind": "doc", "depends_on": [],
         "write_set": ["summary.md"], "satisfies": ["req-2"],
         "scope": "cross-unit"},
    ]},
    "units": [
        {"unit_kind": "workstream", "name": "u1", "goal": "写出 report.md",
         "contract_key": "iface-report",
         "acceptance": [_nonempty("report.md")],
         "write_set": ["report.md"],
         "irreducible_reason": "单文件单产出，再拆是电线",
         "depends_on": []},
        {"unit_kind": "workstream", "name": "u2", "goal": "写出 summary.md",
         "contract_key": "iface-summary",
         "acceptance": [_nonempty("summary.md")],
         "write_set": ["summary.md"],
         "irreducible_reason": "单文件单产出，再拆是电线",
         "depends_on": []},
    ],
    "requirements": ["req-1", "req-2"],
}


def _to_execution(store, name, llm):
    """推进到 execution_dispatching（interface 一步：提案+commit 全 committed）。"""
    _to_interface(store, name, llm)
    UR.step(name, ctx_of(name, llm))   # interface 全 committed → execution




def sect_wave():
    """[W] execution wave：unit.wave_size=2 → 独立双叶同 tick 并行派发。"""
    from unittest.mock import patch as _patch
    from agent_stack.runtime import capacity as _CAP
    from agent_stack.flow import workstream as _WSMOD
    print("[W] execution wave：wave_size=2 双叶同 tick（双闸+交付+装配）")
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        llm = ScriptLLM({"plan": WAVE_PLAN,
                         "review": {"verdict": "pass", "reasons": []},
                         "proposal": PROPOSAL}, [])
        with injected():
            for _ in range(8):
                if store.load(name).phase == TopicPhase.EXECUTION_DISPATCHING.value:
                    break
                UR.step(name, ctx_of(name, llm))
            check("前置：已到 execution_dispatching（双 key 多步 commit）",
                  store.load(name).phase == TopicPhase.EXECUTION_DISPATCHING.value,
                  store.load(name).phase)
            ran: list = []

            def _fake_run(topic, ws, **kw):
                ran.append(ws.id)
                from agent_stack.flow.workspace import make_worktree, topic_workspace
                wt = make_worktree(topic_workspace(topic), topic, ws.id)
                for rel in (ws.write_set or []):
                    f = Path(wt) / rel
                    f.parent.mkdir(parents=True, exist_ok=True)
                    f.write_text(f"# {ws.id} 交付\n", encoding="utf-8")
                store.update_workstream(topic, ws.id,
                                        state=WorkstreamState.SUCCEEDED.value,
                                        worktree=str(wt))

            with _patch.object(UR, "unit_limits",
                               lambda: {"wave_size": 2, "max_depth": 1,
                                        "max_rework": 8, "depth_override": [],
                                        "max_total_units": 40}), \
                 _patch.object(_CAP, "wave_target",
                               lambda n, **kw: (n, "测试固定")), \
                 _patch.object(_WSMOD, "run", side_effect=_fake_run):
                UR.step(name, ctx_of(name, llm))
                # 波后 STAY（执行相位）：下一 tick 无 runnable → CAS 装配
                UR.step(name, ctx_of(name, llm))
        evs = [e for e in
               (store.dir(name) / "events.jsonl").read_text(
                   encoding="utf-8").splitlines() if e.strip()]
        n_dispatch = sum(1 for ln in evs
                         if json.loads(ln).get("event")
                         == "unit.execution.dispatch")
        check("独立双叶同 tick 双派发（unit.execution.dispatch ×2）",
              n_dispatch == 2, f"n={n_dispatch}")
        check("两叶都被 WSR.run 执行（波内并行）",
              sorted(ran) == ["u1", "u2"], str(ran))
        t = store.load(name)
        check("波后全部交付 → assembling",
              t.phase == TopicPhase.ASSEMBLING.value, t.phase)
        bb = Blackboard(store.dir(name))
        check("双交付包齐（同波登记）",
              all((bb.units().get(str(w.unit_id)) or {}).get("output_ref")
                  for w in store.load_workstreams(name)), "")

    # 串行回归钉：wave_size 缺省（=1）时同计划仍逐个派发（行为不变）
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        llm = ScriptLLM({"plan": WAVE_PLAN,
                         "review": {"verdict": "pass", "reasons": []},
                         "proposal": PROPOSAL}, [])
        with injected():
            _to_execution(store, name, llm)
            ran2: list = []

            def _fake_run2(topic, ws, **kw):
                ran2.append(ws.id)
                store.update_workstream(topic, ws.id,
                                        state=WorkstreamState.SUCCEEDED.value)

            with _patch.object(UR, "unit_limits",
                               lambda: {"max_depth": 1, "max_rework": 8,
                                        "depth_override": [],
                                        "max_total_units": 40}), \
                 _patch.object(_CAP, "wave_target",
                               lambda n, **kw: (n, "测试固定")), \
                 _patch.object(_WSMOD, "run", side_effect=_fake_run2):
                UR.step(name, ctx_of(name, llm))
        check("缺省 wave_size=1 → 单叶串行（本轮只跑 u1）",
              ran2 == ["u1"], str(ran2))




def sect_wave2():
    """[W2] research wave：wave_size=2 双 explorer 并发（Barrier 证明）+
    缺省串行回归钉。"""
    import threading
    from unittest.mock import patch as _patch
    from agent_stack.runtime import capacity as _CAP
    print("[W2] research wave：Barrier 双 explorer 并发 / 缺省串行")
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        llm = ScriptLLM({"plan": GOOD_PLAN,
                         "review": {"verdict": "pass", "reasons": []}}, [])
        _to_research(store, name, llm)
        saved_test = os.environ.pop("AGENT_STACK_TEST", None)
        try:
            install_injections(SESSIONS, [])
            barrier = threading.Barrier(2, timeout=20)
            real = UR._explore_one

            def _sync(ctx, name_, uid, wid, root_goal):
                barrier.wait(timeout=20)
                real(ctx, name_, uid, wid, root_goal)

            with _patch.object(UR, "unit_limits",
                               lambda: {"wave_size": 2, "max_depth": 1,
                                        "max_rework": 8, "depth_override": [],
                                        "max_total_units": 40}), \
                 _patch.object(_CAP, "wave_target",
                               lambda n, **kw: (n, "测试固定")), \
                 _patch.object(UR, "_explore_one", side_effect=_sync):
                UR.step(name, ctx_of(name, llm))
        except threading.BrokenBarrierError:
            check("双 explorer 并发（Barrier 同进）", False,
                  "BrokenBarrier：会话是串行的——波化未生效")
            return
        finally:
            restore_gateway()
            if saved_test is not None:
                os.environ["AGENT_STACK_TEST"] = saved_test
        check("双 explorer 并发（Barrier 同进，wave_size=2）", True, "")

    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        llm = ScriptLLM({"plan": GOOD_PLAN,
                         "review": {"verdict": "pass", "reasons": []}}, [])
        _to_research(store, name, llm)
        saved_test = os.environ.pop("AGENT_STACK_TEST", None)
        ran: list = []
        try:
            install_injections(SESSIONS, [])
            real = UR._explore_one

            def _rec(ctx, name_, uid, wid, root_goal):
                ran.append(uid)
                real(ctx, name_, uid, wid, root_goal)

            with _patch.object(UR, "_explore_one", side_effect=_rec):
                UR.step(name, ctx_of(name, llm))
        finally:
            restore_gateway()
            if saved_test is not None:
                os.environ["AGENT_STACK_TEST"] = saved_test
        check("缺省（无 wave_size）→ 两会话仍同 tick 全跑（行为不变）",
              len(ran) == 2, str(ran))




def sect_usage():
    """[U] usage 桥：session 用量→黑板账本→budget 快照（治理活起来）。"""
    import tempfile as _tf
    from agent_stack.flow import budget as _BUD
    print("[U] usage 桥：record_usage 经 sink 落账，budget 快照可计")
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        bb = Blackboard(store.dir(name))
        wt = Path(_tf.mkdtemp(prefix="u-bridge-"))
        UR._UNIT_CWD_REGISTRY[str(wt.resolve())] = (name, "unit-u-1")
        UR._usage_sink(role="executor", cwd=str(wt), tin=100, tout=50,
                       model="fixture/m")
        ufile = bb.root / "usage" / "unit-u-1.jsonl"
        check("sink → usage/<uid>.jsonl 落账", ufile.is_file(), str(ufile))
        snap = _BUD.snapshot(store, name)
        check("budget 快照计入（calls=1 tokens=150）",
              snap["per_topic"][name]["calls"] == 1
              and snap["tokens"] == 150,
              str(snap["per_topic"][name]))
        UR._UNIT_CWD_REGISTRY.pop(str(wt.resolve()), None)


def sect_pact():
    """[P] 契约 pact：消费者 checks 对 provider 交付真跑（layer-2 兑现）。"""
    from unittest.mock import patch as _patch
    from agent_stack.runtime import capacity as _CAP
    from agent_stack.flow import workstream as _WSMOD
    print("[P] pact：坏判据 → pact.violation → 双叶打回 revising")
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        proposal = dict(PROPOSAL)
        # argv 直接执行（不过 shell）：用当前解释器做"必过/必挂"两条判据，
        # 免得 `true`/`test` 在 Windows 上不存在，把"必过"也判成违规。
        proposal["checks"] = [
            {"id": "ok", "argv": [sys.executable, "-c", "import sys;sys.exit(0)"],
             "expect": {"exit": 0}, "timeout_s": 30},
            {"id": "bad", "argv": [sys.executable, "-c",
                                   "import sys;sys.exit(0 if 0 else 1)"],
             "expect": {"exit": 0}, "timeout_s": 30},
        ]
        llm = ScriptLLM({"plan": WAVE_PLAN,
                         "review": {"verdict": "pass", "reasons": []},
                         "proposal": proposal}, [])
        with injected():
            for _ in range(8):
                if store.load(name).phase == TopicPhase.EXECUTION_DISPATCHING.value:
                    break
                UR.step(name, ctx_of(name, llm))

            def _fake_run(topic, ws, **kw):
                import shutil
                from agent_stack.flow.workspace import (make_worktree,
                                                        topic_workspace)
                wt = make_worktree(topic_workspace(topic), topic, ws.id)
                merged = topic_workspace(topic)
                for rel in (ws.write_set or []):
                    f = Path(wt) / rel
                    f.parent.mkdir(parents=True, exist_ok=True)
                    f.write_text(f"# {ws.id} 交付\n", encoding="utf-8")
                    # 真路径 WSR.run 的「合并」步骤：产物进容器工作区（MV
                    # 在合并区重跑验收命令——fake 必须模拟这一步）
                    m = Path(merged) / rel
                    m.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy(f, m)
                store.update_workstream(topic, ws.id,
                                        state=WorkstreamState.SUCCEEDED.value,
                                        worktree=str(wt))

            with _patch.object(UR, "unit_limits",
                               lambda: {"wave_size": 2, "max_depth": 1,
                                        "max_rework": 8, "depth_override": [],
                                        "max_total_units": 40}), \
                 _patch.object(_CAP, "wave_target",
                               lambda n, **kw: (n, "测试固定")), \
                 _patch.object(_WSMOD, "run", side_effect=_fake_run):
                UR.step(name, ctx_of(name, llm))
            for _ in range(8):
                UR.step(name, ctx_of(name, llm))
                _ph = store.load(name).phase
                if _ph == TopicPhase.EXECUTION_DISPATCHING.value:
                    break  # pact 违规 → 已打回执行相位
                if _ph in (TopicPhase.TAIL_PLANNING.value,
                           TopicPhase.CLOSED.value):
                    break
        evs = [json.loads(x) for x in
               (store.dir(name) / "events.jsonl").read_text(
                   encoding="utf-8").splitlines() if x.strip()]
        pv = [e for e in evs if e.get("event") == "pact.violation"]
        check("坏判据 → pact.violation（count=2，双 key 各一）",
              pv and pv[-1].get("count") == 2, str(pv[-1])[:160] if pv else "无")
        rows = {w.id: w for w in store.load_workstreams(name)}
        check("双叶被打回 revising（D5 梯子同轨）",
              rows["u1"].state == WorkstreamState.REVISING.value
              and rows["u2"].state == WorkstreamState.REVISING.value
              and rows["u1"].rework_round == 1,
              f"{rows['u1'].state}/{rows['u2'].state}")


def _evnames(store, name):
    return [json.loads(x).get("event") for x in
            (store.dir(name) / "events.jsonl").read_text(
                encoding="utf-8").splitlines() if x.strip()]




def sect_replan():
    """[R] L2 replan：novel plan 接受（升级账本+退役+落册+回 expanding）/
    同构拒（novelty 闸）/ 预算耗尽不尝试。"""
    from agent_stack.flow import escalation as _ESC
    print("[R] L2 replan：策略变 → 接受；同构 → 拒；耗尽 → 不尝试")
    OLD_PLAN = {
        "skeleton": {"artifacts": [
            {"id": "a1", "producer": "u1", "kind": "doc", "depends_on": [],
             "write_set": ["report.md"], "satisfies": ["req-1"],
             "scope": "cross-unit"}]},
        "units": [
            {"unit_kind": "workstream", "name": "u1", "goal": "写报告",
             "contract_key": "iface-report", "acceptance": [_nonempty("report.md")],
             "write_set": ["report.md"],
             "irreducible_reason": "单文件单产出", "depends_on": []},
            {"unit_kind": "workstream", "name": "u2", "goal": "写摘要",
             "contract_key": "iface-summary",
             "acceptance": [_nonempty("summary.md")],
             "write_set": ["summary.md"],
             "irreducible_reason": "单文件单产出", "depends_on": []},
        ],
        "requirements": ["req-1"],
    }
    NEW_PLAN = {
        "skeleton": {"artifacts": [
            {"id": "b1", "producer": "w1", "kind": "doc", "depends_on": [],
             "write_set": ["docs/report.md"], "satisfies": ["req-1"],
             "scope": "cross-unit"}]},
        "units": [
            {"unit_kind": "workstream", "name": "w1", "goal": "重写报告",
             "contract_key": "iface-report2",
             "acceptance": [_nonempty("docs/report.md")],
             "write_set": ["docs/report.md"],
             "irreducible_reason": "换策略：单文件但走 docs 目录", "depends_on": []},
        ],
        "requirements": ["req-1"],
    }
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        store.set_phase(name, "tail_planning", unit_id="unit-r-0001",
                        depth=0, root_topic_id="unit-r-0001")
        for wid in ("u1", "u2"):
            store.save_workstreams(name, [])  # 占位（save 覆盖式）
        from agent_stack.contracts.workstream import Workstream as _W
        store.save_workstreams(name, [
            _W(id="u1", part="u1", unit_id="unit-old-1", agent="executor",
               write_set=["report.md"], state="blocked"),
            _W(id="u2", part="u2", unit_id="unit-old-2", agent="executor",
               write_set=["summary.md"], state="blocked")])
        for uid in ("unit-old-1", "unit-old-2"):
            store.roster_add(name, {"unit_id": uid, "unit_kind": "workstream",
                                    "required_for_join": True,
                                    "order_key": uid[-1], "created_seq": 1})
        (store.dir(name) / "unit_plan.json").write_text(
            json.dumps({"units": OLD_PLAN["units"], "edges": []}),
            encoding="utf-8")

        class _PopLLM:
            def __init__(self, plans):
                self.plans = list(plans)
                self.calls = []

            def complete_json(self, prompt, *, kind="chat", **_kw):
                self.calls.append(kind)
                return json.loads(json.dumps(self.plans.pop(0)))

        llm = _PopLLM([NEW_PLAN])
        ctx = UR.default_context(name, store=store, llm=llm)
        failed = [{"id": "u1", "note": "blocked"}, {"id": "u2", "note": "blocked"}]
        ok, note = UR._tail_replan(ctx, failed)
        check("novel plan → 接受", ok, note)
        check("升级账本：escalation_round=1",
              store.load(name).escalation_round == 1, "")
        check("fp 入史", len(store.load(name).plan_fp_history) == 1, "")
        check("旧叶处置：终态不复活（blocked 保持）+ 名册 superseded",
              store.load_workstreams(name)[0].state == "blocked"
              and all(e.get("retired") for e in store.load(name).roster
                      if e.get("unit_id") in ("unit-old-1", "unit-old-2")),
              "")
        check("新叶落册（w1）", any(w.id == "w1"
                                   for w in store.load_workstreams(name)), "")
        check("相位回 expanding", store.load(name).phase == "expanding", "")
        evs = [json.loads(x) for x in
               (store.dir(name) / "events.jsonl").read_text(
                   encoding="utf-8").splitlines()]
        check("unit.replan.accepted 在账",
              any(e.get("event") == "unit.replan.accepted" for e in evs), "")

    # 同构拒：fp 已在史 → no_strategy_change，相位不动
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        store.set_phase(name, "tail_planning", unit_id="unit-r-0002",
                        depth=0, root_topic_id="unit-r-0002",
                        escalation_round=1,
                        plan_fp_history=[_ESC.plan_fingerprint(
                            OLD_PLAN["units"])])
        store.save_workstreams(name, [
            _W(id="u1", part="u1", unit_id="unit-old-1", agent="executor",
               write_set=["report.md"], state="blocked")])
        store.roster_add(name, {"unit_id": "unit-old-1",
                                "unit_kind": "workstream",
                                "required_for_join": True,
                                "order_key": "01", "created_seq": 1})
        (store.dir(name) / "unit_plan.json").write_text(
            json.dumps({"units": OLD_PLAN["units"], "edges": []}),
            encoding="utf-8")
        llm2 = _PopLLM([OLD_PLAN])
        ctx = UR.default_context(name, store=store, llm=llm2)
        ok, why = UR._tail_replan(ctx, [{"id": "u1", "note": "n"}])
        check("同构 → no_strategy_change 拒",
              not ok and "no_strategy_change" in why, f"{ok}|{why}")
        check("拒后升级账本不动", store.load(name).escalation_round == 1, "")

    # 预算耗尽：escalation_round=max_replan → 不调模型不尝试
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        store.set_phase(name, "tail_planning", unit_id="unit-r-0003",
                        depth=0, root_topic_id="unit-r-0003",
                        escalation_round=_MAX_REPLAN)
        llm3 = _PopLLM([NEW_PLAN])
        ctx = UR.default_context(name, store=store, llm=llm3)
        ok, why = UR._tail_replan(ctx, [{"id": "x", "note": "n"}])
        check("耗尽 → 不尝试（escalation 耗尽）",
              not ok and "耗尽" in why, f"{ok}|{why}")
        check("耗尽路径零模型调用", llm3.calls == [], str(llm3.calls))




def _mkws(store, name, supplement_rounds=0):
    from agent_stack.contracts.workstream import Workstream as _W
    ws = _W(id="doc-ws", part="doc-ws", unit_id="unit-ws-s7",
            write_set=["out.md"], state="blocked",
            supplement_rounds=supplement_rounds,
            evidence="剧本：执行受挫（rc=1 连败）")
    store.save_workstreams(name, [ws])
    return ws




def sect_supplement():
    """[S7] supplement：BLOCKED 叶配额内补研究（digest 重写→重过检→换角色
    回执行续做）；配额耗尽 → 保持 BLOCKED 如实失败。"""
    from unittest.mock import patch as _patch
    from agent_stack.runtime import capacity as _CAP
    from agent_stack.flow import workstream as _WSMOD
    print("[S7] supplement：BLOCKED → 补研究 → 重过检 → 回执行")
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        store.set_phase(name, "execution_dispatching",
                        unit_id="unit-s7-0001", depth=0,
                        root_topic_id="unit-s7-0001")
        ws = _mkws(store, name)
        bb = Blackboard(store.dir(name))
        llm = ScriptLLM({"review": {"verdict": "pass", "reasons": []}}, [])
        # 前置：exec-1 已派发 + 旧 digest 在账（首轮探索产物）
        bb.write_dispatch({"dispatch_id": "exec-1", "unit_id": ws.unit_id,
                           "role": "executor", "root_goal": "x",
                           "chain_digest_refs": [], "contract_pins": {},
                           "skeleton_version": 0, "write_set": ["out.md"],
                           "materials": [], "permissions": "executor",
                           "created_seq": 1})
        (bb.root / "digest" / f"{ws.unit_id}.md").write_text(
            "旧 digest（已过时）", encoding="utf-8")

        seen_fb: list = []

        def _fake_run(topic, ws, **kw):
            seen_fb.append(str(kw.get("seed_feedback") or ""))
            from agent_stack.flow.workspace import make_worktree, topic_workspace
            wtx = make_worktree(topic_workspace(topic), topic, ws.id)
            for rel in (ws.write_set or []):
                f = Path(wtx) / rel
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text("补研究后续做交付\n", encoding="utf-8")
            store.update_workstream(topic, ws.id,
                                    state=WorkstreamState.SUCCEEDED.value,
                                    worktree=str(wtx))

        ctx = UR.default_context(name, store=store, llm=llm)
        with injected():
            with _patch.object(UR, "unit_limits",
                               lambda: {"wave_size": 1, "max_depth": 1,
                                        "max_rework": 8, "depth_override": [],
                                        "max_total_units": 40,
                                        "max_supplement": 2}), \
                 _patch.object(_CAP, "wave_target",
                               lambda n, **kw: (1, "测试固定")), \
                 _patch.object(_WSMOD, "run", side_effect=_fake_run):
                UR.step(name, ctx)
            rows = {w.id: w for w in store.load_workstreams(name)}
            check("BLOCKED → EXPLORING（supplement.dispatch）",
                  rows["doc-ws"].state == WorkstreamState.EXPLORING.value
                  and rows["doc-ws"].supplement_rounds == 1,
                  f"{rows['doc-ws'].state}/{rows['doc-ws'].supplement_rounds}")
            check("旧 digest 归档（.pre-supplement-1）",
                  (bb.root / "digest" / f"{ws.unit_id}.pre-supplement-1.md")
                  .is_file(), "")
            _dg_new = (bb.root / "digest" / f"{ws.unit_id}.md").read_text(
                encoding="utf-8")
            check("新 digest 已重写（非旧内容且非空）",
                  _dg_new.strip() and _dg_new != "旧 digest（已过时）",
                  repr(_dg_new[:60]))
            with _patch.object(UR, "unit_limits",
                               lambda: {"wave_size": 1, "max_depth": 1,
                                        "max_rework": 8, "depth_override": [],
                                        "max_total_units": 40,
                                        "max_supplement": 2}), \
                 _patch.object(_CAP, "wave_target",
                               lambda n, **kw: (1, "测试固定")), \
                 _patch.object(_WSMOD, "run", side_effect=_fake_run):
                UR.step(name, ctx)
            rows = {w.id: w for w in store.load_workstreams(name)}
            check("重过检 → EXPLORER_CHECK + 换角色",
                  rows["doc-ws"].state == WorkstreamState.EXPLORER_CHECK.value
                  or rows["doc-ws"].state == WorkstreamState.RUNNING.value,
                  rows["doc-ws"].state)
            with _patch.object(UR, "unit_limits",
                               lambda: {"wave_size": 1, "max_depth": 1,
                                        "max_rework": 8, "depth_override": [],
                                        "max_total_units": 40,
                                        "max_supplement": 2}), \
                 _patch.object(_CAP, "wave_target",
                               lambda n, **kw: (1, "测试固定")), \
                 _patch.object(_WSMOD, "run", side_effect=_fake_run):
                UR.step(name, ctx)
            rows = {w.id: w for w in store.load_workstreams(name)}
            check("回执行续做 → succeeded",
                  rows["doc-ws"].state == WorkstreamState.SUCCEEDED.value,
                  rows["doc-ws"].state)
            check("seed_feedback 带探索 digest（handoff 重注入）",
                  any("探索发现（digest" in fb for fb in seen_fb),
                  str(seen_fb)[:160])

    # 配额耗尽：BLOCKED 保持（如实失败）
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        store.set_phase(name, "execution_dispatching",
                        unit_id="unit-s7-0002", depth=0,
                        root_topic_id="unit-s7-0002")
        ws = _mkws(store, name, supplement_rounds=2)
        store.save_workstreams(name, [ws])
        with injected():
            with _patch.object(UR, "unit_limits",
                               lambda: {"wave_size": 1, "max_depth": 1,
                                        "max_rework": 8, "depth_override": [],
                                        "max_total_units": 40,
                                        "max_supplement": 2}):
                UR.step(name, ctx_of(name, llm))
        rows = {w.id: w for w in store.load_workstreams(name)}
        check("配额耗尽 → BLOCKED 保持（如实失败）",
              rows["doc-ws"].state == WorkstreamState.BLOCKED.value, "")


def sect_g():
    print("[G] interface_refining：commit_contract 真跑 / 拒收留痕")
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        llm = ScriptLLM({"plan": GOOD_PLAN, "review": {"verdict": "pass",
                                                       "reasons": []},
                         "proposal": PROPOSAL}, [])
        with injected():
            _to_interface(store, name, llm)
        t = store.load(name)
        check("前置：已到 interface_refining",
              t.phase == TopicPhase.INTERFACE_REFINING.value, t.phase)
        act, why = UR.step(name, ctx_of(name, llm))
        bb = Blackboard(store.dir(name))
        plan = json.loads((store.dir(name) / UR.PLAN_FILE)
                          .read_text(encoding="utf-8"))
        key = plan["edges"][0]["key"]
        cur = bb.read_current(key)
        canon = json.dumps(key, sort_keys=True, ensure_ascii=False)
        stale = bb.check_pins({canon: 1})
        check("compat 空违规 → commit_contract（B1 事务）version=1（pin 不 stale）",
              act == FlowAction.ADVANCE.value
              and cur is not None
              and cur.get("interface_name") == "iface-report"
              and stale == []
              and store.load(name).phase ==
              TopicPhase.EXECUTION_DISPATCHING.value,
              f"{act} {why} stale={stale}")
        check("contract.committed 事件留痕",
              "unit.contract.committed" in ev_types(store, name))

    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        bad_iface = {"name": "iface-report",
                     "params": [{"name": "topic_title", "type": "integer",
                                 "required": True}],
                     "returns": "string"}
        llm = ScriptLLM({"plan": GOOD_PLAN, "review": {"verdict": "pass",
                                                       "reasons": []},
                         "proposal": {"assumes": [IFACE],
                                      "guarantees": [bad_iface],
                                      "checks": []}}, [])
        with injected():
            _to_interface(store, name, llm)
        act, why = UR.step(name, ctx_of(name, llm))
        bb = Blackboard(store.dir(name))
        plan = json.loads((store.dir(name) / UR.PLAN_FILE)
                          .read_text(encoding="utf-8"))
        key = plan["edges"][0]["key"]
        t = store.load(name)
        check("类型不相容提案程序拒收：不 commit、留痕、轮数计",
              act == FlowAction.STAY.value
              and bb.read_current(key) is None
              and "unit.contract.rejected" in ev_types(store, name)
              and t.rounds.get("contract_rejections:iface-report") == 1,
              f"{act} {why} rounds={t.rounds}")
        for _ in range(2):
            UR.step(name, ctx_of(name, llm))
        t = store.load(name)
        check("拒收耗尽 → quarantined（degraded=[contract_compat]）",
              t.phase == TopicPhase.QUARANTINED.value
              and t.degraded == ["contract_compat"],
              f"phase={t.phase} degraded={t.degraded}")


# ══ [H] execution_dispatching ════════════════════════════════
def sect_h():
    print("[H] execution_dispatching：pins 冻结 + WSR.run 委托 + envelope")
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        llm = ScriptLLM({"plan": GOOD_PLAN, "review": {"verdict": "pass",
                                                       "reasons": []},
                         "proposal": PROPOSAL}, [])
        sess_calls: list = []
        with injected(sess_calls):
            _to_execution(store, name, llm)
            act, why = UR.step(name, ctx_of(name, llm))
            rows = {w.part: w for w in store.load_workstreams(name)}
            bb = Blackboard(store.dir(name))
            plan = json.loads((store.dir(name) / UR.PLAN_FILE)
                              .read_text(encoding="utf-8"))
            key = plan["edges"][0]["key"]
            canon = json.dumps(key, sort_keys=True, ensure_ascii=False)
            rec = bb.read_dispatch(rows["u1"].unit_id, "exec-1")
            check("executor 派发：provider 叶 pins={}（不消费 key）+ 词表",
                  rec.get("role") == "executor"
                  and rec.get("contract_pins") == {}
                  and rec.get("permissions") == "executor"
                  and rec.get("write_set") == ["report.md"], str(rec)[:200])
            check("叶子 u1 委托 WSR.run 跑到 succeeded（会话+验收+审查+合并）",
                  rows["u1"].state == WorkstreamState.SUCCEEDED.value,
                  rows["u1"].state)
            check("叶子会话真实发生（executor ≥1 次）",
                  len([c for c in sess_calls
                       if c.get("role") == "executor"]) >= 1)
            env1 = bb.read_delivery(rows["u1"].unit_id)
            check("D4 envelope 代登记（files sha 程序实算 + 四节齐）",
                  env1.get("unit_kind") == "workstream"
                  and env1["files"][0]["path"] == "report.md"
                  and len(env1["files"][0]["sha256"]) == 64
                  and all(w in env1["summary"] for w in
                          ("结论", "变更", "验证", "限制")),
                  str(env1)[:160])
            wt = Path(rows["u1"].worktree or ".")
            actual = hashlib.sha256((wt / "report.md").read_bytes()).hexdigest()
            check("envelope.sha256 与叶子 worktree 实际文件一致",
                  env1["files"][0]["sha256"] == actual)
            act, why = UR.step(name, ctx_of(name, llm))
            rows = {w.part: w for w in store.load_workstreams(name)}
            rec2 = bb.read_dispatch(rows["u2"].unit_id, "exec-1")
            check("executor 派发：consumer 叶 contract_pins 冻结 key→version=1",
                  rec2.get("contract_pins") == {canon: 1},
                  str(rec2.get("contract_pins")))
            check("叶子 u2（依赖+契约就绪）跑到 succeeded",
                  rows["u2"].state == WorkstreamState.SUCCEEDED.value
                  and (bb.units().get(rows["u2"].unit_id) or {})
                  .get("output_ref"), f"{act} {why}")
            act, why = UR.step(name, ctx_of(name, llm))
            t = store.load(name)
            check("叶子全部终态 → assembling",
                  t.phase == TopicPhase.ASSEMBLING.value
                  and act == FlowAction.ADVANCE.value, f"{act} {why}")

    # quiescent 注入拦截
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        llm = ScriptLLM({"plan": GOOD_PLAN, "review": {"verdict": "pass",
                                                       "reasons": []},
                         "proposal": PROPOSAL}, [])
        sess_calls: list = []
        with injected(sess_calls):
            _to_execution(store, name, llm)
            UR.SESSION_QUIESCENT = lambda u, w: False
            act, why = UR.step(name, ctx_of(name, llm))
            UR.SESSION_QUIESCENT = None
            t = store.load(name)
            execs = [c for c in sess_calls if c.get("role") == "executor"]
            check("SESSION_QUIESCENT=False 拦截派发（不启 executor 会话）",
                  t.phase == TopicPhase.EXECUTION_DISPATCHING.value
                  and act == FlowAction.STAY.value
                  and len(execs) == 0,
                  f"{act} {why} sess={sess_calls}")

    # 生产模式：同路径——exec 派发 + WSR.run 真跑叶子 + envelope 代登记
    # （B2.1 接线后无 production_hold 分叉）
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        llm = ScriptLLM({"plan": GOOD_PLAN, "review": {"verdict": "pass",
                                                       "reasons": []},
                         "proposal": PROPOSAL}, [])
        _to_research(store, name, llm)
        bb = Blackboard(store.dir(name))
        plan = json.loads((store.dir(name) / UR.PLAN_FILE)
                          .read_text(encoding="utf-8"))
        uid1 = next(u["unit_id"] for u in plan["units"] if u["name"] == "u1")
        uid2 = next(u["unit_id"] for u in plan["units"] if u["name"] == "u2")
        key = plan["edges"][0]["key"]
        payload = {"proposal_owner_id": uid1, "provider_id": uid1,
                   "consumer_id": uid2, "interface_name": "iface-report",
                   "version": "1", "layer": "interface",
                   "assumes": [IFACE], "guarantees": [IFACE], "checks": [],
                   "status": "proposed", "supersedes": "",
                   "changed_fields": [], "producer_model": "", "key": key}
        payload["evidence_sha256"] = AG.compute_evidence_sha256(payload)
        bb.commit_contract(key, payload)
        store.transition_topic(name, TopicPhase.RESEARCH_DISPATCHING.value,
                               TopicPhase.INTERFACE_REFINING.value)
        store.transition_topic(name, TopicPhase.INTERFACE_REFINING.value,
                               TopicPhase.EXECUTION_DISPATCHING.value)
        saved_test = os.environ.pop("AGENT_STACK_TEST", None)
        sess_calls: list = []
        try:
            with injected(sess_calls):
                act, why = UR.step(name, ctx_of(name, llm))
        finally:
            if saved_test is not None:
                os.environ["AGENT_STACK_TEST"] = saved_test
        t = store.load(name)
        rows = {w.part: w for w in store.load_workstreams(name)}
        rec = bb.read_dispatch(uid1, "exec-1")
        check("生产模式：exec 派发账落（executor 词表 + pins 冻结）",
              rec.get("role") == "executor"
              and rec.get("contract_pins") == {},
              str(rec)[:160])
        check("生产模式：叶子 u1 委托 WSR.run 跑到 succeeded",
              rows["u1"].state == WorkstreamState.SUCCEEDED.value,
              f"{act} {why} u1={rows['u1'].state}")
        check("生产模式：executor 会话真实起跑（替手被调用）",
              len([c for c in sess_calls
                   if c.get("role") == "executor"]) >= 1,
              str(sess_calls))
        env1 = bb.read_delivery(uid1)
        check("生产模式：D4 envelope 代登记（output_ref 在账 + files 实算）",
              bool((bb.units().get(uid1) or {}).get("output_ref"))
              and env1.get("unit_kind") == "workstream"
              and bool(env1.get("files")), str(env1)[:120])
        check("生产模式：相位停留 execution_dispatching（u2 待下步派发）",
              t.phase == TopicPhase.EXECUTION_DISPATCHING.value
              and rows["u2"].state == WorkstreamState.PENDING.value
              and act == FlowAction.STAY.value, f"{act} {why}")


# ══ [I] 装配尾部链主链 ═══════════════════════════════════════
def sect_i():
    print("[I] 装配尾部链（assembling→merged_verify→final_review→tail）")
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        llm = ScriptLLM({"plan": GOOD_PLAN, "review": {"verdict": "pass",
                                                       "reasons": []},
                         "proposal": PROPOSAL}, [])
        with injected():
            _to_execution(store, name, llm)
            for _ in range(3):
                UR.step(name, ctx_of(name, llm))   # 两叶子 + 推进 assembling
            act, why = UR.step(name, ctx_of(name, llm))
            t = store.load(name)
            check("assembling（委托 assembly.run）→ merged_verify",
                  t.phase == TopicPhase.MERGED_VERIFY.value
                  and act == FlowAction.ADVANCE.value, f"{act} {why}")
            check("汇总报告落 report.md",
                  (store.dir(name) / "report.md").is_file())
            act, why = UR.step(name, ctx_of(name, llm))
            t = store.load(name)
            check("merged_verify（合并验收 + D4 envelope sha 复验）"
                  "→ final_review",
                  t.phase == TopicPhase.FINAL_REVIEW.value
                  and act == FlowAction.ADVANCE.value, f"{act} {why}")
            check("delivery.verify 事件在账（交付包复验）",
                  "delivery.verify" in ev_types(store, name))
            act, why = UR.step(name, ctx_of(name, llm))
            t = store.load(name)
            check("final_review（委托 final_review.run）→ tail_planning",
                  t.phase == TopicPhase.TAIL_PLANNING.value
                  and act == FlowAction.ADVANCE.value, f"{act} {why}")
            act, why = UR.step(name, ctx_of(name, llm))
            t = store.load(name)
            check("tail_planning → closed（terminal_outcome=succeeded）",
                  t.phase == TopicPhase.CLOSED.value
                  and t.terminal_outcome == "succeeded"
                  and act == FlowAction.DONE.value, f"{act} {why}")
            check("tail.outcome 事件在账（succeeded 无失败清单）",
                  "tail.outcome" in ev_types(store, name))


# ══ [J] tail 三态 ════════════════════════════════════════════
def _drive_to_execution_done(store, name, llm):
    _to_execution(store, name, llm)
    # 会话槽/静默闸可能合法地多 STAY 一拍；以相位而非固定步数判断。
    why = ""
    for _ in range(20):
        _, why = UR.step(name, ctx_of(name, llm))
        if store.load(name).phase == TopicPhase.ASSEMBLING.value:
            return
    raise AssertionError(f"执行阶段未进入 assembling：{why}")


print("[J0] 执行辅助按相位收敛，合法 STAY 不靠固定步数")
class _PhaseStore:
    phase = TopicPhase.EXECUTION_DISPATCHING.value

    def load(self, _name):
        return self


_phase_store = _PhaseStore()
_phase_steps: list[str] = []
_real_to_execution = _to_execution
_real_step = UR.step
_real_ctx_of = ctx_of


def _stay_then_advance(_name, _ctx):
    _phase_steps.append("step")
    if len(_phase_steps) < 4:
        return FlowAction.STAY.value, "合法等待"
    _phase_store.phase = TopicPhase.ASSEMBLING.value
    return FlowAction.ADVANCE.value, "进入装配"


_to_execution = lambda *_a, **_kw: None
ctx_of = lambda *_a, **_kw: None
UR.step = _stay_then_advance
try:
    _drive_to_execution_done(_phase_store, "phase-probe", None)
finally:
    _to_execution = _real_to_execution
    UR.step = _real_step
    ctx_of = _real_ctx_of
check("三次 STAY 后仍推进到 assembling",
      _phase_store.phase == TopicPhase.ASSEMBLING.value
      and len(_phase_steps) == 4, str(_phase_steps))


def sect_j():
    print("[J] tail_planning 三态：partial 失败清单 / failed")
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        llm = ScriptLLM({"plan": GOOD_PLAN, "review": {"verdict": "pass",
                                                       "reasons": []},
                         "proposal": PROPOSAL}, [])
        with injected():
            _drive_to_execution_done(store, name, llm)
            rows = {w.part: w for w in store.load_workstreams(name)}
            store.update_workstream(name, rows["u2"].id,
                                    state=WorkstreamState.CANCELLED.value,
                                    evidence="剧本：明示取消")
            # 播种 fp（replan 新颖闸）：重放计划同构 → 拒 → 诚实记账路径
            from agent_stack.flow import escalation as _ESC
            _pu = (json.loads((store.dir(name) / UR.PLAN_FILE)
                              .read_text(encoding="utf-8"))
                   .get("units") or [])
            store.set_phase(name, store.load(name).phase,
                            plan_fp_history=[_ESC.plan_fingerprint(_pu)], escalation_round=_MAX_REPLAN)
            for _ in range(6):
                UR.step(name, ctx_of(name, llm))
        t = store.load(name)
        evs = [json.loads(x) for x in
               (store.dir(name) / "events.jsonl").read_text(
                   encoding="utf-8").splitlines() if x.strip()]
        tail = [e for e in evs if e.get("event") == "tail.outcome"]
        check("部分交付 → partial（B3 打回梯子未落，如实记账）",
              t.phase == TopicPhase.CLOSED.value
              and t.terminal_outcome == "partial"
              and tail and any(f.get("id") == "u2"
                               for f in tail[-1]["failed"]),
              f"outcome={t.terminal_outcome} tail={tail[-1:]}")

    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        llm = ScriptLLM({"plan": GOOD_PLAN, "review": {"verdict": "pass",
                                                       "reasons": []},
                         "proposal": PROPOSAL}, [])
        with injected():
            _to_execution(store, name, llm)
            # 派发前就判死全部叶子：执行相位跳过终态叶，装配无成功可汇总
            rows = store.load_workstreams(name)
            for w in rows:
                store.update_workstream(name, w.id,
                                        state=WorkstreamState.BLOCKED.value,
                                        evidence="剧本：判死")
            # 播种 fp（replan 新颖闸）：重放计划同构 → 拒 → 诚实记账路径
            from agent_stack.flow import escalation as _ESC
            _pu = (json.loads((store.dir(name) / UR.PLAN_FILE)
                              .read_text(encoding="utf-8"))
                   .get("units") or [])
            store.set_phase(name, store.load(name).phase,
                            plan_fp_history=[_ESC.plan_fingerprint(_pu)], escalation_round=_MAX_REPLAN)
            # 播种 supplement 配额耗尽（§5.3）：BLOCKED 叶不补研究直落 failed
            for _w0 in store.load_workstreams(name):
                store.update_workstream(name, _w0.id, supplement_rounds=2)
            for _ in range(24):
                act, why = UR.step(name, ctx_of(name, llm))
                print(f"  [dbg] {_}: {store.load(name).phase} {act} {why[:40]}")
        t = store.load(name)
        check("无可交付 → failed",
              t.phase == TopicPhase.CLOSED.value
              and t.terminal_outcome == "failed",
              f"outcome={t.terminal_outcome} phase={t.phase}")


# ══ [K] tree_view ════════════════════════════════════════════
def sect_k():
    print("[K] tree_view 形状")
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        llm = ScriptLLM({"plan": GOOD_PLAN, "review": {"verdict": "pass",
                                                       "reasons": []},
                         "proposal": PROPOSAL}, [])
        with injected():
            _to_interface(store, name, llm)
        os.environ["AGENT_STACK_TOPICS"] = str(home / "topics")
        node = UR.tree_view(name)
        check("根节点键集（unit/phase/control_state/unit_id/children/"
              "workstreams/io refs）",
              {"unit", "phase", "control_state", "unit_id", "children",
               "workstreams", "input_refs", "output_ref",
               "memory_refs"} <= set(node), str(sorted(node)))
        check("根相位/名册事实来自 store",
              node["phase"] == TopicPhase.INTERFACE_REFINING.value
              and node["unit_kind"] == "container"
              and node["children"] == [])
        check("workstreams 行带 state/role_phase/unit_id/io 引用",
              len(node["workstreams"]) == 2
              and all({"id", "state", "role_phase", "unit_id",
                       "input_refs", "output_ref",
                       "memory_refs"} <= set(w) for w in node["workstreams"]))
        w1 = next(w for w in node["workstreams"] if w["id"].endswith("u1"))
        check("叶子 I/O 账本引用（explore-1 派发可见）",
              "explore-1" in w1["input_refs"]
              and w1["memory_refs"].get("digest"), str(w1)[:160])
        try:
            UR.tree_view("no-such-topic")
            check("不存在的 topic → KeyError", False)
        except KeyError:
            check("不存在的 topic → KeyError", True)


# ══ [L] 幂等 ═════════════════════════════════════════════════
def sect_l():
    print("[L] 幂等：名册/派发账/重入")
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        store.roster_add(name, {"unit_id": "a" * 32, "unit_kind": "workstream",
                                "required_for_join": True,
                                "order_key": "w00", "created_seq": 0})
        store.roster_add(name, {"unit_id": "a" * 32, "unit_kind": "workstream",
                                "required_for_join": True,
                                "order_key": "w00", "created_seq": 0})
        check("roster_add unit_id 重复幂等（单条目）",
              len(store.roster_join_set(name)) == 1)
        llm = ScriptLLM({"plan": GOOD_PLAN, "review": {"verdict": "pass",
                                                       "reasons": []}}, [])
        _to_research(store, name, llm)
        with injected():
            UR.step(name, ctx_of(name, llm))
            plan1 = json.loads((store.dir(name) / UR.PLAN_FILE)
                               .read_text(encoding="utf-8"))
            seq1 = plan1.get("dispatch_seq")
            bb = Blackboard(store.dir(name))
            n1 = len(list((bb.root / "dispatches").glob("*.json")))
            UR.step(name, ctx_of(name, llm))  # 重入：explorer_check→推进
            plan2 = json.loads((store.dir(name) / UR.PLAN_FILE)
                               .read_text(encoding="utf-8"))
            n2 = len(list((bb.root / "dispatches").glob("*.json")))
            check("research 重入：派发账不重复、dispatch_seq 不双增",
                  n2 == n1 and plan2.get("dispatch_seq") == seq1
                  and store.load(name).phase ==
                  TopicPhase.INTERFACE_REFINING.value,
                  f"n={n1}->{n2} seq={seq1}->{plan2.get('dispatch_seq')} "
                  f"phase={store.load(name).phase}")


# ══ [M] run_once 全链 ════════════════════════════════════════
def sect_m():
    print("[M] run_once 全链驱动（缺省上下文工厂 + 注入面接管）")
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        calls: list = []
        with injected(calls) as gs:
            gs.script.update({"plan": GOOD_PLAN, "proposal": PROPOSAL,
                              "review": {"verdict": "pass", "reasons": []}})
            res = UR.run_once(name, max_steps=40)
            t = store.load(name)
            check("run_once 推进到 closed（outcome=succeeded）",
                  res["outcome"] == "succeeded"
                  and t.phase == TopicPhase.CLOSED.value, str(res)[:300])
            want_phases = ["received", "skeleton_planning", "expanding",
                           "research_dispatching", "interface_refining",
                           "execution_dispatching", "assembling",
                           "merged_verify", "final_review",
                           "tail_planning", "closed"]
            check("phases 覆盖全链有序",
                  [p for p in res["phases"] if p in want_phases] == want_phases,
                  str(res["phases"]))
            check("步数在预算内", 0 < res["steps"] <= 40, str(res["steps"]))
            check("全链零真模型（只有剧本注入面被调用）",
                  all(c.get("kind") in ("plan", "proposal", "review")
                      for c in calls if "kind" in c), str(calls)[:200])


def sect_liveness():
    """内置 quiescent 探针三态：库缺位静默 / 活会话在飞 / 僵尸超阈值。"""
    import sqlite3 as s3
    from unittest.mock import patch as _patch
    from agent_stack.flow import budget as BD
    with home_ctx() as home:
        with _patch.object(BD, "hermes_dbs", lambda root=None: []):
            check("探针：库缺位→一律静默",
                  UR._default_session_quiescent("T", "a") is True)
        root = home / "hermes"
        root.mkdir(parents=True, exist_ok=True)
        db = root / "state.db"
        conn = s3.connect(db)
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, "
                     "started_at REAL, ended_at REAL, last_activity_at REAL)")
        NOW = 1_000_000.0
        conn.executemany("INSERT INTO sessions VALUES (?,?,?,?,?)", [
            ("alive", "/x/builder/worktrees/T-a", NOW - 300, None, NOW - 300),
            ("zombie", "/x/builder/worktrees/T-b", NOW - 3600, None, NOW - 1800),
            ("done", "/x/builder/worktrees/T-c", NOW - 3600, NOW - 60, NOW - 60),
        ])
        conn.commit()
        conn.close()
        dbs = [db]
        with _patch.object(BD, "hermes_dbs", lambda root=None: dbs):
            check("探针：活会话（5min 前有活动）→ 在飞",
                  UR._default_session_quiescent("T", "a", now=NOW) is False)
            check("探针：僵尸（30min 无活动 null-ended）→ 静默",
                  UR._default_session_quiescent("T", "b", now=NOW) is True)
            check("探针：已结束会话 → 静默",
                  UR._default_session_quiescent("T", "c", now=NOW) is True)


def sect_check_reject():
    """[S8] explorer_check 拒绝→补救路径（2026-11-20 nginx 三连拒实锤）：
    拒→归档 digest 带拒因重探索（配额内）；配额尽→如实 BLOCKED 交尾部。"""
    from unittest.mock import patch as _patch
    from agent_stack.runtime import capacity as _CAP
    print("[S8] explorer_check 拒绝 → 重探索（配额内）→ BLOCKED（配额尽）")
    with home_ctx() as home:
        store = TopicStore(home / "topics")
        name = new_container(store)
        store.set_phase(name, "execution_dispatching",
                        unit_id="unit-s8-0001", depth=0,
                        root_topic_id="unit-s8-0001")
        ws = _mkws(store, name)
        bb = Blackboard(store.dir(name))
        dg = bb.root / "digest" / f"{ws.unit_id}.md"
        dg.write_text("坏 digest（会被同一支笔反复拒）", encoding="utf-8")
        store.update_workstream(name, ws.id,
                                state=WorkstreamState.EXPLORING.value)
        calls: list = []
        llm = ScriptLLM({"review": {"verdict": "fail",
                                    "reasons": ["digest 正文截断"]}}, calls)
        explore_calls: list = []

        def _fake_explore(ctx, nm, uid, wid, goal, **_kw):
            explore_calls.append(wid)
            (bb.root / "digest" / f"{uid}.md").write_text(
                f"重探索 digest v{len(explore_calls)}", encoding="utf-8")

        ctx = UR.default_context(name, store=store, llm=llm)
        _lims = {"wave_size": 1, "max_depth": 1, "max_rework": 8,
                 "depth_override": [], "max_total_units": 40,
                 "max_supplement": 2}
        with injected():
            for expect_sup, expect_state, tag in (
                    (1, WorkstreamState.EXPLORING.value, "第 1 次拒→重探索"),
                    (2, WorkstreamState.EXPLORING.value, "第 2 次拒→重探索"),
                    (2, WorkstreamState.BLOCKED.value, "第 3 次拒→预算尽 BLOCKED")):
                with _patch.object(UR, "unit_limits", lambda: _lims), \
                        _patch.object(_CAP, "wave_target",
                                      lambda n, **kw: (1, "测试固定")), \
                        _patch.object(UR, "_explore_one",
                                      side_effect=_fake_explore):
                    UR.step(name, ctx)
                rows = {w.id: w for w in store.load_workstreams(name)}
                row = rows["doc-ws"]
                check(f"{tag}（supp={expect_sup}, state={expect_state}）",
                      row.supplement_rounds == expect_sup
                      and row.state == expect_state,
                      f"supp={row.supplement_rounds} state={row.state}")
            check("两次旧 digest 归档（.rejected-1/2）",
                  (bb.root / "digest" / f"{ws.unit_id}.rejected-1.md").is_file()
                  and (bb.root / "digest" / f"{ws.unit_id}.rejected-2.md").is_file(),
                  "")
            check("重探索真的跑了两次", len(explore_calls) == 2,
                  str(explore_calls))
            evs = [json.loads(x) for x in
                   (store.dir(name) / "events.jsonl").read_text(
                       encoding="utf-8").splitlines()]
            kinds = [e.get("event") for e in evs]
            check("事件留痕：re-explore×2 + blocked",
                  kinds.count("unit.supplement.re-explore") == 2
                  and "unit.ws.blocked" in kinds, str(kinds[-6:]))


def main() -> int:
    sect_liveness()
    sect_check_reject()
    sect_a()
    sect_b()
    sect_c()
    sect_d()
    sect_e()
    sect_f()
    sect_g()
    sect_h()
    sect_wave()
    sect_wave2()
    sect_supplement()
    sect_pact()
    sect_replan()
    sect_usage()
    sect_i()
    sect_j()
    sect_k()
    sect_l()
    sect_m()
    return summary()


if __name__ == "__main__":
    raise SystemExit(main())
