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
from agent_stack.apps.swarm.views_common import (
    heapq,
    json,
    os,
    _stat,
    time,
    ThreadPoolExecutor,
    _FutureTimeout,
    datetime,
    Path,
    TopicStore,
    _guardrail_build_ledger,
    _guardrail_new_acc,
    _guardrail_scan_topic,
    ORCA_QUERY_ENV,
    _TRUTHY,
    _parse_ts,
)
from agent_stack.apps.swarm.views_activity import (
    _GATE_STATUSES,
    _GATES_SOURCE,
    _gates_unavailable,
    _gate_expired_item,
    _gate_pending_item,
    pending_gates,
    _PANEL_WORDS,
    _PANEL_TOPOLOGIES,
    _PANEL_SEVERITIES,
    _panel_bucket,
    _panel_int,
    _panel_accumulate_votes,
    _panel_accumulate_defects,
    _panel_accumulate_meta,
    _panel_ledger,
    _event_switch,
    _trigger_source_row,
    triggers_view,
    _is_tool_approval,
    pending_tool_approvals,
    _A2A_EVENTS,
    a2a_delegations,
    _a2a_push_accumulate,
    _a2a_push_recent,
    a2a_push_events,
    _orca_unavailable,
    orca_tasks,
)
from agent_stack.apps.swarm.views_system import (
    _DEPENDENCIES_SOURCE,
    _dep_warn,
    _dep_orca_item,
    _dep_hermes_item,
    _dep_agents_sdk_item,
    _dep_otel_item,
    _dep_tiktoken_item,
    dependencies_view,
    _GATEWAY_SOURCE,
    _GATEWAY_CAP,
    _gw_endpoint,
    _gw_credential,
    _gw_issues,
    _gw_provider_rows,
    _gw_driver_rows,
    _gw_config_out,
    _gw_issue_counts,
    gateway_view,
    _AUDIT_SOURCE,
    _audit_unavailable,
    audit_ledger,
    _SESSION_SOURCE,
    session_items_view,
)
from agent_stack.apps.swarm.views_handoff import (
    _capped_pairs,
    _deny_category,
    _handoff_error_category,
    _comm_queue_root,
    _scan_comm_files,
    _new_handoff_scan_state,
    _accumulate_handoff_payload,
    _scan_topic_handoffs,
    _collect_handoff_ledger,
)
from agent_stack.apps.swarm.views_doctor import (
    _archived_at,
    _history_rows,
    _history_alerts_unknown,
    _alert_threshold_config,
    _probe_export_file,
    _doctor_exports_root,
    _doctor_history_compare,
)
from agent_stack.apps.swarm.views_overview import (
    _run_face,
    _run_faces_parallel,
)
from agent_stack.apps.swarm.views_contract import (
    _META_MODES,
    _is_number,
    _validate_meta_scalars,
    _validate_meta_face,
    _validate_meta_faces,
    _validate_meta_lists,
    _validate_meta_counts,
    _validate_meta,
    validate_overview,
    overview_schema_compatibility,
    OVERVIEW_DIFF_SCHEMA_VERSION,
    _DIFF_FACE_LABELS,
    _META_VOLATILE_KEYS,
    _strip_volatile,
    _strip_meta_volatile,
    _failed_faces,
    _overview_diff_side,
    _diff_failed_faces,
    _diff_face_result,
    _diff_verdict,
    diff_overviews,
    render_overview_diff_text,
)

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

# ── guardrail 助手已拆至 guardrail_ledger.py；此处保留公开入口与裁决 payload ──


def _reason_list(raw) -> list[str]:
    from agent_stack.apps.swarm.guardrail_ledger import reason_list
    return reason_list(raw)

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
    ledger = _guardrail_build_ledger(
        acc, names, per_key_limit,
        adjudication_payload=_guardrail_adjudication_payload)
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

def _history_error_codes(error_rule: dict):
    """new_error_code_persistent 规则的 codes 副本与最长新错误连击。"""
    codes = [dict(c) for c in error_rule.get("codes") or []
             if isinstance(c, dict)]
    longest_new = max(
        (c["streak"] for c in codes
         if c.get("is_new_error")
         and isinstance(c.get("streak"), int)), default=0)
    return codes, longest_new


def _history_worsened_block(worsened: dict, thresholds: dict) -> dict:
    """连续恶化规则的控制台块（steps 做浅拷贝）。"""
    return {
        "triggered": bool(worsened.get("triggered")),
        "observed_steps": worsened.get("observed_steps"),
        "threshold": worsened.get(
            "threshold", thresholds["worsened_steps"]),
        "broken_by_skipped": bool(
            worsened.get("broken_by_skipped")),
        "steps": [dict(s) for s in worsened.get("steps") or []]}


def _history_new_error_block(error_rule: dict, codes: list,
                             longest_new: int, thresholds: dict) -> dict:
    """新错误 code 持续规则的控制台块。"""
    return {
        "triggered": bool(error_rule.get("triggered")),
        "threshold": error_rule.get(
            "threshold", thresholds["error_code_streak"]),
        "longest_new_streak": longest_new,
        "codes": codes,
        "codes_total": error_rule.get("codes_total"),
        "codes_omitted": error_rule.get("codes_omitted")}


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
    codes, longest_new = _history_error_codes(error_rule)
    triggered = bool(alerts.get("triggered"))
    summary = {
        "status": "triggered" if triggered else "not_triggered",
        "triggered": triggered,
        "thresholds": dict(thresholds),
        "threshold_source": threshold_source,
        "reasons": list(alerts.get("reasons") or []),
        "errors": [],
        "worsened": _history_worsened_block(worsened, thresholds),
        "new_error_codes": _history_new_error_block(
            error_rule, codes, longest_new, thresholds),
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

def _export_scan_window(root: Path, scan_limit: int):
    # 最近优先有界窗口：同后缀普通文件只以大小 scan_limit 的堆保留最近的，
    # 候选总数照数；非普通文件不占验头名额、全量计 unrecognized。
    window: list = []
    candidate_count = 0
    unrecognized = 0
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
        item = (stat.st_mtime, entry.name, entry, suffix, stat.st_size)
        if len(window) < scan_limit:
            heapq.heappush(window, item)
        elif item[:2] > window[0][:2]:
            heapq.heapreplace(window, item)
    return window, candidate_count, unrecognized

def _export_recognized(window: list) -> tuple[list[dict], int]:
    recognized: list[dict] = []
    unrecognized = 0
    for mtime, name, entry, suffix, size in window:
        version = _probe_export_file(entry, suffix)
        if version is None:
            unrecognized += 1
            continue
        recognized.append({
            "name": name, "format": suffix[1:],
            "size_bytes": size,
            "modified_at": datetime.fromtimestamp(
                mtime).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z"),
            "schema_version": version if version >= 0 else None,
            "_mtime": mtime})
    recognized.sort(key=lambda r: (r["_mtime"], r["name"]))
    return recognized, unrecognized


def _export_note(*, truncated: bool, recognized: list[dict],
                 candidate_count: int, scan_limit: int,
                 scanned_count: int, omitted_count: int, scope: str) -> str:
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
        return note + scope
    if not recognized:
        return f"约定目录内尚无认出的趋势导出（数过为零）。{scope}"
    return scope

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
    root, dir_source = _doctor_exports_root(env, history_root, export_dir)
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
    try:
        window, candidate_count, unrecognized = _export_scan_window(
            root, scan_limit)
    except OSError as exc:  # noqa: swallow（读不出写未知明说）
        return {**base, "exists": True,
                "error": "导出目录读不出来，导出份数/最近"
                         f"一份未知：{type(exc).__name__}",
                "note": scope}
    scanned_count = len(window)
    omitted_count = candidate_count - scanned_count
    truncated = omitted_count > 0
    recognized, extra_unrecognized = _export_recognized(window)
    unrecognized += extra_unrecognized
    latest = None
    if recognized:
        # 窗口是最近的候选：未扫的都更旧（同刻按文件名
        # 定序），窗口内最近认出即全目录最近认出。
        latest = {k: v for k, v in recognized[-1].items()
                  if not k.startswith("_")}
    note = _export_note(
        truncated=truncated, recognized=recognized,
        candidate_count=candidate_count, scan_limit=scan_limit,
        scanned_count=scanned_count, omitted_count=omitted_count,
        scope=scope)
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
    previous, trend, trend_note, warnings_delta = _doctor_history_compare(
        rows, readable, latest, trend_data)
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

def _overview_probe_default(dep_env: dict, orca_enabled,
                            orca_driver) -> bool:
    query_enabled = orca_enabled if orca_enabled is not None else \
        str(dep_env.get(ORCA_QUERY_ENV) or "").strip().lower() in _TRUTHY
    return bool(query_enabled and orca_driver is None)


def _overview_source(enabled: bool, workers: int, timeout_ms) -> str:
    """meta.source：串行固定说明，并行时带 workers/超时口径。"""
    if not enabled:
        return _META_SOURCE
    return ("swarm_overview 逐面计时（第五十三批，本机并行投影实测，"
            f"workers={workers}，单面超时 {timeout_ms} ms 截断明说，"
            "非端到端延迟）")


def _build_overview_meta(faces: dict, *, enabled: bool, workers: int,
                         timeout_ms, config_error, wall_ms: float) -> dict:
    """从各面结果汇总失败/超时/最慢面与串行/并行计时 meta。"""
    failed = [k for k in _FACE_KEYS if not faces[k]["ok"]]
    timed_out = [k for k in _FACE_KEYS if faces[k]["timed_out"]]
    ran = [k for k in _FACE_KEYS if not faces[k]["skipped"]]
    slowest = max(ran, key=lambda k: faces[k]["elapsed_ms"]) if ran else None
    return {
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
        "source": _overview_source(enabled, workers, timeout_ms),
    }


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
        dependency_probe_orca_version = _overview_probe_default(
            dep_env, orca_enabled, orca_driver)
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
    out["meta"] = _build_overview_meta(
        faces, enabled=enabled, workers=workers, timeout_ms=timeout_ms,
        config_error=config_error, wall_ms=wall_ms)
    return out
