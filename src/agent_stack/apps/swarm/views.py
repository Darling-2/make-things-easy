"""控制台 swarm 面投影 —— 只读数据层（第七批，第十五/十九/二十四/
三十四/四十一/四十三/四十六/四十八/五十一/五十七批扩面，
第五十二批 overview 逐面耗时/错误隔离，第五十三批 overview
并行投影，第五十四批 overview JSON 契约版本化，第五十六批
overview diff，第五十八批 doctor 历史面收敛单一事实源，
第五十九批 doctor 历史面带趋势告警摘要，
第六十六批 checker 面板结果账本投影，
第六十七批 handoff/通信账本汇总投影）。

把 swarm 复用线落地的机制面（unit 树拓扑投影、decision gate、
checker 面板分歧、触发源派发、tool-approval 待审批单列、A2A
委派记录、A2A push 回调事件、guardrail 预筛命中、Orca task/
worker 查询）投影成控制台可直接渲染的 dict。Orca 面是唯一会
调外部 CLI 的面：显式开关（AGENT_STACK_ORCA_CONSOLE_QUERY）
才调，默认关时连驱动都不构造、不联网不探活。
与 `apps/console.py` 同纪律：

1. **只读**：本模块不写任何状态、不建目录、不持锁。看一眼不能留下
   副作用（decision gate 账本、trigger 状态都只读文件本身）。
2. **读不到写 null，不写 0**：等待时长算不出（时间戳坏）写 None；
   分歧率无样本写 None。0 只在真数过且为零时出现。
3. **每个数字带来源**：拓扑来自 QuadStore 的 unit 记录、gate 来自
   decision_gate 账本、面板分歧来自 topic 事件账本的 `panel` 字段、
   触发源来自 config/triggers.json + 泵状态 + topic 来源标签，
   触发受理计数来自受理账本 trigger-dispatch-events.jsonl
   （第三十四批，受理/过滤/拒绝三态，关闭/读不出计数 null）；
   decision 面带全状态计数与 expired 墓碑、账本轮转段数
   （第四十一批，计数只覆盖轮转保留段，读不出写 null）；
   tool-approval 是 decision gate 账本里 external.source=
   tool_approval 的子集单列；A2A 委派来自 topic 事件账本的
   unit.a2a_delegate.* 事件；A2A push 来自回调账本
   a2a-push-events.jsonl（gateways.external.a2a_push 落账）；
   审计面来自 human-actions.jsonl 审计账本（第四十三批，
   最近行白名单字段脱敏、action/result 分布尾部窗口真数；
   第四十四批 who/target 分布同窗口、与 doctor 共用
   audit_who_target_counts 口径）；session 面来自
   session_items 库（第四十六批，复用 doctor session_states
   只读三态口径：库大小/session 数/条数/累计淘汰裁剪计数，
   读不到写 null、库不存在真零，不读 payload 不验 sha256）；
   guardrail 命中来自转录 meta
   （input_prescreen / guardrail_tripped / session_items_guardrail，
   事件账本无 guardrail 事件，不编造第二来源；第六十七批同面
   带 ledger 账本汇总——命中事件/条目分开数、tripwire 类别/
   护栏/同条组合分布、回放 checked/clean/errors 与 markers
   分布，input/output 检查分母未知写 None；误报只认显式
   裁决标记，未标记不推断、无裁决样本误报率写 None）；Orca 面来自
   agents.drivers.orca 只读查询（task-list + dispatch-show，
   开关关/Orca 缺失时计数写 null 不写 0）；依赖/版本面来自
   swarm_doctor dependency_states/switch_states（第四十八批，
   Orca/Agents SDK/OTel/tokenizer 四项，版本只读发行元数据
   不 import 包本体；Orca --version 只随控制台查询开关探测，
   开关关时版本写未探测/未知，不为看一眼执行外部 CLI；
   第五十一批扩 Hermes CLI 第五项，同探测纪律）；
   gateway/magpie 面来自 swarm_doctor gateway_states
   （第五十一批，只读配置互核不联网：endpoint 只报形状摘要、
   密钥只报设置与否与来源，原文与值永不进投影）；
   doctor 历史面来自 swarm_doctor history_trend
   （第五十七批建面、第五十八批收敛单一事实源：最近 20 份
   窗口与 doctor --trend 同一读法——current 严查契约、
   legacy 尽力读、坏档逐份跳过同口径；不跑 doctor、不
   存档、不建目录；未配置存档目录计数写 null 明说
   opt-in，不冒充零份，目录路径不进投影；第五十九批
   同面带趋势告警摘要，判定直接取 history_trend 的
   alerts 与 doctor --trend 同账，阈值默认 doctor 口径
   （连续 worsened ≥1 步、新 error code 持续 ≥3 份，
   参数可调），控制台只报告不作 CLI 退出码闸；无可用
   样本/最新坏档/阈值非法时告警写未知，不冒充未触发）。

接线：`scripts/agent-dashboard.py` 的 `GET /api/console/swarm`
（可选 `?name=<topic>` 带单 topic 拓扑）。dashboard HTML 第二十六批
已渲染十五面（console.html #p-swarm，只读；null 写未知不写假 0）。

overview 逐面隔离（第五十二批）：十三面逐个计时、逐个兜异常——
单面投影抛错只降级该面（ok=False + 脱敏 error，计数缺席写未知
不写假 0），其余面照常给数，整页不因一面坏账/坏配置全灭；
每面耗时与成败进顶层 meta（faces/total_elapsed_ms/slowest_face/
failed_faces），耗时是本机串行投影实测，不冒充端到端延迟。
KeyboardInterrupt/SystemExit 不吞（进程级信号不是单面故障）。

overview 并行投影（第五十三批）：开关 AGENT_STACK_CONSOLE_PARALLEL
默认关，关时串行旧口径逐字不变；开时十三面进有界线程池
（workers 默认 4、上限十三面数，env/参数可调），单面超
timeout（默认 5000 ms）截断降级该面并明说（timed_out_faces），
结果与 failed_faces 恒按面序组装、与完成序无关。线程不可强杀：
超时面若已在跑会在后台跑完、结果丢弃（各面只读，无写副作用；
store 面各用独立 TopicStore 实例避开 corrupt_topics 共享竞态），
未启动的排队面取消。meta 带 mode/workers/timeout_ms/
wall_elapsed_ms（整页墙钟）与 total_elapsed_ms（各面耗时和，
并行时大于墙钟，两者分开报不混）。配置写错回默认并在
meta.parallel_config_error 明说，不静默当没配。

overview JSON 契约版本化（第五十四批，口径同 swarm_doctor
snapshot 第五十三批）：顶层首键带整数 `schema_version`
（当前 1）。向后兼容口径——同一版本内只做加法（新增面/键/
枚举值），已有键不删、不改名、不改类型；消费方必须忽略
不认识的键，读不到的数仍是 null 不冒充 0。删键/改名/改
类型/改语义等破坏性变更必须升 schema_version。无
schema_version 的旧 overview 是版本化之前的遗留形状
（legacy_unversioned，可能缺新面与 meta），只能尽力读核心
面、不能假装是当前契约；高于本模块支持版本的 overview
明确报 newer 不硬读。`validate_overview` 是契约校验单一
事实源（顶层十三面/meta 形状/JSON 可序列化），
`overview_schema_compatibility` 给消费方判
current/legacy/newer/invalid。dashboard 耗时卡带 schema
口径（遗留/高于支持版本明说），不把旧形状静默当当前契约。

overview diff（第五十六批，口径同 swarm_doctor snapshot diff
第五十四批）：`diff_overviews` 对比两份已存 overview，十三面
+ meta 逐面深 diff（list 行按唯一 name 键匹配），失败面
新增/消失/持续单列，verdict 判 worsened（新增失败面）/
improved（失败面消失且无新增）/changed/unchanged/
incomparable。耗时噪声不进 diff：meta 的 elapsed_ms/
total_elapsed_ms/wall_elapsed_ms/slowest_face 与各面
wait_seconds（墙钟派生、每秒自增）排除并明说，mode/
workers/timeout/ok/skipped/timed_out/error 变化照报。
脱敏与深 diff 复用 swarm_doctor diff 单一事实源（密钥打码、
路径只留末段、敏感键整值脱敏、容器只报形状、条目封顶省略
明说），不另写一份。legacy 尽力比核心面（meta 缺席时失败面
未知、verdict 不靠失败面升降档），newer/invalid 不可比不硬比；
未知新键/新面不比（同版本加法，消费方忽略）。

doctor 历史面（第五十七批）是 schema v1 同版本加法新增的
第十四面：新 overview 带 doctor_history 面与 meta.faces
同名行，旧十三面 v1 overview 缺此面仍过 validate_overview
（可选面口径），dashboard 对缺席面写未知不写假 0；diff
对比新旧时该面按 added 报。趋势只看最近 20 份窗口内可读
存档的 level 与警告数，最新一份坏档时趋势写 unknown
不拿旧档冒充最新。第五十八批读法收敛：本面不再自读
存档判坏档，窗口读法/坏档分类/level 计数/最新一步方向
全部复用 swarm_doctor history_trend(limit=20)，与 doctor
--trend 同账；轻量窗口与本面形状（recent 封顶、error
词表、same→stable）保留，精确坏档分类另带 error_code。
行为变化：契约不过的 current 存档此前本面只读顶层会
当可读，现与 doctor 同口径判坏档跳过。

趋势告警摘要（第五十九批）是 doctor_history 面内同版本
加法新键 `alerts`：triggered/status/reasons 与两条规则
进度（连续 worsened 步数、新 error code 持续份数）直接
组装自 history_trend(limit=20) 的 alerts，不在本面重判；
阈值默认取 doctor 常量（worsened ≥1 步、error 持续
≥3 份），doctor_history_view 参数可调并明说来源。窗口
仍是最近 20 份（doctor --trend 默认 100 份，同读法不同
窗口，截断时新旧未知口径随 alerts 明说）。控制台只
报告：告警触发不改变 overview 成败、更不是 CLI
--trend-alert 退出码闸。未配置/目录读不出/无可用样本/
最新一份坏档（告警只覆盖到上一份可读）/阈值非法时
status=unknown、triggered=null，不冒充未触发；最新坏档
时上一份可读的 reasons/进度保留并明说口径。

告警阈值 env 透传（第六十一批）：overview 此前不透传
阈值，部署方只能走 doctor CLI 调；现 doctor_history_view
逐阈值按参数 > env > doctor 默认解析，env 名
AGENT_STACK_CONSOLE_ALERT_WORSENED_STEPS /
AGENT_STACK_CONSOLE_ALERT_ERROR_STREAK，与 dependencies_env
同包读（overview 注入保 hermetic，未注入读 os.environ，
dashboard 真部署设 env 即生效）。来源随摘要明说（纯
参数/纯 env/纯默认/混合逐项标）；env 写错（非整数/<1）
同参数非法口径：告警 status=unknown、triggered=null 带
errors 明说 env 名与原值，其余面照常，不静默回默认
冒充判定。参数给定时同名 env 不再咨询（写错也不毒化）。

doctor 导出状态（第六十二批）是 doctor_history 面内同版本
加法新键 `exports`：趋势导出（第五十九/六十一批）没有登记
表、落点由调用方给路径，控制台无从知道全部导出——本面
只扫一个约定目录一层（export_dir 参数 > env
AGENT_STACK_DOCTOR_EXPORT_DIR > 存档目录同扫），逐个验
.csv/.jsonl 文件头（CSV 表头列序 / JSONL 首行 summary 形状）
认出真趋势导出，报份数/分格式计数/最近一份（文件名/格式/
大小/修改时间/导出 schema 版本），目录路径不进投影。
验不过的同后缀文件单列 unrecognized 不冒充导出，符号
链接不跟随。未配置任何目录计数写 null 明说未知；目录
不存在真零；读不出来计数 null + error。note 明说只扫
该目录、导出到别处不可见，份数不是全部导出数。

导出扫描有界化（第六十三批）：约定目录里同后缀文件极
多时逐个验头会拖慢 overview，现验头只做最近优先的
有界窗口——同后缀普通文件按 (修改时间, 文件名) 取最近
EXPORT_SCAN_LIMIT（默认 100，doctor_history_view /
swarm_overview 参数可调）个验头，候选只以有界堆保留
不全量驻留；符号链接/目录等非普通文件不占验头名额、
仍全量计 unrecognized。超限时 truncated=true 并明说
candidate_count（同后缀普通文件总数）/scanned_count
（实际验头数）/omitted_count（较旧未验头数）：份数/
分格式/unrecognized 是窗口口径、真实值只会更多（下限），
不冒充全量数。窗口内认出的最近一份仍是全目录最近
认出的一份（未扫的都更旧）；窗口内零认出且 truncated
时最近一份写未知（较旧未扫文件里可能有导出），不写
真零。scan_limit 参数非法（非整数/<1）时导出计数写
null + error 明说，不回默认冒充扫描过。

扫描上限 env 透传（第六十四批）：上限此前只有参数可调，
真部署 dashboard 进程改不了；现 export_scan_limit 参数
默认 None=未给，逐级按参数 > env
AGENT_STACK_CONSOLE_EXPORT_SCAN_LIMIT > 默认
EXPORT_SCAN_LIMIT=100 解析，env 与 dependencies_env
同包读（overview 注入保 hermetic，未注入读 os.environ，
部署设 env 即生效）。来源随 exports.scan_limit_source
明说（param/env/default）；env 写错（非整数/<1）同
参数非法口径：导出计数 null + error 明说 env 名与原值，
scan_limit 写 null，不静默回默认冒充扫描过。参数给定时
env 不咨询（写错也不毒化）；env 空白视为未设。

handoff/通信账本面（第六十七批）是 schema v1 同版本加法
新增的第十五面：旧十四面 v1 overview 缺此面仍过
validate_overview（可选面口径），dashboard 缺席写未知。
两本账只读汇总——通信队列存量消息（方向分布按
sender_kind→recipient_kind 与发送→收件对、类型/状态/已读、
群发与完成类群发违规）与各 topic unit 的 handoff payload
（outcome 分布、from→to 方向、校验错误分类、双 ID 完成
信号与重复幂等键）。拒绝原因口径必须诚实（第六十八批真账本落地后两数并列）：
comm.denial_ledger 是拒绝真账（queue.send 矩阵拒绝时落
comm-denial-events.jsonl，与队列同根、轮转共用
ledger_rotation、正文只存指纹，AGENT_STACK_COMM_DENIAL_LEDGER
可关/改落点），count 是账上拒绝尝试数（落账失败的那次
不在账上、关闭期间的拒绝也不在，计数是下限）；comm.denied
仍是存量消息按当前矩阵（参数 policy 或 env
AGENT_STACK_COMM_FLOWS 同包读）复核的「按当前声明会被
拒」，与真账不是同一数、不相加不互相冒充；矩阵未启用
denied 写 null 明说，真账照常给。账本不存在 count 写 0
只表示账上没有（从未拒绝与账本从未启用读面分不开，
note 明说）；关闭/无从定位/读不出来 count 写 null。
denial_ledger.trend 是第六十九批趋势/激增判定（近 1 小时
对前 6 小时基线均值逐分类，锚点为账上最新行时间；
基线覆盖不全写 unknown 不冒充未激增，与 doctor 同账）。
handoff 拒绝原因来自
payload 现场校验（validate_payload 错误分类），同样是
存量形状复核不是历史事件。消息正文与 handoff summary
永不进投影（只给方向/类型/状态元数据）。扫描有界：
队列文件与 unit 数各封顶 limit、超限 truncated 明说
窗口口径；队列根不存在真零（从未用过），读不出来计数
null + error。handoff_queue_root 参数注入队列根保
hermetic，缺省 env AGENT_STACK_QUEUE 同包读、再缺省
queue.queue_root() 口径。
"""

from __future__ import annotations

import heapq
import json
import os
import stat as _stat
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as _FutureTimeout
from datetime import datetime
from pathlib import Path

from agent_stack.store.topic import TopicStore

__all__ = ["unit_topology", "pending_gates", "panel_summary",
           "triggers_view", "pending_tool_approvals", "a2a_delegations",
           "a2a_push_events", "guardrail_summary", "orca_tasks",
           "handoff_ledger",
           "dependencies_view", "gateway_view", "audit_ledger",
           "session_items_view", "doctor_history_view",
           "swarm_overview", "validate_overview",
           "overview_schema_compatibility",
           "diff_overviews", "render_overview_diff_text",
           "OVERVIEW_SCHEMA_VERSION",
           "OVERVIEW_DIFF_SCHEMA_VERSION"]

ORCA_QUERY_ENV = "AGENT_STACK_ORCA_CONSOLE_QUERY"
_TRUTHY = ("1", "on", "true", "yes")


def _parse_ts(text: str) -> datetime | None:
    try:
        return datetime.strptime(str(text)[:19], "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):  # noqa: swallow（坏时间戳=算不出等待，写 null 不猜）
        return None


# ── unit 树拓扑投影 ──────────────────────────────────────────────────

def unit_topology(store: TopicStore | None = None, name: str = "") -> dict:
    """单 topic 的 unit 树：流语法投影字符串 + 结构化节点/边。

    投影失败（id 含语法字符、根不唯一、成环）不抛给控制台：
    projection 写 None、why 写原因，结构化部分照常给——画不出
    一行字符串不等于整棵树不可见。check 带 check_topology
    结构校验（第六十六批：环/孤儿/重复边/多父/缺引用/父子不
    一致逐类明说），根口径同投影（唯一无 parent_id 者），
    校验只诊断不改调度裁决；无 unit 时 check 照常给（empty
    明说），不写 None 冒充查过没问题。
    """
    from agent_stack.flow import topology_projection as TP
    from agent_stack.store.quad import QuadStore

    store = store or TopicStore()
    try:
        topic = store.load(name)
    except KeyError:
        return {"ok": False, "why": "topic not found", "name": name}
    from agent_stack.flow.engine_router import QUAD_ENGINE
    if topic.engine_version != QUAD_ENGINE:
        return {"ok": False, "why": "topic is not a Quad workflow",
                "name": name}
    units = QuadStore(store, name).list()
    nodes = [{"unit_id": u.unit_id, "parent_id": u.parent_id or "",
              "phase": u.phase, "children_ids": list(u.children_ids),
              "depends_on": list(u.depends_on),
              "execution_mode": u.execution_mode,
              "control_state": u.control_state}
             for u in units]
    edges = [{"src": d, "dst": u.unit_id}
             for u in units for d in u.depends_on]
    phases: dict[str, int] = {}
    for u in units:
        phases[u.phase] = phases.get(u.phase, 0) + 1
    roots = [u.unit_id for u in units if not u.parent_id]
    projection, why = None, ""
    if units:
        try:
            projection = TP.project_tree(
                units, root_id=roots[0] if len(roots) == 1 else "")
        except TP.ProjectionError as exc:
            why = str(exc)
    else:
        why = "topic 尚无 unit 记录"
    check = TP.check_topology(
        units, root_id=roots[0] if len(roots) == 1 else "")
    return {"ok": True, "name": name, "projection": projection,
            "check": check,
            "projection_why": why, "root": roots[0] if len(roots) == 1
            else None, "roots": roots, "nodes": nodes, "edges": edges,
            "phases": phases, "unit_count": len(units),
            "source": "store/quad unit 记录 + flow.topology_projection"}


# ── pending decision gates ───────────────────────────────────────────

_GATE_STATUSES = ("pending", "resolved", "cancelled", "expired")
_GATES_SOURCE = "flow.decision_gate 账本（life 目录）"


def _gates_unavailable(exc: OSError) -> dict:
    """decision 账本读不出来：计数一律 None，不写 0 冒充没 gate。"""
    return {"count": None, "items": None, "overdue_count": None,
            "gate_count": None, "gate_counts": None,
            "expired_count": None, "expired_items": None,
            "expired_truncated": None,
            "segments": None, "archive_segments": None,
            "rotation": None,
            "error": f"{type(exc).__name__}: {exc}",
            "source": _GATES_SOURCE}


def pending_gates(*, life: Path | None = None,
                  now: datetime | None = None, limit: int = 50,
                  expired_limit: int = 10) -> dict:
    """待裁决 gate 清单 + 全状态计数/expired 墓碑/轮转段数。

    一次全量读（list_gates status=""，跨轮转保留段、同 id 最新段
    胜出）派生各面，不为 expired 再读一遍账本：count/items 仍是
    pending 子集（问题/选项/阻塞对象/等待时长，老的在前）；
    gate_counts 是去重后最新状态计数（词表外 status 计 unknown
    明示，这类 gate 既不阻塞也不在 pending 清单）；expired_items
    是轮转清理过期的墓碑行（新在前封顶 expired_limit，封顶明说
    expired_truncated），带 resolution 过期理由——过期解除阻塞
    不能在控制台静默消失。segments/archive_segments/rotation
    透传 list_gates 的轮转状态，计数只覆盖保留段（被清理段的
    终态行不覆盖，墓碑再被清理后 expired 计数随之减少）。

    等待时长 = now - created_at（秒）；created_at 坏或缺失写 None
    不写 0。账本不存在 = 真没有 gate，计数 0/段数 0（数过的
    结果）；账本段读不出来计数全写 None + error 明说，不冒充
    空账本（与 A2A push 面同口径）。
    """
    from agent_stack.flow import decision_gate as DG

    now = now or datetime.now()
    try:
        listed = DG.list_gates(status="", life=life, now=now)
    except OSError as exc:  # noqa: swallow（读不出来计数写 null 明示）
        return _gates_unavailable(exc)
    rows = listed["items"]
    gate_counts = {s: 0 for s in (*_GATE_STATUSES, "unknown")}
    for g in rows:
        status = str(g.get("status") or "pending")
        gate_counts[status if status in gate_counts else "unknown"] += 1
    expired_rows = [g for g in rows
                    if str(g.get("status") or "") == "expired"]
    expired_items = []
    for g in reversed(expired_rows):
        resolution = g.get("resolution") \
            if isinstance(g.get("resolution"), dict) else {}
        expired_items.append({
            "gate_id": g.get("gate_id", ""), "kind": g.get("kind", ""),
            "question": g.get("question", ""),
            "topic": g.get("topic", ""), "unit_id": g.get("unit_id", ""),
            "task_id": g.get("task_id", ""),
            "decider": g.get("decider", ""),
            "asked_by": g.get("asked_by", ""),
            "created_at": g.get("created_at", ""),
            "expired_at": str(resolution.get("at") or ""),
            "expired_note": str(resolution.get("note") or "")[:300],
            "thread_count": len(g.get("thread") or []),
        })
    items = []
    for g in rows:
        if str(g.get("status") or "pending") != "pending":
            continue
        created = _parse_ts(g.get("created_at") or "")
        items.append({
            "gate_id": g.get("gate_id", ""), "kind": g.get("kind", ""),
            "question": g.get("question", ""),
            "options": [{"id": o.get("id", ""), "label": o.get("label", "")}
                        for o in g.get("options") or []
                        if isinstance(o, dict)],
            "topic": g.get("topic", ""), "unit_id": g.get("unit_id", ""),
            "task_id": g.get("task_id", ""),
            "decider": g.get("decider", ""), "asked_by": g.get("asked_by", ""),
            "created_at": g.get("created_at", ""),
            "deadline": g.get("deadline", ""),
            "overdue": bool(g.get("overdue")),
            "wait_seconds": (max(0, int((now - created).total_seconds()))
                             if created else None),
            "thread_count": len(g.get("thread") or []),
        })
    # 老的在前；算不出等待的排最后（不冒充新/旧）。
    items.sort(key=lambda x: (x["wait_seconds"] is None,
                              -(x["wait_seconds"] or 0)))
    cap = max(1, int(expired_limit))
    return {"count": len(items), "items": items[:limit],
            "overdue_count": sum(1 for i in items if i["overdue"]),
            "gate_count": len(rows), "gate_counts": gate_counts,
            "expired_count": len(expired_items),
            "expired_items": expired_items[:cap],
            "expired_truncated": len(expired_items) > cap,
            "segments": listed.get("segments"),
            "archive_segments": listed.get("archive_segments"),
            "rotation": listed.get("rotation"),
            "error": "", "source": _GATES_SOURCE}


# ── checker 面板分歧率汇总 ───────────────────────────────────────────

_PANEL_WORDS = ("pass", "reject", "manual", "infra")
_PANEL_TOPOLOGIES = ("majority", "debate", "mixture")
_PANEL_SEVERITIES = ("blocker", "major", "minor")


def _panel_bucket(value, allowed: tuple) -> str:
    """账本词表归桶：词表外/缺失写 unknown，不猜、不丢。"""
    word = str(value or "").strip().lower()
    return word if word in allowed else "unknown"


def _panel_int(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _panel_accumulate_votes(votes, vote_words: dict, checkers: dict,
                            models: dict) -> tuple:
    bad_votes = vote_entries = empty_checker = 0
    if votes is not None and not isinstance(votes, list):
        bad_votes += 1
        votes = []
    for vote in votes or []:
        if not isinstance(vote, dict):
            bad_votes += 1
            continue
        vote_entries += 1
        vote_words[_panel_bucket(vote.get("word"), _PANEL_WORDS)] += 1
        cid = str(vote.get("checker_id") or "").strip()
        if cid:
            checkers[cid] = checkers.get(cid, 0) + 1
        else:
            empty_checker += 1
        model = str(vote.get("auditor_model") or "").strip()
        if model:
            models[model] = models.get(model, 0) + 1
    return bad_votes, vote_entries, empty_checker


def _panel_accumulate_defects(defects, severities: dict) -> tuple:
    bad_defects = defect_total = supporters_total = 0
    if defects is not None and not isinstance(defects, list):
        bad_defects += 1
        defects = []
    for defect in defects or []:
        if not isinstance(defect, dict):
            bad_defects += 1
            continue
        defect_total += 1
        severities[_panel_bucket(defect.get("severity"),
                                 _PANEL_SEVERITIES)] += 1
        sup = _panel_int(defect.get("supporters"))
        supporters_total += sup if sup is not None and sup > 0 else 0
    return bad_defects, defect_total, supporters_total


def _panel_accumulate_meta(meta, judge_words: dict, debate_skipped: dict,
                           first_rates: list) -> tuple:
    bad_meta = tie = tie_known = weighted = downgraded = 0
    judge_blocked = judge = 0
    if meta is not None and not isinstance(meta, dict):
        bad_meta += 1
        meta = None
    if isinstance(meta, dict):
        if isinstance(meta.get("tie"), bool):
            tie_known += 1
            tie += meta["tie"]
        weighted += meta.get("weighted") is True
        downgraded += meta.get("pass_downgraded_by_defects") is True
        judge_blocked += meta.get("judge_pass_blocked_by_defects") is True
        if "judge_word" in meta:
            judge += 1
            word = _panel_bucket(meta.get("judge_word"), _PANEL_WORDS)
            judge_words[word] = judge_words.get(word, 0) + 1
        skipped = meta.get("debate_skipped")
        if isinstance(skipped, str) and skipped.strip():
            key = skipped.strip()[:64]
            debate_skipped[key] = debate_skipped.get(key, 0) + 1
        first = meta.get("first_round")
        if isinstance(first, dict):
            fr = first.get("disagreement_rate")
            if isinstance(fr, (int, float)) and not isinstance(fr, bool):
                first_rates.append(float(fr))
    return bad_meta, tie, tie_known, weighted, downgraded, judge_blocked, judge


def _panel_ledger(panels: list) -> dict:
    """面板结果账本汇总（第六十六批）：投票分布/平票/辩论轮次。

    只汇总已落账的 panel dict（checker_panel.PanelVerdict.to_dict
    形状），不重判、不调模型。口径：
    - conclusion/topology/vote word 按词表归桶，词表外/缺失进
      unknown 桶明说，不丢行也不猜词；
    - votes 是账本原判条目（辩论两轮都在内），vote_words 数
      条目不是独立 checker 数，note 明说；
    - 平票只认 meta.tie 是 bool，meta 缺失/坏形状计 tie_unknown，
      不把没记当没平票；tie_rate 分母是 meta 可判样本，无样本
      写 None；
    - rounds 非正整数进 unknown 桶；multi_round 是 rounds>=2
      样本（辩论真跑了复判轮），debate_skipped/judge 只认
      meta 明记，judge 参与数以 judge_word 在场为准；
    - 缺陷按 severity 归桶，supporters 只汇总正整数；
    - checker/model 参与分布封顶 20 + other 明说截断，空 id
      不进分布另计。坏子字段逐项计数，不静默当零。
    """
    conclusions = {w: 0 for w in (*_PANEL_WORDS, "unknown")}
    topologies = {t: 0 for t in (*_PANEL_TOPOLOGIES, "unknown")}
    vote_words = {w: 0 for w in (*_PANEL_WORDS, "unknown")}
    rounds_dist: dict = {}
    severities = {s: 0 for s in (*_PANEL_SEVERITIES, "unknown")}
    judge_words: dict = {}
    debate_skipped: dict = {}
    checkers: dict = {}
    models: dict = {}
    tie = tie_known = multi_round = debate = 0
    judge = judge_blocked = downgraded = weighted = 0
    valid_total = infra_total = vote_entries = 0
    defect_total = supporters_total = 0
    bad_votes = bad_defects = bad_meta = empty_checker = 0
    confidences: list = []
    first_rates: list = []
    rounds_known: list = []
    for panel in panels:
        conclusions[_panel_bucket(panel.get("conclusion"),
                                  _PANEL_WORDS)] += 1
        topo = _panel_bucket(panel.get("topology"), _PANEL_TOPOLOGIES)
        topologies[topo] += 1
        debate += topo == "debate"
        rounds = _panel_int(panel.get("rounds"))
        if rounds is None or rounds < 1:
            rounds_dist["unknown"] = rounds_dist.get("unknown", 0) + 1
        else:
            key = str(rounds)
            rounds_dist[key] = rounds_dist.get(key, 0) + 1
            rounds_known.append(rounds)
            multi_round += rounds >= 2
        valid = _panel_int(panel.get("valid_votes"))
        infra = _panel_int(panel.get("infra_votes"))
        valid_total += valid if valid is not None and valid > 0 else 0
        infra_total += infra if infra is not None and infra > 0 else 0
        conf = panel.get("confidence")
        if isinstance(conf, (int, float)) and not isinstance(conf, bool):
            confidences.append(float(conf))
        bv, ve, ec = _panel_accumulate_votes(
            panel.get("votes"), vote_words, checkers, models)
        bad_votes += bv
        vote_entries += ve
        empty_checker += ec
        bd, dt, st = _panel_accumulate_defects(
            panel.get("defects"), severities)
        bad_defects += bd
        defect_total += dt
        supporters_total += st
        bm, t, tk, w, dg, jb, j = _panel_accumulate_meta(
            panel.get("meta"), judge_words, debate_skipped, first_rates)
        bad_meta += bm
        tie += t
        tie_known += tk
        weighted += w
        downgraded += dg
        judge_blocked += jb
        judge += j

    def capped(dist: dict) -> tuple:
        ranked = sorted(dist.items(), key=lambda kv: (-kv[1], kv[0]))
        top = dict(ranked[:20])
        other = sum(v for _, v in ranked[20:])
        return top, other, len(ranked) > 20

    checker_top, checker_other, checker_trunc = capped(checkers)
    model_top, model_other, model_trunc = capped(models)
    return {
        "conclusions": conclusions, "topologies": topologies,
        "vote_words": vote_words, "vote_entries": vote_entries,
        "valid_votes_total": valid_total,
        "infra_votes_total": infra_total,
        "tie_count": tie, "tie_known": tie_known,
        "tie_unknown": len(panels) - tie_known,
        "tie_rate": (round(tie / tie_known, 4) if tie_known else None),
        "rounds": rounds_dist,
        "avg_rounds": (round(sum(rounds_known) / len(rounds_known), 4)
                       if rounds_known else None),
        "max_rounds": (max(rounds_known) if rounds_known else None),
        "multi_round": multi_round, "debate_count": debate,
        "debate_skipped": debate_skipped,
        "first_round_samples": len(first_rates),
        "avg_first_round_disagreement": (
            round(sum(first_rates) / len(first_rates), 4)
            if first_rates else None),
        "judge_count": judge, "judge_words": judge_words,
        "judge_pass_blocked": judge_blocked,
        "pass_downgraded": downgraded, "weighted_count": weighted,
        "avg_confidence": (round(sum(confidences) / len(confidences), 4)
                           if confidences else None),
        "defect_total": defect_total, "defect_severities": severities,
        "supporters_total": supporters_total,
        "checkers": checker_top, "checkers_other": checker_other,
        "checkers_truncated": checker_trunc,
        "empty_checker_votes": empty_checker,
        "models": model_top, "models_other": model_other,
        "models_truncated": model_trunc,
        "bad_votes": bad_votes, "bad_defects": bad_defects,
        "bad_meta": bad_meta,
        "note": ("vote_words 数账本原判条目（辩论两轮都在内），"
                 "不是独立 checker 数；平票只认 meta.tie 明记，"
                 "未记计 tie_unknown；面板结论是证据不是交付许可"),
    }


def panel_summary(store: TopicStore | None = None, name: str = "",
                  *, limit: int = 800, recent: int = 10) -> dict:
    """从 topic 事件账本读面板分歧：样本数/均值/峰值/最近几条。

    面板默认关，没开过就没有 panel 事件——count 0、均值 None，
    这是"数过、没有"，不是读不到。坏 panel 字段（非 dict、
    分歧率非数）跳过并计数，不静默当 0 分歧。第六十六批同面
    带 ledger 账本汇总（投票分布/平票/辩论轮次，只读汇总
    已落账 panel dict，口径见 _panel_ledger）。
    """
    from agent_stack.apps import console as C

    store = store or TopicStore()
    rows, panels, bad = [], [], 0
    for e in C.events(store, name, limit=limit):
        panel = e.get("panel")
        if panel is None:
            continue
        if not isinstance(panel, dict):
            bad += 1
            continue
        rate = panel.get("disagreement_rate")
        if not isinstance(rate, (int, float)) or isinstance(rate, bool):
            bad += 1
            continue
        panels.append(panel)
        meta = panel.get("meta")
        rows.append({
            "topic": e.get("topic", ""), "event": e.get("event", ""),
            "ts": e.get("ts", ""), "outcome": e.get("outcome", ""),
            "disagreement_rate": float(rate),
            "topology": panel.get("topology", ""),
            "valid_votes": panel.get("valid_votes"),
            "infra_votes": panel.get("infra_votes"),
            "conclusion": panel.get("conclusion", ""),
            "rounds": panel.get("rounds"),
            "tie": (meta.get("tie") if isinstance(meta, dict)
                    and isinstance(meta.get("tie"), bool) else None),
        })
    rates = [r["disagreement_rate"] for r in rows]
    return {
        "count": len(rows), "bad_rows": bad,
        "avg_disagreement": (round(sum(rates) / len(rates), 4)
                             if rates else None),
        "max_disagreement": (max(rates) if rates else None),
        "unanimous": sum(1 for r in rates if r == 0.0),
        "ledger": _panel_ledger(panels),
        "recent": rows[-recent:],
        "source": "topic events.jsonl 的 panel 字段（review_loop 账本）",
    }


# ── 触发源清单与最近派发 ─────────────────────────────────────────────

def _event_switch(enabled: tuple, domain: tuple,
                  defaults: tuple) -> dict:
    """事件开关三列：开启集/未开启集/默认关集合（doctor 同口径）。

    默认关类型没开是明示事实不是缺席：default_off_events 列全集，
    与 disabled 交集即「默认关且未开启」，enabled 交集即部署有意
    开启的默认关类型。合法域/默认集取 triggers 常量单一事实源。
    """
    return {
        "enabled": list(enabled),
        "disabled": [ev for ev in domain if ev not in enabled],
        "default_off": [ev for ev in domain if ev not in defaults],
    }


def _trigger_source_row(c, TR, last_run: dict) -> dict:
    """单源投影行：基础字段 + 事件开关/slash 白名单面（第三十四批）。

    开关面只对对应平台源给值，其余源写 None（不适用，不冒充
    默认）：slack 面认 signature_scheme=slack，linear 同理，
    github 面只认 webhook+github（github_issue kind 只认 issues
    形状，声明非默认值配置期已拒）。slash 默认关：空白名单 =
    slack_slash_enabled False 明示未开启，不靠缺席猜。secret
    只报是否配置（secret_configured），环境变量名与值都不进投影。
    """
    scheme = c.signature_scheme
    slack = scheme == "slack"
    linear = scheme == "linear"
    github = c.kind == TR.WEBHOOK and scheme == "github"
    return {
        "name": c.name, "kind": c.kind, "enabled": c.enabled,
        "interval_minutes": c.interval_minutes, "cron": c.cron,
        "last_run_slot": last_run.get(c.name),
        "signature_scheme": scheme,
        "signature_scheme_label": scheme or "generic",
        "secret_configured": bool(c.secret_env),
        "slack_events": _event_switch(
            c.slack_events, TR.SLACK_EVENT_TYPES,
            TR.SLACK_EVENT_TYPES) if slack else None,
        "slack_slash_commands": list(c.slack_slash_commands)
        if slack else None,
        "slack_slash_enabled": bool(c.slack_slash_commands)
        if slack else None,
        "linear_events": _event_switch(
            c.linear_events, TR.LINEAR_EVENT_TYPES,
            TR.LINEAR_DEFAULT_EVENTS) if linear else None,
        "github_events": _event_switch(
            c.github_events, TR.GITHUB_EVENT_TYPES,
            TR.GITHUB_DEFAULT_EVENTS) if github else None,
    }


def triggers_view(store: TopicStore | None = None, *,
                  config_path: Path | str | None = None,
                  state_path: Path | str | None = None,
                  ledger_path: Path | str | None = None,
                  recent: int = 10) -> dict:
    """触发源清单（enabled 的，load_triggers 口径）+ 最近派发。

    每源带事件开关/slash 白名单面（第三十四批，doctor 同口径）：
    slack/linear/github 事件开启集/未开启集/默认关集合三列，
    默认关没开明示不靠缺席猜；slash 空白名单明示未开启（默认
    关）；不适用平台的源该面写 None。secret 只报是否配置。
    最近派发两个来源互相印证：泵状态的 last_run 时隙（schedule
    源）与 topic 来源标签 `submitted_by=trigger:<name>`（所有源
    派发建的 topic）。配置坏掉不抛给控制台：error 字段明说，
    清单写 None（读不到）而不是空表冒充没配置。

    ledger 子面是受理账本计数（第三十四批）：受理/过滤/拒绝
    三态与逐源计数、最近几行（落账已脱敏不含正文）；账本
    关闭（AGENT_STACK_TRIGGER_LEDGER=off）或读不出来时计数
    null 明示，不写 0 冒充没 dispatch 过。配置坏掉时账本
    计数照常给——历史流水不因当前配置坏了就不可见。
    """
    from agent_stack.gateways.external import trigger_ledger as TLEDGER
    from agent_stack.gateways.external import trigger_pump as PUMP
    from agent_stack.gateways.external import triggers as TR

    store = store or TopicStore()
    try:
        configs = TR.load_triggers(config_path)
        error = ""
    except TR.TriggerError as exc:
        configs, error = None, str(exc)
    spath = Path(state_path) if state_path else PUMP._state_path()
    last_run: dict = {}
    try:
        state = json.loads(spath.read_text(encoding="utf-8"))
        if isinstance(state, dict) and isinstance(state.get("last_run"), dict):
            last_run = state["last_run"]
    except (OSError, ValueError):  # noqa: swallow（无泵状态=从未泵过，last_run 空是事实）
        last_run = {}
    sources = None
    if configs is not None:
        sources = [_trigger_source_row(c, TR, last_run) for c in configs]
    dispatched = []
    for t in store.list():
        by = str(getattr(t.tag, "submitted_by", "") or "")
        if by.startswith("trigger:"):
            dispatched.append({
                "trigger": by[len("trigger:"):], "topic": t.name,
                "phase": t.phase, "created_at": t.created_at,
                "goal": str(t.goal or "")[:120],
            })
    dispatched.sort(key=lambda x: str(x["created_at"] or ""))
    return {"sources": sources, "error": error,
            "recent_dispatched": dispatched[-recent:],
            "dispatched_total": len(dispatched),
            "ledger": TLEDGER.ledger_summary(path=ledger_path,
                                             recent=recent),
            "source": "config/triggers.json + 泵状态 + topic 来源标签"
                      " + 受理账本"}


# ── pending tool-approval gates 单列 ─────────────────────────────────

def _is_tool_approval(g: dict) -> bool:
    """tool-approval gate 的账本指纹（gate_for_tool_approval 写入）：
    external.source 为主判据，asked_by/dedupe_key 前缀兜底旧行。"""
    ext = g.get("external") if isinstance(g.get("external"), dict) else {}
    return (ext.get("source") == "tool_approval"
            or str(g.get("asked_by") or "").startswith("tool-approval:")
            or str(g.get("dedupe_key") or "").startswith("tool-approval:"))


def pending_tool_approvals(*, life: Path | None = None,
                           now: datetime | None = None,
                           limit: int = 50) -> dict:
    """待审批的工具调用单列：工具/类别/参数摘要/等待时长，老的在前。

    pending_gates 是全部待裁决（含 question/blocker/orca 权限），
    这里只挑工具执行前审批——它挡的是正在等裁决的 agent 会话，
    控制台要能一眼看到「哪个工具、什么参数、在等谁批」。
    参数摘要建 gate 时已脱敏（tool_approval 口径），原样透传。
    与 pending_gates 同一本账：段读不出来计数全写 None + error
    明说，不抛给控制台、也不写 0 冒充没待审批。
    """
    from agent_stack.flow import decision_gate as DG

    now = now or datetime.now()
    try:
        rows = DG.list_gates(status="pending", life=life, now=now)["items"]
    except OSError as exc:  # noqa: swallow（读不出来计数写 null 明示）
        return {"count": None, "items": None, "overdue_count": None,
                "by_category": None, "by_tool": None,
                "error": f"{type(exc).__name__}: {exc}",
                "source": "flow.decision_gate 账本 tool_approval 子集"}
    items = []
    for g in rows:
        if not _is_tool_approval(g):
            continue
        ext = g.get("external") if isinstance(g.get("external"), dict) else {}
        asked_by = str(g.get("asked_by") or "")
        created = _parse_ts(g.get("created_at") or "")
        items.append({
            "gate_id": g.get("gate_id", ""),
            "tool": str(ext.get("tool") or ""),
            "category": str(ext.get("category") or ""),
            "arguments_summary": str(ext.get("arguments_summary") or ""),
            "role": (asked_by[len("tool-approval:"):]
                     if asked_by.startswith("tool-approval:") else ""),
            "topic": g.get("topic", ""), "unit_id": g.get("unit_id", ""),
            "decider": g.get("decider", ""),
            "created_at": g.get("created_at", ""),
            "deadline": g.get("deadline", ""),
            "overdue": bool(g.get("overdue")),
            "escalated_at": g.get("escalated_at", ""),
            "wait_seconds": (max(0, int((now - created).total_seconds()))
                             if created else None),
        })
    items.sort(key=lambda x: (x["wait_seconds"] is None,
                              -(x["wait_seconds"] or 0)))
    by_category: dict[str, int] = {}
    by_tool: dict[str, int] = {}
    for i in items:
        by_category[i["category"] or "(未知)"] = \
            by_category.get(i["category"] or "(未知)", 0) + 1
        by_tool[i["tool"] or "(未知)"] = \
            by_tool.get(i["tool"] or "(未知)", 0) + 1
    return {"count": len(items), "items": items[:limit],
            "overdue_count": sum(1 for i in items if i["overdue"]),
            "by_category": by_category, "by_tool": by_tool, "error": "",
            "source": "flow.decision_gate 账本 tool_approval 子集"}


# ── A2A 委派记录汇总 ─────────────────────────────────────────────────

_A2A_EVENTS = ("unit.a2a_delegate.started",
               "unit.a2a_delegate.completed",
               "unit.a2a_delegate.failed",
               "unit.a2a_delegate.config_error")


def a2a_delegations(store: TopicStore | None = None, name: str = "",
                    *, limit: int = 800, recent: int = 10) -> dict:
    """A2A 远端委派记录：started/completed/failed/config_error 计数、
    按 delegate 分组、最近几条终态。

    来源是 quad_runner 写进 topic 事件账本的 unit.a2a_delegate.*
    （ledger_row 形状）。没开过委派就没有这类事件——count 0、
    成功率 None（数过、没有），不写 0%。started 无终态的差额
    单列 in_flight_or_lost：可能是正在跑，也可能是进程死在半路，
    账本分不出来，不冒充任何一种。
    """
    from agent_stack.apps import console as C

    store = store or TopicStore()
    counts = {"started": 0, "completed": 0, "failed": 0,
              "config_error": 0}
    by_delegate: dict[str, dict] = {}
    rows = []
    for e in C.events(store, name, limit=limit):
        ev = str(e.get("event") or "")
        if ev not in _A2A_EVENTS:
            continue
        phase = ev.rsplit(".", 1)[-1]
        counts[phase] += 1
        delegate = str(e.get("delegate") or "")
        if delegate:
            d = by_delegate.setdefault(
                delegate, {"started": 0, "completed": 0, "failed": 0})
            if phase in d:
                d[phase] += 1
        if phase == "started":
            continue
        rows.append({
            "topic": e.get("topic", ""), "ts": e.get("ts", ""),
            "phase": phase, "delegate": delegate,
            "card_name": e.get("card_name", ""),
            "skill": e.get("skill", ""), "task_id": e.get("task_id", ""),
            "state": e.get("state", ""), "ok": e.get("ok"),
            "error_kind": e.get("error_kind", ""),
            "why": str(e.get("why") or "")[:200],
            "polls": e.get("polls"), "text_chars": e.get("text_chars"),
            "on_failure": e.get("on_failure", ""),
        })
    terminal = counts["completed"] + counts["failed"]
    return {
        **counts,
        "count": sum(counts.values()),
        "success_rate": (round(counts["completed"] / terminal, 4)
                         if terminal else None),
        "in_flight_or_lost": max(0, counts["started"] - terminal),
        "by_delegate": by_delegate,
        "recent": rows[-recent:],
        "source": "topic events.jsonl 的 unit.a2a_delegate.* 事件",
    }


# ── A2A push 回调事件面 ──────────────────────────────────────────────

def a2a_push_events(*, path: Path | str | None = None, recent: int = 10,
                    scan_limit: int = 2000, max_tasks: int = 50) -> dict:
    """A2A push 回调账本投影：最近事件/按 task 分组/终态计数。

    只读扫账本尾部 scan_limit 行（truncated 明说窗口外还有），
    计数都是窗口内真数过的。账本不存在 = 从未收到回调，count 0
    是事实；账本读不出来写 error + count None，不冒充空账本。
    坏行计数 bad_rows 不静默。by_task 按最近活动降序封顶
    max_tasks，task_count 是窗口内全部 task 数，封顶明说
    by_task_truncated。terminal 按每 task 最新一条是否 final
    判（final 后续跑的 task 不算终态，与轮询互斥提示同口径）；
    terminal_counts 是 final 事件按 state 的计数。
    文本落账时已脱敏，这里只给预览截断不整包透传。
    """
    from agent_stack.gateways.external import a2a_push as PUSH

    try:
        scan = PUSH.scan_push_ledger(path=path, scan_limit=scan_limit)
    except OSError as exc:  # noqa: swallow（读不出来计数写 null 明示）
        return {"count": None, "error": f"{type(exc).__name__}: {exc}",
                "recent": None, "by_task": None, "task_count": None,
                "terminal_counts": None, "terminal_tasks": None,
                "segments": None, "archive_segments": None,
                "rotation": None,
                "source": "a2a-push-events.jsonl 回调账本"}
    rows = scan["rows"]
    by_kind: dict[str, int] = {}
    by_state: dict[str, int] = {}
    terminal_counts: dict[str, int] = {}
    tasks: dict[str, dict] = {}
    for idx, r in enumerate(rows):
        kind = str(r.get("kind") or "(未知)")
        state = str(r.get("state") or "")
        by_kind[kind] = by_kind.get(kind, 0) + 1
        if state:
            by_state[state] = by_state.get(state, 0) + 1
        if r.get("final") is True:
            key = state or "(无 state)"
            terminal_counts[key] = terminal_counts.get(key, 0) + 1
        task_id = str(r.get("task_id") or "")
        t = tasks.setdefault(task_id, {
            "task_id": task_id, "events": 0, "final_events": 0,
            "kinds": {}, "states": {}, "context_id": "",
            "latest_kind": "", "latest_state": "", "latest_at": "",
            "terminal": False, "_last_idx": idx})
        t["events"] += 1
        t["final_events"] += 1 if r.get("final") is True else 0
        t["kinds"][kind] = t["kinds"].get(kind, 0) + 1
        if state:
            t["states"][state] = t["states"].get(state, 0) + 1
        if r.get("context_id"):
            t["context_id"] = str(r["context_id"])
        t["latest_kind"] = kind
        t["latest_state"] = state
        t["latest_at"] = str(r.get("received_at") or "")
        t["terminal"] = r.get("final") is True
        t["_last_idx"] = idx
    ordered = sorted(tasks.values(), key=lambda t: -t["_last_idx"])
    by_task = {}
    for t in ordered[:max(1, int(max_tasks))]:
        by_task[t["task_id"]] = {k: v for k, v in t.items()
                                 if not k.startswith("_")}
    recent_rows = [{
        "event_id": str(r.get("event_id") or ""),
        "received_at": str(r.get("received_at") or ""),
        "kind": str(r.get("kind") or ""), "task_id": str(r.get("task_id")),
        "context_id": str(r.get("context_id") or ""),
        "state": str(r.get("state") or ""),
        "final": r.get("final") is True,
        "artifact_id": str(r.get("artifact_id") or ""),
        "text_chars": len(str(r.get("text") or "")),
        "text_preview": str(r.get("text") or "")[:200],
    } for r in rows[-max(1, int(recent)):]]
    return {
        "count": len(rows), "bad_rows": scan["bad_rows"],
        "ledger_exists": scan["exists"],
        # total_lines 是轮转保留段内总行数（被清理段不覆盖），
        # 段数/轮转配置随投影给出，计数覆盖范围明说。
        "total_lines": scan["total_lines"],
        "segments": scan["segments"],
        "archive_segments": scan["archive_segments"],
        "rotation": scan["rotation"],
        "truncated": scan["truncated"], "error": "",
        "by_kind": by_kind, "by_state": by_state,
        "terminal_counts": terminal_counts,
        "terminal_total": sum(terminal_counts.values()),
        "task_count": len(tasks),
        "terminal_tasks": sum(1 for t in tasks.values() if t["terminal"]),
        "by_task": by_task,
        "by_task_truncated": len(tasks) > len(by_task),
        "recent": recent_rows,
        "latest_at": (str(rows[-1].get("received_at") or "")
                      if rows else None),
        "source": "a2a-push-events.jsonl 回调账本"
                  "（gateways.external.a2a_push）",
    }


# ── guardrail 预筛命中统计 ───────────────────────────────────────────

_GUARDRAIL_KINDS = ("input_prescreen", "output_tripwire",
                    "replay_prescreen")
_GUARDRAIL_CATEGORIES = ("prompt_injection", "secret_leak",
                         "guardrail_error", "unknown")
_ADJUDICATION_ALIASES = {
    "false_positive": "false_positive",
    "false-positive": "false_positive",
    "fp": "false_positive",
    "误报": "false_positive",
    "confirmed": "confirmed",
    "true_positive": "confirmed",
    "true-positive": "confirmed",
    "tp": "confirmed",
    "确认命中": "confirmed",
    "真阳性": "confirmed",
}


def _guardrail_label(value, limit: int = 160) -> str:
    """账本标签脱敏截断：理由可能带护栏故障异常文本，不原样外发。"""
    from agent_stack.ports.obslog import redact

    return redact(str(value or "").strip())[:limit]


def _reason_list(raw) -> list[str]:
    """兼容旧调用的理由列表口径（只认字符串/字符串列表）。"""
    items, _bad, _shape = _guardrail_reason_items(raw)
    return items


def _guardrail_reason_items(raw) -> tuple[list[str], int, bool]:
    """解析理由字段：返回 (理由, 坏条目数, 整字段形状坏)。

    生产者写 list[str]（session.py）；单字符串按一条认。dict/int
    等形状不 str() 成假理由，计 bad_shape 明说。
    """
    if raw is None:
        return [], 0, False
    if isinstance(raw, str):
        item = _guardrail_label(raw)
        return ([item] if item else []), (0 if item else 1), False
    if not isinstance(raw, list):
        return [], 0, True
    items, bad = [], 0
    for value in raw:
        if isinstance(value, str) and value.strip():
            items.append(_guardrail_label(value))
        else:
            bad += 1
    return items, bad, False


def _guardrail_name(reason: str, kind: str) -> str:
    """理由 ``name: reason`` 拆护栏名；无前缀不编造（回放面生产者
    固定是 prompt-injection 预筛，名字可认）。"""
    head, sep, _tail = str(reason or "").partition(":")
    head = head.strip()
    if sep and head and len(head) <= 64 and all(
            c.isalnum() or c in "_.-" for c in head):
        return head
    return "prompt-injection" if kind == "replay_prescreen" else "unknown"


def _guardrail_category(name: str, reason: str, kind: str) -> str:
    if "护栏故障" in reason or "guardrail_error" in reason:
        return "guardrail_error"
    if name == "secret-leak" or "密钥形状" in reason:
        return "secret_leak"
    if name == "prompt-injection" or kind in (
            "input_prescreen", "replay_prescreen"):
        return "prompt_injection"
    return "unknown"


def _guardrail_capped(dist: dict, limit: int = 20) -> tuple[dict, int, bool]:
    ranked = sorted(dist.items(), key=lambda kv: (-kv[1], kv[0]))
    return (dict(ranked[:limit]),
            sum(v for _k, v in ranked[limit:]),
            len(ranked) > limit)


def _adjudication_word(value) -> str | None:
    """显式裁决词归一：只认 false_positive/confirmed 词表。

    bool 口径：True=已裁决误报，False=已裁决非误报（confirmed）。
    词表外返回 "unknown"（计入已裁决但不进误报/确认任一桶）。
    """
    if isinstance(value, bool):
        return "false_positive" if value else "confirmed"
    if isinstance(value, dict):
        for key in ("verdict", "status", "result"):
            if key in value:
                return _adjudication_word(value[key])
        return None
    if isinstance(value, str) and value.strip():
        return _ADJUDICATION_ALIASES.get(
            value.strip().lower(), "unknown")
    return None


def _guardrail_adjudication(meta: dict, hit_kinds: list[str],
                            ) -> tuple[dict, int, int]:
    """读显式误报裁决标记（只读口径，第六十七批）。

    现有生产者不写裁决标记——命中不等于误报、也没人裁决过，
    本面绝不把未标记推断成误报或真阳性。只认转录 meta 里
    显式留下的标记（人工/外部复核回写时用）：
    ``guardrail_adjudication`` / ``guardrail_review`` 可为全局词、
    {verdict|status|result}，或按 kind 分键的 dict；
    ``guardrail_false_positive`` 可为 bool 或按 kind 分键 bool。
    按 kind 标记优先于全局标记。返回 (kind->裁决词, 坏形状数,
    孤儿标记数)；孤儿 = 标记指向本条没有的命中 kind（或无命中
    却有全局标记），不进裁决分母。
    """
    per_kind: dict[str, str] = {}
    global_word: str | None = None
    bad = 0
    present = False
    for field in ("guardrail_adjudication", "guardrail_review",
                  "guardrail_false_positive"):
        if field not in meta:
            continue
        present = True
        raw = meta[field]
        if isinstance(raw, dict) and any(
                k in raw for k in _GUARDRAIL_KINDS):
            for kind in _GUARDRAIL_KINDS:
                if kind not in raw:
                    continue
                word = _adjudication_word(raw[kind])
                if word is None:
                    bad += 1
                elif kind not in per_kind:
                    per_kind[kind] = word
            continue
        word = _adjudication_word(raw)
        if word is None:
            bad += 1
        elif global_word is None:
            global_word = word
    if not present:
        return {}, 0, 0
    out: dict[str, str] = {}
    orphan = 0
    for kind, word in per_kind.items():
        if kind in hit_kinds:
            out[kind] = word
        else:
            orphan += 1
    if global_word is not None:
        applied = False
        for kind in hit_kinds:
            if kind not in out:
                out[kind] = global_word
                applied = True
        if not applied and not hit_kinds:
            orphan += 1
    return out, bad, orphan


def _guardrail_parse_replay(replay, kind_ledger: dict, state: dict):
    """解析一条 session_items_guardrail 记录并更新回放统计。"""
    if not isinstance(replay, dict):
        state["replay_bad_shapes"] += 1
        return None
    state["replay_checked"] += 1
    tripped = replay.get("tripped")
    markers_raw = replay.get("markers")
    markers = None
    marker_labels: list[str] = []
    if isinstance(markers_raw, bool):
        state["replay_bad_shapes"] += 1
    elif isinstance(markers_raw, int):
        if markers_raw >= 0:
            markers = markers_raw
        else:
            state["replay_bad_shapes"] += 1
    elif isinstance(markers_raw, list):
        marker_labels, bad_items, _shape = _guardrail_reason_items(markers_raw)
        kind_ledger["replay_prescreen"]["bad_reason_items"] += bad_items
        markers = len(marker_labels)
    elif markers_raw is not None:
        state["replay_bad_shapes"] += 1
    if markers is None:
        state["markers_unknown"] += 1
        state["markers_dist"]["unknown"] += 1
    else:
        state["markers_known"] += 1
        state["markers_total"] += markers
        bucket = str(markers) if markers < 3 else "3+"
        state["markers_dist"][bucket] += 1
    error_raw = replay.get("error")
    has_error = False
    if error_raw:
        if isinstance(error_raw, str):
            has_error = True
            state["replay_errors"] += 1
            etype = _guardrail_label(error_raw.split(":", 1)[0], 64) \
                or "unknown"
            state["replay_error_types"][etype] = \
                state["replay_error_types"].get(etype, 0) + 1
        else:
            state["replay_bad_shapes"] += 1
    if not isinstance(tripped, bool):
        state["replay_bad_shapes"] += 1
        return None
    if tripped:
        if markers is not None:
            state["markers_tripped_known"] += 1
            state["markers_tripped_total"] += markers
            if markers == 0:
                state["tripped_without_markers"] += 1
        reasons = marker_labels or [
            "prompt-injection: markers="
            + (str(markers) if markers is not None else "unknown")]
        return ("replay_prescreen", reasons, markers)
    if not has_error:
        state["replay_clean"] += 1
    if markers:
        state["clean_with_markers"] += 1
    return None


def _guardrail_scan_entry(entry, key: str, position: int, kind_ledger: dict,
                          replay_state: dict, adj_latest: dict, GA) -> dict:
    """解析单条转录的护栏命中与裁决（纯计数 helper，不改外层累计器）。"""
    meta = entry.get("meta")
    if meta is None:
        meta = {}
    if not isinstance(meta, dict):
        return {"bad": 1}
    found: list[tuple[str, list[str], int | None]] = []
    for kind, field in (("input_prescreen", "input_prescreen"),
                        ("output_tripwire", "guardrail_tripped")):
        if field not in meta:
            continue
        kind_ledger[kind]["present_entries"] += 1
        reasons, bad_items, bad_shape = _guardrail_reason_items(meta.get(field))
        kind_ledger[kind]["bad_reason_items"] += bad_items
        if bad_shape:
            kind_ledger[kind]["bad_shapes"] += 1
        if reasons:
            found.append((kind, reasons, None))
    replay = meta.get("session_items_guardrail")
    if replay is not None:
        kind_ledger["replay_prescreen"]["present_entries"] += 1
        replay_found = _guardrail_parse_replay(
            replay, kind_ledger, replay_state)
        if replay_found is not None:
            found.append(replay_found)
    hit_kinds = [kind for kind, _r, _m in found]
    verdicts, adj_bad, adj_orphan = _guardrail_adjudication(meta, hit_kinds)
    meta_events = len(verdicts)
    ledger_events = 0
    applied_target = None
    # 旁路账本最新裁决覆盖 meta 标记（后来的显式裁决）；指纹对不上
    # 不应用，目标不在窗口/已漂移的行在 topic 收口计 unapplied 明说。
    if hit_kinds and adj_latest:
        target = (key, position, GA.entry_fingerprint(entry))
        for kind, (word, _row) in adj_latest.get(target, {}).items():
            if kind in hit_kinds:
                # 来源计数：账本应用的 kind 事件数，覆盖 meta 时与
                # meta_marked 重叠
                ledger_events += 1
                verdicts[kind] = word
                applied_target = target
            else:
                adj_orphan += 1
    return {"bad": 0, "found": found, "hit_kinds": hit_kinds,
            "verdicts": verdicts, "meta_events": meta_events,
            "adj_bad": adj_bad,
            "adj_orphan": adj_orphan, "ledger_events": ledger_events,
            "applied_target": applied_target}


def _guardrail_replay_payload(replay_state: dict, replay_hits: int) -> dict:
    checked = replay_state["replay_checked"]
    return {
        "checked_entries": checked,
        "tripped_entries": replay_hits,
        "clean_entries": replay_state["replay_clean"],
        "error_entries": replay_state["replay_errors"],
        "bad_shapes": replay_state["replay_bad_shapes"],
        "trip_rate": (round(replay_hits / checked, 4) if checked else None),
        "markers_total": replay_state["markers_total"],
        "markers_known_entries": replay_state["markers_known"],
        "markers_unknown_entries": replay_state["markers_unknown"],
        "markers_distribution": replay_state["markers_dist"],
        "avg_markers_per_checked": (
            round(replay_state["markers_total"] / replay_state["markers_known"], 4)
            if replay_state["markers_known"] else None),
        "avg_markers_per_tripped": (
            round(replay_state["markers_tripped_total"]
                  / replay_state["markers_tripped_known"], 4)
            if replay_state["markers_tripped_known"] else None),
        "tripped_without_markers": replay_state["tripped_without_markers"],
        "clean_with_markers": replay_state["clean_with_markers"],
        "error_types": replay_state["replay_error_types"],
    }


def _guardrail_adjudication_payload(acc: dict, total_hits: int) -> dict:
    adjudicated = acc["adjudicated"]
    marked_fp = acc["marked_fp"]
    return {
        "adjudicated_events": adjudicated,
        "adjudicated_entries": acc["adjudication_entries"],
        "marked_false_positive_events": marked_fp,
        "confirmed_events": acc["confirmed"],
        "unknown_verdict_events": acc["unknown_verdict"],
        "unadjudicated_events": total_hits - adjudicated,
        "false_positive_rate": (
            round(marked_fp / adjudicated, 4) if adjudicated else None),
        "marked_false_positive_share_of_hits": (
            round(marked_fp / total_hits, 4) if total_hits else None),
        "bad_shapes": acc["adjudication_bad"],
        "orphan_markers": acc["adjudication_orphan"],
        "meta_marked_events": acc["adj_meta_events"],
        "ledger_events": acc["adj_ledger_events"],
        "ledger_rows": acc["adj_ledger_rows"],
        "ledger_bad_rows": acc["adj_ledger_bad"],
        "ledger_applied_targets": acc["adj_ledger_applied"],
        "ledger_unapplied_targets": acc["adj_ledger_unapplied"],
        "note": ("误报只认显式裁决：转录 meta 标记"
                 "（guardrail_adjudication/guardrail_review/"
                 "guardrail_false_positive）或旁路裁决账本"
                 "（guardrail-adjudications.jsonl，第六十八批"
                 "回写面，最新行覆盖 meta 标记、指纹对不上"
                 "不应用计 unapplied）；未标记命中不推断误报"
                 "或真阳性，无裁决样本时 false_positive_rate "
                 "写 None"),
    }


def _guardrail_window_payload(names: list, topics_with_transcripts: int,
                              keys_scanned: int, per_key_limit: int,
                              truncated_keys: int,
                              omitted_entries: int) -> dict:
    return {
        "topics_scanned": len(names),
        "topics_with_transcripts": topics_with_transcripts,
        "keys_scanned": keys_scanned,
        "per_key_limit": per_key_limit,
        "truncated_keys": truncated_keys,
        "omitted_entries": omitted_entries,
        "truncated": truncated_keys > 0,
    }


def _guardrail_new_acc() -> dict:
    return {
        "scanned": 0, "bad": 0,
        "hits": {kind: 0 for kind in _GUARDRAIL_KINDS},
        "by_reason": {}, "by_role": {}, "rows": [],
        "entries_with_hits": 0,
        "combinations": {}, "by_guardrail": {},
        "by_category": {c: 0 for c in _GUARDRAIL_CATEGORIES},
        "by_driver": {}, "by_topic": {},
        "kind_ledger": {kind: {
            "hits": 0, "reasons": 0, "present_entries": 0,
            "checked_entries": None, "clean_entries": None,
            "errors": 0, "bad_shapes": 0, "bad_reason_items": 0,
        } for kind in _GUARDRAIL_KINDS},
        "replay_state": {
            "replay_checked": 0, "replay_clean": 0, "replay_errors": 0,
            "replay_bad_shapes": 0, "markers_total": 0, "markers_known": 0,
            "markers_unknown": 0,
            "markers_dist": {"0": 0, "1": 0, "2": 0, "3+": 0, "unknown": 0},
            "markers_tripped_known": 0, "markers_tripped_total": 0,
            "tripped_without_markers": 0, "clean_with_markers": 0,
            "replay_error_types": {},
        },
        "adjudicated": 0, "marked_fp": 0, "confirmed": 0,
        "unknown_verdict": 0, "adjudication_bad": 0,
        "adjudication_orphan": 0, "adjudication_entries": 0,
        "adj_ledger_rows": 0, "adj_ledger_bad": 0, "adj_ledger_applied": 0,
        "adj_meta_events": 0, "adj_ledger_events": 0,
        "adj_ledger_unapplied": 0,
        "topics_with_transcripts": 0, "keys_scanned": 0,
        "truncated_keys": 0, "omitted_entries": 0,
    }


def _guardrail_apply_entry(entry: dict, topic: str, key: str, result: dict,
                           acc: dict, adj_applied_targets: set) -> None:
    acc["scanned"] += 1
    kind_ledger = acc["kind_ledger"]
    found = result["found"]
    hit_kinds = result["hit_kinds"]
    verdicts = result["verdicts"]
    acc["adjudication_bad"] += result["adj_bad"]
    acc["adjudication_orphan"] += result["adj_orphan"]
    acc["adj_meta_events"] += result["meta_events"]
    acc["adj_ledger_events"] += result["ledger_events"]
    if result["applied_target"] is not None:
        adj_applied_targets.add(result["applied_target"])
    if verdicts:
        acc["adjudication_entries"] += 1
        for word in verdicts.values():
            acc["adjudicated"] += 1
            if word == "false_positive":
                acc["marked_fp"] += 1
            elif word == "confirmed":
                acc["confirmed"] += 1
            else:
                acc["unknown_verdict"] += 1
    if found:
        acc["entries_with_hits"] += 1
        combo = "+".join(
            k for k in _GUARDRAIL_KINDS if k in hit_kinds)
        acc["combinations"][combo] = acc["combinations"].get(combo, 0) + 1
    role = _guardrail_label(entry.get("role"), 80) or "(未知)"
    driver = _guardrail_label(entry.get("driver"), 80) or "(未知)"
    for kind, reasons, markers in found:
        acc["hits"][kind] += 1
        kind_ledger[kind]["hits"] += 1
        kind_ledger[kind]["reasons"] += len(reasons)
        acc["by_role"][role] = acc["by_role"].get(role, 0) + 1
        acc["by_driver"][driver] = acc["by_driver"].get(driver, 0) + 1
        acc["by_topic"][topic] = acc["by_topic"].get(topic, 0) + 1
        names_here = []
        cats_here = []
        for r in reasons:
            acc["by_reason"][r] = acc["by_reason"].get(r, 0) + 1
            gname = _guardrail_name(r, kind)
            category = _guardrail_category(gname, r, kind)
            acc["by_guardrail"][gname] = \
                acc["by_guardrail"].get(gname, 0) + 1
            acc["by_category"][category] += 1
            if category == "guardrail_error":
                kind_ledger[kind]["errors"] += 1
            if gname not in names_here:
                names_here.append(gname)
            if category not in cats_here:
                cats_here.append(category)
        acc["rows"].append({
            "topic": topic, "key": key,
            "at": entry.get("at", ""), "role": role,
            "driver": driver,
            "kind": kind, "reasons": reasons,
            "guardrails": names_here,
            "categories": cats_here,
            "markers": markers,
            "adjudication": verdicts.get(kind),
        })


def _guardrail_scan_slot(store, topic: str, slot: dict, per_key_limit: int,
                         acc: dict, adj_latest: dict, GA,
                         adj_applied_targets: set) -> None:
    from agent_stack.store import transcripts as TR
    acc["keys_scanned"] += 1
    slot_entries = slot.get("entries")
    if isinstance(slot_entries, int) \
            and slot_entries > per_key_limit:
        acc["truncated_keys"] += 1
        acc["omitted_entries"] += slot_entries - per_key_limit
    key = str(slot.get("key") or "")
    rows_in = TR.entries(store.root, topic, key,
                         limit=per_key_limit)
    # _rows 把 serde 坏行跳过并记在 corrupt_count（每次调用
    # 重置），紧跟读一次才是这个文件的坏行数。
    acc["bad"] += int(getattr(TR, "corrupt_count", 0) or 0)
    index_offset = (slot_entries - len(rows_in)
                    if isinstance(slot_entries, int) else 0)
    for pos, entry in enumerate(rows_in):
        result = _guardrail_scan_entry(
            entry, key, index_offset + pos, acc["kind_ledger"],
            acc["replay_state"], adj_latest, GA)
        if result["bad"]:
            acc["bad"] += 1
            continue
        _guardrail_apply_entry(entry, topic, key, result, acc,
                               adj_applied_targets)


def _guardrail_scan_topic(store, topic: str, per_key_limit: int,
                          acc: dict, GA) -> None:
    from agent_stack.store import transcripts as TR
    adj_rows, adj_bad_rows = GA.read_adjudications(store.root, topic)
    adj_latest = GA.latest_verdicts(adj_rows)
    acc["adj_ledger_rows"] += len(adj_rows)
    acc["adj_ledger_bad"] += adj_bad_rows
    adj_applied_targets: set = set()
    slots = TR.keys(store.root, topic)
    if slots:
        acc["topics_with_transcripts"] += 1
    for slot in slots:
        _guardrail_scan_slot(store, topic, slot, per_key_limit, acc,
                             adj_latest, GA, adj_applied_targets)
    acc["adj_ledger_applied"] += len(adj_applied_targets)
    acc["adj_ledger_unapplied"] += (
        len(adj_latest) - len(adj_applied_targets))


def _guardrail_build_ledger(acc: dict, names: list,
                            per_key_limit: int) -> dict:
    hits = acc["hits"]
    scanned = acc["scanned"]
    kind_ledger = acc["kind_ledger"]
    replay_state = acc["replay_state"]
    total_hits = sum(hits.values())
    replay_ledger = kind_ledger["replay_prescreen"]
    replay_ledger["checked_entries"] = replay_state["replay_checked"]
    replay_ledger["clean_entries"] = replay_state["replay_clean"]
    replay_ledger["errors"] = replay_state["replay_errors"]
    replay_ledger["bad_shapes"] = replay_state["replay_bad_shapes"]
    for kind in _GUARDRAIL_KINDS:
        entry_ledger = kind_ledger[kind]
        entry_ledger["hit_share"] = (
            round(entry_ledger["hits"] / total_hits, 4)
            if total_hits else None)
        entry_ledger["hits_per_scanned_entry"] = (
            round(entry_ledger["hits"] / scanned, 4) if scanned else None)
    reason_top, reason_other, reason_trunc = _guardrail_capped(acc["by_reason"])
    guardrail_top, guardrail_other, guardrail_trunc = \
        _guardrail_capped(acc["by_guardrail"])
    driver_top, driver_other, driver_trunc = _guardrail_capped(acc["by_driver"])
    topic_top, topic_other, topic_trunc = _guardrail_capped(acc["by_topic"])
    role_top, role_other, role_trunc = _guardrail_capped(acc["by_role"])
    return {
        "entries_with_hits": acc["entries_with_hits"],
        "entries_without_hits": scanned - acc["entries_with_hits"],
        "entry_hit_rate": (round(acc["entries_with_hits"] / scanned, 4)
                           if scanned else None),
        "hit_events": total_hits,
        "hit_events_per_scanned_entry": (
            round(total_hits / scanned, 4) if scanned else None),
        "reasons_total": sum(acc["by_reason"].values()),
        "by_kind": kind_ledger,
        "combinations": acc["combinations"],
        "by_guardrail": guardrail_top,
        "by_guardrail_other": guardrail_other,
        "by_guardrail_truncated": guardrail_trunc,
        "by_category": acc["by_category"],
        "by_reason": reason_top,
        "by_reason_other": reason_other,
        "by_reason_truncated": reason_trunc,
        "by_role": role_top, "by_role_other": role_other,
        "by_role_truncated": role_trunc,
        "by_driver": driver_top, "by_driver_other": driver_other,
        "by_driver_truncated": driver_trunc,
        "by_topic": topic_top, "by_topic_other": topic_other,
        "by_topic_truncated": topic_trunc,
        "replay": _guardrail_replay_payload(
            replay_state, hits["replay_prescreen"]),
        "adjudication": _guardrail_adjudication_payload({
            "adjudicated": acc["adjudicated"],
            "marked_fp": acc["marked_fp"],
            "adjudication_entries": acc["adjudication_entries"],
            "confirmed": acc["confirmed"],
            "unknown_verdict": acc["unknown_verdict"],
            "adjudication_bad": acc["adjudication_bad"],
            "adjudication_orphan": acc["adjudication_orphan"],
            "adj_meta_events": acc["adj_meta_events"],
            "adj_ledger_events": acc["adj_ledger_events"],
            "adj_ledger_rows": acc["adj_ledger_rows"],
            "adj_ledger_bad": acc["adj_ledger_bad"],
            "adj_ledger_applied": acc["adj_ledger_applied"],
            "adj_ledger_unapplied": acc["adj_ledger_unapplied"],
        }, total_hits),
        "window": _guardrail_window_payload(
            names, acc["topics_with_transcripts"], acc["keys_scanned"],
            per_key_limit, acc["truncated_keys"], acc["omitted_entries"]),
        "note": ("input/output 只在命中时落 meta，检查分母未知"
                 "（checked_entries=None），hits_per_scanned_entry "
                 "不是检查命中率；回放面 checked/clean/errors 是真数；"
                 "命中是预筛信号不是误报判定"),
    }


def guardrail_summary(store: TopicStore | None = None, name: str = "",
                      *, recent: int = 10,
                      per_key_limit: int = 200) -> dict:
    """guardrail 命中统计：input 预筛 / output tripwire / 回放预筛。

    来源是转录 meta（session 收口点写入）：input_prescreen 与
    guardrail_tripped 是理由列表，session_items_guardrail 是
    {tripped, markers}（markers 是命中标记**数**，旧形状也可能是
    标签列表）。只统计真数过的转录条目：scanned_entries 是
    分母，命中率无分母写 None。坏行（serde 校验不过/meta
    非 dict）计数 bad_rows 不静默当干净，也不进分母冒充条目。
    name 空 = 全部 topic。

    第六十七批同面带 ledger 账本汇总（tripwire 分布/误报标记
    口径，只读汇总已落账 meta，不重跑护栏）：
    - 命中事件与命中条目分开数：一条转录可同时 input+output
      命中，total_hits/hit_rate 是事件口径（hit_rate 可 >1，
      旧口径保留），ledger.entry_hit_rate 才是条目口径；
    - input/output 生产者只在命中时写 meta，检查过多少条无账
      可查——checked_entries 写 None 明说未知，不拿 scanned
      冒充检查分母；回放面每查必写 dict，checked/clean/errors
      是真数；
    - 误报只认显式裁决（meta 标记见 _guardrail_adjudication，
      或第六十八批旁路裁决账本 agents.guardrail_adjudication，
      最新行覆盖 meta、来源分开计数、指纹不符不应用）：
      无标记的命中计 unadjudicated，false_positive_rate 分母
      是已裁决事件、无裁决样本写 None，不把命中当误报、也
      不把没标记当真阳性；校准语料数字不是生产裁决；
    - 坏子字段（理由形状/markers/tripped/error/裁决标记）逐项
      计数，分布封顶 20 + other 明说截断；每 key 只读尾部
      per_key_limit 条，窗口截断的 key 数与省略条数明说。
    """
    store = store or TopicStore()
    names = [name] if name else [t.name for t in store.list()]
    from agent_stack.agents import guardrail_adjudication as GA
    acc = _guardrail_new_acc()
    for topic in names:
        _guardrail_scan_topic(store, topic, per_key_limit, acc, GA)
    ledger = _guardrail_build_ledger(acc, names, per_key_limit)
    scanned = acc["scanned"]
    total_hits = sum(acc["hits"].values())
    return {
        "scanned_entries": scanned, "bad_rows": acc["bad"],
        **acc["hits"], "total_hits": total_hits,
        "hit_rate": (round(total_hits / scanned, 4) if scanned else None),
        "by_reason": acc["by_reason"], "by_role": acc["by_role"],
        "ledger": ledger,
        "recent": acc["rows"][-recent:],
        "source": "转录 meta（input_prescreen/guardrail_tripped/"
                  "session_items_guardrail）",
    }

# ── Orca task/worker 查询面（显式开关才调 CLI）──────────────────────

def _orca_unavailable(enabled: bool, status: str, why: str) -> dict:
    """没查到数时的统一形状：计数一律 None，不写 0 冒充空。"""
    return {"enabled": enabled, "available": False, "status": status,
            "count": None, "by_status": None, "tasks": None,
            "tasks_truncated": None, "workers": None,
            "error": why if status == "unavailable" else "",
            "why": why,
            "source": "agents.drivers.orca 只读查询"
                      "（orchestration task-list/dispatch-show）"}


def orca_tasks(*, enabled: bool | None = None, driver=None,
               opts: dict | None = None, cwd=None,
               limit: int = 50, worker_limit: int = 20) -> dict:
    """Orca 编排面汇总：task 状态计数 + dispatched worker 摘要。

    这是 swarm_views 里唯一调外部 CLI 的面，纪律单独定：
    1. **显式开关才调**：enabled 缺省读 AGENT_STACK_ORCA_CONSOLE_QUERY
       （truthy 词表同全仓，写错词按关）；关时连 OrcaDriver 都不
       构造、一条命令都不发，status=disabled、计数 None。
    2. **缺失明说 unavailable**：开关开了但 Orca 没装/没运行/编排
       未启用/返回形状坏，一律 status=unavailable + error 原文，
       count/by_status/tasks/workers 全 None——绝不写 0 冒充
       「Orca 里没有任务」。
    3. **只读命令面**：task-list 全量计数（by_status 按文档词表
       补零，零是真数过的），worker 摘要只对 dispatched 的 task
       逐个 dispatch-show（Orca 无 worker-list，这是派生面），
       封顶 worker_limit 并明说 truncated；单个 task 的 dispatch
       读不到记进该行 error，不把整面判死（task 刚派发还没
       dispatch 是合法中间态），也不冒充有 worker。
    driver 可注入（测试假 CLI 经 opts.command 走同一路径；
    直接注入 driver 时仍受 enabled 开关管辖）。
    """
    if enabled is None:
        enabled = str(os.environ.get(ORCA_QUERY_ENV) or "") \
            .strip().lower() in _TRUTHY
    if not enabled:
        return _orca_unavailable(
            False, "disabled",
            f"开关 {ORCA_QUERY_ENV} 未开：默认不调 Orca CLI、不探活")
    from agent_stack.agents.drivers.orca import (
        OrcaDriver, OrcaQueryError, TASK_STATUSES)

    drv = driver if driver is not None else OrcaDriver(
        "orca-console", opts)
    try:
        tasks = drv.list_tasks(cwd)
    except OrcaQueryError as exc:
        return _orca_unavailable(True, "unavailable", str(exc)[:500])
    by_status = {s: 0 for s in TASK_STATUSES}
    for t in tasks:
        by_status[t["status"]] = by_status.get(t["status"], 0) + 1
    rows = [{
        "task_id": t["task_id"], "status": t["status"],
        "title": str(t.get("title") or "")[:120],
        "run_id": t.get("run_id", ""),
        "depends_on": list(t.get("depends_on") or []),
        "note": str(t.get("note") or "")[:200],
    } for t in tasks[:max(1, int(limit))]]
    dispatched = [t for t in tasks if t["status"] == "dispatched"]
    probe = dispatched[:max(0, int(worker_limit))]
    w_items, w_by_status, w_by_agent = [], {}, {}
    w_errors = 0
    for t in probe:
        try:
            d = drv.get_dispatch(t["task_id"], cwd)
        except OrcaQueryError as exc:
            w_errors += 1
            w_items.append({"task_id": t["task_id"],
                            "dispatch_id": None, "status": None,
                            "agent": None, "terminal": None,
                            "stop_reason": None,
                            "error": str(exc)[:300]})
            continue
        w_items.append({
            "task_id": t["task_id"], "dispatch_id": d["dispatch_id"],
            "status": d.get("status", ""), "agent": d.get("agent", ""),
            "terminal": d.get("terminal", ""),
            "stop_reason": d.get("stop_reason", ""), "error": ""})
        skey = d.get("status") or "(未知)"
        w_by_status[skey] = w_by_status.get(skey, 0) + 1
        akey = d.get("agent") or "(未知)"
        w_by_agent[akey] = w_by_agent.get(akey, 0) + 1
    return {
        "enabled": True, "available": True, "status": "ok",
        "count": len(tasks), "by_status": by_status,
        "tasks": rows, "tasks_truncated": len(tasks) > len(rows),
        "workers": {
            "dispatched_tasks": len(dispatched),
            "probed": len(probe),
            "with_dispatch": len(probe) - w_errors,
            "errors": w_errors,
            "truncated": len(dispatched) > len(probe),
            "by_status": w_by_status, "by_agent": w_by_agent,
            "items": w_items,
        },
        "error": "", "why": "",
        "source": "agents.drivers.orca 只读查询"
                  "（orchestration task-list/dispatch-show）",
    }



# ── 依赖/版本面（Orca / Hermes / Agents SDK / OTel / tokenizer）────

_DEPENDENCIES_SOURCE = ("swarm_doctor dependency_states/switch_states"
                        "（find_spec/which/发行元数据，不 import 包本体）")


def _dep_warn(warnings: list[dict], code: str, message: str) -> None:
    warnings.append({"code": code, "message": message})


def _dep_orca_item(deps: dict, warnings: list[dict],
                   probe_orca_version: bool) -> dict:
    # Orca CLI：命令在场与版本 pin 是两件事，未探测不冒充 match。
    dep = deps.get("orca_cli") or {}
    ver = dep.get("version") if isinstance(dep.get("version"), dict) \
        else {}
    available = dep.get("available") is True
    vstatus = str(ver.get("status") or "unknown")
    if not available:
        status, ready = "unavailable", False
    elif not probe_orca_version:
        status, ready = "not_probed", None
    elif vstatus == "match":
        status, ready = "match", True
    elif vstatus in ("drift", "unpinned", "unknown"):
        status, ready = vstatus, True
        _dep_warn(warnings, f"orca_version_{vstatus}",
                  str(ver.get("warning") or "Orca 版本状态未知"))
    else:
        status, ready = "unknown", None
        _dep_warn(warnings, "orca_version_unknown",
                  str(ver.get("warning") or "Orca 版本状态未知"))
    command = str(ver.get("command") or "")
    return {
        "name": "orca_cli", "label": "Orca CLI",
        "available": available, "ready": ready, "status": status,
        "version": ver.get("detected_version"),
        "version_source": ("cli --version"
                           if ver.get("detected_version")
                           else status),
        "warning": str(ver.get("warning") or "")
        if probe_orca_version else "",
        "note": ("命令在 PATH；控制台查询开关未开，未跑 "
                 "--version，版本未知" if status == "not_probed"
                 else "命令不在 PATH，Orca driver 选型时明确失败"
                 if not available else
                 "版本与 pin 比对见状态；漂移只警告不拦派发"),
        "details": {
            "command": Path(command).name if command else None,
            "pinned_version": ver.get("pinned_version"),
            "detected_version": ver.get("detected_version"),
            "version_status": vstatus,
            "verified_command_surface":
                ver.get("verified_command_surface"),
            "probe_enabled": bool(probe_orca_version),
        },
    }


def _dep_hermes_item(deps: dict, warnings: list[dict],
                     probe_orca_version: bool) -> dict:
    # Hermes CLI（第五十一批）：默认执行引擎，缺失是真故障；
    # engine=command 时非当前引擎，缺失只明说不警告。
    dep = deps.get("hermes_cli")
    if not isinstance(dep, dict):
        _dep_warn(warnings, "hermes_row_missing",
                  "doctor 未返回 hermes_cli 行，Hermes 状态未知")
        return {
            "name": "hermes_cli", "label": "Hermes CLI",
            "available": False, "ready": None, "status": "unknown",
            "version": None, "version_source": "unknown",
            "warning": "doctor 未返回 hermes_cli 行，状态未知",
            "note": "依赖数据缺失，不冒充未装",
            "details": {"engine": None, "command": None,
                        "command_source": None,
                        "detected_version": None,
                        "version_status": "unknown",
                        "probe_enabled": bool(probe_orca_version)},
        }
    ver = dep.get("version") if isinstance(
        dep.get("version"), dict) else {}
    available = dep.get("available") is True
    engine = str(dep.get("engine") or "hermes")
    vstatus = str(ver.get("status") or "unknown")
    warning = ""
    if engine != "hermes":
        status, ready = "not_current_engine", True
        note = (f"当前引擎 engine={engine}（argv 模板），"
                "Hermes 非当前引擎，缺失不影响会话")
    elif not available:
        status, ready = "unavailable", False
        warning = ("默认执行引擎 Hermes 缺失，CLI 会话必失败"
                   "（装 Hermes、设 HERMES_BIN，或改 "
                   "engine=command/外部驱动）")
        note = warning
        _dep_warn(warnings, "hermes_cli_missing", warning)
    elif not probe_orca_version:
        status, ready = "not_probed", None
        note = ("命令在场；控制台查询开关未开，未跑 "
                "--version，版本未知")
    elif vstatus == "detected":
        status, ready = "detected", True
        note = "默认执行引擎，版本已探测"
    else:
        status, ready = "unknown", True
        warning = str(ver.get("warning")
                      or "Hermes 版本探不到")
        note = "命令在场但版本未知，升级/排障时无从比对"
        _dep_warn(warnings, "hermes_version_unknown", warning)
    command = str(dep.get("command") or "")
    return {
        "name": "hermes_cli", "label": "Hermes CLI",
        "available": available, "ready": ready,
        "status": status,
        "version": ver.get("detected_version"),
        "version_source": ("cli --version"
                           if ver.get("detected_version")
                           else status),
        "warning": warning, "note": note,
        "details": {
            "engine": engine,
            "command": Path(command).name if command else None,
            "command_source": dep.get("command_source"),
            "detected_version": ver.get("detected_version"),
            "version_status": vstatus,
            "probe_enabled": bool(probe_orca_version),
        },
    }


def _dep_agents_sdk_item(deps: dict, warnings: list[dict]) -> dict:
    # Agents SDK：发行版本可读，形状面未 import 恒未知。
    dep = deps.get("agents_sdk") or {}
    available = dep.get("available") is True
    if available and not dep.get("version"):
        _dep_warn(warnings, "agents_sdk_version_unknown",
                  "Agents SDK 包在场但发行版本读不到，版本未知")
    return {
        "name": "agents_sdk", "label": "Agents SDK",
        "available": available, "ready": available,
        "status": "available" if available else "missing",
        "version": dep.get("version"),
        "version_source": dep.get("version_source") or "unknown",
        "warning": ("发行版本读不到，版本未知"
                    if available and not dep.get("version") else ""),
        "note": str(dep.get("note") or ""),
        "details": {"distribution": "openai-agents",
                    "surfaces": None,
                    "surfaces_status": "unknown_not_imported"},
    }


def _dep_otel_item(deps: dict, switches: dict,
                   warnings: list[dict]) -> dict:
    # OTel：命名空间在场不等于 sdk/exporter 管线齐备，partial 明说；
    # endpoint 只报是否配置，值可能带凭据永不进投影。
    dep = deps.get("otel_sdk") or {}
    shape = str(dep.get("shape_status") or "unknown")
    trace_configured = bool(
        (switches.get("otel_endpoint") or {}).get("effective"))
    metrics_configured = bool(
        (switches.get("otel_metrics_endpoint") or {}).get("effective"))
    if shape == "installed":
        status, ready = "installed", True
    elif shape == "not_installed":
        status, ready = "missing", False
    elif shape == "partial":
        status, ready = "partial", False
    else:
        status, ready = "unknown", None
    if trace_configured and dep.get("trace_ready") is not True:
        _dep_warn(warnings, "otel_no_sdk",
                  f"配了 OTEL endpoint 但管线未就绪（{shape}），只降级不上报")
    if metrics_configured and dep.get("metrics_ready") is not True:
        _dep_warn(warnings, "otel_metrics_no_sdk",
                  f"配了 OTEL metrics endpoint 但管线未就绪（{shape}），"
                  "只降级不上报")
    dists = dep.get("distributions") \
        if isinstance(dep.get("distributions"), dict) else {}
    return {
        "name": "otel_sdk", "label": "OTel",
        "available": dep.get("available") is True,
        "ready": ready, "status": status,
        "version": dep.get("version"),
        "version_source": dep.get("version_source") or "unknown",
        "warning": ("endpoint 已配置但管线未就绪，只降级不上报"
                    if (trace_configured
                        and dep.get("trace_ready") is not True)
                    or (metrics_configured
                        and dep.get("metrics_ready") is not True)
                    else ""),
        "note": str(dep.get("note") or ""),
        "details": {
            "shape_status": shape,
            "trace_endpoint_configured": trace_configured,
            "metrics_endpoint_configured": metrics_configured,
            "trace_ready": dep.get("trace_ready"),
            "metrics_ready": dep.get("metrics_ready"),
            "distributions": {
                key: {k: (row or {}).get(k) for k in (
                    "distribution", "installed", "version",
                    "version_source")}
                for key, row in dists.items()
                if isinstance(row, dict)},
            "surfaces": None,
            "surfaces_status": "unknown_not_imported",
        },
    }


def _dep_tiktoken_item(deps: dict, switches: dict, env: dict,
                       warnings: list[dict]) -> dict:
    # tokenizer：字符口径是完整可用态，包缺失只在显式 tiktoken
    # 模式下才是降级；编码数据未 import 不探测，真计数时留痕。
    dep = deps.get("tiktoken") or {}
    available = dep.get("available") is True
    raw_mode = str((switches.get("tokenizer") or {}).get("raw")
                   or "").strip().lower()
    encoding = str(dep.get("encoding")
                   or env.get("AGENT_STACK_TOKENIZER_ENCODING")
                   or "cl100k_base").strip()[:64] or "cl100k_base"
    if raw_mode in ("", "chars", "off"):
        status, ready, warning = "chars", True, ""
        note = "字符口径（默认完整可用）；tiktoken 包是否在场不影响"
    elif raw_mode == "tiktoken" and available:
        status, ready, warning = "tiktoken_ready_unverified", True, ""
        note = "tiktoken 包在场；编码形状/数据未 import 不探测"
    elif raw_mode == "tiktoken":
        status, ready = "degraded_chars", False
        warning = "AGENT_STACK_TOKENIZER=tiktoken 但未装 tiktoken，降级字符口径"
        note = warning
        _dep_warn(warnings, "tokenizer_no_tiktoken", warning)
    else:
        status, ready = "unknown_mode_chars", True
        warning = f"tokenizer 模式 {raw_mode[:64]!r} 不认识，按字符口径"
        note = warning
        _dep_warn(warnings, "tokenizer_unknown_mode", warning)
    if available and not dep.get("version"):
        _dep_warn(warnings, "tiktoken_version_unknown",
                  "tiktoken 包在场但发行版本读不到，版本未知")
    return {
        "name": "tiktoken", "label": "Tokenizer",
        "available": available, "ready": ready, "status": status,
        "version": dep.get("version"),
        "version_source": dep.get("version_source") or "unknown",
        "warning": warning, "note": note,
        "details": {"distribution": "tiktoken",
                    "configured_mode": raw_mode or "chars",
                    "encoding": encoding,
                    "surfaces": None,
                    "surfaces_status": "unknown_not_imported"},
    }


def dependencies_view(env: dict | None = None, *,
                      probe_orca_version: bool = False,
                      config_dir: Path | str | None = None) -> dict:
    """可选依赖与版本状态投影：五项逐行报，缺失/未知明说。

    口径单一事实源 = swarm_doctor.dependency_states（探活与
    发行版本）+ switch_states（OTel endpoint/tokenizer 是否
    配置，endpoint 值永不进投影）。包版本只读发行元数据，
    不 import Agents SDK/OTel/tiktoken 本体，形状面恒写未知：
    SDK 兼容矩阵、OTel provider/exporter 类、tiktoken 编码
    数据都要真用时才实测，控制台不拿「包在场」冒充形状可用。

    Orca/Hermes 是仅有两项可能执行外部命令的：
    probe_orca_version 默认关，只探命令在不在，版本状态写
    not_probed、detected 写 None；overview 只在 Orca 控制台
    查询开关开时才传 True 跑带超时的 --version（Hermes
    探测跟随同一开关，doctor 口径）。开关关时看一眼依赖面
    不会执行 CLI。origin/完整路径不进投影，命令只给
    basename。config_dir 给了按注入目录读 runtime.json
    （Hermes 引擎/命令来源，测试 hermetic）。
    """
    from agent_stack.apps.swarm.doctor import (
        dependency_states, switch_states)

    e = dict(os.environ) if env is None else dict(env)
    deps = {d["name"]: d for d in dependency_states(
        e, probe_orca_version=probe_orca_version,
        config_dir=config_dir)}
    switches = {s["name"]: s for s in switch_states(e)}
    warnings: list[dict] = []
    items = [
        _dep_orca_item(deps, warnings, probe_orca_version),
        _dep_hermes_item(deps, warnings, probe_orca_version),
        _dep_agents_sdk_item(deps, warnings),
        _dep_otel_item(deps, switches, warnings),
        _dep_tiktoken_item(deps, switches, e, warnings),
    ]
    by_status: dict[str, int] = {}
    for item in items:
        by_status[item["status"]] = by_status.get(item["status"], 0) + 1
    return {
        "count": len(items),
        "available_count": sum(1 for i in items if i["available"]),
        "missing_count": sum(1 for i in items if not i["available"]),
        "ready_count": sum(1 for i in items if i["ready"] is True),
        "not_ready_count": sum(1 for i in items if i["ready"] is False),
        "unknown_count": sum(1 for i in items if i["ready"] is None),
        "warning_count": len(warnings),
        "by_status": by_status,
        "items": items, "warnings": warnings,
        "error": "", "source": _DEPENDENCIES_SOURCE,
    }


# ── gateway/magpie 配置面（providers/agents/life 互核）──────────────

_GATEWAY_SOURCE = ("swarm_doctor gateway_states（只读配置互核，"
                   "不联网不探活）")
_GATEWAY_CAP = 50


def _gw_endpoint(ep) -> dict | None:
    """endpoint 形状摘要白名单：原文/host 永不进投影。"""
    if not isinstance(ep, dict):
        return None
    return {k: ep.get(k) for k in (
        "set", "valid", "scheme", "host_kind", "loopback", "port",
        "path_shape", "has_userinfo", "has_query", "has_fragment")}


def _gw_credential(cred) -> dict | None:
    """凭据存在性白名单：只报设置与否/来源/env 名，不报值。"""
    if not isinstance(cred, dict):
        return None
    out = {k: cred.get(k) for k in
           ("required", "set", "source", "key_env", "env")}
    key_file = cred.get("key_file")
    if isinstance(key_file, dict):
        out["key_file"] = {k: key_file.get(k) for k in (
            "declared", "shape_valid", "path_set", "exists",
            "field", "field_set", "error")}
    return out


def _gw_issues(rows, cap: int = _GATEWAY_CAP) -> tuple[list, bool]:
    """issue 清单脱敏截断：message/remedy 过 redact 防原文泄漏。"""
    from agent_stack.ports.obslog import redact

    rows = rows if isinstance(rows, list) else []
    out = [{"code": str(r.get("code") or ""),
            "level": str(r.get("level") or ""),
            "message": redact(str(r.get("message") or ""))[:300],
            "remedy": redact(str(r.get("remedy") or ""))[:300],
            "scope": redact(str(r.get("scope") or ""))[:80]}
           for r in rows[:cap] if isinstance(r, dict)]
    return out, len(rows) > cap


def gateway_view(env: dict | None = None, *,
                 config_dir: Path | str | None = None) -> dict:
    """gateway/magpie 配置一致性投影（第五十一批）。

    口径单一事实源 = swarm_doctor.gateway_states（第四十九
    批）：只读互核 providers/agents/life/GATEWAY_URL 四处
    声明，不联网不探活——usable/consistent 只表示配置形状
    与凭据存在性成立，不证明服务在监听或凭据有效（note
    明说）。endpoint 只透传形状摘要（scheme/host 类别/
    loopback/端口/路径类别），原文与 host 永不进投影；
    密钥只报设置与否、来源类别与 env 名，值永不进投影；
    配置文件路径不进投影，只报存在/解析错误/重复键。
    provider/driver/issue 清单封顶明说。env/config_dir
    注入时 hermetic（不偷读真配置/真密钥分区）；读面
    异常计数写 None + error 明说，不冒充无配置。
    """
    from agent_stack.apps.swarm.doctor import gateway_states

    e = dict(os.environ) if env is None else dict(env)
    try:
        st = gateway_states(e, config_dir)
    except Exception as exc:  # noqa: swallow（读面失败计数写 null 明示）
        return {"registry": None, "config": None,
                "provider_count": None, "usable_count": None,
                "not_usable_count": None, "unknown_usable_count": None,
                "providers": None, "providers_truncated": None,
                "agents": None, "gateway": None, "magpie": None,
                "issue_counts": None, "issues": None,
                "issues_truncated": None,
                "error": f"{type(exc).__name__}: {exc}",
                "note": "gateway 配置面读不出来，状态未知"
                        "（不是没有配置）",
                "source": _GATEWAY_SOURCE}
    providers = st.get("providers")         if isinstance(st.get("providers"), list) else []
    prov_rows = []
    for r in providers[:_GATEWAY_CAP]:
        if not isinstance(r, dict):
            continue
        route = r.get("route") if isinstance(
            r.get("route"), dict) else {}
        issues, _trunc = _gw_issues(r.get("issues"), cap=10)
        prov_rows.append({
            "name": r.get("name"), "kind": r.get("kind"),
            "role": r.get("role"), "direct": r.get("direct"),
            "dynamic": r.get("dynamic"), "keyless": r.get("keyless"),
            "needs_key": r.get("needs_key"),
            "fallback": r.get("fallback"),
            "models_count": r.get("models_count"),
            "endpoint": _gw_endpoint(r.get("endpoint")),
            "credential": _gw_credential(r.get("credential")),
            "route": {"endpoint_provider":
                      route.get("endpoint_provider"),
                      "via": route.get("via"),
                      "usable": route.get("usable")},
            "issues": issues,
        })
    agents = st.get("agents") if isinstance(
        st.get("agents"), dict) else {}
    drivers = agents.get("drivers")         if isinstance(agents.get("drivers"), list) else []
    driver_rows = []
    for r in drivers[:_GATEWAY_CAP]:
        if not isinstance(r, dict):
            continue
        issues, _trunc = _gw_issues(r.get("issues"), cap=10)
        driver_rows.append({
            "name": r.get("name"), "type": r.get("type"),
            "mode": r.get("mode"), "selected": r.get("selected"),
            "endpoint": _gw_endpoint(r.get("endpoint")),
            "credential": _gw_credential(r.get("credential")),
            "provider_match": r.get("provider_match"),
            "endpoint_matches_provider":
                r.get("endpoint_matches_provider"),
            "endpoint_matches_route":
                r.get("endpoint_matches_route"),
            "key_env_matches_provider":
                r.get("key_env_matches_provider"),
            "issues": issues,
        })

    def _summary(name: str) -> dict | None:
        row = st.get(name)
        if not isinstance(row, dict):
            return None
        out = {}
        for key, value in row.items():
            if key == "issues":
                out[key], out["issues_truncated"] = _gw_issues(value)
            elif key in ("endpoint", "agent_endpoint"):
                out[key] = _gw_endpoint(value)
            elif key in ("credential", "agent_credential",
                         "gateway_key"):
                out[key] = _gw_credential(value)
            elif key in ("life_gateway_url", "gateway_url") \
                    and isinstance(value, dict):
                out[key] = {k: (_gw_endpoint(v) if k == "endpoint"
                                else v)
                            for k, v in value.items()}
            elif key == "route" and isinstance(value, dict):
                out[key] = {k: value.get(k) for k in
                            ("endpoint_provider", "via", "usable")}
            else:
                out[key] = value
        return out

    config = st.get("config") if isinstance(
        st.get("config"), dict) else {}
    config_out = {}
    for name in ("providers", "agents", "life"):
        row = config.get(name) if isinstance(
            config.get(name), dict) else {}
        config_out[name] = {
            "exists": row.get("exists"),
            "error": bool(row.get("error")),
            "duplicate_keys": row.get("duplicate_keys") or []}
    secrets = config.get("secrets") if isinstance(
        config.get("secrets"), dict) else {}
    config_out["secrets"] = {
        name: {"exists": (row or {}).get("exists"),
               "error": bool((row or {}).get("error"))}
        for name, row in secrets.items() if isinstance(row, dict)}
    issues, issues_truncated = _gw_issues(st.get("issues"))
    all_issues = st.get("issues")         if isinstance(st.get("issues"), list) else []
    issue_counts = {level: sum(
        1 for i in all_issues
        if isinstance(i, dict) and i.get("level") == level)
        for level in ("error", "warn", "info")}
    usable = [r["route"]["usable"] for r in prov_rows]
    return {
        "registry": st.get("registry"),
        "config": config_out,
        "provider_count": len(providers),
        "usable_count": sum(1 for u in usable if u is True),
        "not_usable_count": sum(1 for u in usable if u is False),
        "unknown_usable_count": sum(1 for u in usable if u is None),
        "providers": prov_rows,
        "providers_truncated": len(providers) > _GATEWAY_CAP,
        "agents": {"default": agents.get("default"),
                   "selected": agents.get("selected"),
                   "driver_count": len(drivers),
                   "drivers": driver_rows,
                   "drivers_truncated": len(drivers) > _GATEWAY_CAP},
        "gateway": _summary("gateway"),
        "magpie": _summary("magpie"),
        "issue_counts": issue_counts,
        "issues": issues, "issues_truncated": issues_truncated,
        "error": "",
        "note": str(st.get("note") or "")
                + "；usable/consistent 只表示配置形状与凭据"
                  "存在性成立，不证明服务在监听或凭据有效",
        "source": _GATEWAY_SOURCE,
    }


# ── 审计账本面（human-actions.jsonl）────────────────────────────────

_AUDIT_SOURCE = "human-actions.jsonl 审计账本（flow.human_actions）"


def _audit_unavailable(exc: OSError) -> dict:
    """审计账本读不出来：计数/分布/最近行一律 None，不写 0。"""
    return {"count": None, "valid_rows": None, "bad_rows": None,
            "total_lines": None, "truncated": None,
            "ledger_exists": None, "action_counts": None,
            "result_counts": None, "unknown_actions": None,
            "unknown_results": None,
            "who_counts": None, "who_distinct": None,
            "who_truncated": None, "who_other_count": None,
            "target_counts": None, "target_distinct": None,
            "target_truncated": None, "target_other_count": None,
            "recent": None,
            "segments": None, "archive_segments": None,
            "rotation": None,
            "error": f"{type(exc).__name__}: {exc}",
            "source": _AUDIT_SOURCE}


def audit_ledger(*, life: Path | None = None, recent: int = 10,
                 scan_limit: int = 2000) -> dict:
    """审计账本投影：最近审计行（脱敏）+ action/result 分布。

    只读跨轮转保留段拼读（ledger_rotation.read_ledger_lines，
    无锁快照不落 .lock），统计尾部 scan_limit 行窗口
    （truncated 明说窗口外还有，计数/分布都是窗口内真数；
    超保留窗口的历史已被轮转清理，total_lines 不是历史
    全量）。分布词表取 swarm_doctor.AUDIT_ACTIONS/
    AUDIT_RESULTS 单一事实源（第四十二批写入方核实口径），
    词表补零（零是数过为零）+ unknown 桶，词表外原值在
    unknown_actions/unknown_results 列计数（缺失/非字符串
    写 <missing>/JSON 形状，封顶 20 明说截断）。坏行计
    bad_rows 不进分布、不静默跳过。

    最近行只透传白名单字段 who/at/action/target/result/
    detail，其余键不整包透传；who/target/detail 过
    obslog.redact 密钥打码并截断——审计 detail 可能带人
    写的 note/失败原因原文，控制台不原样外泄。who/target
    分布（第四十四批）同窗口同 valid 行，走 doctor 的
    audit_who_target_counts 共用口径（脱敏截断形计数、
    清单封顶 20 明说、other/distinct 真数，封顶清单 +
    other = 窗口 valid 行数）。账本不存在 = 从未落审计，
    计数/分布真零；段读不出来计数全写 None + error 明说，
    不冒充空账本。
    """
    from agent_stack.apps.swarm.doctor import (
        AUDIT_ACTIONS, AUDIT_RESULTS, audit_who_target_counts)
    from agent_stack.flow import human_actions as HA
    from agent_stack.gateways.external import ledger_rotation as ROT
    from agent_stack.ports.obslog import redact

    path = HA.audit_path(life)
    try:
        scan = ROT.read_ledger_lines(path)
    except OSError as exc:  # noqa: swallow（读不出来计数写 null 明示）
        return _audit_unavailable(exc)
    window = scan["lines"][-max(1, int(scan_limit)):]
    action_counts = {a: 0 for a in (*AUDIT_ACTIONS, "unknown")}
    result_counts = {r: 0 for r in (*AUDIT_RESULTS, "unknown")}
    unknown_actions: dict[str, int] = {}
    unknown_results: dict[str, int] = {}
    rows: list[dict] = []
    raw_rows: list[dict] = []

    def _bucket(value, vocab, unknown: dict) -> str:
        if isinstance(value, str) and value in vocab:
            return value
        shown = "<missing>" if value is None else \
            value if isinstance(value, str) else \
            json.dumps(value, ensure_ascii=False)
        shown = redact(shown)[:80]
        unknown[shown] = unknown.get(shown, 0) + 1
        return "unknown"

    for line in window:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:  # noqa: swallow（坏行计数明示，不因一行丢整账）
            continue
        if not isinstance(row, dict):
            continue
        raw_rows.append(row)
        action = _bucket(row.get("action"), AUDIT_ACTIONS,
                         unknown_actions)
        result = _bucket(row.get("result"), AUDIT_RESULTS,
                         unknown_results)
        action_counts[action] += 1
        result_counts[result] += 1
        rows.append({
            "who": redact(str(row.get("who") or ""))[:60],
            "at": str(row.get("at") or ""),
            "action": redact(str(row.get("action") or ""))[:80],
            "target": redact(str(row.get("target") or ""))[:120],
            "result": redact(str(row.get("result") or ""))[:80],
            "detail": redact(str(row.get("detail") or ""))[:200],
        })

    def _capped(unknown: dict) -> tuple[dict, bool]:
        items = sorted(unknown.items(), key=lambda kv: (-kv[1], kv[0]))
        return dict(items[:20]), len(items) > 20

    ua, ua_trunc = _capped(unknown_actions)
    ur, ur_trunc = _capped(unknown_results)
    return {
        "count": len(rows), "valid_rows": len(rows),
        "bad_rows": len(window) - len(rows),
        "total_lines": len(scan["lines"]),
        "truncated": len(scan["lines"]) > max(1, int(scan_limit)),
        "ledger_exists": scan["exists"],
        "action_counts": action_counts,
        "result_counts": result_counts,
        "unknown_actions": ua, "unknown_results": ur,
        "unknown_actions_truncated": ua_trunc,
        "unknown_results_truncated": ur_trunc,
        **audit_who_target_counts(raw_rows),
        "recent": rows[-max(1, int(recent)):],
        "segments": scan["segments"],
        "archive_segments": scan["archive_segments"],
        "rotation": ROT.rotation_state(path),
        "error": "", "source": _AUDIT_SOURCE,
    }


# ── session 历史库面（session_items.db）─────────────────────────────

_SESSION_SOURCE = ("session_items 库（store.session_items，"
                   "doctor session_states 只读口径）")


def session_items_view(*, env: dict | None = None,
                       path: Path | str | None = None) -> dict:
    """session 历史库投影：库大小/session 数/条数/淘汰计数。

    口径单一事实源 = swarm_doctor.session_states（第四十三/
    四十四批）：只读三态打开（immutable/mode=ro/计数 null
    明说），不建目录不建库不落文件；库不存在计数真零，
    路径无从定位/读不出来计数全 None + error/note 明说，
    不冒充空库；meta 表未迁移累计淘汰/裁剪计数写 None
    不冒充 0，counters_since 明示起算时点。默认上限
    500 条/8 MiB/1000 session 是存储层默认口径，
    per-driver opts 可覆盖/关闭，投影无从核实际值
    （caps_note 明说）。不读 payload 内容、不验 sha256
    （integrity_verified=False 明示）。path 给了按注入
    env 定位（不偷读真库），env 给了整包注入，两者都
    不给读 os.environ 真口径。库路径本身不进投影
    （只给 path_source），控制台不需要文件系统细节。
    """
    from agent_stack.apps.swarm.doctor import session_states
    from agent_stack.store.session_items import SESSION_COUNTER_KEYS

    if path is not None:
        env = {"AGENT_STACK_SESSION_ITEMS_DB": str(path)}
    st = session_states(env)
    keys = ("path_source", "exists", "size_bytes", "wal_bytes",
            "db_file_bytes", "sessions", "total_items",
            "total_payload_bytes", "max_items_per_session",
            "max_payload_bytes_per_session",
            "sessions_over_default_max_items",
            "sessions_over_default_max_bytes", "bad_shape_rows",
            *SESSION_COUNTER_KEYS, "counters_since",
            "meta_table_exists", "oldest_created_at",
            "latest_created_at", "default_caps", "caps_note",
            "integrity_verified", "note")
    return {**{k: st.get(k) for k in keys},
            "error": st.get("error") or "",
            "source": _SESSION_SOURCE}


# ── doctor 历史存档面（snapshot 历史，第五十七批；第五十八批
# 收敛复用 doctor history_trend 单一事实源）──────────────────

_DOCTOR_HISTORY_SOURCE = (
    "swarm_doctor history_trend（最近 20 份窗口只读趋势读法，"
    "与 doctor --trend 同一事实源；不跑 doctor、不存档）")
_DOCTOR_HISTORY_WINDOW = 20
_DOCTOR_HISTORY_RECENT = 10
# 告警阈值 env（第六十一批）：overview 经 dependencies_env
# 同包透传到 doctor_history_view，部署方不必改代码调阈值。
ALERT_WORSENED_ENV = "AGENT_STACK_CONSOLE_ALERT_WORSENED_STEPS"
ALERT_ERROR_STREAK_ENV = "AGENT_STACK_CONSOLE_ALERT_ERROR_STREAK"
# doctor 导出状态（第六十二批）：导出落点无登记表，控制台
# 只扫约定目录一层并验文件头认真导出；目录口径 export_dir
# 参数 > env AGENT_STACK_DOCTOR_EXPORT_DIR > 存档目录同扫。
EXPORT_DIR_ENV = "AGENT_STACK_DOCTOR_EXPORT_DIR"
_EXPORT_FORMATS = (".csv", ".jsonl")
# 验头只读文件开头有界字节，不整份读导出（份数/最近一份
# 不需要行数，整读大导出拖慢 overview 且无收益）。
_EXPORT_HEAD_BYTES = 65536
# 导出扫描有界化（第六十三批）：验头文件数上限。轮转双
# 格式 keep 默认各 20 份共 40，100 留单份导出堆积余量；
# 验头读量随之有界（每份至多 _EXPORT_HEAD_BYTES）。
# 超限只验最近的窗口并 truncated 明说，不冒充全量数。
EXPORT_SCAN_LIMIT = 100
# 扫描上限 env（第六十四批）：参数 > env > 默认，overview
# 经 dependencies_env 同包透传，部署方不必改代码调上限。
EXPORT_SCAN_LIMIT_ENV = "AGENT_STACK_CONSOLE_EXPORT_SCAN_LIMIT"
# doctor 坏档稳定 code → 本面既有 error 词表（第五十七批形状
# 不变，精确 code 另带 error_code）：契约不过/invalid/核心面
# 坏统一 bad_shape，bad_json/newer/unreadable 直通。
_HISTORY_ERROR_CODES = {
    "bad_json": "bad_json",
    "newer_schema": "newer_schema",
    "unreadable": "unreadable",
    "contract_invalid": "bad_shape",
    "invalid_schema": "bad_shape",
    "bad_shape": "bad_shape",
}


def _archived_at(timestamp: str | None) -> str | None:
    """history_trend 的 ISO 时间戳 → 控制台展示形；缺席写 None。"""
    if not timestamp:
        return None
    return timestamp.replace("T", " ").split(".")[0] + " UTC"


def _history_rows(trend: dict) -> list[dict]:
    """history_trend points+skipped → 窗口摘要行（旧→新）。

    可读行只带 level/警告数/schema/兼容状态，不回显 snapshot
    正文；warnings_count 是 doctor 口径的有效警告数（warn+
    error，坏行另计 warnings_malformed），与 --trend 同账。
    坏档行 level/警告数写 None，error 给本面词表、error_code
    给 doctor 精确分类，不在本面另判坏档。
    """
    rows = []
    for point in trend["points"]:
        warnings = point["warnings"]
        rows.append({
            "name": point["name"],
            "archived_at": _archived_at(point["timestamp"]),
            "level": point["level"],
            "warnings_count": warnings["total"],
            "warnings_malformed": warnings["malformed"],
            "schema_version": point["schema_version"],
            "compatibility": point["compatibility"],
            "readable": True, "error": "", "error_code": ""})
    for skipped in trend["skipped"]:
        code = skipped.get("code") or "bad_shape"
        rows.append({
            "name": skipped["name"],
            "archived_at": _archived_at(skipped.get("timestamp")),
            "level": None, "warnings_count": None,
            "warnings_malformed": None,
            "schema_version": skipped.get("schema_version"),
            "compatibility": None,
            "readable": False,
            "error": _HISTORY_ERROR_CODES.get(code, "bad_shape"),
            "error_code": code})
    # 存档名即时间序（doctor list_history 同口径），points 与
    # skipped 合并后按名定序，不靠两边各自的到达序。
    rows.sort(key=lambda r: r["name"])
    return rows


def _history_alerts_unknown(thresholds: dict, threshold_source: str,
                            note: str,
                            errors: list | None = None) -> dict:
    """告警不可判形状：triggered 写 None 不冒充未触发，
    阈值口径照报（请求值），进度计数写 None 不写 0。"""
    return {
        "status": "unknown", "triggered": None,
        "thresholds": dict(thresholds),
        "threshold_source": threshold_source,
        "reasons": [], "errors": list(errors or []),
        "worsened": {
            "triggered": None, "observed_steps": None,
            "threshold": thresholds["worsened_steps"],
            "broken_by_skipped": None, "steps": []},
        "new_error_codes": {
            "triggered": None,
            "threshold": thresholds["error_code_streak"],
            "longest_new_streak": None, "codes": [],
            "codes_total": None, "codes_omitted": None},
        "note": note}


def _history_alerts_summary(trend_data: dict, thresholds: dict,
                            threshold_source: str, *,
                            latest_unreadable: bool,
                            threshold_errors: list) -> dict:
    """history_trend alerts → 控制台告警摘要（不重判）。

    判定/进度/reasons 全部取 doctor alerts 同账；本面只做
    形状组装与未知口径：无可用样本、alerts 自带 errors、
    阈值非法或最新一份坏档（alerts 只覆盖到上一份可读）
    时 status=unknown、triggered=None，不冒充未触发——
    最新坏档时上一份可读的 reasons/进度保留并在 note
    明说。阈值口径（值/来源/窗口/只报告不作闸）随摘要
    明说，dashboard 不另编一套。
    """
    note = (
        f"阈值：连续 worsened ≥{thresholds['worsened_steps']} 步、"
        f"新 error code 持续 ≥{thresholds['error_code_streak']} 份"
        f"（{threshold_source}，窗口最近 "
        f"{_DOCTOR_HISTORY_WINDOW} 份）；控制台只报告，"
        "不是 doctor --trend-alert 退出码闸")
    alerts = trend_data.get("alerts")
    if not isinstance(alerts, dict):
        return _history_alerts_unknown(
            thresholds, threshold_source,
            note + "；history_trend 无 alerts 面，告警未知")
    errors = list(alerts.get("errors") or []) \
        + list(threshold_errors)
    if errors:
        return _history_alerts_unknown(
            thresholds, threshold_source,
            note + "；阈值/判定不可判，告警未知", errors)
    if not trend_data.get("included"):
        return _history_alerts_unknown(
            thresholds, threshold_source,
            note + "；窗口内无可用存档样本，告警未知"
            "（不是未触发）")
    rules = {r.get("rule"): r for r in alerts.get("rules") or []
             if isinstance(r, dict)}
    worsened = rules.get("consecutive_worsened") or {}
    error_rule = rules.get("new_error_code_persistent") or {}
    codes = [dict(c) for c in error_rule.get("codes") or []
             if isinstance(c, dict)]
    longest_new = max(
        (c["streak"] for c in codes
         if c.get("is_new_error")
         and isinstance(c.get("streak"), int)), default=0)
    triggered = bool(alerts.get("triggered"))
    summary = {
        "status": "triggered" if triggered else "not_triggered",
        "triggered": triggered,
        "thresholds": dict(thresholds),
        "threshold_source": threshold_source,
        "reasons": list(alerts.get("reasons") or []),
        "errors": [],
        "worsened": {
            "triggered": bool(worsened.get("triggered")),
            "observed_steps": worsened.get("observed_steps"),
            "threshold": worsened.get(
                "threshold", thresholds["worsened_steps"]),
            "broken_by_skipped": bool(
                worsened.get("broken_by_skipped")),
            "steps": [dict(s)
                      for s in worsened.get("steps") or []]},
        "new_error_codes": {
            "triggered": bool(error_rule.get("triggered")),
            "threshold": error_rule.get(
                "threshold", thresholds["error_code_streak"]),
            "longest_new_streak": longest_new,
            "codes": codes,
            "codes_total": error_rule.get("codes_total"),
            "codes_omitted": error_rule.get("codes_omitted")},
        "note": note}
    if latest_unreadable:
        # 最新坏档未进 points：alerts 只覆盖到上一份可读，
        # 当前是否触发未知，reasons/进度按上一份口径保留。
        summary["status"] = "unknown"
        summary["triggered"] = None
        summary["note"] = (
            note + "；最新一份存档读不出来未纳入判定，"
            "以下 reasons/进度只覆盖到上一份可读存档，"
            "当前告警状态未知（不是未触发）")
    return summary


def _alert_threshold_config(env: dict, worsened_param,
                            error_param, default_worsened: int,
                            default_error: int):
    """告警阈值解析：逐阈值参数 > env > doctor 默认。

    返回 (thresholds, threshold_source, errors)。env 空白
    视为未设；env 非整数/<1 或参数非法进 errors 且原值
    照报进 thresholds（调用方据此把告警写未知，不回默认
    冒充判定）。参数给定时同名 env 不咨询，env 写错不
    毒化已被参数覆盖的阈值。来源逐项标：纯参数/纯 env/
    纯默认/混合（如 参数+env 阈值）。
    """
    specs = (("worsened_steps", ALERT_WORSENED_ENV,
              worsened_param, default_worsened),
             ("error_code_streak", ALERT_ERROR_STREAK_ENV,
              error_param, default_error))
    thresholds: dict = {}
    sources: list[str] = []
    errors: list[str] = []
    for key, env_name, param, default in specs:
        if param is not None:
            value, source = param, "参数"
            if isinstance(value, bool) \
                    or not isinstance(value, int) or value < 1:
                errors.append(
                    f"{key} 须为 ≥1 的整数（参数 {value!r}）")
        else:
            raw = env.get(env_name)
            text = "" if raw is None else str(raw).strip()
            if not text:
                value, source = default, "doctor 默认"
            elif isinstance(raw, bool):
                value, source = raw, "env"
                errors.append(
                    f"{key} 须为 ≥1 的整数（env {env_name}={raw!r}）")
            elif isinstance(raw, int):
                value, source = raw, "env"
                if value < 1:
                    errors.append(
                        f"{key} 须为 ≥1 的整数"
                        f"（env {env_name}={raw!r}）")
            elif text.isascii() \
                    and text.lstrip("+-").isdigit():
                value, source = int(text), "env"
                if value < 1:
                    errors.append(
                        f"{key} 须为 ≥1 的整数"
                        f"（env {env_name}={text!r}）")
            else:
                # 非整数原值照报（字符串），不猜不回默认。
                value, source = text, "env"
                errors.append(
                    f"{key} 须为 ≥1 的整数（env {env_name}={text!r}）")
        thresholds[key] = value
        if source not in sources:
            sources.append(source)
    joined = "+".join(sources)
    return thresholds, joined + (
        " 阈值" if joined.endswith("env") else "阈值"), errors


def _export_scan_limit_config(env: dict, param):
    """导出扫描上限解析：参数 > env > 默认 EXPORT_SCAN_LIMIT。

    返回 (limit, source, error)：limit 合法时为 ≥1 整数、
    error 为 ""；非法时 limit 为 None、error 明说原值与
    来源（调用方据此把导出计数写未知，不回默认冒充扫描
    过）。param 为 None 是未给参数（第六十四批起），此时
    读 env EXPORT_SCAN_LIMIT_ENV（同包注入保 hermetic）；
    env 空白视为未设、带空白可解析，env 非整数/<1 进
    error 且原值照报。参数给定时 env 不咨询，env 写错不
    毒化已被参数覆盖的上限。source 为 param/env/default。
    """
    if param is not None:
        if isinstance(param, bool) \
                or not isinstance(param, int) or param < 1:
            return None, "param", (
                "导出扫描上限须为 ≥1 的整数"
                f"（scan_limit={param!r}）")
        return param, "param", ""
    raw = env.get(EXPORT_SCAN_LIMIT_ENV)
    text = "" if raw is None else str(raw).strip()
    if not text:
        return EXPORT_SCAN_LIMIT, "default", ""
    if isinstance(raw, bool):
        return None, "env", (
            "导出扫描上限须为 ≥1 的整数"
            f"（env {EXPORT_SCAN_LIMIT_ENV}={raw!r}）")
    if isinstance(raw, int):
        if raw < 1:
            return None, "env", (
                "导出扫描上限须为 ≥1 的整数"
                f"（env {EXPORT_SCAN_LIMIT_ENV}={raw!r}）")
        return raw, "env", ""
    if text.isascii() and text.lstrip("+-").isdigit():
        value = int(text)
        if value < 1:
            return None, "env", (
                "导出扫描上限须为 ≥1 的整数"
                f"（env {EXPORT_SCAN_LIMIT_ENV}={text!r}）")
        return value, "env", ""
    # 非整数原值照报（字符串），不猜不回默认。
    return None, "env", (
        "导出扫描上限须为 ≥1 的整数"
        f"（env {EXPORT_SCAN_LIMIT_ENV}={text!r}）")


def _probe_export_file(path: Path, suffix: str):
    """验一个 .csv/.jsonl 是否真趋势导出，返回 schema 版本。

    只读开头有界字节：CSV 须表头列序以 export_schema_
    version,kind,index,name 起头（同版本加法只在尾部加列，
    前缀口径兼容），版本取首数据行第一格；JSONL 须首行是
    带整数 export_schema_version 与 kind 的 JSON 对象。
    验不过/读不出返回 None（调用方计 unrecognized，不
    冒充导出）；版本读不出但形状对返回 0 以外哨兵由调用方
    写 None——这里用 -1 表示形状对、版本未知。
    """
    try:
        with path.open("rb") as fh:
            head = fh.read(_EXPORT_HEAD_BYTES)
    except OSError:  # noqa: swallow（读不出按未认出计，面内明说）
        return None
    text = head.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if not lines:
        return None
    if suffix == ".csv":
        if not lines[0].startswith(
                "export_schema_version,kind,index,name,"):
            return None
        if len(lines) >= 2:
            first = lines[1].split(",", 1)[0].strip()
            if first.isdigit():
                return int(first)
        return -1
    try:
        row = json.loads(lines[0])
    except ValueError:  # noqa: swallow（首行非 JSON 即未认出）
        return None
    if not isinstance(row, dict) \
            or row.get("kind") not in ("summary", "point",
                                       "skipped"):
        return None
    version = row.get("export_schema_version")
    if isinstance(version, bool) or not isinstance(version, int):
        return None
    return version


def _doctor_exports_status(env: dict, history_root,
                           export_dir,
                           scan_limit=None) -> dict:
    """doctor 趋势导出状态：约定目录一层扫描（只读）。

    目录口径 export_dir 参数 > env EXPORT_DIR_ENV > 存档
    目录同扫；三者皆无计数写 None 明说未知（导出落点无
    登记表，控制台不知道全部导出）。只认验过文件头的
    .csv/.jsonl 普通文件，符号链接不跟随、同后缀验不过
    单列 unrecognized；最近一份按修改时间（同刻按文件名）
    定序。目录路径不进投影，note 明说只扫该目录、导出
    到别处不可见。

    扫描有界化（第六十三批）：验头只做最近优先窗口——
    同后缀普通文件按 (修改时间, 文件名) 取最近 scan_limit
    个验头，候选以有界堆保留；非普通文件不占验头名额、
    全量计 unrecognized。candidate_count 是同后缀普通
    文件总数、scanned_count 实际验头数、omitted_count
    较旧未验头数，超限 truncated=true 且份数/分格式/
    unrecognized 明说窗口口径（下限）。窗口内认出的最近
    一份仍是全目录最近认出的一份；窗口内零认出且
    truncated 时最近一份未知不写真零。scan_limit 非法
    （bool/非整数/<1）计数写 None + error，不回默认
    冒充扫描过。

    上限 env 透传（第六十四批）：scan_limit 参数 > env
    EXPORT_SCAN_LIMIT_ENV > 默认 EXPORT_SCAN_LIMIT，
    参数 None=未给才读 env；来源进 scan_limit_source
    （param/env/default）明说，env 写错同参数非法口径
    （计数 None + error 明说 env 名与原值、scan_limit
    写 None），参数给定时 env 不咨询。
    """
    if export_dir is not None and str(export_dir).strip():
        root, dir_source = Path(export_dir), "param"
    elif str(env.get(EXPORT_DIR_ENV) or "").strip():
        root = Path(str(env[EXPORT_DIR_ENV]).strip())
        dir_source = "env"
    elif history_root is not None:
        root, dir_source = history_root, "history_dir"
    else:
        root, dir_source = None, "not_configured"
    # 上限解析（第六十四批）：参数 > env > 默认，来源随
    # 投影明说；非法 limit 为 None、error 明说原值。
    scan_limit, scan_limit_source, limit_error = \
        _export_scan_limit_config(env, scan_limit)
    limit_ok = scan_limit is not None
    base = {"configured": root is not None,
            "dir_source": dir_source, "exists": None,
            "count": None,
            "by_format": {"csv": None, "jsonl": None},
            "unrecognized_count": None, "latest": None,
            "scan_limit": scan_limit,
            "scan_limit_source": scan_limit_source,
            "candidate_count": None, "scanned_count": None,
            "omitted_count": None, "truncated": None,
            "error": "", "note": ""}
    scope = ("只扫约定目录一层并验导出文件头；趋势导出落点"
             "无登记表，导出到别处的文件控制台看不见，"
             "份数不是全部导出数")
    if root is None:
        base["note"] = (
            "导出目录未配置且历史存档未配置，导出份数/最近"
            "一份未知（不是零份）；设 env "
            f"{EXPORT_DIR_ENV} 或配置存档目录后才扫。{scope}")
        if not limit_ok:
            base["error"] = limit_error
        return base
    if dir_source == "history_dir":
        scope = "与存档目录同目录扫描；" + scope
    if not limit_ok:
        return {**base, "exists": root.exists(),
                "error": limit_error + "，导出份数/最近一份未知",
                "note": scope}
    if not root.exists():
        return {**base, "exists": False, "count": 0,
                "by_format": {"csv": 0, "jsonl": 0},
                "unrecognized_count": 0,
                "candidate_count": 0, "scanned_count": 0,
                "omitted_count": 0, "truncated": False,
                "note": f"约定导出目录不存在，数过为零。{scope}"}
    # 最近优先有界窗口（第六十三批）：同后缀普通文件只以
    # 大小 scan_limit 的堆保留最近的，候选总数照数；
    # 非普通文件不占验头名额、全量计 unrecognized。
    window: list = []
    candidate_count = 0
    unrecognized = 0
    try:
        for entry in root.iterdir():
            suffix = entry.suffix.lower()
            if suffix not in _EXPORT_FORMATS:
                continue
            try:
                stat = entry.lstat()
            except OSError:  # noqa: swallow（竞态消失按未认出计）
                unrecognized += 1
                continue
            if not _stat.S_ISREG(stat.st_mode):
                # 符号链接/目录等不跟随不冒充导出文件。
                unrecognized += 1
                continue
            candidate_count += 1
            item = (stat.st_mtime, entry.name, entry, suffix,
                    stat.st_size)
            if len(window) < scan_limit:
                heapq.heappush(window, item)
            elif item[:2] > window[0][:2]:
                heapq.heapreplace(window, item)
    except OSError as exc:  # noqa: swallow（读不出写未知明说）
        return {**base, "exists": True,
                "error": "导出目录读不出来，导出份数/最近"
                         f"一份未知：{type(exc).__name__}",
                "note": scope}
    scanned_count = len(window)
    omitted_count = candidate_count - scanned_count
    truncated = omitted_count > 0
    recognized = []
    for mtime, name, entry, suffix, size in window:
        version = _probe_export_file(entry, suffix)
        if version is None:
            unrecognized += 1
            continue
        recognized.append({
            "name": name, "format": suffix[1:],
            "size_bytes": size,
            "modified_at": datetime.fromtimestamp(
                mtime).astimezone().strftime(
                    "%Y-%m-%d %H:%M:%S %Z"),
            "schema_version": version if version >= 0 else None,
            "_mtime": mtime})
    recognized.sort(key=lambda r: (r["_mtime"], r["name"]))
    latest = None
    if recognized:
        # 窗口是最近的候选：未扫的都更旧（同刻按文件名
        # 定序），窗口内最近认出即全目录最近认出。
        latest = {k: v for k, v in recognized[-1].items()
                  if not k.startswith("_")}
    if truncated:
        note = (
            f"同后缀普通文件共 {candidate_count} 个，超扫描"
            f"上限 {scan_limit}，只验最近 {scanned_count} 个"
            f"（truncated，省略 {omitted_count} 个较旧文件"
            "未验头）；份数/分格式/unrecognized 为窗口口径，"
            "真实值只会更多。")
        if not recognized:
            note += ("窗口内尚无认出的趋势导出，最近一份"
                     "未知（较旧未扫文件里可能有导出，"
                     "不是零份）。")
        note += scope
    elif not recognized:
        note = f"约定目录内尚无认出的趋势导出（数过为零）。{scope}"
    else:
        note = scope
    return {**base, "exists": True, "count": len(recognized),
            "by_format": {
                fmt: sum(1 for r in recognized
                         if r["format"] == fmt)
                for fmt in ("csv", "jsonl")},
            "unrecognized_count": unrecognized,
            "latest": latest,
            "candidate_count": candidate_count,
            "scanned_count": scanned_count,
            "omitted_count": omitted_count,
            "truncated": truncated,
            "note": note}


def doctor_history_view(env: dict | None = None, *,
                        history_dir: Path | str | None = None,
                        export_dir: Path | str | None = None,
                        export_scan_limit: int | None = None,
                        alert_worsened_steps: int | None = None,
                        alert_error_streak: int | None = None) -> dict:
    """doctor snapshot 历史投影：存档份数/最近 level/趋势。

    读法单一事实源（第五十八批）：窗口内每份存档的好坏、
    level 计数与最新一步方向全部来自 swarm_doctor
    history_trend(limit=20)——current 严查契约、legacy 尽力
    读、坏档逐份跳过，与 doctor --trend 同账，本面只把
    结果组装成轻量投影（recent 封顶 10、目录路径不进
    投影、snapshot 正文不回显），不再自读存档另判坏档。
    轻量窗口口径保留：只看最近 20 份，窗口外更早存档只
    进 count 总数。

    目录口径同 doctor 存档（第五十六批）：history_dir 参数
    优先，否则 env AGENT_STACK_DOCTOR_HISTORY_DIR；env 整包
    注入保 hermetic，两者都不给读 os.environ。未配置 =
    存档未 opt-in，计数全 None + note 明说（不是零份）；
    配置了但目录不存在 = 真零份（从未存过档）；目录读不
    出来（是文件/无权限）计数 None + error 明说。只读：
    不建目录、不存档、不跑 doctor。趋势是最新 vs 上一份
    可读存档的方向（history_trend latest_step，same 映射
    本面 stable）与警告数差；最新一份坏档时趋势 unknown，
    不拿旧档冒充最新；可读不足两份 insufficient_data。
    keep 口径同 doctor（env 可调、默认 20，写错明说）。

    趋势告警摘要（第五十九批，`alerts` 键）：判定/进度
    取 history_trend 的 alerts 同账不重判，阈值默认 doctor
    常量（连续 worsened ≥1 步、新 error code 持续 ≥3
    份），alert_worsened_steps/alert_error_streak 参数可调
    并明说来源；阈值非法时告警写未知（其余面照常，不
    静默回默认冒充判定）。控制台只报告不作退出码闸；
    未配置/读不出/无可用样本/最新坏档时告警未知。

    阈值 env 透传（第六十一批）：逐阈值参数 > env
    AGENT_STACK_CONSOLE_ALERT_WORSENED_STEPS /
    AGENT_STACK_CONSOLE_ALERT_ERROR_STREAK > doctor 默认，
    env 与存档目录同包读（env 整包注入保 hermetic，
    overview 经 dependencies_env 透传）；来源随摘要明说
    （混合来源逐项标）。env 写错（非整数/<1）同参数非法
    口径：告警未知带 errors 明说 env 名与原值，不回默认
    冒充判定；参数给定时同名 env 不咨询。

    导出状态（第六十二批，`exports` 键）：趋势导出无登记
    表，本面只扫约定目录一层（export_dir 参数 > env
    AGENT_STACK_DOCTOR_EXPORT_DIR > 存档目录同扫）并验
    .csv/.jsonl 文件头认真导出，报份数/分格式/最近一份；
    未配置计数 None、目录不存在真零、读不出 None+error，
    note 明说导出到别处不可见。历史未配置但导出目录已
    配置时 exports 照常给数。

    导出扫描有界化（第六十三批）：验头只做最近优先窗口，
    export_scan_limit（默认 EXPORT_SCAN_LIMIT=100）封顶
    验头文件数，超限 exports.truncated=true 并明说
    candidate/scanned/omitted 计数与窗口口径，份数是
    下限不冒充全量；窗口内零认出且超限时最近一份未知
    不写真零。export_scan_limit 非法时导出计数 None +
    error，不回默认冒充扫描过。

    上限 env 透传（第六十四批）：export_scan_limit 默认
    None=未给，逐级按参数 > env
    AGENT_STACK_CONSOLE_EXPORT_SCAN_LIMIT > 默认 100
    解析，env 与存档目录同包读（overview 经
    dependencies_env 透传）；来源进
    exports.scan_limit_source 明说。env 写错（非整数/
    <1）同参数非法口径：导出计数 None + error 明说 env
    名与原值，不回默认冒充扫描过；参数给定时 env 不
    咨询。
    """
    from agent_stack.apps.swarm.doctor import (
        HISTORY_DIR_ENV, HISTORY_KEEP_DEFAULT, HISTORY_KEEP_ENV,
        TREND_ALERT_DEFAULT_ERROR_STREAK,
        TREND_ALERT_DEFAULT_WORSENED_STEPS,
        _history_keep, history_trend)

    env = dict(os.environ) if env is None else dict(env)
    if history_dir is not None and str(history_dir).strip():
        root, dir_source = Path(history_dir), "param"
    elif str(env.get(HISTORY_DIR_ENV) or "").strip():
        root = Path(str(env[HISTORY_DIR_ENV]).strip())
        dir_source = "env"
    else:
        root, dir_source = None, "not_configured"
    keep_raw = str(env.get(HISTORY_KEEP_ENV) or "").strip()
    if keep_raw:
        keep, keep_error = _history_keep(keep_raw, HISTORY_KEEP_ENV)
        keep_source = "env"
    else:
        keep, keep_error = HISTORY_KEEP_DEFAULT, None
        keep_source = "default"
    # 告警阈值（第六十一批）：逐阈值参数 > env > doctor
    # 默认常量，来源随摘要明说。非法阈值（参数或 env）不
    # 静默回默认冒充判定——数据面仍按默认阈值读 trend，
    # 告警摘要写未知带 errors。
    thresholds, threshold_source, threshold_errors = \
        _alert_threshold_config(
            env, alert_worsened_steps, alert_error_streak,
            TREND_ALERT_DEFAULT_WORSENED_STEPS,
            TREND_ALERT_DEFAULT_ERROR_STREAK)
    effective = {
        "worsened_steps": TREND_ALERT_DEFAULT_WORSENED_STEPS
        if threshold_errors else thresholds["worsened_steps"],
        "error_code_streak": TREND_ALERT_DEFAULT_ERROR_STREAK
        if threshold_errors else thresholds["error_code_streak"]}
    base = {"configured": root is not None,
            "dir_source": dir_source,
            "exists": None, "count": None, "window_count": None,
            "included_count": None, "legacy_count": None,
            "unreadable_count": None,
            "level_counts": {"ok": None, "warn": None,
                             "error": None},
            "latest": None, "previous_level": None,
            "trend": "unknown", "trend_note": "",
            "warnings_delta": None, "recent": [],
            "recent_truncated": False,
            "keep": keep, "keep_source": keep_source,
            "keep_error": keep_error or "",
            "alerts": _history_alerts_unknown(
                thresholds, threshold_source,
                "趋势告警未知（不是未触发）", threshold_errors),
            "exports": _doctor_exports_status(
                env, root, export_dir,
                scan_limit=export_scan_limit),
            "error": "", "note": "",
            "source": _DOCTOR_HISTORY_SOURCE}
    if root is None:
        base["note"] = (
            "doctor 历史存档未配置（opt-in：swarm-doctor "
            "--archive-dir 或 env AGENT_STACK_DOCTOR_HISTORY_DIR），"
            "存档份数/最近 level 未知，不是零份")
        base["trend_note"] = "未配置存档目录，趋势未知"
        base["alerts"]["note"] = (
            "未配置存档目录，趋势告警未知（不是未触发）；"
            f"阈值口径 worsened ≥{thresholds['worsened_steps']} "
            f"步、新 error 持续 "
            f"≥{thresholds['error_code_streak']} 份"
            f"（{threshold_source}）")
        return base
    trend_data = history_trend(
        root, limit=_DOCTOR_HISTORY_WINDOW,
        alert_worsened_steps=effective["worsened_steps"],
        alert_error_streak=effective["error_code_streak"])
    if trend_data["errors"]:
        # history_trend 的 errors 带目录路径原文，投影只给
        # 失败类别不回显路径（dir_source 已明说来源）。
        detail = trend_data["errors"][0].replace(
            f"（{root}）", "").replace(f"({root})", "")
        base["exists"] = root.exists()
        base["error"] = ("历史存档目录读不出来，份数/level "
                         f"未知：{detail}")
        base["trend_note"] = "存档目录读不出来，趋势未知"
        base["alerts"]["note"] = (
            "存档目录读不出来，趋势告警未知（不是未触发）；"
            f"阈值口径 worsened ≥{thresholds['worsened_steps']} "
            f"步、新 error 持续 "
            f"≥{thresholds['error_code_streak']} 份"
            f"（{threshold_source}）")
        return base
    rows = _history_rows(trend_data)
    readable = [r for r in rows if r["readable"]]
    latest = rows[-1] if rows else None
    if latest is not None and latest["readable"]:
        previous = readable[-2] if len(readable) >= 2 else None
    else:
        # 最新坏档：previous 是它之前最近一份可读（只作参照，
        # 趋势仍 unknown，不冒充最新）。
        previous = readable[-1] if readable else None
    if latest is not None and not latest["readable"]:
        trend = "unknown"
        trend_note = ("最新一份存档读不出来（见 recent），"
                      "趋势未知，不拿旧档冒充最新")
    elif latest is None:
        trend = "insufficient_data"
        trend_note = "尚无存档，无趋势可判"
    elif previous is None:
        trend = "insufficient_data"
        trend_note = "可读存档不足两份，无趋势可判"
    else:
        # 方向取 history_trend 的 latest_step（同账），本面
        # 只做 same→stable 词表映射，不重算 level 高低。
        step = trend_data["level"]["latest_step"]
        trend = {"worsened": "worsened", "improved": "improved",
                 "same": "stable"}.get(step, "unknown")
        trend_note = (f"最新 {latest['level']} vs 上一份可读 "
                      f"{previous['level']}"
                      f"（窗口最近 {len(rows)} 份）")
    warnings_delta = None
    if latest is not None and latest["readable"] \
            and previous is not None:
        warnings_delta = (latest["warnings_count"]
                          - previous["warnings_count"])
    recent = rows[-_DOCTOR_HISTORY_RECENT:]
    return {**base,
            "exists": root.exists(),
            "count": trend_data["archives_total"],
            "window_count": trend_data["considered"],
            "included_count": trend_data["included"],
            "legacy_count": trend_data["legacy_count"],
            "unreadable_count": len(trend_data["skipped"]),
            "level_counts": dict(trend_data["level"]["counts"]),
            "latest": latest,
            "previous_level": previous["level"]
            if previous is not None else None,
            "trend": trend, "trend_note": trend_note,
            "warnings_delta": warnings_delta,
            "recent": recent,
            "recent_truncated": len(rows) > len(recent),
            "alerts": _history_alerts_summary(
                trend_data, thresholds, threshold_source,
                latest_unreadable=latest is not None
                and not latest["readable"],
                threshold_errors=threshold_errors),
            "note": ("存档目录已配置但尚无存档（数过为零）；"
                     "跑 swarm-doctor --archive-dir/--diff-latest "
                     "后才有历史"
                     if not trend_data["archives_total"] else
                     f"趋势/level 计数只覆盖最近 {len(rows)} 份窗口"
                     f"（共 {trend_data['archives_total']} 份，"
                     "与 doctor --trend 同一读法）")}


# ── handoff / 通信账本汇总（第六十七批）──────────────────────────────

def _capped_pairs(counter: dict, cap: int = 20) -> tuple:
    """计数 dict → 封顶明细行（count 降序、名升序定序）+
    other 合计 + truncated。分布明细封顶不丢总数：other
    明说封顶外还有多少，不冒充只有这几类。"""
    rows = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))
    top = [{"name": k, "count": v} for k, v in rows[:cap]]
    other = sum(v for _, v in rows[cap:])
    return top, other, len(rows) > cap


def _deny_category(reason: str) -> str:
    """flows 拒绝理由 → 稳定分类（单一事实源 flows.deny_category，
    拒绝账本落账与本面复核同口径，第六十八批收口）。"""
    from agent_stack.gateways.message.flows import deny_category
    return deny_category(reason)


def _handoff_error_category(error: str) -> str:
    """validate_payload 错误文案 → 稳定分类。"""
    e = str(error or "")
    if e.startswith("缺 from_unit"):
        return "missing_from_unit"
    if e.startswith("outcome 不合法"):
        return "bad_outcome"
    if "缺 task_id" in e or "缺 dispatch_id" in e:
        return "missing_dual_id"
    if "幂等键会歧义" in e:
        return "ambiguous_id"
    return "other"


def _comm_queue_root(queue_root, env_map: dict, env, queue_mod):
    if queue_root is not None:
        return Path(queue_root), "param"
    if str(env_map.get("AGENT_STACK_QUEUE") or "").strip():
        return Path(str(env_map["AGENT_STACK_QUEUE"]).strip()), "env"
    if str(env_map.get("AGENT_STACK_HOME") or "").strip():
        return (Path(str(env_map["AGENT_STACK_HOME"]).strip())
                / ".hermes" / "autonomous" / "message_queue"), "env_home"
    if env is None:
        return queue_mod.queue_root(), "default"
    return None, "unconfigured"


def _scan_comm_files(qroot: Path, cap: int, recent: int, pol,
                     validate_message, deny_category, Q) -> tuple[str, dict]:
    from collections import Counter
    files: list = []
    try:
        for sub in sorted(qroot.iterdir()):
            if sub.is_dir() and not sub.is_symlink():
                files.extend(sub.glob("*.json"))
    except OSError as exc:
        return f"队列目录读不出来：{type(exc).__name__}: {exc}", {}

    def _mtime(p):
        try:
            return p.stat().st_mtime
        except OSError:  # noqa: swallow（stat 失败按最旧排，读时再判坏）
            return 0.0

    files.sort(key=lambda p: (-_mtime(p), str(p)))
    window = files[:cap]
    messages = []
    bad = 0
    for p in window:
        m = Q.QueuedMessage.from_file(p)
        if m is None:
            bad += 1
        else:
            messages.append(m)
    directions: Counter = Counter()
    pairs: Counter = Counter()
    types: Counter = Counter()
    states: Counter = Counter()
    priorities: Counter = Counter()
    read_n = triggering_n = group_n = violations = 0
    denied_reasons: Counter = Counter()
    denied_recent = []
    for m in messages:
        directions[f"{m.sender_kind}->{m.recipient_kind}"] += 1
        pairs[f"{m.sender} -> {m.recipient}"] += 1
        types[m.type or "(空)"] += 1
        states[m.state or "(未认领)"] += 1
        priorities[m.priority or "(空)"] += 1
        read_n += 1 if m.read else 0
        triggering_n += 1 if m.triggering else 0
        if m.recipient_kind.startswith("group:"):
            group_n += 1
        ok_msg, _ = validate_message(m.recipient, m.type)
        if not ok_msg:
            violations += 1
        if pol is not None:
            ok, reason = pol.check_message(m.sender, m.recipient, m.type)
            if not ok:
                cat = deny_category(reason)
                denied_reasons[cat] += 1
                if len(denied_recent) < recent:
                    denied_recent.append({
                        "sender": m.sender,
                        "recipient": m.recipient,
                        "type": m.type, "category": cat})
    pair_rows, pair_other, pair_trunc = _capped_pairs(dict(pairs))
    out = {
        "candidate_count": len(files), "truncated": len(files) > cap,
        "scanned_count": len(window), "count": len(messages),
        "bad_files": bad,
        "directions": dict(sorted(directions.items())),
        "pairs": pair_rows, "pairs_other": pair_other,
        "pairs_truncated": pair_trunc,
        "types": dict(sorted(types.items())),
        "states": dict(sorted(states.items())),
        "priorities": dict(sorted(priorities.items())),
        "read": read_n, "unread": len(messages) - read_n,
        "triggering": triggering_n, "group_recipients": group_n,
        "completion_group_violations": violations,
        "recent": [{"sender": m.sender,
                    "recipient": m.recipient, "type": m.type,
                    "state": m.state, "read": m.read,
                    "timestamp": m.timestamp}
                   for m in messages[:recent]],
    }
    if pol is not None:
        out.update(
            denied=sum(denied_reasons.values()),
            denied_reasons=dict(sorted(denied_reasons.items())),
            denied_recent=denied_recent)
    return "", out


def _collect_comm_ledger(env_map: dict, env, queue_root, policy,
                         cap: int, recent: int) -> dict:
    from agent_stack.gateways.message import denial_ledger as DLEDGER
    from agent_stack.gateways.message import queue as Q
    from agent_stack.gateways.message.flows import (
        CommunicationPolicy, validate_message)
    qroot, root_source = _comm_queue_root(queue_root, env_map, env, Q)
    comm: dict = {"root_source": root_source, "exists": None,
                  "error": "", "candidate_count": None,
                  "scanned_count": None, "truncated": None,
                  "count": None, "bad_files": None,
                  "directions": None, "pairs": None,
                  "pairs_other": None, "pairs_truncated": None,
                  "types": None, "states": None,
                  "priorities": None, "read": None,
                  "unread": None, "triggering": None,
                  "group_recipients": None,
                  "completion_group_violations": None,
                  "policy_enabled": None, "policy_error": "",
                  "denied": None, "denied_reasons": None,
                  "denied_recent": None, "recent": None,
                  "denial_ledger": None}
    # 矩阵解析：参数优先，env 声明次之；声明坏掉明说不回退全通。
    pol = policy
    if pol is None:
        raw_flows = str(env_map.get("AGENT_STACK_COMM_FLOWS")
                        or "").strip()
        if raw_flows:
            try:
                pol = CommunicationPolicy(
                    [s.strip() for s in raw_flows.replace(";", ",")
                     .split(",") if s.strip()])
            except ValueError as exc:
                comm["policy_error"] = (
                    f"AGENT_STACK_COMM_FLOWS 声明非法：{exc}")
    comm["policy_enabled"] = pol is not None

    if qroot is None:
        comm["error"] = ("注入 env 未给 AGENT_STACK_QUEUE/"
                         "AGENT_STACK_HOME，队列根未配置，"
                         "通信计数未知（不是零条消息）")
    elif not qroot.exists():
        comm.update(exists=False, candidate_count=0, scanned_count=0,
                    truncated=False, count=0, bad_files=0,
                    directions={}, pairs=[], pairs_other=0,
                    pairs_truncated=False, types={}, states={},
                    priorities={}, read=0, unread=0, triggering=0,
                    group_recipients=0,
                    completion_group_violations=0, recent=[])
        if pol is not None:
            comm.update(denied=0, denied_reasons={},
                        denied_recent=[])
    elif not qroot.is_dir():
        comm.update(exists=True,
                    error="队列根不是目录，通信计数未知")
    else:
        comm["exists"] = True
        err, payload = _scan_comm_files(
            qroot, cap, recent, pol, validate_message, _deny_category, Q)
        if err:
            comm["error"] = err
        else:
            comm.update(payload)

    # ── 拒绝真账（第六十八批，与复核 denied 并列不相加）──
    denial = DLEDGER.denial_summary(queue_root=qroot, env=env_map,
                                    scan_limit=cap, recent=recent)
    denial.pop("path", None)  # 队列根路径不进投影（同历史面纪律）
    comm["denial_ledger"] = denial
    return comm


def _new_handoff_scan_state() -> dict:
    from collections import Counter
    return {"outcomes": Counter(), "hpairs": Counter(),
            "error_cats": Counter(), "units_scanned": 0,
            "with_handoff": 0, "with_payload": 0, "no_payload": 0,
            "bad_payload": 0, "invalid": 0, "dual_id": 0,
            "duplicate_keys": 0, "corrupt_units": 0,
            "seen_keys": set(), "hrecent": [], "h_truncated": False}


def _accumulate_handoff_payload(st: dict, unit, topic_name: str,
                                raw_payload: dict, recent: int,
                                HandoffPayload, validate_payload,
                                idempotency_key) -> None:
    try:
        payload = HandoffPayload.from_dict(raw_payload)
    except Exception:  # noqa: swallow（坏 payload 计数明说，不拖垮整面）
        st["bad_payload"] += 1
        st["with_payload"] -= 1
        return
    errors = validate_payload(payload)
    if errors:
        st["invalid"] += 1
        for e in errors:
            st["error_cats"][_handoff_error_category(e)] += 1
    st["outcomes"][payload.outcome or "(未声明)"] += 1
    st["hpairs"][f"{payload.from_unit or '?'} -> "
                 f"{payload.to_unit or '?'}"] += 1
    if payload.task_id.strip() and payload.dispatch_id.strip():
        st["dual_id"] += 1
        try:
            key = idempotency_key(payload)
        except ValueError:
            key = ""
        if key:
            if key in st["seen_keys"]:
                st["duplicate_keys"] += 1
            st["seen_keys"].add(key)
    if len(st["hrecent"]) < recent:
        st["hrecent"].append({
            "topic": topic_name, "unit_id": unit.unit_id,
            "from_unit": payload.from_unit,
            "to_unit": payload.to_unit,
            "outcome": payload.outcome,
            "valid": not errors})


def _scan_topic_handoffs(qs, topic_name: str, cap: int, recent: int,
                         st: dict, HandoffPayload, validate_payload,
                         idempotency_key) -> bool:
    if st["units_scanned"] >= cap:
        st["h_truncated"] = True
        return True
    units = qs.list()
    st["corrupt_units"] += len(getattr(qs, "corrupt_units", []) or [])
    for unit in units:
        if st["units_scanned"] >= cap:
            st["h_truncated"] = True
            break
        st["units_scanned"] += 1
        handoff = unit.handoff if isinstance(unit.handoff, dict) else {}
        if not handoff:
            continue
        st["with_handoff"] += 1
        raw_payload = handoff.get("payload")
        if raw_payload is None:
            st["no_payload"] += 1
            continue
        if not isinstance(raw_payload, dict) or not raw_payload:
            st["bad_payload"] += 1
            continue
        st["with_payload"] += 1
        _accumulate_handoff_payload(
            st, unit, topic_name, raw_payload, recent, HandoffPayload,
            validate_payload, idempotency_key)
    return st["h_truncated"]


def _collect_handoff_ledger(store: TopicStore, name: str,
                            cap: int, recent: int) -> dict:
    from agent_stack.agents.handoff_filter import (
        HandoffPayload, idempotency_key, validate_payload)
    from agent_stack.store.quad import QuadStore
    topics = [name] if name else [t.name for t in store.list()]
    st = _new_handoff_scan_state()
    for topic_name in topics:
        qs = QuadStore(store, topic_name)
        if _scan_topic_handoffs(qs, topic_name, cap, recent, st,
                                HandoffPayload, validate_payload,
                                idempotency_key):
            break
    hpair_rows, hpair_other, hpair_trunc = _capped_pairs(dict(st["hpairs"]))
    return {
        "topics_scanned": len(topics),
        "units_scanned": st["units_scanned"],
        "truncated": st["h_truncated"],
        "corrupt_units": st["corrupt_units"],
        "with_handoff": st["with_handoff"],
        "with_payload": st["with_payload"],
        "no_payload": st["no_payload"],
        "bad_payload": st["bad_payload"],
        "invalid": st["invalid"],
        "error_reasons": dict(sorted(st["error_cats"].items())),
        "outcomes": dict(sorted(st["outcomes"].items())),
        "pairs": hpair_rows, "pairs_other": hpair_other,
        "pairs_truncated": hpair_trunc,
        "dual_id_signals": st["dual_id"],
        "duplicate_idempotency_keys": st["duplicate_keys"],
        "recent": st["hrecent"],
    }


def handoff_ledger(store: TopicStore | None = None, name: str = "",
                   *, queue_root: Path | str | None = None,
                   policy=None, env: dict | None = None,
                   limit: int = 2000, recent: int = 10) -> dict:
    """handoff/通信账本只读汇总：方向分布 + 拒绝原因复核。

    通信账：队列存量消息的方向（sender_kind→recipient_kind、
    发送→收件对封顶）、类型/状态/优先级/已读/触发类/群发
    分布，完成类群发违规单列。拒绝两数并列（第六十八批）：
    comm.denial_ledger 是拒绝真账汇总（denial_ledger，
    路径剥除不进投影）；comm.denied 是矩阵启用（policy 参数
    或 env AGENT_STACK_COMM_FLOWS）时存量消息逐条过
    check_message 的复核数——按当前声明会被拒，与真账
    不是同一数。矩阵未启用/声明坏掉 denied 写 None 明说，
    不写 0 冒充没被拒过，真账不受影响照常给。队列根不
    存在真零（从未用过队列），是文件/读不出来计数
    None + error。坏消息文件计数不丢行。

    handoff 账：各 topic（name 给了只扫该 topic）unit 的
    handoff.payload 现场校验汇总——outcome 分布、from→to
    方向对封顶、校验错误分类、双 ID 完成信号数与重复幂等
    键数（重复投递痕迹）、无 payload 的 handoff 数、坏
    payload 形状数。unit 坏账（corrupt_units）计数明说。

    正文纪律：消息 content 与 handoff summary 永不进投影，
    recent 只给方向/类型/状态/outcome 元数据。扫描有界：
    队列文件与 unit 各封顶 limit（队列按 mtime 最近优先），
    超限 truncated 明说窗口口径，计数是窗口内真数不是全量。
    """
    env_map = dict(os.environ) if env is None else dict(env)
    cap = max(1, int(limit))
    comm = _collect_comm_ledger(env_map, env, queue_root, policy, cap, recent)
    handoff_part = _collect_handoff_ledger(
        store or TopicStore(), name, cap, recent)
    return {
        "comm": comm,
        "handoff": handoff_part,
        "note": ("denial_ledger.count 是拒绝真账上的拒绝尝试数"
                 "（落账失败/账本关闭期间的拒绝不在账上，计数"
                 "是下限；账本不存在写 0 只表示账上没有，从未"
                 "拒绝与账本从未启用分不开）；denied 是存量消息"
                 "按当前通信矩阵复核的结果，与真账不是同一数、"
                 "不相加；矩阵未启用时 denied 写未知、真账照常"
                 "给；denial_ledger.trend 逐分类激增判定（近窗对基线"
                 "均值，覆盖不全写 unknown）。handoff 校验错误同为存量 payload 现场"
                 "复核。消息正文与 handoff summary 不进投影"
                 "（真账正文只存指纹）。"),
        "source": ("通信队列存量消息文件 + comm-denial-events.jsonl "
                   "拒绝真账 + 各 topic unit 的 handoff.payload"
                   "（只读汇总，不调模型）"),
    }


# ── 汇总入口 ─────────────────────────────────────────────────────────

_FACE_KEYS = ("gates", "tool_approvals", "panel", "triggers", "a2a",
              "a2a_push", "guardrails", "audit", "session",
              "dependencies", "gateway", "doctor_history",
              "handoff", "orca", "topology")
# schema v1 同版本加法新增面（第五十七批 doctor_history、
# 第六十七批 handoff）：旧 overview 缺可选面仍是当前契约，
# 校验不因缺席报错；新 overview 必带，dashboard 缺席写未知。
_OPTIONAL_FACES = frozenset(("doctor_history", "handoff"))
# overview JSON 契约版本（第五十四批，口径同 swarm_doctor
# SNAPSHOT_SCHEMA_VERSION）：同一版本内只做加法（新增面/键），
# 已有键不删不改名不改类型；破坏性变更才升版。无此字段的旧
# overview 是版本化前遗留形状，见模块头口径。
OVERVIEW_SCHEMA_VERSION = 1
# 遗留形状核心面：版本化前 overview 随批次扩面（audit/session/
# dependencies/gateway/meta 都是后来加的），allow_legacy 只
# 要求最早的面齐、其余有则查形状无则不冒充。
_LEGACY_CORE_FACES = ("gates", "panel", "triggers", "orca",
                      "topology")
_META_SOURCE = ("swarm_overview 逐面计时（第五十二批，本机串行"
                "投影实测，非端到端延迟）")


def _run_face(key: str, fn, *, skipped: bool = False) -> tuple:
    """单面计时+隔离：异常降级该面，不拖垮其余面。

    降级形状与各面既有「读不到」口径对齐：ok=False + error
    （类型名 + redact 脱敏截断消息，防异常文本带出 endpoint/
    密钥原文）+ why 同文（topology 卡读 why）+ source 明说
    是隔离降级；计数键缺席，dashboard 写未知不写假 0。
    只兜 Exception：KeyboardInterrupt/SystemExit 是进程级
    信号，吞掉会让停机/中断失效，必须上抛。
    """
    started = time.perf_counter()
    try:
        value = fn()
    except Exception as exc:  # noqa: swallow（单面隔离降级，error 明说不静默）
        from agent_stack.ports.obslog import redact
        error = f"{type(exc).__name__}: {redact(str(exc))[:300]}"
        value = {"ok": False, "error": error, "why": error,
                 "source": f"swarm_overview 单面隔离：{key} 面投影"
                           "异常，该面计数未知，其余面照常"}
        ok = False
    else:
        ok = True
        error = ""
    elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
    return value, {"elapsed_ms": elapsed_ms, "ok": ok,
                   "skipped": skipped, "timed_out": False,
                   "error": error}


PARALLEL_ENV = "AGENT_STACK_CONSOLE_PARALLEL"
PARALLEL_WORKERS_ENV = "AGENT_STACK_CONSOLE_PARALLEL_WORKERS"
PARALLEL_TIMEOUT_ENV = "AGENT_STACK_CONSOLE_PARALLEL_TIMEOUT_MS"
_PARALLEL_DEFAULT_WORKERS = 4
_PARALLEL_DEFAULT_TIMEOUT_MS = 5000
_PARALLEL_MAX_TIMEOUT_MS = 60000


def _parallel_config(env: dict, parallel, workers, timeout_ms):
    """并行开关/池宽/单面超时解析：参数优先于 env，写错回默认明说。

    返回 (enabled, workers, timeout_ms, config_error)。workers
    上限面数（再宽无面可跑）、下限 1；timeout_ms 10..60000。
    越界/非数不静默钳制：回默认值并在 config_error 明说原值，
    与 doctor 阈值口径一致。串行时 workers/timeout 仍解析上报
    （meta 明示生效口径），但不建线程池。
    """
    errors = []
    if parallel is None:
        enabled = str(env.get(PARALLEL_ENV) or "").strip().lower() \
            in _TRUTHY
    else:
        enabled = bool(parallel)

    def _num(raw, default, lo, hi, label):
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return default
        try:
            value = float(raw)
        except (TypeError, ValueError):  # noqa: swallow（配置写错回默认，config_error 明说）
            errors.append(f"{label}={raw!r} 非数，回默认 {default}")
            return default
        if value != int(value) or not lo <= value <= hi:
            errors.append(
                f"{label}={raw!r} 超出 {lo}..{hi}，回默认 {default}")
            return default
        return int(value)

    eff_workers = _num(
        workers if workers is not None else env.get(PARALLEL_WORKERS_ENV),
        _PARALLEL_DEFAULT_WORKERS, 1, len(_FACE_KEYS), "workers")
    eff_timeout = _num(
        timeout_ms if timeout_ms is not None
        else env.get(PARALLEL_TIMEOUT_ENV),
        _PARALLEL_DEFAULT_TIMEOUT_MS, 10, _PARALLEL_MAX_TIMEOUT_MS,
        "timeout_ms")
    return enabled, eff_workers, eff_timeout, "；".join(errors)


def _run_faces_parallel(specs, skipped_keys, workers, timeout_ms):
    """十五面进有界线程池：单面超时截断明说，结果按面序组装。

    超时口径：每面自并行阶段开始起 timeout_ms 内须完成（含
    排队等待——池宽有界，排队本身就是慢，截断明说不假装跑过）。
    收集恒按 specs 面序：先完成慢面不挡已完成面（result 对已
    完成 future 立即返回），failed 序与完成序无关。超时面降级
    形状同 _run_face 异常面（ok=False + error/why/source、
    计数缺席），meta 面 timed_out=True、elapsed_ms 为实际等到
    截断的墙钟。线程不可强杀：已在跑的超时面后台跑完结果
    丢弃（各面只读），未启动的取消；shutdown(wait=False) 让
    overview 按时返回，进程退出时解释器仍会等残余线程收尾。
    KeyboardInterrupt/SystemExit 自 future 上抛不吞。
    """
    results: dict = {}
    started = time.perf_counter()
    deadline = started + timeout_ms / 1000
    executor = ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="swarm-overview")
    futures = {key: executor.submit(_run_face, key, fn)
               for key, fn in specs if key not in skipped_keys}
    try:
        for key, fn in specs:
            if key in skipped_keys:
                results[key] = _run_face(key, fn, skipped=True)
                continue
            remaining = deadline - time.perf_counter()
            try:
                results[key] = futures[key].result(
                    timeout=max(remaining, 0.0))
            except _FutureTimeout:  # noqa: swallow（单面超时截断降级，error 明说不静默）
                cancelled = futures[key].cancel()
                fate = ("未启动已取消" if cancelled else
                        "后台线程仍在跑（线程不可强杀），结果丢弃")
                error = (f"TimeoutError: {key} 面投影超过 "
                         f"{timeout_ms} ms 已截断（{fate}）")
                value = {"ok": False, "error": error, "why": error,
                         "source": f"swarm_overview 并行投影：{key} 面"
                                   "单面超时截断，该面计数未知，"
                                   "其余面照常"}
                elapsed_ms = round(
                    (time.perf_counter() - started) * 1000, 3)
                results[key] = (value, {
                    "elapsed_ms": elapsed_ms, "ok": False,
                    "skipped": False, "timed_out": True,
                    "error": error})
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    return results


def swarm_overview(store: TopicStore | None = None, name: str = "",
                   *, life: Path | None = None,
                   a2a_push_path: Path | str | None = None,
                   trigger_ledger_path: Path | str | None = None,
                   session_db_path: Path | str | None = None,
                   dependencies_env: dict | None = None,
                   gateway_config_dir: Path | str | None = None,
                   doctor_history_dir: Path | str | None = None,
                   doctor_export_dir: Path | str | None = None,
                   doctor_export_scan_limit: int | None = None,
                   handoff_queue_root: Path | str | None = None,
                   dependency_probe_orca_version: bool | None = None,
                   orca_enabled: bool | None = None,
                   orca_driver=None, orca_opts: dict | None = None,
                   orca_cwd=None,
                   parallel: bool | None = None,
                   parallel_workers: int | None = None,
                   parallel_timeout_ms: int | None = None) -> dict:
    """控制台 swarm 面一页数据。name 给了才带单 topic 拓扑。

    orca 面默认随 AGENT_STACK_ORCA_CONSOLE_QUERY 开关：关时
    orca_tasks 不调 CLI，依赖面也不跑 Orca --version（版本
    写未探测/未知）；开关开且未注入测试 driver 时依赖面才
    探测版本（Hermes 跟随同一开关）。dependencies_env 可
    整包注入（测试 hermetic，不偷读真 env），同包 env 也
    喂 gateway 面与 doctor 历史面（存档目录与告警阈值
    AGENT_STACK_CONSOLE_ALERT_WORSENED_STEPS /
    AGENT_STACK_CONSOLE_ALERT_ERROR_STREAK 同包读，
    第六十一批；env 写错告警写未知不回默认冒充）；
    gateway_config_dir 注入配置目录
    （providers/agents/life/runtime.json 同目录口径）；
    doctor_history_dir 注入存档目录覆盖 env；
    doctor_export_dir 注入趋势导出扫描目录（第六十二批，
    缺省 env AGENT_STACK_DOCTOR_EXPORT_DIR 同包读、再缺省
    与存档目录同扫，导出状态进 doctor_history.exports）；
    doctor_export_scan_limit 封顶导出验头文件数（第六十
    三批，默认 EXPORT_SCAN_LIMIT=100，超限只验最近窗口
    并 truncated 明说；第六十四批起默认 None=未给，
    参数 > env AGENT_STACK_CONSOLE_EXPORT_SCAN_LIMIT
    同包读 > 默认 100，env 写错导出计数未知明说）；
    dependency_probe_orca_version 显式给值时覆盖上述推导；
    handoff_queue_root 注入通信队列根（第六十七批，缺省
    env AGENT_STACK_QUEUE / AGENT_STACK_COMM_FLOWS 同包读，
    handoff 面方向分布与拒绝复核口径见 handoff_ledger）。

    十五面逐面计时+错误隔离（第五十二批起，第五十七批扩
    doctor 历史面、第六十七批扩 handoff 面）：单面异常只
    降级该面（见 _run_face），
    顶层 meta 给每面 elapsed_ms/ok/skipped/error、失败面
    清单、最慢面与串行总耗时；未选主题 topology 不跑
    （skipped=True、值 None 旧口径不变，不计入最慢面）。
    meta 不是数据面，是投影自述。

    并行投影（第五十三批）：parallel=None 时读 env 包
    AGENT_STACK_CONSOLE_PARALLEL（与 dependencies_env 同包，
    注入时保 hermetic），默认关=串行旧口径；开时有界线程池
    （parallel_workers/AGENT_STACK_CONSOLE_PARALLEL_WORKERS，
    默认 4）+ 单面超时截断（parallel_timeout_ms/
    AGENT_STACK_CONSOLE_PARALLEL_TIMEOUT_MS，默认 5000 ms，
    串行时不截断）。meta.mode 明示 serial/parallel，
    wall_elapsed_ms 是整页墙钟、total_elapsed_ms 是各面耗时
    和；超时面进 failed_faces 与 timed_out_faces 并明说。

    顶层首键 schema_version（第五十四批，当前 1）：JSON
    契约版本，同版本只做加法，口径见模块头；消费方校验
    用 validate_overview。
    """
    store = store or TopicStore()
    dep_env = dict(os.environ) if dependencies_env is None \
        else dict(dependencies_env)
    if dependency_probe_orca_version is None:
        query_enabled = orca_enabled if orca_enabled is not None else \
            str(dep_env.get(ORCA_QUERY_ENV) or "").strip().lower() \
            in _TRUTHY
        dependency_probe_orca_version = bool(
            query_enabled and orca_driver is None)
    enabled, workers, timeout_ms, config_error = _parallel_config(
        dep_env, parallel, parallel_workers, parallel_timeout_ms)

    def face_store():
        # 并行时 store 面各用独立 TopicStore（同 root）：list()
        # 会写实例 corrupt_topics，共享实例跨线程竞态；串行
        # 旧口径用注入实例本身。
        return TopicStore(store.root) if enabled else store

    specs = [
        ("gates", lambda: pending_gates(life=life)),
        ("tool_approvals", lambda: pending_tool_approvals(life=life)),
        ("panel", lambda: panel_summary(face_store(), name)),
        ("triggers", lambda: triggers_view(
            face_store(), ledger_path=trigger_ledger_path)),
        ("a2a", lambda: a2a_delegations(face_store(), name)),
        ("a2a_push", lambda: a2a_push_events(path=a2a_push_path)),
        ("guardrails", lambda: guardrail_summary(face_store(), name)),
        ("audit", lambda: audit_ledger(life=life)),
        ("session", lambda: session_items_view(path=session_db_path)),
        ("dependencies", lambda: dependencies_view(
            dep_env,
            probe_orca_version=dependency_probe_orca_version,
            config_dir=gateway_config_dir)),
        ("gateway", lambda: gateway_view(
            dep_env, config_dir=gateway_config_dir)),
        ("doctor_history", lambda: doctor_history_view(
            dep_env, history_dir=doctor_history_dir,
            export_dir=doctor_export_dir,
            export_scan_limit=doctor_export_scan_limit)),
        ("handoff", lambda: handoff_ledger(
            face_store(), name, queue_root=handoff_queue_root,
            env=None if dependencies_env is None else dep_env)),
        ("orca", lambda: orca_tasks(
            enabled=orca_enabled, driver=orca_driver,
            opts=orca_opts, cwd=orca_cwd)),
        ("topology", lambda: unit_topology(face_store(), name)
         if name else None),
    ]
    skipped_keys = {"topology"} if not name else set()
    wall_started = time.perf_counter()
    if enabled:
        results = _run_faces_parallel(
            specs, skipped_keys, workers, timeout_ms)
    else:
        results = {key: _run_face(key, fn, skipped=key in skipped_keys)
                   for key, fn in specs}
    wall_ms = round((time.perf_counter() - wall_started) * 1000, 3)
    # 契约版本首键（第五十四批，同 doctor snapshot）：消费方
    # 先看 schema_version 再读面，遗留/新版形状不硬读。
    out: dict = {"schema_version": OVERVIEW_SCHEMA_VERSION}
    faces: dict = {}
    for key in _FACE_KEYS:
        out[key], faces[key] = results[key]
    failed = [k for k in _FACE_KEYS if not faces[k]["ok"]]
    timed_out = [k for k in _FACE_KEYS if faces[k]["timed_out"]]
    ran = [k for k in _FACE_KEYS if not faces[k]["skipped"]]
    slowest = max(ran, key=lambda k: faces[k]["elapsed_ms"]) \
        if ran else None
    source = _META_SOURCE if not enabled else (
        "swarm_overview 逐面计时（第五十三批，本机并行投影实测，"
        f"workers={workers}，单面超时 {timeout_ms} ms 截断明说，"
        "非端到端延迟）")
    out["meta"] = {
        "face_count": len(_FACE_KEYS),
        "ok_count": len(_FACE_KEYS) - len(failed),
        "failed_faces": failed,
        "timed_out_faces": timed_out,
        "mode": "parallel" if enabled else "serial",
        "workers": workers if enabled else 1,
        "timeout_ms": timeout_ms if enabled else None,
        "parallel_config_error": config_error,
        "total_elapsed_ms": round(
            sum(faces[k]["elapsed_ms"] for k in _FACE_KEYS), 3),
        "wall_elapsed_ms": wall_ms,
        "slowest_face": slowest,
        "faces": faces,
        "source": source,
    }
    return out


# overview 契约的顶层形状（第五十四批，第五十七批加法扩面）：
# 十五面分开钉类型（topology 未选主题为 None，其余恒 dict，
# 单面隔离降级也是 dict）；未知新键/新面允许（同版本加法
# 演进，消费方忽略不认识的键），已有键缺失/改类型是契约
# 破坏，校验当场报。_OPTIONAL_FACES 是同版本后来加的面：
# 旧 overview 缺席仍过校验，在场则查类型/meta 行。
_META_MODES = ("serial", "parallel")


def _is_number(value) -> bool:
    # bool 是 int 子类，耗时/计数不认 bool；NaN 的 >= 比较恒
    # False，顺带被非负检查挡下。
    return isinstance(value, (int, float)) \
        and not isinstance(value, bool)


def _validate_meta_scalars(meta: dict, errors: list) -> None:
    for key in ("face_count", "ok_count", "workers"):
        value = meta.get(key)
        if isinstance(value, bool) or not isinstance(value, int) \
                or value < 0:
            errors.append(f"meta.{key} 不是非负整数（{value!r}）")
    if meta.get("mode") not in _META_MODES:
        errors.append(f"meta.mode 非法（{meta.get('mode')!r}，"
                      f"应在 {_META_MODES} 内）")
    timeout = meta.get("timeout_ms")
    if timeout is not None and not (_is_number(timeout)
                                    and timeout > 0):
        errors.append(f"meta.timeout_ms 非法（{timeout!r}，"
                      "应为正数或 null）")
    for key in ("total_elapsed_ms", "wall_elapsed_ms"):
        value = meta.get(key)
        if not (_is_number(value) and value >= 0):
            errors.append(f"meta.{key} 不是非负数（{value!r}）")
    if not isinstance(meta.get("parallel_config_error"), str):
        errors.append("meta.parallel_config_error 缺失或不是 str")


def _validate_meta_face(key: str, face: dict, errors: list) -> None:
    elapsed = face.get("elapsed_ms")
    if not (_is_number(elapsed) and elapsed >= 0):
        errors.append(f"meta.faces.{key}.elapsed_ms "
                      f"不是非负数（{elapsed!r}）")
    for flag in ("ok", "skipped", "timed_out"):
        if not isinstance(face.get(flag), bool):
            errors.append(f"meta.faces.{key}.{flag} 不是 bool")
    if not isinstance(face.get("error"), str):
        errors.append(f"meta.faces.{key}.error 不是 str")


def _validate_meta_faces(meta: dict, errors: list) -> dict:
    faces = meta.get("faces")
    if not isinstance(faces, dict):
        errors.append("meta.faces 缺失或不是 dict")
        faces = {}
    for key in _FACE_KEYS:
        face = faces.get(key)
        if not isinstance(face, dict):
            if key not in _OPTIONAL_FACES or key in faces:
                errors.append(f"meta.faces.{key} 缺失或不是 dict")
            continue
        _validate_meta_face(key, face, errors)
    return faces


def _validate_meta_lists(meta: dict, faces: dict, errors: list) -> None:
    for key in ("failed_faces", "timed_out_faces"):
        names = meta.get(key)
        if not isinstance(names, list) or any(
                not isinstance(n, str) for n in names):
            errors.append(f"meta.{key} 缺失或不是 str list")
        elif any(n not in faces for n in names):
            errors.append(f"meta.{key} 含 meta.faces 没有的面"
                          f"（{names!r}）")
    slowest = meta.get("slowest_face")
    if slowest is not None and slowest not in faces:
        errors.append(f"meta.slowest_face 不是已知面"
                      f"（{slowest!r}）")


def _validate_meta_counts(meta: dict, faces: dict, errors: list) -> None:
    # 计数自洽（生产方不变量，同版本加面仍成立）：截断/篡改
    # 的 meta 在这里现形，不让消费方拿错计数当真。
    face_count = meta.get("face_count")
    if isinstance(face_count, int) \
            and not isinstance(face_count, bool) \
            and isinstance(faces, dict) and faces \
            and face_count != len(faces):
        errors.append(f"meta.face_count={face_count} 与 "
                      f"meta.faces 面数 {len(faces)} 不一致")
    ok_count = meta.get("ok_count")
    failed = meta.get("failed_faces")
    if isinstance(ok_count, int) and not isinstance(ok_count, bool) \
            and isinstance(face_count, int) \
            and isinstance(failed, list) \
            and ok_count != face_count - len(failed):
        errors.append(f"meta.ok_count={ok_count} 与 face_count"
                      f"-len(failed_faces) 不一致")


def _validate_meta(meta, errors: list) -> None:
    """meta 自述形状：计数/模式/逐面耗时，坏一处报一处。"""
    if not isinstance(meta, dict):
        errors.append("meta 缺失或不是 dict")
        return
    _validate_meta_scalars(meta, errors)
    faces = _validate_meta_faces(meta, errors)
    _validate_meta_lists(meta, faces, errors)
    _validate_meta_counts(meta, faces, errors)

def validate_overview(ov, *, allow_legacy: bool = False) -> list:
    """校验 overview 是否符合当前 JSON 契约，返回错误清单（空=过）。

    allow_legacy=True 时无 schema_version 的版本化前遗留形状
    不因缺版本报错，且只要求核心面齐（新面/meta 有则查形状、
    无则不冒充）；默认严格，缺版本/缺面即报错。高于支持
    版本的 overview 明确报错不硬读——新契约可能已改语义，
    消费方须先升级。JSON 不可序列化同样是契约破坏
    （/api/console/swarm 发不出去），一并报。
    """
    errors: list[str] = []
    if not isinstance(ov, dict):
        return [f"overview 不是 dict（{type(ov).__name__}）"]
    version = ov.get("schema_version")
    legacy = version is None and allow_legacy
    if version is None:
        if not allow_legacy:
            errors.append(
                "缺 schema_version（版本化前遗留形状，"
                "不能假装当前契约；尽力读核心面用 allow_legacy）")
    elif isinstance(version, bool) or not isinstance(version, int):
        errors.append(f"schema_version 不是整数（{version!r}）")
    elif version < 1:
        errors.append(f"schema_version 非法（{version}）")
    elif version > OVERVIEW_SCHEMA_VERSION:
        errors.append(
            f"schema_version={version} 高于本模块支持的 "
            f"{OVERVIEW_SCHEMA_VERSION}，先升级消费方再读")
    required = _LEGACY_CORE_FACES if legacy else tuple(
        k for k in _FACE_KEYS if k not in _OPTIONAL_FACES)
    for key in _FACE_KEYS:
        if key not in ov:
            if key in required:
                errors.append(f"{key} 面缺失")
            continue
        value = ov[key]
        if key == "topology":
            if value is not None and not isinstance(value, dict):
                errors.append("topology 面不是 dict 或 null")
        elif not isinstance(value, dict):
            errors.append(f"{key} 面不是 dict")
    if "meta" in ov or not legacy:
        _validate_meta(ov.get("meta"), errors)
    try:
        json.dumps(ov, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        errors.append(f"JSON 不可序列化：{exc}")
    return errors


def overview_schema_compatibility(ov) -> dict:
    """消费方判 overview 契约状态：current/legacy/newer/invalid。

    只判版本面不查全形状（全查用 validate_overview）；legacy
    是无 schema_version 但带核心面的版本化前遗留形状，只能
    尽力读、不能假装当前契约。
    """
    base = {"supported_schema_version": OVERVIEW_SCHEMA_VERSION}
    if not isinstance(ov, dict):
        return {**base, "status": "invalid", "schema_version": None,
                "note": "overview 不是 dict"}
    version = ov.get("schema_version")
    if version is None:
        if all(k in ov for k in _LEGACY_CORE_FACES):
            return {**base, "status": "legacy_unversioned",
                    "schema_version": None,
                    "note": "版本化前遗留形状，只能尽力读核心面，"
                            "新面/meta 可能缺席"}
        return {**base, "status": "invalid", "schema_version": None,
                "note": "缺 schema_version 且核心面不全"}
    if isinstance(version, bool) or not isinstance(version, int) \
            or version < 1:
        return {**base, "status": "invalid",
                "schema_version": version,
                "note": "schema_version 不是正整数"}
    if version > OVERVIEW_SCHEMA_VERSION:
        return {**base, "status": "newer",
                "schema_version": version,
                "note": "高于本模块支持版本，先升级消费方再读，"
                        "不硬读新契约"}
    return {**base, "status": "current", "schema_version": version,
            "note": "当前契约；同版本只做加法，未知键忽略"}


# overview diff（第五十六批，口径同 swarm_doctor snapshot diff
# 第五十四批）：diff 自身形状带版本，同版本只做加法。深 diff/
# 脱敏/封顶复用 swarm_doctor 的 diff 助手（单一事实源，脱敏
# 口径不许两处漂移），本模块只定 overview 的面清单、耗时噪声
# 排除与失败面 verdict。
OVERVIEW_DIFF_SCHEMA_VERSION = 1
_DIFF_FACE_LABELS = {
    "gates": "decision gate", "tool_approvals": "工具审批",
    "panel": "checker 面板", "triggers": "触发源",
    "a2a": "A2A 委派", "a2a_push": "A2A push",
    "guardrails": "guardrail 预筛", "audit": "审计账本",
    "session": "session 历史", "dependencies": "依赖/版本",
    "gateway": "gateway/magpie",
    "doctor_history": "doctor 历史",
    "handoff": "handoff/通信账本", "orca": "Orca",
    "topology": "unit 拓扑", "meta": "投影自述",
}
# meta 耗时噪声键：单次投影墙钟实测，进 diff 只会每次全红；
# slowest_face 随抖动漂移同样排除（mode/workers/timeout/
# ok/skipped/timed_out/error 是状态，照报）。
_META_VOLATILE_KEYS = ("total_elapsed_ms", "wall_elapsed_ms",
                       "slowest_face", "source")


def _strip_volatile(value):
    """深拷贝并剔除墙钟派生键（wait_seconds 每秒自增）。

    elapsed_ms 由 doctor diff 的 volatile 集在 walk 时排除，
    这里只剔它不认的 wait_seconds；不改原 overview。
    """
    if isinstance(value, dict):
        return {k: _strip_volatile(v) for k, v in value.items()
                if k != "wait_seconds"}
    if isinstance(value, list):
        return [_strip_volatile(v) for v in value]
    return value


def _strip_meta_volatile(meta):
    if not isinstance(meta, dict):
        return meta
    out = {k: v for k, v in meta.items()
           if k not in _META_VOLATILE_KEYS}
    faces = out.get("faces")
    if isinstance(faces, dict):
        out["faces"] = {
            k: ({kk: vv for kk, vv in face.items()
                 if kk != "elapsed_ms"}
                if isinstance(face, dict) else face)
            for k, face in faces.items()}
    return out


def _failed_faces(ov) -> list | None:
    """meta.failed_faces 真数；meta 缺席/坏形状写 None 不冒充无失败。"""
    if not isinstance(ov, dict) \
            or not isinstance(ov.get("meta"), dict):
        return None
    failed = ov["meta"].get("failed_faces")
    if not isinstance(failed, list) or any(
            not isinstance(n, str) for n in failed):
        return None
    return list(failed)


def _overview_diff_side(ov) -> tuple[dict, list]:
    """一侧可比性：current 严查契约，legacy 尽力，余者不可比。"""
    compat = overview_schema_compatibility(ov)
    side = {"schema_version": compat["schema_version"],
            "compatibility": compat["status"],
            "failed_faces": _failed_faces(ov)}
    if compat["status"] == "current":
        return side, validate_overview(ov)
    if compat["status"] == "legacy_unversioned":
        return side, []
    return side, [f"{compat['status']}：{compat['note']}"]


def diff_overviews(before, after) -> dict:
    """对比两份 overview，返回脱敏变化摘要（只读纯函数）。

    comparable=False 时 errors 明说原因、faces 不硬比（空面
    不冒充无变化）。verdict：worsened（新增失败面）/ improved
    （失败面消失且无新增）/ changed（面或 meta 有变化）/
    unchanged / incomparable；任一侧失败面未知（legacy 无
    meta）时 verdict 不靠失败面升降档，只判 changed/unchanged
    并在 notes 明说。未知新键/新面不比（同版本加法）。
    """
    from agent_stack.apps.swarm.doctor import (
        _DIFF_ENTRY_CAP, _diff_entry, _diff_value, _diff_walk)
    side_b, errors_b = _overview_diff_side(before)
    side_a, errors_a = _overview_diff_side(after)
    errors = [f"before {e}" for e in errors_b] \
        + [f"after {e}" for e in errors_a]
    notes = ["耗时噪声不进 diff：meta elapsed/total/wall/"
             "slowest 与各面 wait_seconds 是墙钟实测/派生；"
             "mode/workers/timeout/ok/skipped/timed_out/"
             "error 变化照报",
             "自由文本已脱敏（密钥打码、路径只留末段、敏感键"
             "整值脱敏），容器只报形状；未知新键/新面不比"]
    for tag, side in (("before", side_b), ("after", side_a)):
        if side["compatibility"] == "legacy_unversioned":
            notes.append(f"{tag} 是未版本化遗留形状：尽力比核心"
                         "面，缺席面按新增报")
        if side["failed_faces"] is None and not errors:
            notes.append(f"{tag} 失败面未知（meta 缺席/坏形状），"
                         "verdict 不靠失败面升降档")
    base = {"diff_schema_version": OVERVIEW_DIFF_SCHEMA_VERSION,
            "before": side_b, "after": side_a,
            "comparable": not errors, "errors": errors,
            "notes": notes}
    if errors:
        return {**base, "failed_faces": None, "faces": {},
                "summary": {"verdict": "incomparable",
                            "faces_changed": [],
                            "entries_total": 0,
                            "omitted_total": 0}}
    failed_b, failed_a = side_b["failed_faces"], \
        side_a["failed_faces"]
    if failed_b is None or failed_a is None:
        failed = {"before": failed_b, "after": failed_a,
                  "added": None, "resolved": None,
                  "persisting": None}
    else:
        failed = {
            "before": failed_b, "after": failed_a,
            "added": [f for f in _FACE_KEYS
                      if f in failed_a and f not in failed_b],
            "resolved": [f for f in _FACE_KEYS
                         if f in failed_b and f not in failed_a],
            "persisting": [f for f in _FACE_KEYS
                           if f in failed_b and f in failed_a]}
    faces: dict[str, dict] = {}
    state = {"omitted": 0}
    entries_total = 0
    for face in (*_FACE_KEYS, "meta"):
        entries: list = []
        omitted_before = state["omitted"]
        if face not in before and face not in after:
            faces[face] = {"label": _DIFF_FACE_LABELS[face],
                           "changed": False, "entries": [],
                           "omitted": 0, "absent_both": True}
            continue
        strip = _strip_meta_volatile if face == "meta" \
            else _strip_volatile
        if face not in before or face not in after:
            kind = "added" if face in after else "removed"
            present = strip(after.get(face) if face in after
                            else before.get(face))
            _diff_entry(entries, state, face, kind,
                        None if kind == "added"
                        else _diff_value(face, present),
                        _diff_value(face, present)
                        if kind == "added" else None)
        else:
            _diff_walk(face, face, strip(before[face]),
                       strip(after[face]), entries, state)
        entries_total += len(entries)
        faces[face] = {"label": _DIFF_FACE_LABELS[face],
                       "changed": bool(entries)
                       or state["omitted"] > omitted_before,
                       "entries": entries,
                       "omitted": state["omitted"] - omitted_before}
    faces_changed = [f for f in (*_FACE_KEYS, "meta")
                     if faces[f]["changed"]]
    if failed["added"]:
        verdict = "worsened"
    elif failed["resolved"]:
        verdict = "improved"
    elif faces_changed:
        verdict = "changed"
    else:
        verdict = "unchanged"
    return {**base, "failed_faces": failed, "faces": faces,
            "summary": {"verdict": verdict,
                        "faces_changed": faces_changed,
                        "entries_total": entries_total,
                        "omitted_total": state["omitted"],
                        "entry_cap": _DIFF_ENTRY_CAP}}


def render_overview_diff_text(diff: dict) -> str:
    """diff_overviews 结果的文本形态（已脱敏，可直接贴报告）。"""
    from agent_stack.apps.swarm.doctor import _diff_fmt
    if not diff.get("comparable"):
        lines = ["swarm overview diff: 不可比"]
        lines += [f"  - {e}" for e in diff.get("errors") or []]
        return "\n".join(lines)
    failed = diff["failed_faces"]
    lines = [f"swarm overview diff: {diff['summary']['verdict']}"]
    if failed["added"] is None:
        lines.append("  失败面未知（任一侧 meta 缺席/坏形状）")
    else:
        if failed["added"]:
            lines.append("  新增失败面: "
                         + ", ".join(failed["added"]))
        if failed["resolved"]:
            lines.append("  消失失败面: "
                         + ", ".join(failed["resolved"]))
        if failed["persisting"]:
            lines.append("  持续失败面: "
                         + ", ".join(failed["persisting"]))
    for face in diff["summary"]["faces_changed"]:
        block = diff["faces"][face]
        lines.append(f"{block['label']}（{face}）:")
        for e in block["entries"]:
            if e["kind"] == "added":
                lines.append(f"  + {e['path']}: "
                             f"{_diff_fmt(e['after'])}")
            elif e["kind"] == "removed":
                lines.append(f"  - {e['path']}: "
                             f"{_diff_fmt(e['before'])}")
            else:
                lines.append(f"  ~ {e['path']}: "
                             f"{_diff_fmt(e['before'])} → "
                             f"{_diff_fmt(e['after'])}")
        if block["omitted"]:
            lines.append(f"  …另有 {block['omitted']} 条变化因"
                         "条目封顶省略")
    if diff["summary"]["verdict"] == "unchanged":
        lines.append("  无变化（耗时抖动不计）")
    return "\n".join(lines)
