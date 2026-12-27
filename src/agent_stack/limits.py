"""全系统节流的唯一读写口。

设计约束：
  * 只有 config/limits.json 一份真值。各闸门脚本一律从这里取，不再各自持有常量。
  * 网页端（agent-dashboard 的 /api/limits）与 CLI（python3 -m agent_stack.limits）
    写的是同一个文件，原子写 + 校验，下一轮生效，不需要重启。
  * 本文件管的是**节流**，不是**护栏**。frozen.json / allowed_paths / 双盲审计 /
    沙箱 / priv-exec 白名单不从这里取值，调限额不会削弱它们。
"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
import time
from pathlib import Path

from agent_stack.core import filecache
from agent_stack.store.jsonio import atomic_json

# 路径唯一推导在 runtime.paths，调用时求值、不在 import 时冻结。
# 旧版 STACK=parents[2] + Path.home()：不认 AGENT_STACK_ROOT /
# AGENT_STACK_HOME——bin/agent-stack 注入的 ROOT 指向另一棵树时面板
# 读写的是源码树那份 limits.json（与 config_cli 校验的那份分叉），
# 隔离环境（只设 AGENT_STACK_HOME）里审计日志/Hermes 配置还会写进
# 真 ~/life、~/.hermes。外部显式赋值（测试重绑 LIMITS_FILE 等）即
# 覆盖：赋值进模块命名空间后内部解析器优先认它，删掉赋值恢复动态。
from agent_stack.runtime.paths import config_file as _config_file
from agent_stack.runtime.paths import home as _home
from agent_stack.runtime.paths import stack_root as _stack_root


def _path(name: str) -> Path:
    """路径常量解析：显式重绑 > runtime.paths 动态推导。"""
    override = globals().get(name)
    if override is not None:
        return Path(override)
    if name == "STACK":
        return _stack_root()
    if name == "LIMITS_FILE":
        return _config_file("limits.json")
    # 自主循环的兜底副本：面板可读时它被 overlay_life() 覆盖，面板读不到
    # 时它就是真值。所以这里的值必须和面板保持一致，否则"限额面板上
    # 关掉的那条限制"会在一次读不到面板的时候自己回来。见 apply_life()。
    if name == "LIFE_CFG":
        return _config_file("life.json")
    if name == "AUDIT_LOG":
        return _home() / "life" / "limits-audit.jsonl"
    hermes = _home() / ".hermes"
    if name == "HERMES":
        return hermes
    if name == "HERMES_CFG":
        return hermes / "config.yaml"
    profile = {"HERMES_LIFE": "life", "HERMES_WORKER": "worker",
               "HERMES_MANAGER": "manager"}.get(name)
    if profile:
        return hermes / "profiles" / profile / "config.yaml"
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


_PATH_NAMES = ("STACK", "LIMITS_FILE", "LIFE_CFG", "AUDIT_LOG", "HERMES",
               "HERMES_CFG", "HERMES_LIFE", "HERMES_WORKER", "HERMES_MANAGER")


def __getattr__(name: str):
    if name in _PATH_NAMES:
        return _path(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_PATH_NAMES))

# 硬地板：防止有人把间隔设成 0 之后闸门退化成忙等。
# 这些不是「额度」，是「别把自己的日志刷爆」的下界。**单位与字段本身一致**
# （*_h 用小时、*_s 用秒），别在这里做换算，做换算就会算错。
FLOORS = {
    "cooldowns.project_h": 1 / 60,
    "cooldowns.capability_h": 1 / 60,
    "cooldowns.meta_h": 1 / 60,
    "cooldowns.curiosity_h": 1 / 60,
    "cooldowns.curiosity_revisit_h": 1 / 60,
    "cooldowns.retry_after_h": 1 / 60,
    "timeout_budget.implement_s": 120,
    "timeout_budget.propose_s": 60,
    "timeout_budget.audit_s": 60,
    "timeout_budget.explore_note_s": 60,
    "concurrency.cooldown_s": 0,
    # v3 常驻循环的空转间隔。同一条理由：
    # 设成 0 不是"更卖力"，是每 tick 重新扫一遍 topic 的忙等——4GB 的板子
    # 会一直醒着，还会把日志刷满。地板 10 秒。见 ops/loopd.tick_interval()。
    "flow.tick_s": 10,
}

# 取值范围：网页端据此渲染滑块，写入前据此拒绝越界。
RANGE = {
    "attempt_budget.per_day": (0, 10000),
    "attempt_budget.min_burst": (0, 1000),
    "integrations_per_day": (0, 100000),
    "explorer_backlog_per_day": (0, 10000),
    "self_review_every": (0, 10000),
    "cooldowns.project_h": (0, 720),
    "cooldowns.capability_h": (0, 720),
    "cooldowns.meta_h": (0, 720),
    "cooldowns.curiosity_h": (0, 720),
    "cooldowns.curiosity_revisit_h": (1, 720),
    "cooldowns.retry_after_h": (0, 168),
    "user_busy_grace_s": (0, 3600),
    "timeout_budget.implement_s": (120, 21600),
    "timeout_budget.propose_s": (60, 7200),
    "timeout_budget.audit_s": (60, 7200),
    "timeout_budget.explore_note_s": (60, 7200),
    "timeout_budget.explore_note_min_interval_s": (0, 86400),
    "models.hot_calls_per_window": (0, 10000),
    "models.window_s": (60, 86400),
    "concurrency.ceiling": (1, 64),
    "concurrency.system_budget_mb": (256, 65536),
    "concurrency.session_mb": (0, 2048),
    "concurrency.per_model_concurrent": (1, 8),
    "concurrency.cooldown_s": (0, 3600),
    "concurrency.admit_backoff_h": (0, 168),
    "turns.agent_max_turns": (10, 1000),
    "turns.life_profile_max_turns": (10, 500),
    "turns.worker_profile_max_turns": (10, 500),
    "turns.manager_profile_max_turns": (10, 500),
    "turns.delegation_max_iterations": (10, 5000),
    "turns.max_concurrent_children": (1, 32),
    # 委派环路的两道闸：深度与"机器级同时在跑几个会话"。
    # 之前它们是四处硬编码的常数（插件 2 / tell 6 / 桥 3 / 面板 8），
    # 面板上那一行只管 hermes 的 delegation.*，够不到 agent 自己派同伴这条路。
    "turns.recursion_max_depth": (1, 10),
    "turns.session_max_children": (1, 32),
    "turns.code_execution_max_tool_calls": (5, 1000),
    "bridge.max_runs_per_hour": (0, 10000),
    "explorer.promote_per_round": (1, 64),
    "explorer.collect_per_round": (1, 64),
    "gating.mute_after_manual": (1, 999),
    "gating.muted_ttl_hours": (1, 720),
    "gating.starvation_after_rounds": (1, 999),
    "gating.starvation_after_hours": (1, 168),
    # 迭代深度：一个任务允许返工几轮、重规划几次、交接几次。
    # （stall/plan_cap/max_questions 的消费者经典 pipeline 已删除，
    # 旋钮随之删除——面板上留着调不动的旋钮就是假旋钮。）
    # 这些不是次数额度，是**思考深度**的上限——原来全是模块级常量，
    # 面板改不动，也就等于「系统有多努力」是写死的。
    "pipeline.max_rework": (1, 20),
    "pipeline.max_replan": (0, 10),
    "pipeline.max_handoffs": (1, 50),
    "models.affinity_max_wait_s": (0, 600),
    # 限速计划闸的"最多等几秒"：窗口满了时，剩余等待 ≤ 该值就等一下再发
    # （几十秒级的 rpm 窗口等 2~5 秒常常就能发，省一次候选轮换）；超过就
    # 立刻拦下换候选。计划本体在 config/rateplan.json，每家单独写。
    "models.rateplan_max_wait_s": (0, 60),
    "due.scale": (0.05, 10.0),
    "restarts.per_hour": (1, 200),
    # 外部 Hermes 的提交配额。0 = 不限量。**这是唯一一个"外人能写"的入口**，
    # 所以它必须像其它额度一样可在面板上关，而不是只有一枚环境变量。
    "external.submit_per_day": (0, 10000),
    # v3 流程预算。`flow.runner` 的 DEFAULTS 原来读不到面板——于是"一个
    # topic 最多烧多少轮"只能改代码，而面板上那一栏写着"系统有多努力"。
    # 这一组是**整套 DEFAULTS**，不是挑几条：只接一半就等于剩下那半仍是死配置，
    # 而"改不动的默认值"和"没有默认值"在事故报告里长得一模一样。
    # 这一组**没有一行允许取 0**（下限 1，`flow.max_steps` 下限 5）：不存在
    # "0 = 不限量"的读法，所以不用登记进 tests/test-zero-means-unlimited.py
    # （那一条只盯"0 被当成限量"的键）。
    "flow.discovery_rounds": (1, 12),
    "flow.plan_rounds": (1, 12),
    "flow.review_rounds": (1, 8),
    "flow.running_rounds": (1, 20),
    "flow.assembly_rounds": (1, 8),
    "flow.final_rounds": (1, 6),
    "flow.assembly_rework": (1, 6),
    "flow.max_steps": (5, 400),
    "flow.max_topic_slice_s": (60, 86400),
    "flow.infra_rounds": (1, 10),
    "flow.resume_cooldown_s": (30, 86400),
    "flow.tick_s": (10, 3600),
    # 波内并行度（runner._h_running）。1 = 串行（旧行为）；实际并行数还要
    # 过 capacity.plan_parallelism 的内存闸——面板这只是"愿意开几个"，
    # 设备装不下时自动降到串行，不会因为拖了滑块就把 4GB 打爆。
    "flow.wave_concurrency": (1, 64),
    # 上下文交接（agents/base.act ⇄ agents/context.py）。
    # max_handoffs：同一个会话槽最多交接几次，到顶按"预算问题"报 BLOCKED
    # 转人工，而不是让交接-超限-再交接无限滚下去。
    "flow.max_handoffs": (1, 20),
    # 交接不再有"占比早触发"（用户口径 2026-11-07：交接应发生在窗口满→
    # 压缩反复多次之后，不是还没满就交）。判据只剩两个：压缩次数与硬超窗。
    "flow.handoff_window": (16384, 2000000),
    "flow.handoff_compress_limit": (1, 10),
    # 自主探索驱动器（flow/autonomy.py）。这几条以前不存在：v3 的自主线
    # 只有"有人 submit 一条 origin=autonomous 的 topic"才会动，等于没有自主。
    "autonomy.interval_s": (300, 86400),
    "autonomy.explorer_every_s": (300, 86400),
    "autonomy.manager_every_s": (1800, 604800),
    "autonomy.explorer_max_per_day": (0, 200),
    "autonomy.manager_max_per_day": (0, 200),
    "autonomy.explorer_fetch_budget": (0, 100),
    "autonomy.max_per_day": (0, 200),
    "autonomy.idle_grace_s": (0, 86400),
    "autonomy.discovery_rounds": (1, 6),
    # 高自主：failed 的 topic 自主线自己带教训重试，超限才转人工。
    # cooldown 是同一个 topic 两次自动重试之间的最短间隔（防对死上游连撞）。
    "autonomy.auto_retry_max": (1, 5),
    "autonomy.auto_retry_cooldown_s": (300, 604800),
}

#: 阶梯型旋钮：一列数，不是单值。面板按逗号分隔读写，存成整数列表。
#: 这两条以前只存在于 conductor 的常量里——面板上看不见，也就永远调不动，
#: 而 conductor 的注释一直声称"冷却最长到 6 小时"。
LISTS = {
    # 上游失败后的冷却阶梯（模型策略层）。0 级会让每次失败都立刻重试同一个坏模型。
    "models.cooldown_steps_s": {"min": 1, "max": 86400, "max_items": 8},
}

BOOLS = {
    "attempt_budget.pacing",
    "defer_when_user_busy",
    "models.respect_provider_quota",
    "models.free_only",
    # 按每家限速计划（config/rateplan.json）在发请求前拦截：窗口满了不发，
    # 一次上游调用都不烧。与 respect_provider_quota 的区别：那是对 rank 表
    # 里手填的 per-model 额度做事后挪位，这是对**声明式**的每家计划做事前硬闸。
    "models.rateplan",
    "external.submit_enabled",
    "autonomy.enabled",
    "autonomy.auto_retry",
    "autonomy.lessons",
}

# 人类可读的面板元数据（网页端直接渲染这份，不再自己抄一遍）。
LABELS: dict[str, dict] = {
    "autonomy.enabled": {"label": "启用自主探索", "group": "自主探索",
                         "help": "开=空闲时由管理者体检 + 探索者调研，"
                                 "经检查者评估后自行立项。关=只接人/外部提交。"},
    "autonomy.interval_s": {"label": "两轮探索的间隔", "unit": "秒", "group": "自主探索",
                            "help": "一次探索会起 2~3 个会话（探索/检查）。"
                                    "太勤会挤占主线额度，太懒则系统不进化。"},
    "autonomy.explorer_every_s": {"label": "探索者外部研究间隔", "unit": "秒", "group": "自主探索",
                                  "help": "探索者向外：按能力缺口上网查 GitHub/论文/文档，"
                                          "与自身对比产出 adopt/adapt/reject 提议。"},
    "autonomy.manager_every_s": {"label": "管理者体检间隔", "unit": "秒", "group": "自主探索",
                                 "help": "管理者向内：读自身指标与流程/设备/架构，产出内部提议。"
                                         "提议不会直接立项，必须经检查者与 Quad intake。"},
    "autonomy.explorer_max_per_day": {"label": "探索者每天轮次上限", "unit": "次/天", "group": "自主探索",
                                      "help": "0 = 不限量。与管理者配额分开，互不挤占。"},
    "autonomy.manager_max_per_day": {"label": "管理者每天轮次上限", "unit": "次/天", "group": "自主探索",
                                     "help": "0 = 不限量。与探索者配额分开，互不挤占。"},
    "autonomy.explorer_fetch_budget": {"label": "探索者每轮取数配额", "unit": "次", "group": "自主探索",
                                       "help": "每轮外部研究最多发几次源请求（限速+缓存另计）。"
                                               "高强度但有界。"},
    "autonomy.max_per_day": {"label": "每天自主立项上限", "unit": "次/天", "group": "自主探索",
                             "help": "0 = 不限量（仍受间隔与空闲判据约束）。"},
    "autonomy.idle_grace_s": {"label": "主线空闲多久才自主", "unit": "秒", "group": "自主探索",
                              "help": "有 P0~P2 的 topic 在跑时不探索，避免和人的任务抢网关。"
                                      "这里是最短静默时间。"},
    "autonomy.discovery_rounds": {"label": "立项审查轮数", "unit": "轮", "group": "自主探索",
                                  "help": "探索者⇄检查者最多讨论几轮。2 轮通常够；"
                                          "调大=更严格，也更贵。"},
    "autonomy.auto_retry": {"label": "失败自动复盘重试", "group": "自主探索",
                            "help": "开=failed 的 topic 由自主线带着上一轮的缺陷清单"
                                    "自动重试（origin 不变、排同档队尾），用尽重试次数"
                                    "才转人工。人手动 retry 不受此限。关=失败立即转人工"
                                    "（旧行为）。"},
    "autonomy.auto_retry_max": {"label": "同一 topic 自动重试上限", "unit": "次",
                                "group": "自主探索",
                                "help": "反复失败说明方向或能力有问题，重试到上限就"
                                        "提炼失败教训并转人工——机器不该对同一堵墙"
                                        "无限撞。"},
    "autonomy.auto_retry_cooldown_s": {"label": "自动重试最短间隔", "unit": "秒",
                                       "group": "自主探索",
                                       "help": "同一个 failed topic 两次自动重试之间"
                                               "至少隔这么久，防对着死上游连撞。"},
    "autonomy.lessons": {"label": "交付/失败/介入后提炼教训", "group": "自主探索",
                         "help": "开=每次交付、判死、人工介入之后调一次模型，把经历"
                                 "提炼成可泛化的教训写进知识库（含人的介入原因——"
                                 "『人为什么要说话』是最高质量的改进信号）。"
                                 "提炼失败不影响主流程。"},
    "attempt_budget.per_day": {"label": "每天尝试次数上限", "unit": "次/天", "group": "每日额度",
                               "help": "0 = 不限量。这是原先卡住自主循环的那一条（旧值 12）。"},
    "attempt_budget.pacing": {"label": "按小时摊开额度", "group": "每日额度",
                              "help": "开=允许量随一天时间增长。不限量时无关。"},
    "attempt_budget.min_burst": {"label": "摊开额度的起步突发", "unit": "次", "group": "每日额度",
                                 "help": "开「按小时摊开」后，一天开始时先允许的最小突发次数（0=完全按小时线性放行）。"},
    "integrations_per_day": {"label": "每天自动落地上限", "unit": "次/天", "group": "每日额度",
                             "help": "0 = 不限量（落地仍由风险分级与回归门控把关，不是无条件落地）。"},
    "explorer_backlog_per_day": {"label": "每天候选写入上限", "unit": "条/天", "group": "每日额度",
                                 "help": "0 = 观察阶段不限量产出候选。"},
    "self_review_every": {"label": "每 N 轮架构自审", "unit": "轮", "group": "每日额度",
                          "help": "0 = 关闭。这类轮次历史上几乎只产文档，不提升能力。"},
    "defer_when_user_busy": {"label": "用户在忙时让路", "group": "每日额度",
                             "help": "开=检测到你活跃就整轮跳过后台探索。这不是额度，是让优先级的："
                                     "你在这台机器上敲命令时，后台不跟你的会话抢网关。用户明确要求保留。"},
    "user_busy_grace_s": {"label": "让路宽限窗口", "unit": "秒", "group": "每日额度",
                          "help": "判定「你还在用机器」的回看窗口：最近这么多秒内有活动就算忙。配合「用户在忙时让路」使用。"},
    "cooldowns.project_h": {"label": "项目类冷却", "unit": "小时", "group": "冷却与间隔",
                            "help": "同一项目两次动手的最小间隔（旧值 6h）。"},
    "cooldowns.capability_h": {"label": "能力类冷却", "unit": "小时", "group": "冷却与间隔"},
    "cooldowns.meta_h": {"label": "自检类冷却", "unit": "小时", "group": "冷却与间隔",
                         "help": "旧值 7 天。"},
    "cooldowns.curiosity_h": {"label": "好奇类冷却", "unit": "小时", "group": "冷却与间隔"},
    "cooldowns.curiosity_revisit_h": {"label": "同一颗种子重访间隔", "unit": "小时", "group": "冷却与间隔"},
    "cooldowns.retry_after_h": {"label": "失败后重试间隔", "unit": "小时", "group": "冷却与间隔",
                                "help": "旧值 2h。"},
    "timeout_budget.implement_s": {"label": "一次改造的时间预算", "unit": "秒", "group": "时间预算",
                                   "help": "旧值 1800。这是给任务的预算，不是判活秒表。"},
    "timeout_budget.propose_s": {"label": "提案预算", "unit": "秒", "group": "时间预算"},
    "timeout_budget.audit_s": {"label": "审计预算", "unit": "秒", "group": "时间预算"},
    "timeout_budget.explore_note_s": {"label": "探索报告预算", "unit": "秒", "group": "时间预算"},
    "timeout_budget.explore_note_min_interval_s": {"label": "探索报告最小间隔", "unit": "秒", "group": "时间预算"},
    "models.respect_provider_quota": {"label": "避开打满上游额度的模型", "group": "模型选择",
                                      "help": "这不是自设额度，是上游 429 的现实；关掉只会更多失败重试。"},
    "models.hot_calls_per_window": {"label": "同模型过热阈值", "unit": "次/窗口", "group": "模型选择",
                                    "help": "0 = 不判过热。"},
    "models.window_s": {"label": "过热统计窗口", "unit": "秒", "group": "模型选择"},
    "models.free_only": {"label": "只用免费模型（防花钱）", "group": "模型选择",
                         "help": "⚠ 关掉以后付费模型会被自动选中并产生真实账单。这一条默认保持开启。"},
    "models.rateplan": {"label": "按每家限速计划拦截（rateplan）", "group": "模型选择",
                        "help": "开=发请求前按 config/rateplan.json 声明的每家 RPM/RPD/TPM 检查，"
                                "窗口满了不发（一次上游调用都不烧）。计划文件手工维护，每家规则带来源。"
                                "429 从此不靠猜。"},
    "models.rateplan_max_wait_s": {"label": "限速窗口最多等几秒", "unit": "秒", "group": "模型选择",
                                   "help": "出口闸发现窗口满时：剩余等待 ≤ 该值就等一下再发，"
                                           "否则立刻换候选。0 = 不等，直接换。"},
    "concurrency.ceiling": {"label": "兼容调度器会话上限", "unit": "个会话", "group": "并发与深度",
                            "help": "经典调度器（scheduler.py）用；Quad 引擎的总量由系统设计"
                                    "内存决定：concurrency.system_budget_mb ÷ concurrency.session_mb。"},
    "concurrency.system_budget_mb": {"label": "系统设计内存上限", "unit": "MB", "group": "并发与深度",
                                     "help": "这套系统自己最多占多少内存，与设备大小无关。"
                                             "设备更紧时按“可用内存 - 300MB”的 75% 自动收紧。"},
    "concurrency.session_mb": {"label": "单会话资源核算", "unit": "MB", "group": "并发与深度",
                               "help": "0 = 按实测自动（推荐）：用真实会话峰值 RSS 折算；"
                                       ">0 才人工覆盖。设计上限 ÷ 该值 = 会话槽总数。"},
    "concurrency.per_model_concurrent": {"label": "同一模型并发数", "unit": "个", "group": "并发与深度",
                                         "help": "保持 1：同一个免费模型并发必互撞 429。"},
    "concurrency.cooldown_s": {"label": "角色冷却", "unit": "秒", "group": "并发与深度"},
    "concurrency.admit_backoff_h": {"label": "准入退避", "unit": "小时", "group": "并发与深度",
                                    "help": "旧值 12h——一次失败就让该角色半天进不来。"},
    "turns.agent_max_turns": {"label": "单次会话最大轮数", "unit": "轮", "group": "并发与深度",
                              "help": "旧值 40（框架默认 150）。这是思考**深度**，最贴近「变聪明」的一条。"},
    "turns.life_profile_max_turns": {"label": "life 角色轮数", "unit": "轮", "group": "并发与深度",
                                     "help": "旧值 20。"},
    "turns.worker_profile_max_turns": {"label": "worker 角色轮数", "unit": "轮", "group": "并发与深度",
                                       "help": "旧值 20。"},
    "turns.manager_profile_max_turns": {"label": "manager 角色轮数", "unit": "轮", "group": "并发与深度",
                                        "help": "旧值 20。调度者要读队列、比候选、判风险，20 步只够列个清单。"},
    "turns.delegation_max_iterations": {"label": "委派最大迭代", "unit": "次", "group": "并发与深度"},
    "turns.max_concurrent_children": {"label": "子 agent 并发（单个 agent 能同时派几个）",
                                      "unit": "个", "group": "并发与深度",
                                      "help": "旧值 5。写进 hermes 的 delegation.max_concurrent_children，"
                                             "管的是**一个 agent 自己**能同时挂几个孩子；"
                                             "机器级总量由「同时在跑的会话数」那一行 + 内存决定。"},
    "turns.recursion_max_depth": {"label": "委派嵌套深度", "unit": "层", "group": "并发与深度",
                                  "help": "A 叫 B、B 叫 C… 最多几层。这是环路保险丝，不是额度："
                                         "没有它，两个 agent 互相 @ 就能把机器刷满。"
                                         "旧值硬编码 3（插件层、tell.py、room.py、消息桥各写各的）。"},
    "turns.session_max_children": {"label": "同时在跑的会话数（委派闸）", "unit": "个",
                                   "group": "并发与深度",
                                   "help": "agent 自己派同伴时的**机器级**并发闸（含发起者自己）。"
                                          "实际上限取 min(这一行, 内存算出来的数)：内存不够时照样拒，"
                                          "但拒绝理由会说是哪一条绑住的。"
                                          "旧值三处矛盾：插件层 2 / tell.py 6 / 面板 8。"},
    "turns.code_execution_max_tool_calls": {"label": "代码执行工具调用上限", "unit": "次", "group": "并发与深度",
                                            "help": "旧值 50。"},
    "bridge.max_runs_per_hour": {"label": "消息桥每小时会话数", "unit": "个/小时", "group": "并发与深度",
                                 "help": "0 = 不限量。旧值 20，是硬编码常量。防跑飞的仍是 MAX_DEPTH=3 与 MAX_ATTEMPTS=3。"},
    "explorer.promote_per_round": {"label": "每轮转正候选数", "unit": "条", "group": "每日额度",
                                   "help": "旧值 1（硬编码）：每轮只放行一条，候选池再大也是排队。"},
    "explorer.collect_per_round": {"label": "每轮观察采集数", "unit": "条", "group": "每日额度",
                                   "help": "旧值 8（硬编码）。"},
    "gating.mute_after_manual": {"label": "连判几次「交人工」后静音", "unit": "次", "group": "冷却与间隔",
                                 "help": "旧值 2：同一个问题被判两次 manual 就静音，等于把它永久藏起来。"},
    "gating.muted_ttl_hours": {"label": "静音有效期", "unit": "小时", "group": "冷却与间隔",
                               "help": "旧值 24。静音过期后重新评估一次。"},
    "gating.starvation_after_rounds": {"label": "几轮见底算枯竭", "unit": "轮", "group": "冷却与间隔",
                                       "help": "旧值 6。这是把「根本没在查」说出来的告警线，调低更敏感。"},
    "gating.starvation_after_hours": {"label": "几小时无产出算枯竭", "unit": "小时", "group": "冷却与间隔",
                                      "help": "旧值 6，与轮数取「或」。"},
    "pipeline.max_rework": {"label": "checker 打回后允许返工几轮", "unit": "轮", "group": "并发与深度",
                            "help": "旧值 3（模块常量）。这是「一条路走不通之前允许试几次」，直接决定复杂任务的成功率。"},
    "pipeline.max_replan": {"label": "任务级重规划次数", "unit": "次", "group": "并发与深度",
                            "help": "旧值 1。0 = 拆错了也只能认。"},
    "pipeline.max_handoffs": {"label": "同一任务最多交接几次", "unit": "次", "group": "并发与深度",
                              "help": "旧值 5（R8：达上限必须改策略）。"},
    "due.scale": {"label": "周期维护节律乘数", "unit": "倍", "group": "循环节律",
                  "help": "<1 更勤、>1 更懒。乘在 due.py 的每个 cadence 上（备份/夜间汇总/日审/维护/模型清单刷新）。旧值：源码常数不可调。注意调快会压缩备份窗（保留 7 份 × 周期）。"},
    "restarts.per_hour": {"label": "自愈动作每小时几次", "unit": "次", "group": "循环节律",
                          "help": "supervisor 重启 conductor/网关这类动作的限速。挡的是崩溃循环，不是模型额度；旧值 3 写死在源码，三次之后它就此罢手等人来。recover.py 的独立恢复路径不进面板（frozen L8）。"},
    "models.affinity_max_wait_s": {"label": "宁可等首选模型几秒", "unit": "秒", "group": "模型选择",
                                   "help": "旧值 45。切模型的代价是重新 prime 上下文，等一会儿通常更便宜。"},
    "models.cooldown_steps_s": {"label": "上游失败冷却阶梯", "unit": "秒", "group": "模型选择",
                                "list": True,
                                "help": "第 1/2/3/4 次失败后分别冷却多久。旧值 60,180,420,900。"},
    "external.submit_enabled": {"label": "外部 Hermes 可以提交任务", "group": "外部接入",
                                "help": "旧值：只有 AGENT_STACK_EXTERNAL_SUBMIT 一枚环境变量，"
                                        "面板上看不见这一条入口。这是系统里唯一一个「外人能写」的"
                                        "入口，所以它必须能在这里一键关掉；关掉后 stack_submit 一律"
                                        "拒绝并说明原因，只读工具（状态/topic/交接包）不受影响。"
                                        "环境变量是紧急拉闸：两边任一为关即关闭。"},
    "external.submit_per_day": {"label": "外部每天可新建 topic 数", "unit": "个/天", "group": "外部接入",
                                "help": "0 = 不限量。计的是**今天由外部新建出来的 topic 数**，"
                                        "直接从 topic 账本派生，不另记一份流水——所以重启、改配置都"
                                        "不会把已经用掉的额度清零。同一目标重复提交落在同一个 topic，"
                                        "不重复占额。"},
    # ── v3 流程预算（`flow/runner.py` 的 DEFAULTS 现在能被面板调）──────────
    "flow.discovery_rounds": {"label": "探索阶段最多几轮", "unit": "轮", "group": "并发与深度",
                              "help": "自主来源先探索、再立项。**环外**班数：一轮 = 探索者出一版"
                                      "发现 + 检查者审一次（审完没过时意见留在账本里，下一班接着改）。"
                                      "用完仍未通过就判 failed 转人工。"},
    "flow.plan_rounds": {"label": "规划阶段最多几轮", "unit": "轮", "group": "并发与深度",
                         "help": "**环外**班数。每一班都带着检查者上一轮的缺陷接着改"
                                 "（`topic.review_feedback`），不是从零重想一遍。规划反复被驳回时，"
                                 "到数就转人工，而不是继续对着同一份目标磨。"},
    "flow.review_rounds": {"label": "检查者⇄生产者最多循环几轮", "unit": "轮", "group": "并发与深度",
                           "help": "**环内**的循环，探索/规划/每个工作流/汇总共用同一个数"
                                   "（同一条 `review_loop` 实现，预算也该是同一个）。"
                                   "一轮 = 检查者判一次，没过生产者改一次，然后**再判**——"
                                   "runner 以前把它硬写成 1，改完没人复审，「讨论到没问题」就只剩"
                                   "「我说了你改了」。这个数乘在产物上：6 个并行部分 × 4 轮 = 24 次会话，"
                                   "所以它比别的旋钮便宜得少，上限也压得更低。"},
    "flow.running_rounds": {"label": "RUNNING 阶段最多几轮", "unit": "轮", "group": "并发与深度",
                            "help": "一轮 = 把所有「依赖已满足」的工作流各跑一次（每个工作流内部"
                                    "还有自己的审查循环）。原来 runner 只有 `max_steps` 兜底，"
                                    "而 `max_steps` 数的是「步」不是「轮」：一个 topic 卡在"
                                    "反复返工时，每一轮都在起真会话、烧真额度，80 步之内没人喊停。"
                                    "用完这轮数就判 failed 转人工——「停下来等人」比「再试一轮」便宜。"},
    "flow.assembly_rounds": {"label": "汇总阶段最多几轮", "unit": "轮", "group": "并发与深度",
                             "help": "汇总者写报告 + 被审的次数（不含打回工作流那些轮）。"},
    "flow.final_rounds": {"label": "终审最多几轮", "unit": "轮", "group": "并发与深度",
                          "help": "终审打回是带着意见打回汇总者的。用完仍未通过就 failed 转人工——"
                                  "终审是最后一道闸，它不接受「无限再试」。"},
    "flow.assembly_rework": {"label": "汇总最多打回几次工作流", "unit": "次", "group": "并发与深度",
                             "help": "汇总者发现某几个部分互相矛盾时把它们打回重做。下限 1："
                                     "0 会被读成「一次都不许打回」，那是另一个意思，别混在这里。"},
    "flow.max_steps": {"label": "单个 topic 一次最多走几步", "unit": "步", "group": "并发与深度",
                       "help": "一次 `run_topic` 内的状态机步数。到顶就暂停（`paused_by=budget`）"
                               "并等冷却，不判失败——步数用尽说明我们可能绕进了环，"
                               "而不是产物不合格。"},
    "flow.max_topic_slice_s": {"label": "同档时间片", "unit": "秒", "group": "并发与深度",
                               "help": "单通道推进器里，一个 topic 连续跑多久后让位给同优先级 peer。"
                                       "只在还有同档 topic 等待时生效；让位不判失败、不烧轮次。"},
    "flow.infra_rounds": {"label": "上游连续不可用几次才停", "unit": "次", "group": "并发与深度",
                          "help": "只数「连续」的上游失败（502/超时），中间只要跑成一次就清零。"
                                  "上游不可用不是产物的错，不该记进产物账；但「不计轮数」如果没有任何"
                                  "上界，就成了对着死上游无限重试——4GB 的板子会一直醒着烧额度。"
                                  "到数就暂停并等冷却，不判 failed。"},
    "flow.resume_cooldown_s": {"label": "自暂停后隔多久再试", "unit": "秒", "group": "冷却与间隔",
                               "help": "被 `paused_by=upstream` 或 `paused_by=budget` 自暂停的"
                                       "topic 至少要隔这么久才自动恢复。缺了它，`run_once` 每轮都会"
                                       "把它恢复回去（它每个循环都调用 resume_paused），于是「暂停」"
                                       "只活 60 秒，冷却形同虚设——这跟 2026-11-02 发现的「conductor "
                                       "注释说冷却到 6 小时、面板却管不动」是同一类错。"
                                       "P0 抢占的恢复不看这个值：人来了就立刻让路、人走了就立刻接上。"},
    "flow.tick_s": {"label": "v3 循环空转多久再看一次", "unit": "秒", "group": "冷却与间隔",
                    "default": 60,   # 仅显示兜底：键未配置时面板显示 60（loopd 的出厂值），不是 None

                    "help": "`flow.py run --loop` 在**这一轮什么都没推进**时睡多久（推进了就连着跑，"
                            "不看这个值）。以前常驻模式写死 `--interval 60` 在单元文件里：切档、"
                            "改节律都要改单元并重载 systemd，而面板上看不着它。"},
    "flow.wave_concurrency": {"label": "一波同时跑几个工作流", "unit": "个", "group": "并发与深度",
                              "help": "规划按「部分」分波之后，同波写集不相交的部分**真的同时**起会话"
                                      "（原来是一个跑完再跑下一个——分解可以并行，执行却是串行）。"
                                      "这只是意愿值：实际并行数取 min(这里, 本波宽度, 内存装得下几个)，"
                                      "内存不够自动降回串行。每个会话实测 220~240MB。"},
    "flow.max_handoffs": {"label": "同一会话槽最多交接几次", "unit": "次", "group": "并发与深度",
                          "help": "上下文超限 → 总结 → 新会话接手是自动的；但一个槽位反复交接说明"
                                  "任务本身在膨胀。到顶按「预算问题」报 BLOCKED 转人工，"
                                  "而不是让交接-超限-再交接滚成死循环。只数真交接（note=handoff），"
                                  "worktree 重建、续会话失败换新都不算。"},
    "flow.handoff_window": {"label": "会话上下文窗口", "unit": "token", "group": "并发与深度",
                            "help": "交接预算的分母。跟 hermes 会话的模型窗口走；换了长窗口模型就把"
                                    "这里一起调大，否则压缩计数还没攒够就先撞硬窗口。"},
    "flow.handoff_compress_limit": {"label": "同会话压缩几次就交接", "unit": "次", "group": "并发与深度",
                                    "help": "hermes 自己压过 2 次说明摘要已经摘要过了，信息损耗开始"
                                            "大于收益——这时该换一个带着交接包的新会话，而不是继续压。"},
}

PRESETS: dict[str, dict] = {
    "unrestricted": {
        "desc": "不限量：想跑就跑，只受内存、上游 429 与风险分级约束（付费开关不动）",
        "values": {
            "attempt_budget.per_day": 0, "attempt_budget.pacing": False,
            "integrations_per_day": 0, "explorer_backlog_per_day": 0,
            # 让路不属于"自设额度"：它限的不是系统能干多少活，而是**用户在用这台
            # 机器时后台不抢网关**（用户明确要保留这一条）。所以三个预设都是 True。
            "defer_when_user_busy": True, "self_review_every": 0,
            "cooldowns.project_h": 0.5, "cooldowns.capability_h": 0.5,
            "cooldowns.meta_h": 6, "cooldowns.curiosity_h": 0.5,
            # 1 而不是 0.5：life.py 用 `int(retry_after_hours)` 取小时数，
            # 0.5 会被截成 0 —— 那不是"退避很短"，是"完全不退避"，
            # 同一个失败候选每轮被重复挑中，额度烧在同一个坑里。
            "cooldowns.retry_after_h": 1,
        
            "concurrency.admit_backoff_h": 2, "concurrency.cooldown_s": 15,
            "turns.agent_max_turns": 150, "turns.life_profile_max_turns": 80,
            "turns.worker_profile_max_turns": 80, "turns.max_concurrent_children": 8,
            # turns.* 必须**整组**出现在每个预设里：原来三档都漏了下面三行，
            # 点「不限量」后它们保持旧值不动，而"不限量"是个全称承诺。
            # 补齐的值按规则推，不是拍脑袋：manager 与 life/worker 同档；
            # 全局深度类按本预设 agent_max_turns 的比例缩放（基准 500 / 100）。
            "turns.manager_profile_max_turns": 80,
            "turns.delegation_max_iterations": 500,
            "turns.code_execution_max_tool_calls": 100,
            # 委派闸门也归面板管：以前插件层写死 2、tell.py 写死 6，
            # 面板拖到 8 也够不到这条路（delegation.* 只影响 hermes 内部）。
            "turns.recursion_max_depth": 5, "turns.session_max_children": 8,
            # 深度/持久度：不限量不只是"多跑几轮"，更是"每轮啃得更狠"。
            "pipeline.max_rework": 8,
            "pipeline.max_replan": 6, "pipeline.max_handoffs": 20,
            "models.affinity_max_wait_s": 90,
            "models.cooldown_steps_s": [45, 120, 240, 420],
            "due.scale": 0.75, "restarts.per_hour": 12,
            # 下面这批是 2026-11-02 补齐的：预设原本只覆盖 61 行里的 35 行，
            # 点「不限量」后 bridge.max_runs_per_hour（每小时会话数）、
            # gating.*（静音/枯竭）、explorer.promote_per_round（每轮只转正 1 条）
            # 等 26 行保持旧值不动——"不限量"是个全称承诺，漏一行就是假承诺。
            # 唯一的例外见 PRESET_EXEMPT：那两行不是自设额度，是花钱开关与上游现实。
            "bridge.max_runs_per_hour": 0,
            "attempt_budget.min_burst": 0, "user_busy_grace_s": 120,
            # 设计内存上限：不限量档给 16GB（设备真不够时硬件额度会自动收紧），
            # 单会话核算保持 320MB；per_model 保持 1：同一个免费模型并发
            # 必互撞 429，那是上游现实不是自设额度。
            "concurrency.system_budget_mb": 16384, "concurrency.session_mb": 0,
            "concurrency.ceiling": 24, "concurrency.per_model_concurrent": 1,
            "cooldowns.curiosity_revisit_h": 1,
            "explorer.collect_per_round": 24, "explorer.promote_per_round": 4,
            # 静音是"同一个已判交人工的问题别反复提"，不是永久藏起来：
            # 放宽触发次数 + 缩短有效期 = 同一问题更早回来被重看一次。
            "gating.mute_after_manual": 4, "gating.muted_ttl_hours": 1,
            "gating.starvation_after_hours": 3, "gating.starvation_after_rounds": 4,
            "models.hot_calls_per_window": 0, "models.window_s": 3600,
            # 不限量 = 计划闸也不等：窗口满了立刻换候选，不钉在网关上。
            "models.rateplan": False, "models.rateplan_max_wait_s": 0,
            # 时间预算是"给任务多少时间"，不是判活秒表：不限量就该给足。
            "timeout_budget.implement_s": 7200, "timeout_budget.propose_s": 1800,
            "timeout_budget.audit_s": 1800, "timeout_budget.explore_note_s": 1800,
            "timeout_budget.explore_note_min_interval_s": 300,
            # v3 流程预算：轮次类一律给到宽（RANGE 的上界是"夹手"的护栏，
            # 不是推荐值，所以这里取"够跑完一件真事"的那一侧），冷却取下界 30 秒：
            # 这一档要的是"上游一恢复就立刻接着跑"，不是"省额度"。
            "flow.discovery_rounds": 6, "flow.plan_rounds": 6,
            "flow.review_rounds": 6, "flow.running_rounds": 20,
            "flow.assembly_rounds": 6, "flow.final_rounds": 4,
            "flow.assembly_rework": 4, "flow.max_steps": 200,
            "flow.max_topic_slice_s": 1800,
            "flow.infra_rounds": 10, "flow.resume_cooldown_s": 30, "flow.tick_s": 10,
            # 不限量档：波内并行开到 4（内存闸仍是真上限），交接放宽到 8 次。
            "flow.wave_concurrency": 4, "flow.max_handoffs": 8,
            "flow.handoff_window": 131072,
            "flow.handoff_compress_limit": 4,
            # 外部入口在"不限量"档当然不限量。它不是花钱开关，所以跟着走；
            # 真正不该跟着预设动的是付费与上游 429 那两行（见 PRESET_EXEMPT）。
            "external.submit_enabled": True, "external.submit_per_day": 0,
            # 自主探索：不限量档 = 10 分钟一轮、体检每小时一次、每天不封顶。
            # 仍然受"主线空闲"约束——那不是额度，是优先级。
            "autonomy.enabled": True, "autonomy.interval_s": 600,
            "autonomy.explorer_every_s": 600, "autonomy.manager_every_s": 3600,
            "autonomy.explorer_max_per_day": 0, "autonomy.manager_max_per_day": 0,
            "autonomy.explorer_fetch_budget": 12, "autonomy.max_per_day": 0,
            "autonomy.idle_grace_s": 300, "autonomy.discovery_rounds": 4,
            "autonomy.auto_retry": True, "autonomy.auto_retry_max": 2,
            "autonomy.auto_retry_cooldown_s": 600, "autonomy.lessons": True,
        },
    },
    "balanced": {
        "desc": "放开次数但保留节律：不烧一早上，也不整天睡觉",
        "values": {
            "attempt_budget.per_day": 0, "attempt_budget.pacing": False,
            "integrations_per_day": 0, "explorer_backlog_per_day": 40,
            "defer_when_user_busy": True, "self_review_every": 0,
            "cooldowns.project_h": 1, "cooldowns.capability_h": 1,
            "cooldowns.meta_h": 12, "cooldowns.curiosity_h": 1,
            "cooldowns.retry_after_h": 1,
        
            "concurrency.admit_backoff_h": 3, "concurrency.cooldown_s": 30,
            "turns.agent_max_turns": 120, "turns.life_profile_max_turns": 60,
            "turns.worker_profile_max_turns": 60, "turns.max_concurrent_children": 6,
            # 补齐规则见 unrestricted 里的说明（manager 与 life 同档，
            # 全局深度类按 agent_max_turns 比例缩放）
            "turns.manager_profile_max_turns": 60,
            "turns.delegation_max_iterations": 400,
            "turns.code_execution_max_tool_calls": 80,
            "turns.recursion_max_depth": 4, "turns.session_max_children": 6,
            "pipeline.max_rework": 5,
            "pipeline.max_replan": 4, "pipeline.max_handoffs": 12,
            "models.affinity_max_wait_s": 60,
            "models.cooldown_steps_s": [45, 120, 240, 420],
            "due.scale": 1.0, "restarts.per_hour": 6,
            # 均衡 = 次数放开、节律保留：额度类仍是 0/不限量，
            # 补的是"别把一早上烧完"的那部分——冷却、退避、静音有效期。
            "bridge.max_runs_per_hour": 0, "attempt_budget.min_burst": 0,
            "user_busy_grace_s": 180,
            "concurrency.system_budget_mb": 4096, "concurrency.session_mb": 0,
            "concurrency.ceiling": 24, "concurrency.per_model_concurrent": 1,
            "cooldowns.curiosity_revisit_h": 3,
            "explorer.collect_per_round": 16, "explorer.promote_per_round": 2,
            "gating.mute_after_manual": 3, "gating.muted_ttl_hours": 6,
            "gating.starvation_after_hours": 6, "gating.starvation_after_rounds": 6,
            "models.hot_calls_per_window": 80, "models.window_s": 3600,
            # 均衡档开计划闸：满了等一小会儿（rpm 窗口常是几十秒级），
            # 等不到就换候选。
            "models.rateplan": True, "models.rateplan_max_wait_s": 5,
            "timeout_budget.implement_s": 3600, "timeout_budget.propose_s": 900,
            "timeout_budget.audit_s": 900, "timeout_budget.explore_note_s": 1200,
            "timeout_budget.explore_note_min_interval_s": 600,
            # v3 流程预算（均衡档）：一个 topic 正常该在 2~3 轮内收敛，5 轮是
            # "再给它一次机会"的余量；上游连续 3 次不可用就停手，15 分钟再看。
            # 这一组就是 DEFAULTS 的出厂值，改这里等于改默认行为。
            "flow.discovery_rounds": 3, "flow.plan_rounds": 3,
            "flow.review_rounds": 3, "flow.running_rounds": 5,
            "flow.assembly_rounds": 3, "flow.final_rounds": 2,
            "flow.assembly_rework": 2, "flow.max_steps": 80,
            "flow.max_topic_slice_s": 1800,
            "flow.infra_rounds": 3, "flow.resume_cooldown_s": 900, "flow.tick_s": 60,
            # 均衡档 = DEFAULTS 的出厂值：并行 64（真实上限由运行期 CPU/内存
            # 动态闸和会话槽守）、交接 3 次。
            "flow.wave_concurrency": 64, "flow.max_handoffs": 3,
            "flow.handoff_window": 131072,
            "flow.handoff_compress_limit": 2,
            "external.submit_enabled": True, "external.submit_per_day": 0,
            "autonomy.enabled": True, "autonomy.interval_s": 3600,
            "autonomy.explorer_every_s": 3600, "autonomy.manager_every_s": 21600,
            "autonomy.explorer_max_per_day": 12, "autonomy.manager_max_per_day": 4,
            "autonomy.explorer_fetch_budget": 6, "autonomy.max_per_day": 12,
            "autonomy.idle_grace_s": 600, "autonomy.discovery_rounds": 2,
            "autonomy.auto_retry": True, "autonomy.auto_retry_max": 1,
            "autonomy.auto_retry_cooldown_s": 1800, "autonomy.lessons": True,
        },
    },
    "quiet": {
        "desc": "省额度：给你专心用机器的时段",
        "values": {
            "attempt_budget.per_day": 12, "attempt_budget.pacing": True,
            "integrations_per_day": 40, "explorer_backlog_per_day": 5,
            "defer_when_user_busy": True, "self_review_every": 24,
            "cooldowns.project_h": 6, "cooldowns.capability_h": 12,
            "cooldowns.meta_h": 168, "cooldowns.curiosity_h": 3,
            "cooldowns.retry_after_h": 2,
        
            "concurrency.admit_backoff_h": 12, "concurrency.cooldown_s": 60,
            "turns.agent_max_turns": 40, "turns.life_profile_max_turns": 20,
            "turns.worker_profile_max_turns": 20, "turns.max_concurrent_children": 5,
            "turns.manager_profile_max_turns": 20,
            "turns.delegation_max_iterations": 130,
            "turns.code_execution_max_tool_calls": 30,
            "turns.recursion_max_depth": 3, "turns.session_max_children": 3,
            # 安静 = 少动手也少费劲：返工/重规划/拆分一起收窄，省的是模型调用。
            "pipeline.max_rework": 2,
            "pipeline.max_replan": 2, "pipeline.max_handoffs": 5,
            "models.affinity_max_wait_s": 30,
            "models.cooldown_steps_s": [60, 180, 360, 720],
            "due.scale": 1.5, "restarts.per_hour": 3,
            # 安静档是真的会设上限——这一档的存在意义就是"这段时间少花额度"，
            # 所以它必须能盖住 bridge 每小时会话数和 explorer 吞吐。
            "bridge.max_runs_per_hour": 4, "attempt_budget.min_burst": 0,
            "user_busy_grace_s": 300,
            "concurrency.system_budget_mb": 2048, "concurrency.session_mb": 0,
            "concurrency.ceiling": 12, "concurrency.per_model_concurrent": 1,
            "cooldowns.curiosity_revisit_h": 12,
            "explorer.collect_per_round": 8, "explorer.promote_per_round": 1,
            "gating.mute_after_manual": 2, "gating.muted_ttl_hours": 24,
            "gating.starvation_after_hours": 12, "gating.starvation_after_rounds": 12,
            "models.hot_calls_per_window": 30, "models.window_s": 3600,
            # 安静档更惜额度：闸开着，愿意多等几秒再发，减少白换一轮。
            "models.rateplan": True, "models.rateplan_max_wait_s": 8,
            "timeout_budget.implement_s": 1800, "timeout_budget.propose_s": 600,
            "timeout_budget.audit_s": 300, "timeout_budget.explore_note_s": 900,
            "timeout_budget.explore_note_min_interval_s": 1800,
            # 流程侧给"少绕几圈"而不是"停掉流程"：安静档压的是自主循环的花费，
            # 不是把状态机的轮次上限改成 0（0 会让每个工作流一次都跑不完）。
            # 每一行都至少留 1 轮：一次都不许跑 = 自主循环停摆，那不是"省额度"。
            "flow.discovery_rounds": 1, "flow.plan_rounds": 2,
            "flow.review_rounds": 2, "flow.running_rounds": 3,
            "flow.assembly_rounds": 2, "flow.final_rounds": 1,
            "flow.assembly_rework": 1, "flow.max_steps": 30,
            "flow.max_topic_slice_s": 1800,
            "flow.infra_rounds": 2, "flow.resume_cooldown_s": 3600, "flow.tick_s": 600,
            # 安静档串行执行（并行只是省钱的对立面），交接压缩 1 次就换人。
            "flow.wave_concurrency": 1, "flow.max_handoffs": 2,
            "flow.handoff_window": 131072,
            "flow.handoff_compress_limit": 1,
            # 安静档给外部入口一条**小上限**而不是关掉：入口本身是用户设计的
            # 两条正式通道之一，关掉等于把门焊死；限速才是"这段时间少接活"。
            "external.submit_enabled": True, "external.submit_per_day": 5,
            # 安静档把自主探索**关掉**：它是这套系统里唯一"没人要求也会花额度"
            # 的路径。关掉是明确的省额度动作，不是把间隔调长——调长仍然会在
            # 你专心用机器的时候突然起三个会话。
            "autonomy.enabled": False, "autonomy.interval_s": 7200,
            "autonomy.explorer_every_s": 86400, "autonomy.manager_every_s": 86400,
            "autonomy.explorer_max_per_day": 1, "autonomy.manager_max_per_day": 1,
            "autonomy.explorer_fetch_budget": 2, "autonomy.max_per_day": 3,
            "autonomy.idle_grace_s": 1800, "autonomy.discovery_rounds": 1,
            "autonomy.auto_retry": False, "autonomy.auto_retry_max": 1,
            "autonomy.auto_retry_cooldown_s": 3600, "autonomy.lessons": False,
        },
    },
}

#: 唯一不跟着任何预设走的行，以及为什么。
#:
#: 「一键不限量」是个全称承诺，所以预设必须覆盖面板每一行——只有这两行例外，
#: 而且例外理由是"它们不是自设额度"：
#:   · models.free_only 是花不花钱的决定。跟着预设打开它，等于你点一下"不限量"
#:     就开始产生真实账单。这个开关只该由它自己的手柄 + 二次确认来动。
#:   · models.respect_provider_quota 避开的是上游已经打满的额度——429 是现实，
#:     关掉只会换来更多失败重试，不会多出任何一次可用调用。
#: tests/test-limits-knobs-real.py 逐项断言这里只能是布尔开关、且总数 ≤3，
#: 想往这里塞一个"次数"旋钮躲覆盖，测试会当场拦住。
PRESET_EXEMPT: dict[str, str] = {
    "models.free_only": "花钱开关，只由它自己的手柄与二次确认控制",
    "models.respect_provider_quota": "上游 429 是现实，不是自设限制",
}


#: 配置文件整体不可用时（半截写入、手工改坏、磁盘问题）的出厂兜底。
#: 这里只放**真正会挡住循环**的键，取不限量一侧的值：面板坏了不该让自主循环停摆。
SAFE_FALLBACK: dict[str, object] = {
    "mode": "unrestricted",
    "attempt_budget": {"per_day": 0, "pacing": False, "min_burst": 0},
    "integrations_per_day": 0,
    "explorer_backlog_per_day": 0,
    "defer_when_user_busy": True,
    "user_busy_grace_s": 120,
    "self_review_every": 0,
    "cooldowns": {"project_h": 0.5, "capability_h": 0.5, "meta_h": 6,
                  "curiosity_h": 0.5, "curiosity_revisit_h": 24, "retry_after_h": 0.5},
    "due": {"scale": 1.0},
    "restarts": {"per_hour": 6},
    "loop": {"idle_s": 60, "empty_s": 300, "min_s": 30, "max_s": 3600,
             "step_pause_s": 5, "fail_backoff_s": [30, 90, 240], "max_fails": 3,
             "stop_backoff_s": [900, 1800, 3600, 7200]},
    "timeout_budget": {"implement_s": 2700, "propose_s": 600, "audit_s": 300,
                       "explore_note_s": 900, "explore_note_min_interval_s": 900},
    "models": {"respect_provider_quota": True, "hot_calls_per_window": 0,
               "window_s": 3600, "free_only": True,
               "rateplan": True, "rateplan_max_wait_s": 5,
               # paid_allow 出厂为空（2026-11-06 用户口径："完全杜绝使用付费
               # 模型的可能，默认不用，除非特别开启对应供应商的"）。真免费的
               # 模型（如 llmhub 的 gpt-oss-120b 副本）在 rank 表里已有
               # free:true，不需要这条旁路；要给个别模型开洞就显式写这里。
               "paid_allow": []},
    "concurrency": {"max_concurrent": "auto", "ceiling": 24,
                    "system_budget_mb": 4096, "session_mb": 320,
                    "per_model_concurrent": 1,
                    "cooldown_s": 15, "admit_backoff_h": 2,
                    "role_caps": {"planner": 4, "executor": 8, "explorer": 8,
                                  "assembler": 4, "checker": 1, "scribe": 1,
                                  "manager": 1}},
    "turns": {"agent_max_turns": 150, "life_profile_max_turns": 80,
              "worker_profile_max_turns": 80, "manager_profile_max_turns": 80,
              "delegation_max_iterations": 500,
              "max_concurrent_children": 8, "code_execution_max_tool_calls": 100,
              "recursion_max_depth": 3, "session_max_children": 8},
    "bridge": {"max_runs_per_hour": 0},
    # 自主探索的出厂值：开着、一小时一轮、六小时体检一次、每天 12 次。
    # 放在 SAFE_FALLBACK 里不只是"兜底"——它同时是 `apply_preset` 的合法
    # 顶层段清单（`test-limits.py` 断言预设不许新增未知段）。缺了它，
    # 三档预设写 `autonomy.*` 就会被判成"往面板里塞野键"。
    "autonomy": {"enabled": True, "interval_s": 3600, "explorer_every_s": 3600,
                 "manager_every_s": 21600, "explorer_max_per_day": 12,
                 "manager_max_per_day": 4, "explorer_fetch_budget": 6,
                 "max_per_day": 12, "idle_grace_s": 600,
                 "discovery_rounds": 2, "auto_retry": True,
                 "auto_retry_max": 1, "auto_retry_cooldown_s": 1800,
                 "lessons": True},
    "explorer": {"promote_per_round": 1, "collect_per_round": 8},
    "gating": {"mute_after_manual": 2, "muted_ttl_hours": 24,
               "starvation_after_rounds": 6, "starvation_after_hours": 6},
    "pipeline": {"max_rework": 5, "max_replan": 4, "max_handoffs": 12},
    # v3 流程预算的兜底是这一份里**唯一不取"不限量一侧"**的组，理由和其他组相反：
    # 其余键挡住的是"今天还能不能再干一件"，这里的键乘的是"一件干多深"。
    # 面板读不到时给 20 轮 × 400 步，不是"循环不会停摆"，是"对着一个坏上游
    # 把 4GB 的板子跑到 OOM"。所以取**正常努力**那一档：与 `runner.DEFAULTS`
    # 和 balanced 预设逐行相等（tests/unit/test_flow_budget.py 锁住这个相等关系，
    # 三个地方各写一份数字就是下一次漂移的开始）。
    "flow": {"discovery_rounds": 3, "plan_rounds": 3, "review_rounds": 3,
             "running_rounds": 5, "assembly_rounds": 3, "final_rounds": 2,
             "assembly_rework": 2, "max_steps": 80,
             "max_topic_slice_s": 1800,
             "infra_rounds": 3, "resume_cooldown_s": 900,
             "wave_concurrency": 64, "max_handoffs": 3,
             "handoff_window": 131072,
             "handoff_compress_limit": 2},
    # 外部提交：默认开、不限量。这一条与其余兜底同侧——面板读不到时，
    # 用户设计的正式入口不能因为"面板坏了"就自己变成关闭。
    "external": {"submit_enabled": True, "submit_per_day": 0},
    # ── unit.*（递归三角单元系统，B0b）─────────────────────────────────
    # B0b 仅落位（config/limits.json 同步同值），RANGE/BOOLS/LABELS/PRESETS
    # 注册随消费者落地（B1/B2）——tests/test-limits-knobs-real.py 要求面板
    # 每行都有动态探针、tests/test-limits.py [A] 要求 LABELS 与可校验表闭合，
    # 而本批 unit.* 没有面板写入口，先注册就是「会撒谎的滑块」。
    # 默认全关/全零 ⇒ 闸（unit_gate_problems）零违规零抛，golden 逐项不变。
    "unit": {"max_depth": 1, "turnaround": False, "contracts": False,
             "b3_gate_passed": False,
             # 动态预算：max_total_units=0 时由 Topic 的真实 calls/tokens/时长推导。
             "dynamic_budget": False,
             # 暂不强制检查者换模型家族；置 true 才恢复跨家族盲审。
             "require_independent_checker": False,
             # ADaPT 提升触发（默认开、有界）：父级等待收口时「修复耗尽
             # 的失败叶子」提升为新子 Unit 再拆（每父级终身 ≤2 次，
             # promotion.promote_failed_children）；超限回部分交付决策。
             "adapt_promotion": True,
             # 波次并行（B5 三级并行第一级，默认 1=串行行为不变）：
             # execution_dispatching 一波同时跑几个就绪叶子；
             # 双闸 capacity.wave_target（CPU/内存）+ role_caps 槽位。
             "wave_size": 1,
             "max_total_units": 40, "max_repair": 3, "max_supplement": 2,
             "contract_revision_cap": 3,
             "topic_max_calls": 0, "topic_max_tokens": 0,
             "topic_max_active_wall_h": 0.0,
             "session_timeout_s": 900, "infra_pause_streak": 3,
             "budget_soft_ratio": 0.8, "budget_suspend_max_h": 72,
             "depth_override": [],
             # 新任务切换闸：通过 unit_gate_problems 且 max_depth>=1 后，
             # intake.submit 创建 Quad-Step 根 Unit；历史 engine_version 为空的
             # topic 仍由兼容路由排空，不再回退到经典 Pipeline/Epic。
             # 扳闸=用户拍板项，本批只装电线不扳闸。不进 BOOLS/LABELS/RANGE
             # ——与 W3 先例同口径：test-limits-knobs-real.py 要求面板每行
             # 都有手工探针行，而本键没有面板写入口，先注册就是「会撒谎的
             # 滑块」；LABELS/RANGE 注册随面板消费者落地。
             "intake_cutover": False},
}

# ── unit.* 的 fail-closed 加载闸（B0b）────────────────────────────────────
#
# 闸是本批 unit.* 键（max_depth / turnaround / contracts / b3_gate_passed /
# topic_max_calls / topic_max_tokens / topic_max_active_wall_h / max_total_units /
# depth_override）的唯一消费者：改面板文件里这些键的值会改变 load() 的结果
# （放行 or 抛 UnitGateError），这条行为变化由 tests/test-unit-gate.py 钉住。
# 其余键（max_repair / max_supplement / contract_revision_cap /
# budget_soft_ratio / budget_suspend_max_h）消费者在 flow 层。
# digest_max_tokens / digest_supplement_max_tokens 已删：全仓无消费点，
# digest 注入截断早已由 flow/context_budget 动态口径接管，留着是
# 会撒谎的旋钮（改它什么都不发生）。旧面板文件残留同名键会被合并
# 透传但无人读，下次保存即消失。

#: 闸内的缺省口径：键缺省时按「未配置」处理——开关=关、预算=0（0=未配，
#: 不是不限量）、max_depth=1（单层，不触发规则③）。与 SAFE_FALLBACK["unit"]
#: 的唯一差别：那里 max_total_units 出厂 40（合并路径永远有值），这里按 0 判——
#: 直接喂裸 cfg 的负向用例（W4）里「四项预算未配」必须报满 4 条。
_UNIT_GATE_DEFAULTS: dict[str, object] = {
    "max_depth": 1, "turnaround": False, "contracts": False,
    "b3_gate_passed": False,
    "dynamic_budget": False, "require_independent_checker": False,
    "topic_max_calls": 0, "topic_max_tokens": 0,
    "topic_max_active_wall_h": 0.0, "max_total_units": 0,
    "depth_override": [],
}
#: 规则①要求必须全 >0 的四项预算。
_UNIT_BUDGET_KEYS = ("topic_max_calls", "topic_max_tokens",
                     "topic_max_active_wall_h", "max_total_units")


class UnitGateError(RuntimeError):
    """unit.* 配置未通过 fail-closed 加载闸（违规项全部列在消息里）。"""


def as_bool(v) -> bool:
    """配置布尔读法：bool/None 保持原义；字符串只认 1/true/yes/on。

    手工把配置值改成 "true"/"1" 也算开；intake/quad 的开关读法共用这一份。
    """
    if isinstance(v, bool) or v is None:
        return bool(v)
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _unit_bool(u: dict, key: str) -> bool:
    """布尔读法与 _validate 的写入口径一致：手工把值改成 "true" 也算开。"""
    return as_bool(u.get(key, _UNIT_GATE_DEFAULTS[key]))


def _unit_num(u: dict, key: str):
    """读数值；读不懂（脏值/类型不对）按「未配置」返回 None。"""
    try:
        return float(u.get(key, _UNIT_GATE_DEFAULTS[key]))
    except (TypeError, ValueError):
        return None


def _depth_override_problems(u: dict) -> list[str]:
    """depth_override 的形状校验：形状坏 = 配置不可信 = fail-closed。"""
    ov = u.get("depth_override", _UNIT_GATE_DEFAULTS["depth_override"])
    if ov is None:
        return []
    if not isinstance(ov, list):
        return [f"unit.depth_override 必须是列表（当前 {type(ov).__name__}）"]
    problems: list[str] = []
    for i, el in enumerate(ov):
        if not isinstance(el, dict):
            problems.append(
                f"unit.depth_override[{i}] 必须是对象（当前 {type(el).__name__}）")
            continue
        if "topic" not in el:
            problems.append(f"unit.depth_override[{i}] 缺 topic 键（当前 {el!r}）")
        elif not isinstance(el["topic"], str) or not el["topic"].strip():
            problems.append(f"unit.depth_override[{i}].topic 必须是非空字符串"
                            f"（当前 {el['topic']!r}）")
        if "max_depth" not in el:
            problems.append(
                f"unit.depth_override[{i}] 缺 max_depth 键（当前 {el!r}）")
        else:
            try:
                md = float(el["max_depth"])
            except (TypeError, ValueError):
                problems.append(f"unit.depth_override[{i}].max_depth 必须是数字"
                                f"（当前 {el['max_depth']!r}）")
            else:
                if not 1 <= md <= 4:
                    problems.append(f"unit.depth_override[{i}].max_depth="
                                    f"{el['max_depth']!r} 超出 [1,4]")
    return problems


def unit_gate_problems(cfg: dict) -> list[str]:
    """unit.* 开关组合的 fail-closed 判定（纯函数：不改 cfg、不读盘）。

    规则（B0b 任务书 §3）：
      ① unit.max_depth>1 ∨ depth_override 非空 ∨ turnaround ∨ contracts
         ⇒ topic_max_calls / topic_max_tokens / topic_max_active_wall_h /
         max_total_units 四项预算必须全 >0，缺一项报一条；
      ② contracts ∧ ¬turnaround ⇒ 违规（契约层不能跑在往返机制之外）；
      ③ max_depth>1 ⇒ 必须 turnaround ∧ contracts ∧ b3_gate_passed
        （depth_override 单独开树不受 ③，但仍受 ①）。
    depth_override 的形状违规（非列表 / 元素缺 topic、max_depth /
    max_depth 出 [1,4] 域）各自单报。没有 unit 段或全默认 ⇒ 返回 []。
    """
    if not isinstance(cfg, dict):
        return ["limits 配置必须是对象"]
    u = cfg.get("unit")
    if u is None:
        return []                 # 没有 unit 段 = 一切默认关 = 零违规
    if not isinstance(u, dict):
        return [f"unit 段必须是对象（当前 {type(u).__name__}）"]
    problems: list[str] = []
    problems.extend(_depth_override_problems(u))
    md = _unit_num(u, "max_depth")
    if md is None:
        problems.append(
            f"unit.max_depth 必须是数字（当前 {u.get('max_depth')!r}）")
    elif md < 0:
        problems.append(
            f"unit.max_depth 必须 >=0（当前 {u.get('max_depth')!r}；0=动态）")
    md_on = md is not None and md > 1
    ov = u.get("depth_override", _UNIT_GATE_DEFAULTS["depth_override"])
    ov_on = bool(ov) if ov is not None else False
    ta = _unit_bool(u, "turnaround")
    ct = _unit_bool(u, "contracts")
    dyn = _unit_bool(u, "dynamic_budget")
    if md_on or ov_on or ta or ct:            # 规则①
        for key in _UNIT_BUDGET_KEYS:
            n = _unit_num(u, key)
            if dyn and key == "max_total_units":
                # 动态预算：0 = 由真实 calls/tokens/时长推导，不是“未配置”。
                if n is None or n < 0:
                    problems.append(
                        f"unit.{key} 必须是 >=0 的数字（当前 "
                        f"{u.get(key, _UNIT_GATE_DEFAULTS[key])!r}；0=按真实资源动态推导）")
                continue
            if n is None or not n > 0:
                problems.append(
                    f"unit.{key} 必须 >0（当前 {u.get(key, _UNIT_GATE_DEFAULTS[key])!r}，"
                    "0=未配）：单元系统已启用（unit.max_depth>1 / "
                    "unit.depth_override 非空 / unit.turnaround / unit.contracts 任一）")
    if ct and not ta:                          # 规则②
        problems.append(
            "unit.contracts=true 需要 unit.turnaround=true"
            f"（当前 unit.turnaround={u.get('turnaround', _UNIT_GATE_DEFAULTS['turnaround'])!r}）")
    if md_on:                                  # 规则③（depth_override 不受③）
        for on, key in ((ta, "turnaround"), (ct, "contracts"),
                        (_unit_bool(u, "b3_gate_passed"), "b3_gate_passed")):
            if not on:
                problems.append(
                    f"unit.{key} 必须 =true"
                    f"（当前 {u.get(key, _UNIT_GATE_DEFAULTS[key])!r}）："
                    "unit.max_depth>1 需要完整的往返机制与 B3 门禁")
    return problems


def unit_budget(ul: dict | None = None) -> dict:
    """根 Unit 预算快照（四键口径的唯一出处）。

    受理（flow / 外部 gateway intake）、Quad 推进兜底回填、旧 unit_runner
    首戳都写这组键；预算硬闸的读方 `_budgets()` 认 `max_*` 这套名字。
    多写或漏写一个键 = 某项上限静默失效，所以只留这一份推导。
    """
    u = ul if isinstance(ul, dict) else {}
    return {
        "max_calls": int(u.get("topic_max_calls") or 0),
        "max_tokens": int(u.get("topic_max_tokens") or 0),
        "max_active_wall_h": float(u.get("topic_max_active_wall_h") or 0.0),
        "max_total_units": int(u.get("max_total_units") or 0),
    }


def intake_admission_problems(cfg: dict) -> list[str]:
    """新任务受理前的 fail-closed 准入判定（纯函数：不改 cfg、不读盘）。

    flow.intake.submit 与 gateways.external.intake.submit 共用这一份：
    两条入口只要有一条漏了闸，另一条入口的拒绝就能被绕过去。
    返回空列表 = 可受理；第一条即主因（cutover 关直接短路，与历史口径一致）。
    """
    if not isinstance(cfg, dict):
        cfg = {}
    u = cfg.get("unit")
    ul = u if isinstance(u, dict) else {}
    if not as_bool(ul.get("intake_cutover")):
        return ["复杂目标入口已切换为递归容器路径：unit.intake_cutover 未开"
                " → 拒绝提交（旧经典/epic 管道已于 2026-11-19 退役，"
                " Git 历史可查）。简单目标请直接用"
                " Hermes。"]
    problems: list[str] = []
    gate = unit_gate_problems(cfg)
    if gate:
        problems.append(
            "unit.intake_cutover 已开但 unit.* 配置未过闸"
            f"（{len(gate)} 项违规），拒绝提交："
            + "；".join(gate[:5]))
    # 0 = 动态：由真实资源预算决定树深/单元数；负值仍然 fail-closed。
    try:
        md = int(ul.get("max_depth") or 0)
    except (TypeError, ValueError):
        md = 0                       # 非数字已由 unit_gate_problems 报违规
    if md < 0:
        problems.append("unit.max_depth 必须 ≥0（0=动态；负值拒绝提交）")
    engine = str(ul.get("engine") or "quad").strip().lower()
    if engine != "quad" and os.environ.get("AGENT_STACK_ALLOW_LEGACY_INTAKE") != "1":
        problems.append("新任务只允许 Quad-Step（唯一引擎；legacy 已删除）")
    return problems


def unit_panel_problems(cfg: dict) -> list[str]:
    """面板 unit.* 的语义自检（doctor / 控制台共用）。

    受理解闸与 ``intake_admission_problems`` 同源，避免 doctor 手抄一份规则
    后与真实入口分叉（历史上动态预算已允许 max_total_units=0，doctor 仍报
    fail-closed）。``wave_size`` 是面板旋钮约束，不在受理解闸里，单独校验。
    """
    problems = list(intake_admission_problems(cfg))
    u = cfg.get("unit") if isinstance(cfg, dict) else None
    u = u if isinstance(u, dict) else {}
    ws = u.get("wave_size")
    if not (isinstance(ws, int) and not isinstance(ws, bool) and 1 <= ws <= 8):
        msg = f"unit.wave_size 必须是 [1,8] 的整数（当前 {ws!r}）"
        if msg not in problems:
            problems.append(msg)
    if as_bool(u.get("adapt_promotion")) and not _unit_bool(u, "b3_gate_passed"):
        msg = "adapt_promotion 开但 b3_gate_passed=false（提升触发需评测证据+人审）"
        if msg not in problems:
            problems.append(msg)
    return problems


def intake_admission() -> dict:
    """受理入口统一闸：读配置并判定，未过闸 raise ValueError；返回 unit.* 视图。

    load() 在配置违规时自己会抛 UnitGateError——原样转成 ValueError 说明
    「配置未过闸」，不吞成「cutover 未开」误导排障。读盘失败按闸关处理。
    """
    try:
        cfg = load()
    except UnitGateError as exc:
        raise ValueError(str(exc)) from exc
    except Exception:  # noqa: BLE001  # noqa: swallow（读配置失败 = 按闸关处理，下面统一拒绝）
        cfg = {}
    problems = intake_admission_problems(cfg)
    if problems:
        raise ValueError(problems[0] if len(problems) == 1
                         else "；".join(problems))
    u = cfg.get("unit")
    return u if isinstance(u, dict) else {}


#: 间隔类字段的语义：**0 不等于不限量，等于「取地板值」**。
#: 额度类字段（per_day / integrations / backlog）是 0 = 不限量。
#: ⚠ 但「0」在面板里不是一个统一含义，别看这条注释就下判断——以各键的
#:   help 为准：`self_review_every` 的 0 是**关闭**（不是不限量），
#:   `bridge.max_runs_per_hour` 的 0 是**不限量**。写反一次的代价实测过两次：
#:   integrate() 曾经把「0=关掉上限」实现成「一条都落不了地」，
#:   agent-bridge 的 `_runs_budget_ok` 曾经把「0=不限量」实现成 `n < 0` 恒假。
#:   这两种都是**静默死锁**，日志只会说"达上限"。消费端的写法由
#:   tests/test-zero-means-unlimited.py 盯住。
#: 混起来的结果是「把冷却设成 0」→ 同一个候选每轮被重复挑中 → 忙等烧额度。
#: 所以只有出现在 FLOORS 里的路径享受「0 → 地板」这条规则。


_MERGED: dict[tuple[str, tuple[int, int]], dict] = {}


def _raw_view() -> dict:
    """面板文件的**原始内容**（没 merge 出厂值），每次都是独立副本。

    为什么单独一个函数：写路径（`set_value`/`apply_preset`）不能读合并视图。
    合并视图是共享的，谁就地改一下它就活在该进程的缓存里；写路径要是从它出发
    `deepcopy`，就会把那个手滑忠实地写进盘——2026-11-03 加缓存时就是这样，
    测试里一行 `view["__poison__"]=1` 就把野键写进了 limits.json。
    盘上该有什么，只能由"文件里有什么 + 这次要改什么"决定。
    """
    raw = filecache.json_view(_path("LIMITS_FILE"), None)
    return copy.deepcopy(raw) if isinstance(raw, dict) else {}


def load() -> dict:
    """读面板。文件坏了就回退到出厂值并继续跑，绝不让循环因为一次坏写入停摆。

    解析和 merge 都按**文件签名**缓存（`core/filecache`）：选路一次要读这几百遍，
    不缓存的话"解锁额度 → 候选链变长 → 选路从 4ms 涨到 500ms"。
    缓存键是 mtime+size，不是时间 TTL，所以网页端改完仍然立刻生效。
    返回的是**共享只读**视图：只许读，不许就地改。
    视图与文件解析结果**不共享任何对象**（两边都 deepcopy），所以手滑改视图
    只会脏这一次进程的读，不会脏盘——写路径走 `_raw_view`，不看这个缓存。
    合并完成后过一道 fail-closed 闸（`unit_gate_problems`）：unit.* 的开关
    组合不成套时 raise UnitGateError，违规项全部列出；AGENT_STACK_TEST=1 的
    测试上下文豁免。默认配置（全关/全零）零违规。
    """
    limits_file = _path("LIMITS_FILE")
    sig = filecache.signature(limits_file)
    if sig is None:
        return copy.deepcopy(SAFE_FALLBACK)
    # 键里带上路径：只按签名会在"两个不同文件恰好同一纳秒、同一字节数"时串台。
    # 概率极低，但串台的后果是读到手艺错的额度上限，不值得省这一点字典空间。
    key = (str(limits_file), sig)
    hit = _MERGED.get(key)
    if hit is not None:
        return hit
    raw = _raw_view()
    if not raw:
        return copy.deepcopy(SAFE_FALLBACK)
    out = _merge(copy.deepcopy(SAFE_FALLBACK), raw)
    # fail-closed 闸（B0b）：unit.* 开关组合不成套（开了单元模式却不给预算、
    # contracts 脱离 turnaround、max_depth>1 没过 B3 门禁）就拒绝这次加载，
    # 违规项全部列出。AGENT_STACK_TEST=1 的测试上下文豁免——负向测试要在
    # 违规配置上验证闸本身。默认配置零违规，这一行对既有行为是 no-op。
    problems = unit_gate_problems(out)
    if problems and os.environ.get("AGENT_STACK_TEST") != "1":
        raise UnitGateError(
            f"unit 配置未通过 fail-closed 闸，{len(problems)} 项违规："
            + "；".join(problems))
    _MERGED.clear()          # 只留当前内容：签名换了旧视图就没用了，别攒着
    _MERGED[key] = out
    return out


def load_safe() -> dict:
    """load() 坏配置兜底：任何异常都回 SAFE_FALLBACK 的独立副本。

    编排/升级闸的心脏不能在读配置时整体抛异常；需要严格 fail-closed 的
    调用方（`load()` 本尊）仍会拿到 UnitGateError，这里只服务兜底路径。
    """
    try:
        return dict(load() or {})
    except Exception:  # noqa: BLE001  # noqa: swallow（坏配置回出厂值，拷贝避免共享脏数据）
        return copy.deepcopy(SAFE_FALLBACK)


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def get(path: str, fallback=None):
    """按点号取值，套用地板。`get("attempt_budget.per_day")`。"""
    if path.endswith("role_caps") or path.endswith("paid_allow"):
        return get_nested(path, fallback)
    node = load()
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return _floor(path, fallback)
        node = node[part]
    return _floor(path, node)



def all_values() -> dict:
    """摊平成 {点号路径: 值}，网页端一次拿全。"""
    flat: dict[str, object] = {}

    def walk(node: dict, prefix: str = ""):
        for k, v in node.items():
            if str(k).startswith("_"):
                continue
            p = f"{prefix}{k}"
            if isinstance(v, dict) and not LABELS.get(p):
                walk(v, p + ".")
            else:
                flat[p] = get(p, v)

    walk(load())
    return flat


def _validate(path: str, val):
    if path in BOOLS:
        if isinstance(val, bool):
            return val
        return str(val).strip().lower() in ("1", "true", "yes", "on")
    if path == "concurrency.max_concurrent":
        if isinstance(val, str) and val.strip() == "auto":
            return "auto"
        return int(float(val))
    spec = LISTS.get(path)
    if spec is not None:
        parts = ([p for p in re.split(r"[,\s]+", val.strip()) if p]
                 if isinstance(val, str) else list(val or []))
        try:
            nums = [int(float(p)) for p in parts]
        except (TypeError, ValueError):
            raise ValueError(f"{path} 需要逗号分隔的整数阶梯，收到 {val!r}") from None
        if not nums:
            raise ValueError(f"{path} 至少要留一级阶梯")
        for n in nums:
            if n < spec["min"] or n > spec["max"]:
                raise ValueError(f"{path} 每一级需要在 {spec['min']}~{spec['max']} 之间，收到 {n}")
        return nums[:spec["max_items"]]
    lo_hi = RANGE.get(path)
    if lo_hi is None:
        raise KeyError(f"未知限额 {path}")
    lo, hi = float(lo_hi[0]), float(lo_hi[1])
    try:
        n = float(val)
    except (TypeError, ValueError):
        raise ValueError(f"{path} 需要数字，收到 {val!r}") from None
    if n < lo or n > hi:
        raise ValueError(f"{path} 需要在 {lo:g}~{hi:g} 之间，收到 {val}")
    # 整数型旋钮保持整数（网页端滑块按整数走），但 *_h 允许小数：
    # 0.5 小时这种"半个钟头"是真实需求，取整会直接变成 0 或 1。
    if path.endswith("_h"):
        return round(n, 3)
    return int(n) if n == int(n) else round(n, 3)


def set_value(path: str, val, who: str = "web") -> dict:
    clean = _validate(path, val)
    # 从**文件原文**出发，不从共享视图出发：视图被别人手滑改过时，
    # 这次写盘不能把手滑写进去（见 `_raw_view`）。
    data = _merge(copy.deepcopy(SAFE_FALLBACK), _raw_view())
    node = data
    for p in path.split(".")[:-1]:
        node = node.setdefault(p, {})
    node[path.split(".")[-1]] = clean
    _atomic_write(data)
    _audit(path, clean, who)
    return {"ok": True, "path": path, "value": clean, **_sync_downstream()}


def apply_preset(name: str, who: str = "web") -> dict:
    """整组写入。先逐项校验（任何一项非法就整体不动），再落盘。"""
    preset = PRESETS.get(name)
    if not preset:
        raise KeyError(f"未知预设 {name}")
    cleaned = {k: _validate(k, v) for k, v in preset["values"].items()}
    data = _merge(copy.deepcopy(SAFE_FALLBACK), _raw_view())  # 同上
    for path, val in cleaned.items():
        node = data
        for p in path.split(".")[:-1]:
            node = node.setdefault(p, {})
        node[path.split(".")[-1]] = val
    data["mode"] = name
    _atomic_write(data)
    _audit(f"preset:{name}", cleaned, who)
    return {"ok": True, "mode": name, "applied": len(cleaned), **_sync_downstream()}


def _sync_downstream() -> dict:
    """面板落盘后必须跟着做的两件同步——所以放在写路径**里面**，而不是每个调用方
    自己记得做一次。

    这两步原来只有网页端做了：CLI `limits set turns.agent_max_turns 150` 写完
    limits.json 就返回，Hermes 仍按 config.yaml 跑；而 config/life.json 里那批
    同名影子键一直是旧值，于是"面板读不到时"会静默回到 2026-11-02 之前的限制
    （实测文件里还写着每天 12 次 + 按小时摊开，面板早就归 0 了）。
    谁记得调用谁生效 = 迟早有一个调用方忘记。
    """
    return {"hermes": apply_turns(), "life": apply_life()}


def apply_life() -> dict:
    """把面板值刷进 config/life.json 的同名影子键（自主循环的兜底副本）。

    life.cfg() 的优先级是 DEFAULTS ← life.json ← overlay_life()：面板能读时
    面板赢，所以线上生效的确实是面板的数。但影子键留着旧值有两个后果——
    一个是面板坏掉的那天，限制自己回来了；另一个更常见：自主循环自己读写的
    就是这个文件，它看到 12 就以为自己设了 12，并在文件里写下"已恢复 12 次/天"
    的说明。文件开始替系统说谎，比数值错更难查。

    只改 overlay 映射到的那几个键；其余内容与注释原样保留。
    """
    try:
        life_cfg = _path("LIFE_CFG")
        data = json.loads(life_cfg.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("life.json 不是对象")
    except (OSError, ValueError):
        # 兜底副本读不到/坏了：不能因此挡住调参，也不能凭空造一份。
        return {"ok": False, "changed": {}, "error": "life.json 读不到，跳过兜底同步"}

    changed: dict[str, dict] = {}

    def norm(v):
        # _floor 会把整数值算成 float（7200.0）。写进给的人和模型读的文件时
        # 收回到 int，免得"7200.0 秒"这种写法让人怀疑它是不是有特殊含义。
        if isinstance(v, float) and v == int(v):
            return int(v)
        return v

    for key, want in overlay_life().items():
        want = norm(want)
        if data.get(key) != want:
            changed[key] = {"from": data.get(key), "to": want}
            data[key] = want
    idle = data.get("idle")
    if isinstance(idle, dict):
        for key, want in overlay_idle().items():
            want = norm(want)
            if idle.get(key) != want:
                changed[f"idle.{key}"] = {"from": idle.get(key), "to": want}
                idle[key] = want

    if changed:
        data["_shadow_note"] = (
            "这里以及 idle 段里由限额面板管理的键，是 config/limits.json 的兜底副本："
            "面板可读时以面板为准（overlay_life / overlay_idle 覆盖），面板读不到时才用这里的值。"
            "改这里不会生效，要改请到网页端限额面板改。面板每次写入都会把这些键刷成当时的面板值，"
            "所以两条路都不会出现「文件写着限额、系统其实不限量」那种假象。")
        _backup(life_cfg)
        _atomic_write(data, life_cfg)
    return {"ok": True, "changed": changed, "keys": len(changed)}


def _atomic_write(data: dict, dest: Path | None = None) -> None:
    dest = dest or _path("LIMITS_FILE")
    data.setdefault("_saved_at", "")
    data["_saved_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    atomic_json(dest, data, indent=2, trailing_newline=True)


def _audit(path: str, val, who: str) -> None:
    try:
        audit_log = _path("AUDIT_LOG")
        audit_log.parent.mkdir(parents=True, exist_ok=True)
        with audit_log.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                                "who": who, "path": path, "value": val},
                               ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001  # noqa: swallow（审计写不进去不能挡住调参）
        pass


def schema_for_ui() -> list[dict]:
    rows = []
    vals = all_values()
    for path, meta in LABELS.items():
        lo_hi = RANGE.get(path)
        rows.append({
            "path": path,
            "label": meta.get("label", path),
            "group": meta.get("group", "其他"),
            "unit": meta.get("unit", ""),
            "help": meta.get("help", ""),
            "value": vals.get(path, meta.get("default")),
            "bool": path in BOOLS,
            # 阶梯型旋钮（一列数）不能用滑块画：滑块只能表达一个数。
            "list": path in LISTS,
            "list_min": LISTS.get(path, {}).get("min"),
            "list_max": LISTS.get(path, {}).get("max"),
            "min": lo_hi[0] if lo_hi else None,
            "max": lo_hi[1] if lo_hi else None,
        })
    return rows


# ── 与既有配置键的桥 ──────────────────────────────────────────────────────
#
# life.py / idle.py / scheduler.py / policy.py 原本各自从自己的 json 里读这些
# 键。与其把 15 个表达式逐个改掉（改一个漏一个，正是这套系统反复出现过的
# 「同一个策略写在两个地方就一定分叉」），不如在这里**一次性**给出旧键形状，
# 让每个消费方在自己的 cfg() 入口覆盖一次。映射只存在这一份。


def overlay_life() -> dict:
    """config/life.json 的同名键，值来自面板。"""
    return {
        "max_attempts_per_day": get("attempt_budget.per_day"),
        "budget_pacing": get("attempt_budget.pacing"),
        "budget_min_burst": get("attempt_budget.min_burst"),
        "max_integrations_per_day": get("integrations_per_day"),
        "defer_when_user_busy": get("defer_when_user_busy"),
        "self_review_every": get("self_review_every"),
        "retry_after_hours": get("cooldowns.retry_after_h"),
        "implement_timeout": get("timeout_budget.implement_s"),
        "propose_timeout": get("timeout_budget.propose_s"),
        "audit_timeout": get("timeout_budget.audit_s"),
        "explore_note_timeout": get("timeout_budget.explore_note_s"),
        "explore_note_hours": float(get("timeout_budget.explore_note_min_interval_s") or 0) / 3600.0,
        "user_busy_grace_s": get("user_busy_grace_s"),
        # 静音与「交人工」计数：它们决定某类问题还会不会变成一次尝试，
        # 原来只能改 life.json 且面板看不见——是限额面板上缺的两个真闸门。
        "mute_after_manual": get("gating.mute_after_manual"),
        "muted_ttl_hours": get("gating.muted_ttl_hours"),
    }


def overlay_idle() -> dict:
    """life.json 里 `idle` 段的冷却键（idle.py 的 _cfg() 只读这一段）。"""
    return {
        "project_cooldown_hours": get("cooldowns.project_h"),
        "capability_cooldown_hours": get("cooldowns.capability_h"),
        "meta_cooldown_days": float(get("cooldowns.meta_h") or 0) / 24.0,
        "curiosity_cooldown_hours": get("cooldowns.curiosity_h"),
        "curiosity_revisit_days": float(get("cooldowns.curiosity_revisit_h") or 0) / 24.0,
        "explorer_backlog_per_day": get("explorer_backlog_per_day"),
        "starvation_after_rounds": get("gating.starvation_after_rounds"),
        "starvation_after_hours": get("gating.starvation_after_hours"),
    }


def overlay_bridge() -> dict:
    return {"max_runs_per_hour": get("bridge.max_runs_per_hour")}


def overlay_external() -> dict:
    """外部 Hermes 提交口的两道闸：开关 + 每日新建 topic 数。

    原来"能不能提交"只有 `AGENT_STACK_EXTERNAL_SUBMIT` 一枚环境变量：
    面板上看不见这一行，也就等于系统里唯一一个"外人能写"的入口没有手柄。
    必须**调用时读**（不是 import 时固化）：出问题时要能当场在面板上关掉。
    """
    v = get("external.submit_enabled", True)
    # 与 `_validate` 对布尔写入的口径一致：手工把 limits.json 改成 "false"
    # 不该被 bool() 读成 True——那正是"面板上关掉了，门还开着"。
    on = v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")
    return {"submit_enabled": on,
            "submit_per_day": int(get("external.submit_per_day", 0) or 0)}


def overlay_explorer() -> dict:
    """explorer 每轮的采集/转正条数。

    原来写成 `promote(limit=1)` / `collect(limit=8)` 两个默认参数：
    「每天候选写入上限」放开之后，每轮还是只放行一条，池子再大也是排队。
    """
    return {"promote_per_round": get("explorer.promote_per_round"),
            "collect_per_round": get("explorer.collect_per_round")}


def overlay_scheduler() -> dict:
    return {
        "max_concurrent": get("concurrency.max_concurrent"),
        "max_concurrent_ceiling": get("concurrency.ceiling"),
        "per_model_concurrent": get("concurrency.per_model_concurrent"),
        "cooldown_s": get("concurrency.cooldown_s"),
        "admit_backoff_h": get("concurrency.admit_backoff_h"),
        "role_caps": get("concurrency.role_caps"),
    }


def overlay_models_policy() -> dict:
    return {
        "free_only": get("models.free_only"),
        "paid_allow": get("models.paid_allow"),
        "respect_provider_quota": get("models.respect_provider_quota"),
        "hot_calls": get("models.hot_calls_per_window"),
        "window_s": get("models.window_s"),
        "affinity_max_wait": get("models.affinity_max_wait_s"),
        "cooldown_steps": get("models.cooldown_steps_s"),
        "rateplan": get("models.rateplan"),
        "rateplan_max_wait_s": get("models.rateplan_max_wait_s"),
    }


def overlay_pipeline() -> dict:
    """任务线迭代深度旋钮（键名保留 pipeline 前缀，面板/配置兼容）。

    返工几轮（life 零产物抢救）、重规划几次（flow/escalation）、
    交接几次（handoff）。它们原来是模块常量，面板看不见、也就永远
    调不动——「系统有多努力」被写死在代码里了。

    **必须调用时读**，不能在 import 时固化：消费者在长驻进程内调用，
    import 时取值会让"改完下一轮生效"变成"改完重启才生效"。
    """
    return {
        "max_rework": get("pipeline.max_rework"),
        "max_replan": get("pipeline.max_replan"),
        "max_handoffs": get("pipeline.max_handoffs"),
    }


def overlay_flow() -> dict:
    """v3 状态机（`flow/runner.py`）的预算旋钮，键名与 `Context.rounds()` 一致。

    和 `overlay_pipeline` 同一个理由：**必须调用时读**。runner 的 DEFAULTS
    原来只有代码能改——面板上写着"系统有多努力"，实际控制 effort 的那张表
    却读不到它，等于把最贵的一组旋钮做成了死配置。

    返回的是 `runner.DEFAULTS` 的同名键，所以 `Context` 可以直接
    `{**DEFAULTS, **overlay_flow()}`；调用方显式传的 limits 再覆盖在上面
    （测试与 `--limit` 之类的临时压档要能赢过面板）。
    """
    return {
        "discovery_rounds": get("flow.discovery_rounds"),
        "plan_rounds": get("flow.plan_rounds"),
        "review_rounds": get("flow.review_rounds"),
        "running_rounds": get("flow.running_rounds"),
        "assembly_rounds": get("flow.assembly_rounds"),
        "final_rounds": get("flow.final_rounds"),
        "assembly_rework": get("flow.assembly_rework"),
        "max_steps": get("flow.max_steps"),
        "max_topic_slice_s": get("flow.max_topic_slice_s"),
        "infra_rounds": get("flow.infra_rounds"),
        "resume_cooldown_s": get("flow.resume_cooldown_s"),
        # 波内并行与交接预算。消费方有两处：runner（wave_concurrency）与
        # agents/base.act + agents/context.tracker()（其余三条）——它们都
        # 调用时读，改完面板下一轮生效。
        "wave_concurrency": get("flow.wave_concurrency"),
        "max_handoffs": get("flow.max_handoffs"),
        "handoff_window": get("flow.handoff_window"),
        "handoff_compress_limit": get("flow.handoff_compress_limit"),
    }


def overlay_due() -> float:
    """周期任务的节律乘数：<1 更勤，>1 更懒。见 due.py。"""
    return float(get("due.scale", 1.0) or 1.0)


def overlay_restarts() -> dict:
    """supervisor 的自愈动作限速。它是崩溃循环保险丝，不是模型额度。"""
    return {"per_hour": get("restarts.per_hour")}


def get_nested(path: str, fallback=None):
    """concurrency.role_caps 这种字典型旋钮要单独取，不走 _floor。"""
    node = load()
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return fallback
        node = node[part]
    return node


def _floor(path: str, val):
    """间隔类字段：None/负数/0/过小的正数 → 地板。额度类字段原样返回（0 = 不限量）。"""
    floor = FLOORS.get(path)
    if floor is None or isinstance(val, bool) or val is None:
        return val
    try:
        n = float(val)
    except (TypeError, ValueError):
        return floor
    return n if n > floor else floor


def apply_turns() -> dict:
    """把 `turns.*` 真的写进 Hermes 配置。

    为什么必须有这一步：面板里那些"思考深度"旋钮如果只落在 limits.json，
    Hermes 仍然按 config.yaml 的 40/20 跑——网页上拖着滑块，实际什么都没用。
    这是最典型的"看起来改了"。所以写入面板之后必须同步一次，返回值里
    也要能在网页上看到"已经落到哪些文件"。

    只按 **(段落, 键)** 精确改数字，注释与其余内容原样保留。
    `max_concurrent_children` 在 `delegation:` 下——不能因为键名唯一就全局替换：
    同名键在别的段落里含义不同。
    """
    import re

    # delegation.* 必须同时落到**每个 profile**：hermes 解析配置时 profile 覆盖
    # 全局，而三个 profile 文件里本来就写着 `delegation: max_iterations`
    # （life 300 / worker 250 / manager 250，实测 2026-11-02）。只写全局那份的话，
    # 面板上「委派迭代上限 500」这一行拖着有反馈、实际一轮 300 就被掐——
    # 这正是本文件反复在治的那种"看起来改了"。
    _DELEG = [("delegation", "max_iterations", "turns.delegation_max_iterations"),
              ("delegation", "max_concurrent_children", "turns.max_concurrent_children")]
    targets = {
        _path("HERMES_CFG"): [
            ("agent", "max_turns", "turns.agent_max_turns"),
            ("code_execution", "max_tool_calls", "turns.code_execution_max_tool_calls"),
            ("delegation", "max_iterations", "turns.delegation_max_iterations"),
            ("delegation", "max_concurrent_children", "turns.max_concurrent_children"),
        ],
        _path("HERMES_LIFE"): [("agent", "max_turns", "turns.life_profile_max_turns"), *_DELEG],
        _path("HERMES_WORKER"): [("agent", "max_turns", "turns.worker_profile_max_turns"), *_DELEG],
        _path("HERMES_MANAGER"): [("agent", "max_turns", "turns.manager_profile_max_turns"), *_DELEG],
    }
    changed: list[dict] = []
    for path, rules in targets.items():
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:  # noqa: swallow（目标文件读不出就跳过这个 profile）
            continue
        lines = text.splitlines(keepends=True)
        section = ""
        dirty = False
        # 先攒"打算改哪些"，写成功才并进 `changed`——否则报告里会出现
        # 一笔根本没落地的改动，而这份报告是"改坏了能不能回滚"的依据。
        pending: list[dict] = []
        for i, line in enumerate(lines):
            if re.match(r"^[A-Za-z_][\w]*:", line):          # 顶层段落名
                section = line.split(":", 1)[0].strip()
                continue
            for sec, key, knob in rules:
                if section != sec:
                    continue
                m = re.match(rf"^(\s+{key}:\s*)(\d+)(\s*(?:#.*)?)$", line.rstrip("\n"))
                if not m:
                    continue
                want = int(get(knob) or 0)
                if want and int(m.group(2)) != want:
                    lines[i] = f"{m.group(1)}{want}{m.group(3)}\n"
                    pending.append({"file": str(path), "key": f"{sec}.{key}",
                                    "from": int(m.group(2)), "to": want})
                    dirty = True
        if not dirty:
            continue
        if not _backup(path):
            # 没留下副本就不改：这条命令"改坏了能回滚"是一半承诺，
            # 没有副本的那一半不能靠假设兑现。前面已经落地的改动照实返回。
            return {"ok": False, "changed": changed,
                    "files": len({c["file"] for c in changed}),
                    "why": f"备份 {path} 失败，它及之后的文件未改动"}
        path.write_text("".join(lines), encoding="utf-8")
        changed.extend(pending)
    return {"ok": True, "changed": changed, "files": len({c["file"] for c in changed})}


def _backup(path: Path) -> bool:
    """改 Hermes 配置前先留一份原样副本（这个文件坏了 hermes 起不来）。

    返回是否**真的**留下了副本。以前失败就静默 `pass`，调用方照样往下写——
    于是"先备份再改"在没有副本的机器上悄悄不成立，而这正是它唯一的用途。
    """
    dst = path.with_name(path.name + ".bak.limits")
    try:
        dst.write_bytes(path.read_bytes())
    except OSError as exc:
        print(f"! 备份 {path} → {dst.name} 失败（{type(exc).__name__}: {exc}）",
              file=sys.stderr)
        return False
    return True


def main(argv=None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="limits", description="全系统节流面板")
    ap.add_argument("cmd", nargs="?", default="show",
                    choices=["show", "get", "set", "preset", "unlimit"])
    ap.add_argument("key", nargs="?")
    ap.add_argument("value", nargs="?")
    a = ap.parse_args(argv)

    if a.cmd in ("set", "preset") and not a.key:
        ap.error(f"{a.cmd} 需要参数")
    if a.cmd == "set" and a.value is None:
        ap.error("set 需要 <路径> <值>")

    if a.cmd == "show":
        cur = all_values()
        mode = load().get("mode", "?")
        print(f"模式：{mode}\n")
        group = ""
        for row in schema_for_ui():
            if row["group"] != group:
                group = row["group"]
                print(f"── {group} " + "─" * max(0, 40 - len(group) * 2))
            v = cur.get(row["path"])
            print(f"  {row['path']:<44} {str(v):>8} {row['unit']:<8} {row['label']}")
        return 0
    if a.cmd == "get":
        print(json.dumps(get(a.key), ensure_ascii=False))
        return 0
    if a.cmd == "set":
        print(json.dumps(set_value(a.key, a.value, who="cli"), ensure_ascii=False))
        return 0
    if a.cmd == "preset":
        print(json.dumps(apply_preset(a.key, who="cli"), ensure_ascii=False))
        return 0
    if a.cmd == "unlimit":
        print(json.dumps(apply_preset("unrestricted", who="cli"), ensure_ascii=False))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
