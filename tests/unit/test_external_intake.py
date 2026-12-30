#!/usr/bin/env python3
"""外部接入网关测试：`gateways/external/intake.py` 打标签 + `api.py` 提交闸门。

为什么这一组值得单独钉
----------------------
`stack_submit` 是整套系统里**唯一一个外人能写**的入口。它出错的方式全是静默的：

  * 闸门被绕过 → 账本上没有审查痕迹，事后没人知道这批 topic 从哪来。
  * 闸门被误关 → 用户设计的两条正式入口之一当天作废，外部只看见"提交失败"。
  * 配额算错方向 → 要么形同虚设，要么把正常提交挡在门外。

而且写这个文件的时候，`api.py` 顶部已经在宣称"受 `limits.external.submit_enabled`
与每日配额约束"——面板上没有这两行，配额也不存在，开关只有
`AGENT_STACK_EXTERNAL_SUBMIT` 一枚环境变量。**注释说的是一套、代码做的是另一套**
是最难查的缺口：读注释的人会放心。所以 [B][C][F] 三组钉的是"承诺与行为一致"。

全程临时目录：面板写到临时 limits.json（要测的就是"面板改一下闸门跟着变"），
topic 落到临时根，服务查询走 `agent_stack.ops.services` 的桩——不碰生产配置、不真查服务。
`set_value` 的下游（life.json 兜底副本、Hermes 四份 config.yaml）也一起指走：
少拦一个就是在生产系统里做了一次真调参。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack import limits as LIM                           # noqa: E402
from agent_stack.contracts import Origin, TopicPhase             # noqa: E402
from agent_stack.gateways.external import api as EXT             # noqa: E402
from agent_stack.gateways.external import intake as EI           # noqa: E402
from agent_stack.ops import services as SVC                      # noqa: E402
from agent_stack.ports import exec as P_EXEC                     # noqa: E402
from agent_stack.ports.exec import ExecResult                    # noqa: E402
from agent_stack.store.topic import TopicStore, slug, tag_for    # noqa: E402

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


def _raises(fn):
    """fn() 抛出的异常实例；没抛就返回 None。"""
    try:
        fn()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（这里要的就是异常本身）
        return exc
    return None


TMP = Path(tempfile.mkdtemp(prefix="stack-ext-"))
GOAL_A = "给看板加一列端到端延迟"
GOAL_B = "给看板加一列吞吐统计"
GOAL_C = "给交接包补一段验收命令"

# ── 面板与它的所有下游：一次搬干净 ─────────────────────────────
_SANDBOX = ("LIMITS_FILE", "AUDIT_LOG", "LIFE_CFG", "HERMES_CFG",
            "HERMES_LIFE", "HERMES_WORKER", "HERMES_MANAGER")
_real = {a: getattr(LIM, a) for a in _SANDBOX}
LIM.LIMITS_FILE = TMP / "limits.json"
LIM.AUDIT_LOG = TMP / "limits-audit.jsonl"
for _a in _SANDBOX[2:]:
    setattr(LIM, _a, TMP / f"{_a}.absent")

_pad = 0


def panel(**external) -> None:
    """把一份 `external` 段写进临时面板（unit 段默认给可受理的最小配置）。

    `__pad` 让每次写入的字节数都不同：`core/filecache` 按 mtime+size 做签名，
    同一纳秒里写进两份**长度相同**的内容就会读到旧的那份——那时测试测的是
    缓存，不是面板。
    """
    _write_panel({"external": dict(external),
                  "unit": {"intake_cutover": True}})


def panel_unit(unit: dict, **external) -> None:
    """写一份带显式 `unit` 段的临时面板——受理准入闸的靶子。"""
    _write_panel({"external": dict(external), "unit": dict(unit)})


def _write_panel(doc: dict) -> None:
    global _pad
    # 每次至少多 64 字节：true/false 之类长度差不能把增量抵消，
    # 否则在 Windows 粗粒度 mtime 下会撞上同一个 (mtime_ns, size) 签名。
    _pad += 64
    LIM.LIMITS_FILE.write_text(
        json.dumps({**doc, "__pad": "x" * _pad}, ensure_ascii=False),
        encoding="utf-8")


def mk_store(tag: str) -> TopicStore:
    root = TMP / f"topics-{tag}"
    root.mkdir(parents=True, exist_ok=True)
    return TopicStore(root=root)


def set_env(value: str | None) -> None:
    """设/撤那枚紧急拉闸环境变量。默认必须撤干净，否则用例之间互相污染。"""
    if value is None:
        os.environ.pop("AGENT_STACK_EXTERNAL_SUBMIT", None)
    else:
        os.environ["AGENT_STACK_EXTERNAL_SUBMIT"] = value


def redate(store: TopicStore, name: str, day: str) -> None:
    """把一个 topic 的 created_at 改成别的日子（跨天配额的靶子）。"""
    p = store.dir(name) / "meta.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    d["created_at"] = f"{day} 03:00:00"
    p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


class FakeExec:
    """最小 `ExecPort`：按脚本返回一个 ExecResult，并记下每次的 argv。"""

    def __init__(self, out: str = "", rc: int = 0, err: str = ""):
        self.res = ExecResult(rc, out, err, False, 0.0)
        self.calls: list[str] = []

    def run(self, cmd, *, cwd=None, timeout=None, env=None, **_kw) -> ExecResult:
        argv = [str(c) for c in cmd] if isinstance(cmd, (list, tuple)) else [str(cmd)]
        self.calls.append(" ".join(argv))
        return self.res


# 初始面板：不先写一份的话 [A] 读的是 SAFE_FALLBACK（intake_cutover=False），
# 外部提交会被受理准入闸拒掉——那是闸生效，不是用例要测的东西。
panel()

try:
    # ── [A] intake：打标签、优先级、幂等 ────────────────────────────
    print("\n[A] 外部 intake：origin 固定 external、幂等落回同一个 topic")
    st = mk_store("a")
    r = EI.submit(GOAL_A, submitted_by="ext-alice", note="用户要求", store=st)
    check("submit 成功建出 topic", r.ok and bool(r.topic.name), r.topic.name)
    check("origin 固定为 external（调用方改不了）",
          r.topic.tag.origin == Origin.EXTERNAL.value, r.topic.tag.origin)
    check("external 优先级 = 0（与人同档 P0）", r.priority == 0, str(r.priority))
    check("新建即进入 received 阶段",
          r.topic.phase == TopicPhase.RECEIVED.value, r.topic.phase)
    check("外部新任务盖 Quad 引擎戳并建根 Unit",
          r.topic.engine_version == "quad_step_v1"
          and (st.dir(r.topic.name) / "nodes" / r.topic.unit_id / "unit.json").is_file(),
          f"{r.topic.engine_version}|{r.topic.unit_id}")
    check("topic 名 = slug(目标)", r.topic.name == slug(GOAL_A), r.topic.name)
    # 注意两个返回型不一样：intake 给 ExternalIntakeResult（.topic 是 Topic），
    # 网关的 submit 给 SubmitResult（.topic **已经是名字这个字符串**）。
    check("submitted_by 落进标签", r.topic.tag.submitted_by == "ext-alice",
          r.topic.tag.submitted_by)
    check("note 落进标签", r.topic.tag.note == "用户要求", r.topic.tag.note)
    check("channel 固定标出这是外部通道",
          r.topic.tag.channel == "external-hermes", r.topic.tag.channel)
    check("工作区在提交时就建好（不等执行现建）",
          (st.dir(r.topic.name) / "workspace").is_dir(), str(st.dir(r.topic.name)))
    ev = [json.loads(x) for x in (st.dir(r.topic.name) / "events.jsonl")
          .read_text(encoding="utf-8").splitlines() if x.strip()]
    check("账本记下 topic.submitted 且带上来源与发起人",
          any(e.get("event") == "topic.submitted"
              and e.get("origin") == Origin.EXTERNAL.value
              and e.get("by") == "ext-alice" for e in ev), str(ev))

    r2 = EI.submit(GOAL_A, submitted_by="ext-bob", store=st)
    check("同一目标重复提交不再新建", r2.created is False, str(r2.created))
    check("重复提交落在同一个 topic 名",
          r2.topic.name == r.topic.name, f"{r2.topic.name} != {r.topic.name}")
    check("重复提交不多出目录", len(st.list()) == 1, str(len(st.list())))
    check("重复提交把发起人记成最后一次",
          st.load(r.topic.name).tag.submitted_by == "ext-bob",
          st.load(r.topic.name).tag.submitted_by)
    check("重复提交仍然留一条事件（谁在什么时候又提过一次）",
          len([x for x in (st.dir(r.topic.name) / "events.jsonl")
               .read_text(encoding="utf-8").splitlines() if x.strip()]) == 2,
          str(ev))

    # 幂等键是 slug(目标) 而不是原文：标点差异不该分裂出第二个 topic。
    punct = EI.submit(GOAL_A + "！", store=st)
    check("只差一个全角标点的目标仍落在同一个 topic",
          punct.created is False and punct.topic.name == r.topic.name,
          f"{punct.created} {punct.topic.name}")
    check("标点变体没有多出目录", len(st.list()) == 1, str(len(st.list())))

    raised = None
    try:
        EI.submit("   ", store=st)
    except ValueError as exc:
        raised = exc
    check("空目标直接抛 ValueError（不建出名叫 topic 的空壳）",
          isinstance(raised, ValueError), repr(raised))

    # 撞名保护：24 字 slug 截断导致不同长目标撞同名，不得静默覆盖已有 goal。
    long_prefix = "共同前缀" * 10
    g1 = long_prefix + "甲方案交付物清单"
    g2 = long_prefix + "乙方案交付物清单"
    c1 = EI.submit(g1, store=st)
    c2 = EI.submit(g2, store=st)
    check("不同长目标撞 24 字 slug → 稳定后缀另开新 topic",
          c1.created and c2.created and c2.topic.name != c1.topic.name
          and c2.topic.name.startswith(c1.topic.name + "-"),
          f"{c1.topic.name}|{c2.topic.name}")
    check("原 topic 的 goal 未被新目标覆盖",
          st.load(c1.topic.name).goal == g1, st.load(c1.topic.name).goal[:40])
    c3 = EI.submit(g1 + "！", store=st)
    check("同一长目标（标点变体）重提仍幂等回原 topic",
          not c3.created and c3.topic.name == c1.topic.name,
          f"{c3.created}|{c3.topic.name}")
    EI.submit("显式固定名目标甲", name="ext-fixed", store=st)
    clash = _raises(lambda: EI.submit("显式固定名目标乙", name="ext-fixed",
                                      store=st))
    check("显式 name 撞不同目标 → ValueError（不劫持）",
          isinstance(clash, ValueError) and "占用" in str(clash), repr(clash))
    check("撞名被拒后原 goal 保持不变",
          st.load("ext-fixed").goal == "显式固定名目标甲",
          st.load("ext-fixed").goal)
    same_name = EI.submit("显式固定名目标甲！", name="ext-fixed", store=st)
    check("显式同名且同目标 → 幂等复用", not same_name.created, str(same_name.created))

    # 续提运行中/终态的 Topic：不改写 goal/来源标签/相位（审计记录不可改）
    run_store = mk_store("resubmit-frozen")
    rr = EI.submit(GOAL_A, submitted_by="ext-carol", note="原始提交",
                   store=run_store)
    rname = rr.topic.name
    run_store.set_phase(rname, TopicPhase.RUNNING.value)
    before_run = run_store.load(rname)
    EI.submit(GOAL_A, submitted_by="ext-dave", note="late", store=run_store)
    after_run = run_store.load(rname)
    check("续提运行中 Topic 不改写 goal/标签/相位",
          after_run.goal == before_run.goal
          and after_run.tag == before_run.tag
          and after_run.phase == TopicPhase.RUNNING.value,
          f"{after_run.tag}|{after_run.phase}")
    run_store.set_phase(rname, TopicPhase.CLOSED.value,
                        terminal_outcome="succeeded")
    before_closed = run_store.load(rname)
    EI.submit(GOAL_A, submitted_by="ext-erin", note="after-close",
              store=run_store)
    after_closed = run_store.load(rname)
    check("续提已关闭 Topic 不改写 goal/标签/相位",
          after_closed.goal == before_closed.goal
          and after_closed.tag == before_closed.tag
          and after_closed.phase == TopicPhase.CLOSED.value,
          f"{after_closed.tag}|{after_closed.phase}")

    print("\n[A2] request_id：重放幂等、同 Topic 多请求不互相覆盖")
    from agent_stack.store import external_requests as REQ
    rst = mk_store("request-ids")
    ra = EI.submit(GOAL_A, request_id="req-A", reply_to="chat:A", store=rst)
    rb = EI.submit(GOAL_A, request_id="req-B", reply_to="chat:B", store=rst)
    ra2 = EI.submit(GOAL_A, request_id="req-A", reply_to="chat:SHOULD-NOT-OVERWRITE",
                    store=rst)
    check("A/B 复用同一 Topic", ra.topic.name == rb.topic.name == ra2.topic.name)
    check("首次创建后均不重复初始化", ra.created is True
          and rb.created is False and ra2.created is False)
    rows = REQ.for_topic(rst, ra.topic.name)
    by_id = {x["request_id"]: x for x in rows}
    check("A/B 各自保留 reply_to",
          by_id.get("req-A", {}).get("reply_to") == "chat:A"
          and by_id.get("req-B", {}).get("reply_to") == "chat:B", str(rows))
    same = _raises(lambda: EI.submit(GOAL_B, request_id="req-A", store=rst))
    check("同一 request_id 改投不同目标被拒绝", isinstance(same, ValueError), repr(same))

    cst = mk_store("request-ids-concurrent")
    from concurrent.futures import ThreadPoolExecutor
    def _submit(i):
        return EI.submit(GOAL_C, request_id=f"concurrent-{i}",
                         reply_to=f"chat:{i}", store=cst)
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_submit, range(12)))
    check("并发不同 request_id 只建一个 Topic",
          len({r.topic.name for r in results}) == 1 and len(cst.list()) == 1)
    check("并发请求索引无丢失",
          len(REQ.for_topic(cst, results[0].topic.name)) == 12)
    replayed = EI.submit(GOAL_C, request_id="concurrent-0",
                         reply_to="changed", store=cst)
    first = next(x for x in REQ.for_topic(cst, results[0].topic.name)
                 if x["request_id"] == "concurrent-0")
    check("并发后同 request_id 重放不改原 reply_to",
          replayed.created is False and first["reply_to"] == "chat:0", first)

    qst = mk_store("request-quota-replay")
    EI.submit(GOAL_A, request_id="quota-A", reply_to="chat:q", store=qst)
    panel(submit_per_day=1)
    quota_replay = EXT.submit(GOAL_A, request_id="quota-A",
                              reply_to="chat:q", store=qst)
    check("额度耗尽后同 request_id 重试不被入口挡住",
          quota_replay.ok and quota_replay.created is False, str(quota_replay))

    # ── [A3] 受理准入与根预算：外部入口与 flow 入口同一套闸 ────────────
    print("\n[A3] 受理准入：cutover/违规/负深度/旧账撞名 → 拒；新建落根预算")
    gst = mk_store("admission")
    panel_unit({"intake_cutover": False})
    e_off = _raises(lambda: EI.submit(GOAL_A, store=gst))
    check("intake_cutover 未开 → 外部提交同样被拒（fail-closed）",
          isinstance(e_off, ValueError) and "退役" in str(e_off), repr(e_off))
    check("被拒前零创建", len(gst.list()) == 0, str(len(gst.list())))
    e_api = EXT.submit(GOAL_A, store=gst)
    check("经 api.submit 走同一道闸且 ok=False",
          e_api.ok is False and "退役" in e_api.error, str(e_api.to_dict()))

    panel_unit({"intake_cutover": True, "turnaround": True, "max_total_units": 0})
    e_bad = _raises(lambda: EI.submit(GOAL_A, store=gst))
    check("unit.* 配置违规 → 外部提交被拒并报违规",
          isinstance(e_bad, ValueError) and "违规" in str(e_bad), repr(e_bad))

    panel_unit({"intake_cutover": True, "max_depth": -1})
    e_md = _raises(lambda: EI.submit(GOAL_A, store=gst))
    check("unit.max_depth 为负 → 拒绝",
          isinstance(e_md, ValueError) and "max_depth" in str(e_md), repr(e_md))
    check("三道闸拒绝后仍然零创建", len(gst.list()) == 0, str(len(gst.list())))

    # 撞非容器旧账：与 flow 入口同口径拒绝（不能把旧账改造成 Quad 容器）
    panel()
    lname = slug(GOAL_B)
    gst.create(lname, GOAL_B, tag_for(Origin.HUMAN.value))
    e_legacy = _raises(lambda: EI.submit(GOAL_B, store=gst))
    check("外部提交撞非容器旧账 → ValueError（不劫持旧账）",
          isinstance(e_legacy, ValueError) and "旧账" in str(e_legacy),
          repr(e_legacy))
    check("旧账未被盖 Quad 戳",
          not str(gst.load(lname).unit_id or "").strip(),
          str(gst.load(lname).unit_id))

    # 新建：根预算快照随首戳落账（四键与 flow 入口同一份 unit_budget）
    panel_unit({"intake_cutover": True, "topic_max_calls": 100,
                "topic_max_tokens": 100000, "topic_max_active_wall_h": 2.0,
                "max_total_units": 10})
    created_row = EI.submit(GOAL_C, store=gst)
    budget = dict(created_row.topic.budget or {})
    check("外部新建的根 Unit 带预算快照（四键与面板 unit.* 一致）",
          budget == {"max_calls": 100, "max_tokens": 100000,
                     "max_active_wall_h": 2.0, "max_total_units": 10},
          str(budget))
    panel()

    # ── [B] 开关：面板 + 紧急拉闸，任一为关即关 ──────────────────────
    print("\n[B] 提交开关：面板是正式手柄，环境变量只能往关的方向拉")
    set_env(None)
    panel()                        # 面板里没有 external 的任何键
    on, why = EXT.submit_enabled()
    check("默认（面板没写）= 开", on is True, why)
    check("开的时候不编造理由", why == "", why)

    panel(submit_enabled=False)
    on, why = EXT.submit_enabled()
    check("面板关掉 → 关闭", on is False, str(on))
    check("关掉的理由点出是面板那一行", "限额面板" in why, why)

    set_env("1")
    on, why = EXT.submit_enabled()
    check("面板关着时 env=1 撬不开（否则紧急手柄能反过来解禁）",
          on is False, f"{on} {why}")

    set_env(None)
    panel(submit_enabled=True)
    check("面板明确打开 → 开启", EXT.submit_enabled()[0] is True, "")

    for bad in ("0", "false", "no", "off"):
        set_env(bad)
        on, why = EXT.submit_enabled()
        check(f"AGENT_STACK_EXTERNAL_SUBMIT={bad} 拉闸",
              on is False and "AGENT_STACK_EXTERNAL_SUBMIT" in why, f"{on} {why}")
    set_env("1")
    check("env=1 且面板开 → 开启（拉闸撤销后自动恢复）",
          EXT.submit_enabled()[0] is True, "")
    set_env(None)

    panel(submit_enabled=True, submit_per_day=0)
    check("只写配额那一行时，开关仍按面板给的值", EXT.submit_enabled()[0] is True, "")
    panel(submit_per_day=2)
    check("面板只写配额时开关取出厂默认（开）",
          EXT.submit_enabled()[0] is True, str(LIM.overlay_external()))

    # 手工把 limits.json 写成字符串 "false" 也会被读成开——那正是"面板上关掉了、
    # 门还开着"，所以读取口径必须和写入校验一致。
    panel(submit_enabled="false")
    on, why = EXT.submit_enabled()
    check('面板里字符串 "false" 按关处理（不是 bool("false")=True）',
          on is False, f"{on} {why}")

    st = mk_store("b")
    panel(submit_enabled=False)
    res = EXT.submit(GOAL_A, store=st)
    check("面板关掉后 submit 一律拒绝", res.ok is False, str(res.to_dict()))
    check("拒绝原因就是闸门那一条（不是另一套说辞）", "限额面板" in res.error,
          res.error)
    check("被拒的提交一个 topic 都没落下来", len(st.list()) == 0, str(len(st.list())))

    panel(submit_enabled=True)
    LIM.LIMITS_FILE = TMP / "no-such-limits.json"
    check("面板文件读不到时仍然开（入口不因面板坏了自己作废）",
          EXT.submit_enabled()[0] is True, "")
    check("面板读不到时配额也是不限量",
          LIM.overlay_external()["submit_per_day"] == 0, str(LIM.overlay_external()))
    LIM.LIMITS_FILE = TMP / "limits.json"
    panel()

    # ── [C] 每日配额：从 topic 账本派生 ─────────────────────────────
    print("\n[C] 每日配额：算的是今天由外部新建出来的 topic 数")
    st = mk_store("c")
    panel(submit_enabled=True, submit_per_day=2)
    check("空账本用量为 0", EXT.used_today(st) == 0, str(EXT.used_today(st)))

    r1 = EXT.submit(GOAL_A, store=st)      # SubmitResult：r1.topic 是 str
    check("额度内第一次提交成功", r1.ok and r1.created, str(r1.to_dict()))
    check("第一次的用量与余额报得准", (r1.used, r1.left) == (1, 1),
          f"{r1.used}/{r1.left}")
    r2 = EXT.submit(GOAL_B, store=st)
    check("第二次仍放行、余额归 0", r2.ok and (r2.used, r2.left) == (2, 0),
          str(r2.to_dict()))

    r3 = EXT.submit(GOAL_C, store=st)
    check("第三次被配额挡住", r3.ok is False, str(r3.to_dict()))
    check("拒绝理由带上用量（外部自己看得懂是额度不是故障）",
          "2/2" in r3.error, r3.error)
    check("拒绝理由指向面板那一行", "外部每天可新建 topic 数" in r3.error, r3.error)
    check("被配额挡住的提交没有落盘", len(st.list()) == 2, str(len(st.list())))
    check("拒绝结果也如实报用量", (r3.used, r3.per_day, r3.left) == (2, 2, 0),
          str(r3.to_dict()))

    # 幂等重提既不占额、也不该被额度挡住：目标早就在系统里，
    # 对它说"额度用完"是让外部以为自己提的东西被拒收。
    r4 = EXT.submit(GOAL_A, store=st)
    check("满额之后重提已有目标仍然成功", r4.ok and r4.created is False,
          str(r4.to_dict()))
    check("重提不重复占额（用量仍是 2）", r4.used == 2, str(r4.used))

    st.create("human-task", "人直接提的目标", tag_for(Origin.HUMAN.value))
    st.create("auto-task", "自主探索的目标", tag_for(Origin.AUTONOMOUS.value))
    check("human/autonomous 的 topic 不吃外部额度",
          EXT.used_today(st) == 2, str(EXT.used_today(st)))

    yday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    redate(st, r1.topic, yday)
    check("昨天的外部 topic 不吃今天的额度（配额是每天而不是总共）",
          EXT.used_today(st) == 1, str(EXT.used_today(st)))
    r5 = EXT.submit(GOAL_C, store=st)
    check("腾出额度后那条目标能进来", r5.ok and r5.created, str(r5.to_dict()))

    panel(submit_enabled=True, submit_per_day=1)
    cst = mk_store("c-collide")
    lp = "共同前缀" * 10
    x1 = EXT.submit(lp + "甲方案交付", store=cst)
    x2 = EXT.submit(lp + "乙方案交付", store=cst)
    check("撞 24 字 slug 的新目标算新建并占额（不能借同名绕过配额）",
          x1.ok and x1.created and x2.ok is False and "1/1" in x2.error,
          f"{x1.to_dict()} | {x2.to_dict()}")
    cst2 = mk_store("c-collide-name")
    y1 = EXT.submit("外部显式名目标甲", name="api-fixed", store=cst2)
    y2 = EXT.submit("外部显式名目标乙", name="api-fixed", store=cst2)
    check("API 显式 name 撞不同目标 → ok=False 且原 goal 不变",
          y1.ok and y2.ok is False and "占用" in y2.error
          and cst2.load("api-fixed").goal == "外部显式名目标甲",
          f"{y1.to_dict()} | {y2.to_dict()}")

    panel(submit_enabled=True, submit_per_day=0)
    outs = [EXT.submit(f"额外目标-{i}-号", store=st) for i in range(4)]
    check("per_day=0 是不限量（4 次全过，不是 4 次全拒）",
          all(o.ok for o in outs), str([o.error for o in outs if not o.ok]))
    check("不限量时余额报 None（不用一个大数冒充）",
          all(o.left is None for o in outs), str([o.left for o in outs]))
    check("不限量时用量仍然如实累计",
          outs[-1].used == EXT.used_today(st) and outs[-1].used >= 6,
          f"{outs[-1].used} vs {EXT.used_today(st)}")

    # ── [D] gate / status 与 submit 同一口径 ────────────────────────
    print("\n[D] external_gate：status 与 submit 说同一套话")
    st = mk_store("d")
    panel(submit_enabled=True, submit_per_day=1)
    g = EXT.external_gate(st)
    check("gate 的字段是这五个",
          set(g) == {"can_submit", "closed_by", "per_day", "used_today", "left"},
          str(sorted(g)))
    check("空账本时余额 = 上限", g["left"] == 1 and g["used_today"] == 0, str(g))
    check("gate.can_submit 与 submit_enabled 同步",
          g["can_submit"] == EXT.submit_enabled()[0], str(g))
    ok = EXT.submit(GOAL_A, store=st)
    g = EXT.external_gate(st)
    check("提交一次后 gate 立刻反映用量",
          ok.ok and g["used_today"] == 1 and g["left"] == 0, str(g))
    blocked = EXT.submit(GOAL_B, store=st)
    check("gate 说 left=0 与 submit 被拒是同一件事",
          blocked.ok is False and EXT.external_gate(st)["left"] == 0,
          blocked.error)
    panel(submit_enabled=False)
    g = EXT.external_gate(st)
    check("闸门关掉时 gate 把理由一并带出",
          g["can_submit"] is False and "限额面板" in g["closed_by"], str(g))

    d = EXT.SubmitResult(ok=True, topic="x", created=True,
                         used=3, per_day=5, left=2).to_dict()
    check("SubmitResult.to_dict 把用量摊成 quota 子块",
          d["quota"] == {"per_day": 5, "used_today": 3, "left": 2}, str(d))
    check("to_dict 保留 created（外部能分清新建还是撞见旧的）",
          d["created"] is True and d["topic"] == "x", str(d))

    s = EXT.status(store=mk_store("status"))
    check("status 里带 external 块", isinstance(s.get("external"), dict),
          str(s)[:120])
    check("status 的 external 就是 gate 那一份（不另算一遍）",
          set(s["external"]) == set(g), f"{s.get('external')} vs {g}")
    check("how_to 教外部怎么看被拒的原因",
          any("external" in str(v) for v in EXT._HOWTO.values()), str(EXT._HOWTO))

    # 在飞主题：Quad 容器没有工作流账，也必须出现在 inflight（网页首屏同源）
    qst = mk_store("inflight-quad")
    qr = EI.submit(GOAL_A, store=qst)
    s2 = EXT.status(store=qst)
    qrows = [x for x in s2.get("inflight") or [] if x.get("topic") == qr.topic.name]
    check("Quad 在飞主题出现在 status.inflight（不再被'无工作流'滤掉）",
          len(qrows) == 1, str(s2.get("inflight")))
    wsx = (qrows[0].get("workstreams") if qrows else {}) or {}
    check("inflight 行仍带 workstreams 计数（网页进度条依赖这组键）",
          set(wsx) == {"total", "succeeded", "pending", "blocked"}
          and wsx.get("total") == 1 and wsx.get("succeeded") == 0
          and wsx.get("blocked") == 0, str(wsx))
    check("inflight 行带 engine 标明是 Quad",
          bool(qrows) and qrows[0].get("engine") == "quad_step_v1",
          str(qrows[:1]))

    # ── [E] failed_units：走统一服务层，问不到就是 None ────────────
    print("\n[E] 健康：failed_units 只报服务后端真说过的话")
    real_exec = P_EXEC._default
    real_has_bus = SVC.has_bus
    real_failed = SVC.failed_units
    svc_calls: list[str] = []

    def _fake_failed(names):
        def _fn(*a, **k):
            svc_calls.append("failed_units")
            return list(names)
        return _fn

    try:
        SVC.has_bus = lambda *a, **k: (svc_calls.append("has_bus") or True)
        SVC.failed_units = _fake_failed(["agent-flow.service"])
        got = EXT.failed_units()
        check("failed 单元按名字报出来", got == ["agent-flow.service"], str(got))
        check("先问总线可用性、再取 failed 列表（不再自己拼 systemctl argv）",
              "has_bus" in svc_calls and "failed_units" in svc_calls,
              str(svc_calls))

        SVC.failed_units = _fake_failed([])
        check("问到了、且没有失败单元 → 空列表（真的没东西坏）",
              EXT.failed_units() == [], str(EXT.failed_units()))

        SVC.has_bus = lambda *a, **k: False
        check("总线不可用时报 None 而不是 []——[] 会被读成一切正常",
              EXT.failed_units() is None, str(EXT.failed_units()))

        def _boom(*a, **k):
            raise RuntimeError("service backend unavailable")
        SVC.has_bus = _boom
        check("服务层抛异常（如没有 systemctl/后端不支持）也是 None（不抛出）",
              EXT.failed_units() is None, str(EXT.failed_units()))

        many = [f"u{i}.service" for i in range(30)]
        SVC.has_bus = lambda *a, **k: True
        SVC.failed_units = _fake_failed(many)
        check("给了上限就截断", len(EXT.failed_units(limit=12)) == 12,
              str(len(EXT.failed_units(limit=12))))
        check("默认上限也是 12（不把整份 unit 表塞给外部会话）",
              len(EXT.failed_units()) == 12, str(len(EXT.failed_units())))

        SVC.has_bus = lambda *a, **k: False
        h = EXT.health()
        check("health 里的 failed_units 在总线不可用时为 None（不真跑 systemctl）",
              h["failed_units"] is None, str(h["failed_units"]))
        check("health 其余设备字段没被这次改动碰坏",
              set(h) >= {"mem_avail_mb", "disk_free_mb", "temp_c", "load1",
                         "failed_units"}, str(sorted(h)))
        check("恒为 null 的死键 services_down 已经撤掉（不留一个假承诺在载荷里）",
              "services_down" not in h, str(sorted(h)))
    finally:
        P_EXEC.set_default(real_exec)
        SVC.has_bus = real_has_bus
        SVC.failed_units = real_failed

    # ── [F] 面板契约：external 两行是真旋钮 ─────────────────────────
    print("\n[F] 面板契约：external 两行可校验、有标签、被预设覆盖")
    check("submit_enabled 登记为布尔旋钮",
          "external.submit_enabled" in LIM.BOOLS, "")
    check("submit_per_day 有取值范围且下界是 0（0=不限量）",
          LIM.RANGE["external.submit_per_day"][0] == 0,
          str(LIM.RANGE["external.submit_per_day"]))
    for p in ("external.submit_enabled", "external.submit_per_day"):
        lab = LIM.LABELS.get(p) or {}
        check(f"{p} 有中文标签与分组", bool(lab.get("label")) and bool(lab.get("group")),
              str(lab))
    check("两行同属一个分组（网页端把它们渲染在一起）",
          {LIM.LABELS[p].get("group") for p in
           ("external.submit_enabled", "external.submit_per_day")} == {"外部接入"},
          str([LIM.LABELS[p].get("group") for p in
               ("external.submit_enabled", "external.submit_per_day")]))
    check("overlay_external 摊出这两行",
          set(LIM.overlay_external()) == {"submit_enabled", "submit_per_day"},
          str(LIM.overlay_external()))
    check("SAFE_FALLBACK 的 external 段：默认开、不限量",
          LIM.SAFE_FALLBACK["external"] == {"submit_enabled": True,
                                            "submit_per_day": 0},
          str(LIM.SAFE_FALLBACK.get("external")))
    for nm in sorted(LIM.PRESETS):
        pv = LIM.PRESETS[nm]["values"]
        check(f"预设 {nm} 覆盖 external 两行（一键切档不许漏）",
              {"external.submit_enabled", "external.submit_per_day"} <= set(pv),
              str(sorted(k for k in pv if k.startswith("external"))))
    check("三档都不把外部入口焊死（它是正式入口，不是额度）",
          all(LIM.PRESETS[n]["values"]["external.submit_enabled"] is True
              for n in LIM.PRESETS), "")
    check("不限量档把外部配额设成 0（真不限量）",
          LIM.PRESETS["unrestricted"]["values"]["external.submit_per_day"] == 0, "")
    check("安静档给外部一条小上限而不是关掉",
          0 < LIM.PRESETS["quiet"]["values"]["external.submit_per_day"] < 100, "")
    check("配额越界被拒（面板不会接受一个说不通的数）",
          isinstance(_raises(lambda: LIM.set_value("external.submit_per_day", 99999)),
                     ValueError), "")

    # 面板改一下、闸门跟着变——这才是"滑块不是装饰"。
    set_env(None)
    st = mk_store("f")
    panel()
    LIM.set_value("external.submit_enabled", False, who="test")
    check("写面板关掉之后 submit 立刻被拒（不用改代码、不用重启）",
          EXT.submit(GOAL_A, store=st).ok is False, "")
    check("关掉写入口之后只读工具照常可用",
          EXT.topics(store=st)["ok"] is True, "")
    LIM.set_value("external.submit_enabled", True, who="test")
    LIM.set_value("external.submit_per_day", 1, who="test")
    check("调回开关后第一次提交放行", EXT.submit(GOAL_A, store=st).ok is True, "")
    check("再把配额压到 1 之后第二条被挡（同一进程内立即生效）",
          EXT.submit(GOAL_B, store=st).ok is False, "")
    check("set_value 的返回值里看得见下游同步（external 不牵连别的文件也要有反馈）",
          set(LIM.set_value("external.submit_per_day", 4, who="test")) >=
          {"ok", "path", "value", "hermes", "life"}, "")

    # ── [G] 与 flow 入口同锁/journal/磁盘闸（可靠性收编）────────────
    print("\n[G] 外部受理收编：候选锁、journal、磁盘水位闸")
    panel()
    st = mk_store("g")
    r = EI.submit(GOAL_A, submitted_by="ext-g", store=st)
    journal = json.loads(
        (st.dir(r.topic.name) / "intake-journal.json").read_text(
            encoding="utf-8"))
    check("外部受理落 intake journal 且 complete",
          journal.get("complete") is True and journal.get("created") is True,
          str(journal))
    check("候选名提交锁文件与 flow 入口同路径",
          (st.root / ".intake-locks" / f"{r.topic.name}.lock").exists(), "")
    # 磁盘闸：阈值拉满 → 新受理拒绝；同目标续提不受影响
    os.environ["AGENT_STACK_INTAKE_MIN_FREE_MB"] = "999999999"
    try:
        exc = _raises(lambda: EI.submit(GOAL_B, submitted_by="ext-g",
                                        store=st))
        check("磁盘低水位拒绝外部新受理",
              isinstance(exc, ValueError) and "磁盘低水位" in str(exc),
              str(exc))
        r2 = EI.submit(GOAL_A, submitted_by="ext-g", store=st)
        check("磁盘低水位不拦同目标续提", r2.ok and r2.created is False, "")
    finally:
        os.environ.pop("AGENT_STACK_INTAKE_MIN_FREE_MB", None)
    # 并发同目标只建一根
    import threading as _th
    st2 = mk_store("g2")
    results: list = []
    def _sub():
        results.append(EI.submit(GOAL_C, submitted_by="ext-g", store=st2))
    threads = [_th.Thread(target=_sub) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check("8 线程并发外部提交只建一个 topic",
          len(st2.list()) == 1
          and sum(1 for x in results if x.created) == 1,
          f"{len(st2.list())} topics, "
          f"{sum(1 for x in results if x.created)} created")

finally:
    for _a in _SANDBOX:
        setattr(LIM, _a, _real[_a])
    os.environ.pop("AGENT_STACK_EXTERNAL_SUBMIT", None)
    shutil.rmtree(TMP, ignore_errors=True)


print(f"\n合计 {_ok} 条通过，{len(_bad)} 条失败"
      + ("　" + "; ".join(_bad) if _bad else ""))
sys.exit(1 if _bad else 0)
