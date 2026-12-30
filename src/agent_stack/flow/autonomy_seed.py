"""自主探索种子拼装与选择 —— 下一轮探索从哪开始。

2026-12-30 结构收敛自 ``flow/autonomy.py`` 迁出（棘轮豁免拆分计划）：
默认方向轮换、失败/提案/增量种子文本拼装与 ``_pick_seed`` 优先级
选择。``autonomy.py`` 再导出全部名字，调用面与测试 patch 面不变
（内部调用方经 autonomy 模块全局解析，patch 仍生效）。
"""
from __future__ import annotations

import json
from pathlib import Path

from agent_stack.contracts import TopicPhase
from agent_stack.flow.autonomy_state import _evolution, _sync_proposals
from agent_stack.runtime.paths import life_dir, stack_root
from agent_stack.store.topic import TopicStore

_stack = stack_root



#: 默认探索方向。用户的原话是"探索 agent 搜索了网页、GitHub，发现有个项目
#: 应用到设备会更好"。这三条就是那个动作的具体化：**先看现成的**，再看
#: 自己的失败模式，最后看通用技术。顺序有意义——从便宜到贵。
DEFAULT_SEEDS = (
    "在 GitHub 与网页上寻找适合 4GB 树莓派 5 的个人 agent 基础设施项目："
    "能在免费/离线模型下运行、能提升多 agent 协作或可观测性的。"
    "只考虑最近一年有维护、许可证清晰、依赖能在 aarch64 上装起来的。",
    # 分工口径（2026-11-07）：探索者管**向外升级**（外部新可能），向内的
    # 系统体检归管理者（manager_tick）。失败根因不用占轮换位——failed
    # topic 本来就有独立的 failure 种子机制。
    "在网上与 GitHub 上寻找能直接借鉴的 agent skills、工具与工作流实践"
    "（上下文管理、评测、沙箱、记忆、提示词模式），核对许可证与落地成本，"
    "评估引入后能替换或增强本系统的哪一块。",
    "寻找让 agent 会话更省 token、更快收敛的通用技术（上下文压缩、工具裁剪、"
    "结果缓存、批处理），并核对它能否在本机 4GB 内存与免费模型配额下落地。",
)



def _latest_failed_topic(store: TopicStore, st: dict):
    tried = set(st.get("failure_seed") or [])
    failed = [t for t in store.list(phase=TopicPhase.FAILED.value)
              if t.name not in tried]
    if not failed:
        return None
    # 按**最近一次更新**取，不是按名字字典序取最后一条：字典序选中的
    # 永远是"名字排在最后的旧 topic"，新失败反而永远排不上。
    return sorted(failed, key=lambda x: (x.updated_at or "", x.name))[-1]


def _failure_seed(t) -> tuple[str, str, str, str]:
    return (f"topic `{t.name}` 以「{t.closed_reason or '未知原因'}」失败在"
            f" {t.failed_at_phase or '未知阶段'}。查清根因：是模型能力、"
            f"提示词、流程闸门还是环境限制？给出一个可验证的改进。",
            "failure", "", t.name)


def _seed_inline(label: str, value) -> str:
    """同一行追加的可选字段（来源类型后的「｜复用方式」）；空值省略。"""
    return f"｜{label}：{value}" if value else ""


def _seed_line(label: str, value) -> str:
    """独占一行的可选标量字段；空值（含 0/空串/None）省略。"""
    return f"\n{label}：{value}" if value else ""


def _seed_list_line(label: str, value) -> str:
    """独占一行的可选列表字段；非空才输出，元素用「；」连接。"""
    if not value:
        return ""
    return f"\n{label}：{'；'.join(value or [])}"


def _experiment_seed_text(p: dict) -> str:
    exp = p.get("experiment") or {}
    if not exp.get("metric"):
        return ""
    return (f"假设「{exp.get('hypothesis') or '见预期收益'}」；"
            f"主指标 {exp['metric']}（{exp.get('direction')}），"
            f"观察窗 {exp.get('window_days') or 7} 天后系统自动"
            "判定兑现——验收标准必须与该指标对齐，不许用"
            "无关指标冒充收益")


def _risk_seed_text(p: dict) -> str:
    grade = p.get("risk_grade") or ""
    if grade == "guarded":
        return ("guarded（触及 src/scripts/config 或路径不明）："
                "验收必须含负向测试与回滚路径，改坏了要能自恢复")
    return grade


def _proposal_seed(p: dict) -> tuple[str, str, str, str]:
    src = str(p.get("source") or "explorer")
    srcs = "；".join(str(x.get("url") or "") for x in
                     (p.get("sources") or []) if isinstance(x, dict))
    missing = (p.get("completeness") or {}).get("missing")
    completeness = (
        f"\n字段完整性缺失：{'、'.join(missing or [])}"
        "（探索时补齐，不要当作已查过）"
        if missing else "")
    seed = (
        f"{p.get('problem', '')}\n\n"
        f"提议：{p.get('proposal', '')}\n"
        f"来源类型：{p.get('origin_kind') or src}"
        + _seed_inline("复用方式", p.get("reuse_mode"))
        + f"\n选择评分：{p.get('score')}（{p.get('score_why', '')}）"
        + _seed_line("与自身差异", p.get("diff_vs_self"))
        + _seed_line("根因假设", p.get("root_cause"))
        + f"\n证据：{'；'.join(p.get('evidence') or [])}"
        + _seed_line("外部来源", srcs)
        + _seed_line("预期收益", p.get("expected_benefit"))
        + _seed_line("成本", p.get("cost"))
        + _seed_list_line("风险", p.get("risks"))
        + _seed_list_line("备选方案", p.get("alternatives"))
        + _seed_list_line("预计触及路径", p.get("touched_paths"))
        + _seed_list_line("新维度", p.get("new_dimensions"))
        + _seed_line("实验契约", _experiment_seed_text(p))
        + _seed_line("风险分级", _risk_seed_text(p))
        + _seed_line("谱系", (f"父提案 {p.get('parent_id')} 的变体："
                              f"{p.get('variant_note')}"
                              if p.get("parent_id") else ""))
        + completeness
        + "\n请核实这条提议：它是否真的成立、有没有更简单的做法、"
          "会不会弄坏现有系统。落地统一经 Quad intake；"
          "验收标准必须能判定预期收益是否兑现（结局会回写进化账本复盘）。")
    return seed, src, str(p.get("id") or ""), ""


def _increment_seed() -> tuple[str, str, str, str] | None:
    """交付后增量探索：返回种子元组；无候选/读账失败返回 None。"""
    try:
        done_inc = set()
        for line in reversed(Path(life_dir()).joinpath("autonomy.jsonl")
                             .read_text(encoding="utf-8",
                                        errors="replace").splitlines()[-600:]):
            if '"source": "increment"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:  # noqa: swallow（丢一条 increment 残行 = done_inc 少记一个已集成 topic：集成清单可能把该 topic 再列一次；集成侧同日同目标复用不重切，幂等无损失）
                continue
            if d.get("topic"):
                done_inc.add(str(d["topic"]))
        integrated = []
        for line in reversed(Path(life_dir()).joinpath("autonomy.jsonl")
                             .read_text(encoding="utf-8",
                                        errors="replace").splitlines()[-800:]):
            if '"kind": "integrated"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:  # noqa: swallow（丢一条 integrated 候选坏行：清单少一行候选，只是展示不完整，没有写副作用）
                continue
            if str(d.get("topic") or "") not in done_inc:
                integrated.append(d)
        if integrated:
            d0 = integrated[0]     # 最近一次交付（倒序第一个）
            topic0 = str(d0.get("topic") or "")
            if topic0:
                seed = (
                    f"「{topic0}」刚刚交付（轮数 {d0.get('rounds')}，"
                    f"缺陷 {d0.get('defects')}）。以它为地基做一次"
                    f"**增量探索**：还漏了哪些维度/方面/现成方案/改进空间？"
                    f"新发现若成立，将触发新一轮规划与执行，逼近更优。"
                    f"证据给足，重复已知内容没有价值。")
                return seed, "increment", "", ""
    except Exception:  # noqa: BLE001  # noqa: swallow（增量探索读账失败=退回常规种子）
        pass
    return None


def _pick_seed(store: TopicStore, st: dict) -> tuple[str, str, str, str]:
    """选一个探索方向。返回 `(seed, 来源, proposal_id, 用掉的失败 topic)`。

    优先级：进化账本评分最高的合格提案 > 增量探索 > 失败模式 >
    轮换的默认方向（评分含来源战绩，管理者证据型提案天然占优）。
    提议带着证据，比默认方向具体得多；默认方向是"没有具体线索时看什么"。

    **每条失败只当一次种子**（第 4 个返回值会落进 `st["failure_seed"]`）。
    原来这里每次都取 `failed[-1]`，而 FAILED 是一条不会自己消失的账：
    实测 2026-11-04 的 `~/life/autonomy.jsonl` 六行里有五行是同一条
    「wp7e-ops-kit 规划多轮未通过」——自主线对着一条三周前的旧失败打了
    五夜转，既没搜网页也没看 github，完全偏离了"发现问题"这条线的设计。
    退休它，而不是把它当成永久的作业。
    """
    # 提案选择走进化账本评分（价值/成本/风险/证据/战绩/老化），
    # 不再 FIFO；reject 负知识与冻结触碰提案永不自动选中。
    _sync_proposals(st)
    EV = _evolution()
    try:
        from agent_stack.flow import autonomy_roles as _AR
        weak = set(_AR.collect_internal_metrics(
            store, stack_root=_stack()).get("weak_themes") or [])
    except Exception:  # noqa: BLE001  # noqa: swallow（指标读不到就不加弱主题分，评分其余分项照常）
        weak = set()
    p = EV.select_next(weak_themes=weak)
    if p and str(p.get("analyzer") or "") == "deterministic":
        # 确定性阈值提案（最大文件这类卫生信号）让位于具体的新
        # 失败：失败现场有根因可查，卫生信号下轮还在。模型综合
        # 提案与外部提案不受此限（证据更具体）。
        t = _latest_failed_topic(store, st)
        if t is not None:
            return _failure_seed(t)
    if p:
        return _proposal_seed(p)
    inc = _increment_seed()
    if inc is not None:
        return inc
    t = _latest_failed_topic(store, st)
    if t is not None:
        return _failure_seed(t)
    seeds = list(DEFAULT_SEEDS)
    i = int(st.get("seed_cursor") or 0) % len(seeds)
    return seeds[i], "rotation", "", ""

