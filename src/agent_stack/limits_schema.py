"""limits 的配置范围、面板元数据与安全兜底常量（从 limits.py 拆出）。"""
from __future__ import annotations


FLOORS = {
    "timeout_budget.implement_s": 120,
    "timeout_budget.audit_s": 60,
    "timeout_budget.explore_note_s": 60,
    "concurrency.cooldown_s": 0,
    "flow.tick_s": 10,
}

RANGE = {
    "timeout_budget.implement_s": (120, 21600),
    "timeout_budget.audit_s": (60, 7200),
    "timeout_budget.explore_note_s": (60, 7200),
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
    "turns.recursion_max_depth": (1, 10),
    "turns.session_max_children": (1, 32),
    "turns.code_execution_max_tool_calls": (5, 1000),
    "bridge.max_runs_per_hour": (0, 10000),
    "pipeline.max_rework": (1, 20),
    "pipeline.max_replan": (0, 10),
    "pipeline.max_handoffs": (1, 50),
    "models.affinity_max_wait_s": (0, 600),
    "models.rateplan_max_wait_s": (0, 60),
    "due.scale": (0.05, 10.0),
    "restarts.per_hour": (1, 200),
    "external.submit_per_day": (0, 10000),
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
    "flow.wave_concurrency": (1, 64),
    "flow.max_handoffs": (1, 20),
    "flow.handoff_window": (16384, 2000000),
    "flow.handoff_compress_limit": (1, 10),
    "autonomy.interval_s": (300, 86400),
    "autonomy.explorer_every_s": (300, 86400),
    "autonomy.manager_every_s": (1800, 604800),
    "autonomy.explorer_max_per_day": (0, 200),
    "autonomy.manager_max_per_day": (0, 200),
    "autonomy.explorer_fetch_budget": (0, 100),
    "autonomy.max_per_day": (0, 200),
    "autonomy.idle_grace_s": (0, 86400),
    "autonomy.discovery_rounds": (1, 6),
    "autonomy.auto_retry_max": (1, 5),
    "autonomy.auto_retry_cooldown_s": (300, 604800),
}

LISTS = {
    "models.cooldown_steps_s": {"min": 1, "max": 86400, "max_items": 8},
}

BOOLS = {
    "models.respect_provider_quota",
    "models.free_only",
    "models.rateplan",
    "external.submit_enabled",
    "autonomy.enabled",
    "autonomy.auto_retry",
    "autonomy.lessons",
}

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
    "timeout_budget.implement_s": {"label": "一次改造的时间预算", "unit": "秒", "group": "时间预算",
                                   "help": "旧值 1800。这是给任务的预算，不是判活秒表。"},
    "timeout_budget.audit_s": {"label": "审计预算", "unit": "秒", "group": "时间预算"},
    "timeout_budget.explore_note_s": {"label": "探索报告预算", "unit": "秒", "group": "时间预算"},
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
            "concurrency.admit_backoff_h": 2, "concurrency.cooldown_s": 15,
            "turns.agent_max_turns": 150, "turns.life_profile_max_turns": 80,
            "turns.worker_profile_max_turns": 80, "turns.max_concurrent_children": 8,
            "turns.manager_profile_max_turns": 80,
            "turns.delegation_max_iterations": 500,
            "turns.code_execution_max_tool_calls": 100,
            "turns.recursion_max_depth": 5, "turns.session_max_children": 8,
            "pipeline.max_rework": 8,
            "pipeline.max_replan": 6, "pipeline.max_handoffs": 20,
            "models.affinity_max_wait_s": 90,
            "models.cooldown_steps_s": [45, 120, 240, 420],
            "due.scale": 0.75, "restarts.per_hour": 12,
            "bridge.max_runs_per_hour": 0,
            "concurrency.system_budget_mb": 16384, "concurrency.session_mb": 0,
            "concurrency.ceiling": 24, "concurrency.per_model_concurrent": 1,
            "models.hot_calls_per_window": 0, "models.window_s": 3600,
            "models.rateplan": False, "models.rateplan_max_wait_s": 0,
            "timeout_budget.implement_s": 7200,
            "timeout_budget.audit_s": 1800, "timeout_budget.explore_note_s": 1800,
            "flow.discovery_rounds": 6, "flow.plan_rounds": 6,
            "flow.review_rounds": 6, "flow.running_rounds": 20,
            "flow.assembly_rounds": 6, "flow.final_rounds": 4,
            "flow.assembly_rework": 4, "flow.max_steps": 200,
            "flow.max_topic_slice_s": 1800,
            "flow.infra_rounds": 10, "flow.resume_cooldown_s": 30, "flow.tick_s": 10,
            "flow.wave_concurrency": 4, "flow.max_handoffs": 8,
            "flow.handoff_window": 131072,
            "flow.handoff_compress_limit": 4,
            "external.submit_enabled": True, "external.submit_per_day": 0,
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
            "concurrency.admit_backoff_h": 3, "concurrency.cooldown_s": 30,
            "turns.agent_max_turns": 120, "turns.life_profile_max_turns": 60,
            "turns.worker_profile_max_turns": 60, "turns.max_concurrent_children": 6,
            "turns.manager_profile_max_turns": 60,
            "turns.delegation_max_iterations": 400,
            "turns.code_execution_max_tool_calls": 80,
            "turns.recursion_max_depth": 4, "turns.session_max_children": 6,
            "pipeline.max_rework": 5,
            "pipeline.max_replan": 4, "pipeline.max_handoffs": 12,
            "models.affinity_max_wait_s": 60,
            "models.cooldown_steps_s": [45, 120, 240, 420],
            "due.scale": 1.0, "restarts.per_hour": 6,
            "bridge.max_runs_per_hour": 0,
            "concurrency.system_budget_mb": 4096, "concurrency.session_mb": 0,
            "concurrency.ceiling": 24, "concurrency.per_model_concurrent": 1,
            "models.hot_calls_per_window": 80, "models.window_s": 3600,
            "models.rateplan": True, "models.rateplan_max_wait_s": 5,
            "timeout_budget.implement_s": 3600,
            "timeout_budget.audit_s": 900, "timeout_budget.explore_note_s": 1200,
            "flow.discovery_rounds": 3, "flow.plan_rounds": 3,
            "flow.review_rounds": 3, "flow.running_rounds": 5,
            "flow.assembly_rounds": 3, "flow.final_rounds": 2,
            "flow.assembly_rework": 2, "flow.max_steps": 80,
            "flow.max_topic_slice_s": 1800,
            "flow.infra_rounds": 3, "flow.resume_cooldown_s": 900, "flow.tick_s": 60,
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
            "concurrency.admit_backoff_h": 12, "concurrency.cooldown_s": 60,
            "turns.agent_max_turns": 40, "turns.life_profile_max_turns": 20,
            "turns.worker_profile_max_turns": 20, "turns.max_concurrent_children": 5,
            "turns.manager_profile_max_turns": 20,
            "turns.delegation_max_iterations": 130,
            "turns.code_execution_max_tool_calls": 30,
            "turns.recursion_max_depth": 3, "turns.session_max_children": 3,
            "pipeline.max_rework": 2,
            "pipeline.max_replan": 2, "pipeline.max_handoffs": 5,
            "models.affinity_max_wait_s": 30,
            "models.cooldown_steps_s": [60, 180, 360, 720],
            "due.scale": 1.5, "restarts.per_hour": 3,
            "bridge.max_runs_per_hour": 4,
            "concurrency.system_budget_mb": 2048, "concurrency.session_mb": 0,
            "concurrency.ceiling": 12, "concurrency.per_model_concurrent": 1,
            "models.hot_calls_per_window": 30, "models.window_s": 3600,
            "models.rateplan": True, "models.rateplan_max_wait_s": 8,
            "timeout_budget.implement_s": 1800,
            "timeout_budget.audit_s": 300, "timeout_budget.explore_note_s": 900,
            "flow.discovery_rounds": 1, "flow.plan_rounds": 2,
            "flow.review_rounds": 2, "flow.running_rounds": 3,
            "flow.assembly_rounds": 2, "flow.final_rounds": 1,
            "flow.assembly_rework": 1, "flow.max_steps": 30,
            "flow.max_topic_slice_s": 1800,
            "flow.infra_rounds": 2, "flow.resume_cooldown_s": 3600, "flow.tick_s": 600,
            "flow.wave_concurrency": 1, "flow.max_handoffs": 2,
            "flow.handoff_window": 131072,
            "flow.handoff_compress_limit": 1,
            "external.submit_enabled": True, "external.submit_per_day": 5,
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

PRESET_EXEMPT: dict[str, str] = {
    "models.free_only": "花钱开关，只由它自己的手柄与二次确认控制",
    "models.respect_provider_quota": "上游 429 是现实，不是自设限制",
}


SAFE_FALLBACK: dict[str, object] = {
    "mode": "unrestricted",
    "due": {"scale": 1.0},
    "restarts": {"per_hour": 6},
    "loop": {"idle_s": 60, "empty_s": 300, "min_s": 30, "max_s": 3600,
             "step_pause_s": 5, "fail_backoff_s": [30, 90, 240], "max_fails": 3,
             "stop_backoff_s": [900, 1800, 3600, 7200]},
    "timeout_budget": {"implement_s": 2700, "audit_s": 300,
                       "explore_note_s": 900},
    "models": {"respect_provider_quota": True, "hot_calls_per_window": 0,
               "window_s": 3600, "free_only": True,
               "rateplan": True, "rateplan_max_wait_s": 5,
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
    "autonomy": {"enabled": True, "interval_s": 3600, "explorer_every_s": 3600,
                 "manager_every_s": 21600, "explorer_max_per_day": 12,
                 "manager_max_per_day": 4, "explorer_fetch_budget": 6,
                 "max_per_day": 12, "idle_grace_s": 600,
                 "discovery_rounds": 2, "auto_retry": True,
                 "auto_retry_max": 1, "auto_retry_cooldown_s": 1800,
                 "lessons": True},
    "pipeline": {"max_rework": 5, "max_replan": 4, "max_handoffs": 12},
    "flow": {"discovery_rounds": 3, "plan_rounds": 3, "review_rounds": 3,
             "running_rounds": 5, "assembly_rounds": 3, "final_rounds": 2,
             "assembly_rework": 2, "max_steps": 80,
             "max_topic_slice_s": 1800,
             "infra_rounds": 3, "resume_cooldown_s": 900,
             "wave_concurrency": 64, "max_handoffs": 3,
             "handoff_window": 131072,
             "handoff_compress_limit": 2},
    "external": {"submit_enabled": True, "submit_per_day": 0},
    "unit": {"max_depth": 1, "turnaround": False, "contracts": False,
             "b3_gate_passed": False,
             "dynamic_budget": False,
             "require_independent_checker": False,
             "adapt_promotion": True,
             "wave_size": 1,
             "max_total_units": 40, "max_repair": 3, "max_supplement": 2,
             "contract_revision_cap": 3,
             "topic_max_calls": 0, "topic_max_tokens": 0,
             "topic_max_active_wall_h": 0.0,
             "session_timeout_s": 900, "infra_pause_streak": 3,
             "budget_soft_ratio": 0.8, "budget_suspend_max_h": 72,
             "depth_override": [],
             "intake_cutover": False},
}
