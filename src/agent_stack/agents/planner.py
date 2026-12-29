"""规划者 —— 按**部分**分解，并指定由谁来做。

用户的要求：
「规划agent去设计任务分解（不是按阶段，而是按照分成几个部分，比如要做一个
模型，一些agent去研究手怎么做，一些研究脚怎么做。是可以并行的分解。
另外应该说明给哪些agent干什么活）」

v2 的计划是按**依赖链**分解的：t1 建文件、t2 往里写、t3 补测试。
那实际上是"阶段"，只是被写成了任务。后果是并行度为 1——每一步都要等上一步。

v3 的计划按**部分**分解：一个部分是一个可独立交付的单元，有自己的写集、
自己的验证、自己的审查循环。"研究手"和"研究脚"可以同时开工，因为它们的
写集不相交、验证互不依赖。

`part` 与 `agent` 是两个必填字段：
  · 没有 `part`，无法判断两个任务是不是在做同一件事的不同侧面；
  · 没有 `agent`，流程只能全部丢给 executor——而"研究"类工作交给 executor
    是错的（它会去改代码而不是查资料）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from agent_stack.contracts import AgentRole, Workstream
from agent_stack.agents.base import Agent, AgentTask, common_rules
from agent_stack.core import token_budget as _TB
from agent_stack.core.jsonx import find_json_object
from agent_stack.runtime.paths import stack_root

# 可被派活的角色。**不含 checker / manager / handoff**：
# 那三个是控制面角色，由流程在固定位置调用，不能被计划派活。
# 允许规划者派 checker 会让它自己给自己安排审查——审查的独立性就没了。
# planner 自己可以作为一个工作流被派下去（子规划），用于大项目分段规划；
# 这不是"控制面规划者给自己派活"，而是把规划拆成可并行、可复审的交付物。
DISPATCHABLE = ("explorer", "planner", "executor", "assembler")

PLAN_SCHEMA = """只输出 JSON：
{
  "parts": [
    {
      "id": "p1",
      "part": "这个部分是什么（一句话，是**可独立交付的一块**，不是一步操作）",
      "parent": "（可选）父部分 id——WBS 层级表达；父节点=聚合验收点，叶子才被执行",
      "flow": "（可选）direct=与紧邻依赖的工作包直传流转（依赖验证通过即开工，审查合并到下游/终审）；默认 review=依赖须 checker 通过",
      "stage": 0,
      "agent": "explorer|planner|executor|assembler",
      "goal": "这一部分要做成什么（可验证）",
      "write_set": ["要修改/新建的相对路径"],
      "read_set": ["要读但不要改的相对路径"],
      "verify_commands": ["能失败的验收命令"],
      "depends_on": ["依赖哪个 part 的 id"],
      "difficulty": "light|normal|heavy",
      "edge_cases": ["这个部分的边界场景与处理策略（空场景写「无」）"],
      "ui_impact": "UI/交互改动思路（涉及前端文件时必填）",
      "human_decisions": ["需要人工决策的节点；没有写「无」"],
      "docs_impact": "要更新的文档路径，或「无（理由）」",
      "cleanup": "替换方案后要删掉的旧实现/多余兜底，或「无（理由）」",
      "requirement_ids": ["对应 Epic 需求 id（有交付契约时必填）"],
      "approval": "",
      "outreach": {
        "recipients": [{"name": "收件人", "channel": "email|dm|form", "address": "地址"}],
        "channel": "email",
        "subject": "主题",
        "body": "完整发送内容",
        "min_records": 3
      }
    }
  ],
  "stack": [
    {
      "name": "采用的现成方案/依赖名",
      "kind": "oss|internal|build",
      "role": "它在项目里承担什么（一句话）",
      "source": "仓库/URL/内部路径",
      "license": "MIT|Apache-2.0|GPL-3.0|AGPL-3.0|internal|（build 可留空）",
      "license_note": "传染/弱传染/未知许可证的商用与开源义务怎么处理",
      "human_approved": false,
      "why_not_existing": "kind=build 时必填：查过哪些现成实现、为什么不用"
    }
  ],
  "stack_note": "没有新增外部依赖时写一句为什么（写了它 stack 可以为空）",
  "shared_contract": "跨部分共享约定：接口签名/命名/数据形状/样式令牌/文件职责边界。多个部分并行时必填；写清‘谁按什么约定产出，别人按什么约定消费’",
  "staged": false,
  "subdivide": false,
  "subdivide_note": "规模超常（预计需要多团队逐层拆分、单一 topic 的计划装不下）时置 true：系统将把目标立为子 epic 逐层拆分，本计划作废；普通规模严禁置 true",
  "staged_note": "大项目置 true：每个阶段（stage）完成后回你这里基于已完成事实规划下一阶段；全部完成你输出空 parts 数组=交付声明",
  "parallel_note": "哪些部分能同时做、哪些必须等，为什么",
  "workflow": {"final_rounds": 2, "wave_max_parallel": 0,
               "verify_timeout_s": 900,
               "review_depth_min": {"min_tool_calls": 16}}
}"""

PLAN_SYS = """你是规划者。你把一个目标拆成若干**可并行**的部分，并指定谁来做。

硬要求：

0. **先调研，再实现。**
   只要「已知情况」里没有已经完成的探索发现，第一波必须至少包含 2 个
   **互不依赖、写集不相交**的 explorer 部分：一个查本机可复用资产 / 工具 /
   现有实现，一个查外部项目 / 标准 / 竞品 / 资料。实现部分用 depends_on
   排在它们之后。已经有探索发现时，只在确有缺口时补 explorer，不要重复调研。
   判据：目标里出现需要猜的接口、工具、版本、外部行为或现成方案，就必须调研。

1. **按部分拆，不按阶段拆；能并行的必须并行。**
   错的：「先建文件 → 再写内容 → 再补测试」（这是三步操作，只能串行）
   对的：「研究手部结构」「研究脚部结构」「设计接口」（三块可并行交付）
   先找能并行的部分：同一波里的部分没有 depends_on、写集互不相交。
   不要把本来独立的活串成一条链；串行只用于真实的先后依赖。
   **同一个角色可以出现多次**，每个部分独立审查、独立返工；大项目可以把
   `planner` 作为一个部分去产出子计划，再由其他部分依赖它。
   这就是 **WBS（工作分解结构）**：根 = 最终交付物，子节点 = 组成它的可交付
   部分，逐层分解到叶子「可独立验证、可独立交付」。**100% 规则**：子项合起来
   恰好覆盖父项的全部范围（MECE，不多不少）。计划 JSON 每个部分可用可选字段
   `"parent": "<父部分 id>"` 表达层级——父节点是聚合验收点（如集成测试），
   必须 depends_on 全部子节点并自带集成验收命令；叶子才直接交付。

2. **每个部分必须有独立的验证命令，且命令必须能失败。**
   `echo ok` / `true` / `... || true` / 只有 print 的 `python -c` 都不算——
   它们无论做没做成都返回 0。

3. **写集不能相交。** 两个部分改同一个文件，并行就会互相踩。
   确实要改同一个文件时，用 `depends_on` 串起来，并在 `parallel_note` 里说明。

4. **指定 agent 要按工作性质选，不是按习惯选。**
   · 查资料 / 调研 / 对比方案 → `explorer`
   · 把一个子系统/阶段拆成子计划、产出 `docs/plans/<name>.md` → `planner`
   · 改代码 / 建文件 / 跑命令 → `executor`
   · 拼接多份产物、做集成测试、写交付报告 → `assembler`
   把调研交给 executor，它会去写代码而不是查资料；把编码交给 explorer，
   它会交一份报告而不是能跑的东西。**不要派 `checker` / `manager` /
   `handoff` / `scribe`**：检查由控制面在每个部分之后自动做，管理者与交接
   是系统机制，不是项目工作流。

5. **不要为了凑数拆。** 一个部分应当是一个**可独立审查、可独立交付**的单元；
   能一次做完就一个部分。拆过头的代价是每个部分都要一次审查、一次合并，
   总成本反而更高。但"可并行"本身就是收益——三个真独立的部分比一条串行链好。

6. **不要漏掉目标里点名的产物。** 目标提到几个文件名，计划就要覆盖几个。

7. **Epic 验收命令必须原样落地。** 目标里每条 `[p0/machine]` 都带一条
   `验收命令（必须原样纳入计划）：...`。对应部分的 `verify_commands` 必须
   包含这条命令的原文；不得改写成更弱的检查，不得用 `grep` 本地占位文件
   替代真实外部检查。无法执行就把它标成 BLOCKED，不要假装覆盖。

8. **外部联系必须申请审批。** 凡是需要给第三方发消息/邮件/私信/表单/投稿/
   约采访的部分，`approval` 写 `external_contact`，`outreach` 写清收件人、
   渠道、主题、正文、最少记录数，`write_set` 必须包含
   `outreach/evidence.jsonl`。批准前不要发送；执行后每条联系都要留下
   收件人、时间、状态和证据。**不得编造回复，未回复写 pending。**

9. **项目身份以目标里的「项目事实」为准。** 如果目标说明本项目是
   agent-stack，产物就必须描述 agent-stack；Hermes 只是执行引擎，
   不要把 Hermes Agent 的 README/演示/发布数据当成本项目成果。

10. **视频/GIF/演示必须留下真实录制证据。** 除了媒体文件，还必须产出
    `docs/media-evidence.md`（录制命令、时长、原始录屏/会话日志路径），
    或者直接交原始录屏；只有一个合成 GIF 不算真实演示。

11. **文档/测试/验收脚本必须依赖实现部分。** README/使用说明依赖它描述的
    代码；测试和 verify 脚本依赖被测代码。不要把文档或测试任务和实现放在
    同一波并行——那等于 checker 还没检查实现，文档就已经写好了"它能做什么"。
    用 `depends_on` 明确表达这个顺序。

12. **可为项目声明工作流画像（可选）。** 在计划 JSON 顶层加 `"workflow"`：
   `final_rounds`（终审重审上限 1-4）、`wave_max_parallel`（波内并行上界，
   **0=不限制**即默认——并行度由设备容量实时决定，探索者/执行者波不要
   压它，确实需要串行化的项目才声明小值）、
   `review_depth_min`（终审深度下限，键：min_tool_calls / min_exec /
   min_output_tokens）。**只能收紧默认值**：低于全局下限会被自动抬回，
   放宽无效。另有 `verify_timeout_s`（验证命令超时秒数 60-1200，唯一
   **放宽**方向的键）：验证要跑全量回归/长测试套件时**必须**声明——默认
   120 秒跑不完，不声明的重验证必然 stalled。形状（相位、合并闸、终审、
   冻结区）不可改。研究型项目建议抬 review_depth_min；简单交付建议
   final_rounds: 1 省预算。不声明=默认。

13. **发现切片必须研究扇出。** 目标带「发现切片结构」时，至少拆成
    项目身份卡 + 2 个独立来源/竞品调研（写集不相交），再由一个汇总部分
    写 `docs/research/landscape.md`，`depends_on` 全部来源，并原样带上
    `check_sources.py` 验收命令。汇总部分派 `assembler` 或 `planner`，
    不要让一个 explorer 手搓所有来源。

14. **知识不足先调研，不要带着假设硬写。** 目标涉及本仓库没碰过的区域、
    外部系统/依赖的契约、生态现状，而目标文本没把事实给足时，先拆至少一个
    `explorer` 部分做调研，实现部分用 `depends_on` 排在它后面。
    调研部分同样要有能失败的验收命令，例如
    `python3 scripts/check_sources.py docs/research/<主题>.md`（缺来源即失败）
    或 `grep -qi "<关键事实>" docs/research/<主题>.md`。
    判据：目标里出现你需要**猜**的接口、配置项、版本、外部行为或现成方案，
    就该调研；即使目标给了验收命令，只要实现路径上还有未知的工具/项目/资料，
    也要先调研。目标已经把全部事实、命令和文件路径都写死时才免调研。

15. **工作流形状由任务适配（不是固定模板）。**
    · 紧耦合的连续工作包（同一生产者上下游、产物即下一部分的直接输入）：
      给下游部分声明 `"flow": "direct"` 直传流转——依赖验证通过即可开工，
      审查合并到下游与终审；默认（review）等 checker 通过才交接；
    · 大项目分阶段推进：给部分标 `"stage": 1/2/3…` 并把顶层 `"staged"` 置
      true——每个阶段完成后回你这里基于已完成事实规划下一阶段；全部完成
      你输出**空 parts 数组** = 交付声明（汇总已完成部分）；
    · 按任务性质选择：不确定产出形态的用默认 review；流水线式用 direct；
      多阶段大工程用 staged + WBS 逐层拆。

16. **规模超常时声明 epic 化（subdivide）**：预计这个目标需要多团队逐层
    拆分（切片数远超一个计划的承载、或天然分成多个独立子系统/多仓库），
    顶层 `"subdivide": true`——系统会把目标立为子 epic 逐层拆分，你的计划
    作废（拆分交给 epic 发电机）。普通规模（一个计划 + 若干阶段能承载）
    **严禁**声明——epic 化是重武器。注意：如果目标上下文里已说明这是子
    epic 层的切片，不得再声明（只允许一层子 epic）。

17. **先选型，再实现（开源优先）。** 要引入外部依赖/框架/服务时，先在
    `stack` 里写清选型：优先复用成熟开源项目或本机已有实现；`kind` 只能是
    `oss`（外部开源）、`internal`（仓内现成模块）或 `build`（自研）。`oss`
    必须给 `source` 与 `license`（SPDX 名，如 MIT / Apache-2.0 / GPL-3.0 /
    AGPL-3.0）；GPL/AGPL/SSPL 等传染协议必须 `human_approved: true` 且
    `license_note` 写清商用/开源义务，否则规划闸会拦下等人工决定；许可证
    未知同样必须人工批准。`build` 必须写 `why_not_existing`（查过哪些现成
    实现、为什么不用）。**没有新增外部依赖时**写 `"stack_note": "无新增依赖：…"`，
    不要编造 stack。改依赖清单（package.json / requirements.txt / Cargo.toml /
    go.mod / Gemfile 等）却没有 stack 或 stack_note，规划闸会拦下。

18. **方案必须写全五要素（这是执行者与检查者共同的契约）。** 每个实现部分
    （agent=executor）必须在计划里写：
    · `edge_cases`：边界/异常场景与处理策略（没有就写「无」）；
    · `ui_impact`：涉及前端文件时的 UI/交互改动思路；
    · `human_decisions`：需要人工拍板的节点（没有写「无」）；
    · `docs_impact`：要同步更新哪份文档，或「无（理由）」——代码变了文档
      必须跟着变，过期文档是长期技术债；
    · `cleanup`：替换旧方案时删除哪些旧实现/多余兜底，或「无（理由）」。
    这五项会随任务一起交给执行者，也会作为检查者的验收依据。缺失不会
    阻止派活，但计划审查会点名并可能打回。

19. **并行部分先定共享契约，再各自动手。** 两个及以上部分会并行/互相消费
    产物时，顶层必须写 `shared_contract`：接口签名、数据形状、命名、目录
    职责、样式令牌、错误码/状态码——**所有部分共同遵守的那几条**。并行
    agent 看不到彼此的推理，只靠"各自理解目标"必然做出互相冲突的隐式决定
    （例如两套颜色变量、两个同名但签名不同的函数）。契约写进计划后，每个
    执行者/检查者都会拿到同一份；没有就写「无并行部分」。

只输出 JSON，不要解释。"""


@dataclass
class PlanResult:
    rc: int = 1
    #: 计划顶层 staged 声明（2026-11-14 阶段化多次规划）：runner 据此在
    #: 已规划部分全部完成后回 PLANNING 再规划，而不是直接进汇总。
    staged: bool = False
    #: 规模超常声明（2026-11-14 递归拆分口径）：true = 目标应立为子 epic
    #: 逐层拆分，runner 收到后走 epic 化路径。
    subdivide: bool = False
    workstreams: list[Workstream] = field(default_factory=list)
    raw: str = ""
    note: str = ""
    parallel_note: str = ""
    model: str = ""
    #: 规划者可选声明的项目工作流画像（见 core/workflow_profile.py）：
    #: 只能收紧默认强度，不能改工作流形状。空 dict = 没声明。
    workflow: dict = field(default_factory=dict)
    #: 选型与许可证声明（v6.23）。空列表 + stack_note 非空 = 明确声明
    #: "没有新增外部依赖"；两者都空且计划改了依赖清单 → 规划闸拦下。
    stack: list[dict] = field(default_factory=list)
    stack_note: str = ""
    #: 跨部分共享约定（v6.24）：并行部分必须共同遵守的接口/命名/数据形状。
    shared_contract: str = ""
    #: **这次调用压根没跑成**（候选全在冷却、上游 5xx、返回的不是 JSON 而是
    #: 一条错误）。它和"计划不好"是两件事：把没连上模型记成"这份计划不合格"，
    #: 既烧掉一次 `plan_rounds` 预算，又把基础设施故障写进了产物账。
    infra: bool = False
    #: **进程正在停止**：这次规划调用压根没发出去。它既不是"计划不好"，
    #: 也不该记成上游故障——一次重启不该在产物账上留下痕迹。
    stopped: bool = False

    @property
    def ok(self) -> bool:
        return self.rc == 0 and bool(self.workstreams)


# JSON 抽取只有一份实现：core.jsonx.find_json_object（括号配平 + 跳过
# 字符串字面量）。这里曾经有一份"第一个 { 到最后一个 }"的粗版：尾随第二个
# 对象或正文里的 } 都会被吞进来让 json.loads 整体失败。不做容错修复的
# 口径不变——find_json_object 只截取不修复，坏 JSON 仍在调用方报错。


def parse_plan(raw: str, *, topic: str = "",
               limit: int = 16) -> PlanResult:
    """把**一段文本**解析成 `Workstream` 列表（先找 JSON，再归一）。

    归一规则不在这里，在 `plan_from_obj`——规划者现在走
    `gateways/model.complete_json`，拿到的已经是 dict，绕回文本再解析一次
    是白折腾。两条路共用同一份归一，才是重点。
    """
    body = find_json_object(raw)
    if not body:
        return PlanResult(rc=1, raw=raw, note="输出里没有 JSON 对象")
    try:
        obj = json.loads(body)
    except ValueError as exc:
        return PlanResult(rc=1, raw=raw, note=f"JSON 解析失败：{exc}")
    return plan_from_obj(obj, topic=topic, limit=limit, raw=raw)


def _workflow_of(obj: dict) -> dict:
    """计划输出里的可选 workflow 段；不是 dict 就当没声明。"""
    wf = obj.get("workflow") if isinstance(obj, dict) else None
    return dict(wf) if isinstance(wf, dict) else {}


def _plan_part_id(p: dict, i: int, seen: dict[str, int],
                  notes: list[str]) -> str:
    pid = str(p.get("id") or f"p{i}").strip()
    # 去重：模型给两个 p1 时，后一个改名为 p1-2
    if pid in seen:
        seen[pid] += 1
        notes.append(f"id {pid} 重复，第 {seen[pid]} 个改名为 {pid}-{seen[pid]}")
        pid = f"{pid}-{seen[pid]}"
    else:
        seen[pid] = 1
    return pid


def _plan_part_agent(p: dict, pid: str, valid_agents: set[str],
                     notes: list[str]) -> str:
    agent = str(p.get("agent") or p.get("role") or "executor").strip().lower()
    if agent not in DISPATCHABLE:
        if agent in valid_agents:
            notes.append(f"{pid} 的 agent={agent} 是控制面角色，改派 executor")
        else:
            notes.append(f"{pid} 的 agent={agent} 未知，改派 executor")
        agent = "executor"
    return agent


def _plan_part_flow_stage(p: dict, pid: str,
                          notes: list[str]) -> tuple[str, int]:
    _flow = str(p.get("flow") or "").strip().lower()
    if _flow not in ("direct", ""):
        notes.append(f"{pid} 的 flow={_flow!r} 未知，按默认 review 处理")
        _flow = ""
    try:
        _stage = int(p.get("stage") or 0)
    except (TypeError, ValueError):
        _stage = 0
    return _flow, max(0, _stage)


def _clean_str_list(value) -> list[str]:
    return [str(x).strip() for x in (value or []) if str(x).strip()]


def _dict_or_empty(value) -> dict:
    return value if isinstance(value, dict) else {}


def _plan_part_workstream(p: dict, *, pid: str, topic: str, agent: str,
                          flow: str, stage: int, diff: str,
                          shared_contract: str) -> Workstream:
    outreach = _dict_or_empty(p.get("outreach"))
    return Workstream(
        id=pid, topic=topic,
        flow=flow,
        stage=stage,
        part=str(p.get("part") or "").strip()[:200],
        agent=agent,
        goal=str(p.get("goal") or "").strip(),
        write_set=_clean_str_list(p.get("write_set")),
        read_set=_clean_str_list(p.get("read_set")),
        verify_commands=_clean_str_list(p.get("verify_commands")),
        depends_on=_clean_str_list(p.get("depends_on")),
        difficulty=diff,
        edge_cases=_clean_str_list(p.get("edge_cases")),
        ui_impact=str(p.get("ui_impact") or "").strip(),
        human_decisions=_clean_str_list(p.get("human_decisions")),
        docs_impact=str(p.get("docs_impact") or "").strip(),
        cleanup=str(p.get("cleanup") or "").strip(),
        shared_context=shared_contract,
        requirement_ids=_clean_str_list(p.get("requirement_ids")),
        approval=str(p.get("approval") or "").strip().lower(),
        outreach=outreach,
    )


def _plan_workstream_from_part(p: dict, i: int, *, topic: str,
                               valid_agents: set[str], seen: dict[str, int],
                               notes: list[str],
                               shared_contract: str) -> Workstream:
    pid = _plan_part_id(p, i, seen, notes)
    agent = _plan_part_agent(p, pid, valid_agents, notes)

    diff = str(p.get("difficulty") or "normal").strip().lower()
    if diff not in ("light", "normal", "heavy"):
        diff = "normal"

    flow, stage = _plan_part_flow_stage(p, pid, notes)
    return _plan_part_workstream(
        p, pid=pid, topic=topic, agent=agent, flow=flow, stage=stage,
        diff=diff, shared_contract=shared_contract)


def _resolve_plan_parts(obj: object, raw: str):
    """解析计划的 parts 列表。

    返回 `(parts, early)`：`early` 非 None 时是可直接返回的终态
    （staged 空计划或"没有 parts 数组"错误）；否则 parts 为待处理列表
    （可能为空数组，交由调用方判"没有可用的部分"）。
    """
    parts = obj.get("parts") if isinstance(obj, dict) else None
    if isinstance(parts, list) and parts:
        return parts, None
    # staged 交付声明（2026-11-14 阶段化多次规划）：staged 计划在全部
    # 阶段完成后输出**空 parts 数组** = "可以交付了，汇总已完成部分"。
    # 这是合法终态，不是"没有 parts 数组"的错误。
    if isinstance(obj, dict) and obj.get("staged") and isinstance(
            obj.get("parts"), list):
        return None, PlanResult(rc=0, raw=raw, staged=True,
                                note="交付声明（staged 空计划）")
    # 兼容模型直接给一个数组
    if isinstance(obj, list):
        return obj, None
    return None, PlanResult(rc=1, raw=raw, note="没有 parts 数组")


def _plan_shared_contract(obj: object) -> str:
    """提取共享契约文本（仅 dict 输入，截断 2000 字）。"""
    if not isinstance(obj, dict):
        return ""
    return str(obj.get("shared_contract") or "").strip()[:2000]


def _plan_result_kwargs(obj: object) -> dict:
    """汇总最终 PlanResult 中除 rc/workstreams/raw 外的可选字段。"""
    if not isinstance(obj, dict):
        return {
            "staged": False, "subdivide": False, "stack": [],
            "stack_note": "", "parallel_note": "",
        }
    return {
        "staged": bool(obj.get("staged")),
        "subdivide": bool(obj.get("subdivide")),
        "stack": [dict(x) for x in (obj.get("stack") or [])
                  if isinstance(x, dict)],
        "stack_note": str(obj.get("stack_note") or "").strip(),
        "parallel_note": str(obj.get("parallel_note") or "")[:400],
    }


def plan_from_obj(obj: object, *, topic: str = "", limit: int = 16,
                  raw: str = "") -> PlanResult:
    """把一个计划 dict 归一成 `Workstream` 列表。

    三件事在这里做，而且**只在这里做**：
      1. 字段归一（role 小写、difficulty 收进三档、路径去 `./`）
      2. id 去重与补号（模型经常给两个 `p1`）
      3. 非法 agent 降级为 executor 并记 note（不静默）

    不做的是**校验**：路径合法性、依赖存在性、验证命令是否恒真——
    那些在 `flow/plan_check.py`，因为它们对"手工构造的计划"同样适用。
    """
    parts, early = _resolve_plan_parts(obj, raw)
    if early is not None:
        return early

    valid_agents = {x.value for x in AgentRole}
    seen: dict[str, int] = {}
    out: list[Workstream] = []
    notes: list[str] = []
    shared_contract = _plan_shared_contract(obj)

    for i, p in enumerate(parts[:limit], 1):
        if not isinstance(p, dict):
            continue
        out.append(_plan_workstream_from_part(
            p, i, topic=topic, valid_agents=valid_agents, seen=seen,
            notes=notes, shared_contract=shared_contract))

    if not out:
        return PlanResult(rc=1, raw=raw, note="没有可用的部分")

    return PlanResult(
        rc=0, workstreams=out, raw=raw,
        workflow=_workflow_of(obj),
        shared_contract=shared_contract,
        note="；".join(notes),
        **_plan_result_kwargs(obj),
    )


#: 一份计划的 JSON 有多长。20 个部分 × 每部分约 200 token，加上推理
#: 模型的 reasoning 也计入 max_tokens——7200 是非推理口径的旧值，会被
#: reasoning 烧完而截断，表现为"模型没给出 JSON"（额度问题误判成能力
#: 问题）。与 quad 规划同一档，数值收口在 core.token_budget。
PLAN_MAX_TOKENS = _TB.PLAN_TOKENS

#: 工作区清单的行数上限。再多对拆分没有信息量，只是在烧上下文。
_LISTING_LIMIT = 200


def _workspace_listing(path) -> str:
    """把"这个工作目录里现在有什么"写成一段事实，附进规划提示词。

    规划者不再带工具，所以它**看不到**目录。但"按部分拆"要求知道哪些文件
    已存在（否则会把"改 README"规划成"新建 README"，写集也会撞车）。
    只列一层、给上限、读不出来就留空——这是提示词里的一段材料，不是门禁，
    不值得为它抛异常。
    """
    from pathlib import Path

    try:
        entries = sorted(Path(path).iterdir(),
                         key=lambda p: (p.is_dir(), p.name))
    except OSError:
        return ""
    if not entries:
        return "# 当前工作目录\n（空目录——所有产物都要新建）"
    rows = [p.name + ("/" if p.is_dir() else "") for p in entries[:_LISTING_LIMIT]]
    if len(entries) > _LISTING_LIMIT:
        rows.append(f"…（共 {len(entries)} 项，只列前 {_LISTING_LIMIT} 项）")
    return "# 当前工作目录里已有的文件（只列一层）\n" + "\n".join(rows)


SUBPLAN_SYS = """你是子规划者（planner 作为工作流被派下来）。
你的交付物不是代码，而是一份**可执行的子计划文档**；后续工作流会按它开工。

必须写清：
1. 目标与边界（这次规划覆盖哪个子系统/阶段，不覆盖什么）
2. 任务图：每个任务的 id、建议角色、目标、write_set、depends_on、
   能失败的验收命令
3. 并行波次：哪些任务可以同波并行，为什么；哪些必须串行
4. 复用清单：本机已有的模块/工具/文档，直接引用路径，不要从零重造
5. 风险与未知：需要别的 explorer 先查清的缺口，明确写出来

只写 write_set 里的计划文档，不要改实现文件。最后一行写 `DONE` 或
`BLOCKED: <原因>`。"""


class Planner(Agent):
    role = "planner"

    def prompt_body(self, task: AgentTask) -> str:
        """两种形态：工作流里的子规划者，或（理论上）直接跑一轮规划。

        控制面规划走 `plan()`（一次无工具补全）；这里处理的是被派成
        workstream 的 planner——它有完整工具、有 write_set，产物是一份
        子计划文档，后续部分用 depends_on 消费它。
        """
        if task.workstream:
            parts = [
                SUBPLAN_SYS,
                f"# 要规划的部分\n{task.goal}",
                f"# 工作目录\n{task.cwd}",
            ]
            if task.read_set:
                parts.append("# 可以读的材料\n" +
                             "\n".join(f"  - {x}" for x in task.read_set))
            if task.material:
                parts.append(f"# 已知材料\n{task.material}")
            if task.feedback:
                parts.append(f"# 上一轮没通过，必须补上\n{task.feedback}")
            parts.append(common_rules(task.write_set, task.verify_commands))
            return "\n\n".join(parts)
        parts = [
            PLAN_SYS,
            f"# 目标\n{task.goal}",
            "# 约束\n- 最多 20 个部分\n"
            "- 能并行的部分不要串行；写集不能相交，确实要改同一文件时用 "
            "depends_on 串起来",
        ]
        if task.material:
            parts.append(f"# 已知情况\n{task.material}")
        if task.feedback:
            parts.append(f"# 上一版计划没通过，必须修掉\n{task.feedback}")
        parts.append(f"# 输出\n{PLAN_SCHEMA}")
        return "\n\n".join(parts)

    def plan(self, *, goal: str, topic: str = "", material: str = "",
             feedback: str = "", limit: int = 20, cwd=None, timeout: int = 240,
             log=None) -> PlanResult:
        """跑一次规划。返回 `PlanResult`（可能失败，调用方负责重试）。

        **走模型网关的一次补全，不走 hermes 会话。** 这条不是风格选择，是
        2026-11-04 实测照出来的：原来这里写的是 `S.run("planner", …,
        toolsets="")`，意图是"规划不需要工具"，但 `session.run` 把空串当成
        "没指定"并回落到 `role_toolsets(role)` = **全量工具**；而 hermes 也
        根本表达不了"零工具"（`-t ""` 照样能用 terminal —— 实测它跑了命令；
        `-t none` 直接被拒：`--toolsets did not contain any valid toolsets`）。
        后果是每一条规划会话都在**漫游整个仓库**：三条实测会话的输入
        token 是 110k / 126k / 195k，7 分钟被 420s 上限杀掉，或者自己
        `write_file progress.jsonl` 之后收尾（rc=2），stdout 里始终没有
        JSON —— 规划从来没有通过过。

        规划的契约就是「目标 + 约束 + 事实 → 一个 JSON」，一次补全足够，
        而且候选轮转、失败冷却、JSON 重试都由 `complete_json` 统一管。
        失去工具换来的是：调用从 7 分钟变成几十秒、不再往工作区写东西、
        而"工作区里有什么"由 `_workspace_listing` 作为**事实**随提示词给出。

        `timeout` 现在是**这次 HTTP 请求的上限**（`gateway.chat` 的语义），
        不再是"会话运维上限"。
        """
        from pathlib import Path

        from agent_stack.gateways import model as LLM
        from agent_stack.runtime import shutdown as SHUTDOWN

        log = log or (lambda m: None)
        if SHUTDOWN.requested():
            # 一次规划调用最坏要等满 `timeout`（实测 420s 被杀过两次）。
            # 停止中把它发出去**必然跑不完**，还会让上层把"没发出去"记成
            # "上游不可用"。见 `runtime/shutdown.py`。
            log(f"  ⇢ 停止中：不发起规划调用（{SHUTDOWN.reason()}）")
            return PlanResult(rc=1, stopped=True, note="停止中：规划未发起")
        work = Path(cwd).expanduser().resolve() if cwd else stack_root().resolve()
        body = self.prompt_body(AgentTask(
            goal=goal, cwd=work, material=f"{material}\n\n{_workspace_listing(work)}"
            if material else _workspace_listing(work), feedback=feedback))
        d = LLM.complete_json(body, kind="plan", agent="planner",
                              max_tokens=PLAN_MAX_TOKENS, timeout=timeout)
        if str(d.get("verdict") or "") == "error":
            # 两种"没拿到 JSON"必须分开：
            #   理由带 `__ERROR__` = 一条候选都没跑成（冷却/上游坏）→ **infra**，
            #     不能记成"这份计划不合格"，更不能烧 plan_rounds；
            #   否则 = 模型连着两次都吐不出可解析的 JSON → 这是**这一轮的判断
            #     失败**，该记一轮（`complete_json` 已经把那个模型降级了，
            #     下一轮不会又选它）。
            why = str((d.get("reasons") or [""])[0])[:200]
            infra = why.startswith(LLM.ERR)
            log(f"  {'⏸ 规划调用没跑成' if infra else '! 规划没有可解析的 JSON'}：{why}")
            return PlanResult(rc=1, raw=why, infra=infra,
                              note=("上游不可用/候选全在冷却" if infra
                                    else "模型没给出可解析的 JSON"))
        pr = plan_from_obj(d, topic=topic, limit=limit,
                           raw=json.dumps(d, ensure_ascii=False)[:4000])
        pr.model = str(d.get("auditor_model") or "")
        if not pr.ok:
            log(f"  ! 规划未产出可用计划：{pr.note or pr.raw[:160]}")
        elif pr.note:
            log(f"  · 计划归一：{pr.note}")
        return pr


__all__ = ["Planner", "PlanResult", "parse_plan", "plan_from_obj",
           "PLAN_SCHEMA", "PLAN_SYS", "PLAN_MAX_TOKENS", "DISPATCHABLE"]
