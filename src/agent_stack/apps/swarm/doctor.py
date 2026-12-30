"""swarm 面 doctor 自检 —— 只读汇总（第十八批）。

swarm 复用线攒了十余个开关、三份可选配置、四类可选依赖，状态
散在 env 与 config/ 里，部署时「到底开了什么、缺什么」没人能一
眼答全。本模块把四面收成一份只读报告：

1. **开关状态**：docs/SWARM_ORCA_REUSE_ZH.md 开关清单逐项的
   raw 值与生效值（按各接线点的真实解析语义判：写错词按关、
   guardrails 写错词按默认开、AST 双键缺一不开……），默认值明示。
2. **配置存在性**：triggers / a2a-delegates / tool-approval 三份
   可选配置——不存在 = 行为不变（ok），存在则真调各自 loader
   校验并报条数，坏配置报 error 带 loader 原话，不冒充空表。
3. **可选依赖可用性**：OTel SDK / tiktoken / Agents SDK 只用
   find_spec 探存在不 import（探活不能有副作用）；Agents SDK
   另读发行元数据（openai-agents）报版本，形状面（core/
   handoff/as_tool/guardrails/session 兼容矩阵）不 import
   探不到、写未知，driver run 时实测进 meta/错误文案
   （第四十七批）；OTel 另逐发行包（api/sdk/exporter）读
   元数据报版本与 partial 状态（第四十八批）：只装 api 时
   find_spec(opentelemetry) 在场但 trace/metrics 管线缺
   sdk/exporter 只会降级，trace_ready/metrics_ready 按
   发行包齐备判，形状面（TracerProvider/MeterProvider/
   exporter 类）不 import 探不到、写未知，flush 惰性
   import 时实测；tiktoken 同读发行版本并报配置编码名，
   get_encoding/encode 形状与编码数据不探测（探测要 import
   且可能下载编码数据），真计数时降级留痕；Orca CLI 用
   shutil.which 按 driver 的命令解析口径（ORCA_CLI_COMMAND 优先，
   Linux 默认 orca-ide）探路径，在场时另跑带超时的
   `orca --version` 与 pin（AGENT_STACK_ORCA_PINNED_VERSION）
   比对（第四十七批）：命令面只核实到 2026-12-22 版文档、
   无已核实发布版本号，故未 pin 明说 warn 不编造默认 pin；
   漂移/探不到版本同样 warn，不静默；Hermes CLI 是默认
   执行引擎（非可选）：按 session 解析口径（env HERMES_BIN >
   config/runtime.json 的 bin > ~/.local/bin/hermes）探在场，
   在场时跑带超时的 `hermes --version` 报版本（第四十九批；
   recover.py 同口径只读探测，不起会话）；engine=command 时
   Hermes 非当前引擎，缺失只明说不警告；engine=hermes 且
   缺失进 warnings（默认引擎会话必失败），版本探不到同样
   warn 不静默。控制台依赖面关 Orca 探测时 Hermes 同关，
   看一眼不执行 CLI。
4. **账本隔离清单计数**：corrupt_topics / corrupt_units 计数
   （隔离但留清单的坏账），扫描有界并标 partial，不把抽样说全量。
5. **A2A/OAuth 面**（第二十二批）：delegate 配置的 oauth 字段与
   凭据环境变量存在性（只报设置与否，值永不回显）、本机
   agent-card 的 security 声明一致性（用 client 侧 validate_card
   验自己发出的 card）、push 回调账本计数。doctor 不联网：
   远端 card 的 securitySchemes 不在此核，delegate 行明示。
6. **triggers 面**（第二十九批，第三十三批扩事件开关）：逐
   enabled 触发源报 kind、signature_scheme 与签名头、payload
   形状口径、secret_env 存在性（只报设置与否，值永不回显）、
   slack_events / linear_events / github_events 受理口径与
   slack slash 白名单；新增事件类型（Linear comment/project/
   cycle/document、GitHub workflow_run、Slack slash）默认关
   明示（行内列默认关集合与未开启项），开启记 info 噪音提示；
   平台形状一致性问题（未验签的 HTTP 源、secret 缺失、非 HTTP
   源声明 secret、schedule 无时隙口径等）进 issues，warn/error
   汇总进 warnings，info 只记行内不误报。受理账本计数
   （第三十四批）同面给出：受理/过滤/拒绝三态与坏行数，
   账本关闭/读不出计数 null 明示不写 0。
7. **账本文件面**（第三十七批，第三十九批扩 decision gate，
   第四十一批扩 human-actions 审计账本，第六十八批扩通信
   拒绝账本）：trigger 受理账本、A2A push 回调账本、
   decision gate 账本、human-actions 审计账本与通信拒绝
   账本（comm-denial-events.jsonl，与队列同根，拒绝分类
   分布与趋势/激增判定随行给出，第六十九批：近 1 小时
   对此前 6 小时基线均值逐分类判定，激增/绝对爆发进
   warnings 抬 level，基线覆盖不全写 unknown 不冒充未
   激增，阈值 env 可调写错判定未知）的文件大小、总行数、有效/坏行、扫描截断与轮转
   状态；decision 行另给段数与 gate 状态计数（pending/
   expired/resolved/cancelled/unknown，同 gate_id 最新段
   胜出——墓碑胜出不复活，pending 在归档段照常计数）；
   audit 行另给尾部窗口内 action/result 分布计数
   （第四十二批，词表补零、词表外计 unknown 并列出原值，
   窗口截断时分布只覆盖窗口明说）与 who/target 分布
   （第四十四批，自由文本无词表：脱敏截断后计数、清单
   封顶明说、封顶外合计数与 distinct 真数同给，控制台
   审计面共用 audit_who_target_counts 同一口径）。
   trigger/push/audit 有效/坏行是尾部窗口内真数；decision
   是状态账本，pending 可能在任一保留段，故全保留段扫描
   不截断（scan_window 写 null 明示口径不同）。五本账共用
   内置轮转（ledger_rotation：trigger/push/audit/denial 写前、
   decision 创建时 ≥10000 行/≥8 MiB 归档、保留 3 段，env
   可关可调，配置写错报 warn 且本轮不轮转），同目录归档
   （内置段名 .<时间戳>.<微秒>[-序号] 与部署层手工
   .1/.gz/日期后缀）只探测计数不读取内容，内置段与手工
   归档分开计数；现役段大小 ≥10 MiB 或保留段总行数
   ≥50000 进 warnings——轮转阈值低于警告阈值，超警告阈
   说明轮转未生效（被关/配置错误/阈值调得过大/轮转
   失败），文案按因明说；decision/audit/denial 账本读不出/坏行
   无其它面代报，本面直接进 warnings。复用第五/六面的
   账本汇总不重复扫描。
8. **session_items 库面**（第四十三批）：可续跑对话项 SQLite
   库（默认 ~/.agent-stack/session-items.db，
   AGENT_STACK_SESSION_ITEMS_DB 可改）的大小（主库/WAL/SHM
   分开报）、session 数、条目数、payload 字节、单 session
   最大条数/字节与默认上限口径（500 条/8 MiB/1000 session；
   per-driver opts 可覆盖或显式关闭，doctor 无从核实际值，
   超默认上限只明说可能覆盖/opt-out/存量，不冒充违规）。
   只读打开不建库不建目录：已 checkpoint（无非空 WAL）用
   immutable 真只读，活跃 WAL（-wal/-shm 齐备）用 mode=ro
   不新建文件（SQLite 可能更新 -shm 读标记，不改主库/WAL）；
   非空 WAL 缺 -shm 时只读打开会新建 -shm、immutable 又会
   漏读 WAL 数据，故计数写 null 明说未知。不读 payload
   内容、不验 sha256（完整性由续跑读面逐条校验），只做
   聚合计数与行形状类型计数。累计淘汰/裁剪计数读库内
   meta 表（第四十四批，counters_since 起算）；旧库未迁移
   （无 meta 表）时计数写 null 明说未知，doctor 只读不迁移，
   下次经正常 session 路径打开自动迁移。
9. **模型 gateway/magpie 配置一致性面**（第四十九批）：
   providers 注册表、agents endpoint 驱动、life gateway_url
   与 GATEWAY_URL 四处声明互核——endpoint 只报存在性、形状、
   scheme/host 类别/端口/路径类别，不回显原文（userinfo/
   query/fragment 可能带凭据）；密钥只报设置与否与来源类别
   （进程 env / private secrets / stack.env / key_file 字段），
   值永不进报告。default/egress/fallback 引用、egress+fallback
   实际路由、magpie direct/dynamic、provider 与同名 agent
   驱动的 endpoint 基址与 key env 名一致性逐项判；不联网、
   不调 external_gateway.probe，preset 只作形状参照、部署
   改端口只记 info 不误报。注入 env/config_dir 时只读注入
   的配置与密钥分区，不偷读真实配置。

snapshot 另带 performance 耗时剖面（第五十二批）：九面逐面
墙钟耗时（perf_counter，含依赖面 --version 子进程等待）与
总耗时、最慢面；单面超慢面阈值（默认 1000 ms，
AGENT_STACK_DOCTOR_PERF_WARN_MS 可调，写错/非正数回默认并
进 warnings 明说，不静默当没配）逐面进 warnings 带 remedy。
剖面是单次运行的实测墙钟，受机器负载影响，只作定位慢面
的证据，不作性能结论；计时本身不改变各面只读语义，面内
异常照旧上抛不吞。

snapshot JSON 契约版本化（第五十三批）：顶层带整数
`schema_version`（当前 1）。向后兼容口径——同一版本内只做
加法（新增面/键/枚举值），已有键不删、不改名、不改类型；
消费方必须忽略不认识的键，读不到的数仍是 null 不冒充 0。
删键/改名/改类型/改语义等破坏性变更必须升 schema_version。
无 schema_version 的旧 snapshot 是版本化之前的遗留形状
（legacy_unversioned），只能尽力读核心键、不能假装是当前
契约；高于本模块支持版本的 snapshot 明确报 newer 不硬读。
`validate_snapshot` 是契约校验单一事实源（顶层键/类型/
level/warnings 形状/JSON 可序列化），`schema_compatibility`
给消费方判 current/legacy/newer/invalid；CLI `--json`
发射前先自校验，校验不过明说并以退出 1 信号（JSON 仍打
到 stdout 供诊断），不把坏契约静默当正常报告发出去。

snapshot diff（第五十四批）：`diff_snapshots(before, after)`
对比两份 snapshot——level 方向、warnings 按 code 分组
（新增/消失/持续/等级变化）、九面 + performance 逐面深
diff（list 行按 name 键匹配、条目封顶明说省略数）。
performance 的 elapsed/total 等墙钟抖动键不进 diff（单次
实测噪声，不是状态变化），slow_faces/阈值等口径变化照报。
diff 输出是给人/CI 看的摘要不是原文转储：自由文本过
obslog.redact 密钥打码、绝对路径只留末段、敏感键名下的
字符串整值脱敏、容器只报形状不整段回显。legacy 遗留
形状尽力比（缺席面按新增报并明说），newer/invalid 明说
不可比不硬比。CLI `--diff before.json after.json`：
变差（level 升档或新增 error 警告）或不可比退出 1，
用法/读文件错误退出 2，可作部署前后回归闸。

snapshot 历史存档（第五十六批）：默认不写盘——doctor 只读
纪律不变；显式 opt-in（CLI `--archive-dir <dir>` 或 env
`AGENT_STACK_DOCTOR_HISTORY_DIR`）才把本次 snapshot 以
`snapshot-<UTC时间戳>.json` 原子存进该目录（0600、无覆盖
唯一命名、内容就是 snapshot 原文可直接喂 `--diff`），
`--no-archive` 可压过 env 关闭。轮转保留最近 N 份（默认
20，`--history-keep` / env `AGENT_STACK_DOCTOR_HISTORY_KEEP`
可调，须 ≥1）：存档成功后删最旧的严格命名存档，外来文件
永不删。`--diff-latest` 生成新 snapshot 与存档中最新一份
比（首次无上一份明说并存档作基线）；对比成立（可比）才
存档新一份，上一份坏 JSON/不可比时不存档、不把坏证据埋
掉，退出 1 明说先人工处置。变差或新 snapshot level=error
退出 1。存档目录只在 opt-in 时创建。

doctor 历史趋势（第五十七批）：`history_trend(dir)` 只读多份
存档汇总 level 分布/走向/连续段、warnings 按 code 的出现
频次/首末见/最新状态（新增/持续/已消失）、慢面频次与逐面
耗时中位/最大/最新——趋势是状态摘要不是性能结论，墙钟耗时
受负载影响只作定位证据。坏存档（坏 JSON、newer/invalid、
契约校验不过）逐份明说跳过（skipped 带稳定 code，第五十
八批控制台历史面同口径消费）、不冒充正常样本也不拖垮
整份趋势；legacy 遗留形状尽力读 level/warnings，performance
缺席时慢面写 null 未知不写 0。只读不写盘、不生成新
snapshot、不轮转。CLI `--trend --archive-dir <dir> [--json]`
（env 历史目录同样可作来源）；无可用存档、含坏存档跳过或
最新 level=error 退出 1，用法错退出 2。

doctor 趋势告警（第五十八批）：`history_trend` 常带 `alerts`
判定（trend schema v1 同版本加法），两条规则——连续
worsened（最新一份往回数相邻存档 level 逐份升档的步数，
中间跳过坏存档即断开不假装连续；level 只有三档故最多
2 步，error 饱和后不再 worsened）默认 ≥1 步触发；新 error
code 持续（某 code 在窗口内首次以 error 出现、且到最新
一份连续相邻存档都以 error 在场）默认持续 ≥3 份触发，
窗口首份已是 error 的 code 不算新（更早历史被 limit 截断
时明说新旧未知、持续份数只是下限），warn 升级为 error
算新 error。阈值可调（`alert_worsened_steps` /
`alert_error_streak`，须 ≥1）。CLI 退出码闸门 opt-in：
`--trend-alert`（或任一 `--trend-alert-*` 阈值参数）开启
后告警触发即退出 1——只加严不放松，无可用存档/坏存档/
最新 level=error 的既有退出 1 口径不变，单份 error 未达
持续阈值仍按最新 error 退出 1，不靠告警闸降噪放行。

doctor 趋势导出（第五十九批）：`trend_export_rows(trend)` 把
趋势压成同列摘要行——首行 summary（存档计数/走向/最新
level/告警触发与原因/errors），其后每份存档一行（可用样本
point：level、warnings 三计数与 code 清单、慢面/总耗时；
坏存档 skipped：稳定 code 与跳过原因，不静默丢行让时间轴
假装连续），`render_trend_export(trend, "csv"|"jsonl")`
同行同列两种形态（CSV 带表头、null 写空、bool 写
true/false；JSONL 每行一个 JSON 对象、null 保留未知不写
0）。导出是给表格/日志摄入的摘要不是原文转储：存档目录
路径不进导出，自由文本（code/面名/原因/errors/告警原因）
过 diff 同一脱敏口径（密钥打码、绝对路径只留末段、截断），
清单封顶省略明说；CSV 单元格另防公式注入（首字符
= + - @ | % 或制表/回车起头加单引号前缀，JSONL 不改值）。
CLI `--trend --trend-export csv|jsonl` 打到 stdout（重定向
落文件），与 `--json` 同用是用法错退出 2；告警闸注走
stderr 不污染导出流，退出码口径与 `--trend` 相同（只加严
不放松）。导出行带 `export_schema_version`，同版本只做
加法。

doctor 趋势导出落文件（第六十一批）：`write_trend_export_file
(trend, fmt, path)` / CLI `--trend --trend-export csv|jsonl
--trend-export-file <path>` 原子落盘——同目录临时文件
0600 写满 fsync 后 os.link 到终名，终名已存在（普通文件/
目录/符号链接含断链）明确失败绝不覆盖、不跟随链接，父
目录不存在不创建（防路径写错静默落别处），格式须由
`--trend-export` 明示不按文件后缀猜。落盘成功 stdout 不
打导出（确认与告警闸注走 stderr）；落盘失败退出 1 且不
回退把导出打到 stdout。趋势本身的退出码口径不变：坏
存档/最新 error/告警闸触发时文件照常落、退出仍 1。

doctor 趋势导出周期轮转（第六十二批）：单份不覆盖语义下
周期导出须调用方自带时间戳文件名——`rotate_trend_export
(trend, fmt, dir, keep=20)` / CLI `--trend --trend-export
csv|jsonl --trend-export-dir <dir> [--trend-export-keep <N>]`
把这步收口：目录显式 opt-in 才创建（flag 或 env
`AGENT_STACK_DOCTOR_EXPORT_DIR`；显式 `--trend-export-file`
压过 env 目录走单份），文件名
`trend-export-<UTC时间戳>-<序号>.<fmt>` 恒带序号保文件名
时间序、同名换序号永不覆盖，落盘走第六十一批原子写
（0600/fsync/不跟随链接）；写成功后轮转保留最近 keep 份
（默认 20，`--trend-export-keep` / env
`AGENT_STACK_DOCTOR_EXPORT_KEEP`，须 ≥1），只删同格式严格
命名导出，外来文件、另一格式、符号链接永不删。轮转删
失败不回滚已落导出、errors 明说；趋势退出码口径不变。

doctor 趋势导出显式 stdout（第六十三批）：env
`AGENT_STACK_DOCTOR_EXPORT_DIR` 是部署级 opt-in，设了它
的部署想临时把导出打到 stdout 此前只能显式单文件或
unset env——`--trend --trend-export csv|jsonl
--trend-export-stdout` 把目的地显式钉回 stdout，压过
env 轮转目录（本次不建目录、不落文件、不轮转删，env
keep 也不咨询，stderr 明说压过口径不污染导出流）。
冲突口径：须配 `--trend` 与 `--trend-export` 明示格式
（不猜格式）；与显式落盘目的地 `--trend-export-file` /
`--trend-export-dir`、只对轮转有意义的
`--trend-export-keep`、以及 `--json` 同用都是用法错
退出 2 不导出。无 env 目录时与默认 stdout 导出同口径，
退出码（坏存档/最新 error/告警闸）不变。

doctor CLI 参数面审计（第六十四批）：参数表与 usage 单一
事实源在本模块（CLI_BOOLEAN_FLAGS / CLI_VALUE_FLAGS /
CLI_USAGE，薄入口 scripts/swarm-doctor.py 直接引用，不再
各存一份漂移）。统一口径：布尔开关重复给出幂等（--json /
--trend / --trend-export-stdout 等，含 --diff 模式的
--json）；带值参数重复给出是用法错退出 2（此前静默
last-wins，--archive-dir 写两次会悄悄存进第二个目录）；
带值参数的下一项若是已知参数词（如 --archive-dir
--trend）判缺参数值退出 2，不把模式词当目录名劫持
模式；--history-keep 显式给出却无存档目录（无
--archive-dir、无 env 历史目录、或配 --no-archive）是
用法错，不静默忽略（env keep 无存档时仍不咨询，部署级
env 不因本次不存档报错）；trend 专属参数缺 --trend、
自检专属参数配 --trend 都明说模式不符退出 2；模块入口
main(["--help"/"-h"]) 与薄脚本同口径独立给出退出 0
（详细说明仍在薄脚本 docstring），--help 与其它参数
同用仍是用法错。等号形（--archive-dir=<dir>）与 `--`
终止符不支持，未知参数退出 2，不静默忽略。

纪律同 apps/diagnostics：只读（不建目录、不改账本）、读不到写
null 不写 0、结论带 evidence。开关与配置/依赖的错配（开了开关
缺配置、配了 endpoint 缺 SDK、双键只开一键）汇总进 warnings，
每条带 remedy。endpoint 等可能带凭据的值只报「已设置」不回显。
"""

from __future__ import annotations

import csv
import io
import ipaddress
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from importlib.util import find_spec
from pathlib import Path
from urllib.parse import urlsplit

from agent_stack.runtime.paths import config_dir as _paths_config_dir
from agent_stack.store.session_items import (
    DEFAULT_MAX_BYTES, DEFAULT_MAX_ITEMS, DEFAULT_MAX_SESSIONS,
    SESSION_COUNTER_KEYS)
from agent_stack.store.topic import TopicStore
from agent_stack.apps.swarm.doctor_support import (
    _warnings_switch_config, _warnings_otel, _warnings_orca_hermes,
    _warnings_misc_switches, _warnings_a2a, _warnings_trigger_sources,
    _warnings_ledger_error_tail, _endpoint_desc, _credential_desc,
    _dep_otel_desc, _render_a2a, _render_trigger_row,
    _render_trigger_ledger_line, _ledger_rotation_desc, _dist_text,
    _ledger_decision_extra, _ledger_denial_trend_extra, _ledger_arch_desc,
    _render_session_items, _render_performance, _render_history_lines,
    _render_trend_header, _render_trend_level_lines,
    _render_trend_warnings_lines, _render_trend_slow_lines,
    _render_trend_alert_lines, _export_number, _export_csv_cell,
)

__all__ = ["switch_states", "config_states", "dependency_states",
           "ledger_isolation", "a2a_states", "trigger_states",
           "ledger_states", "session_states", "gateway_states",
           "snapshot", "validate_snapshot", "schema_compatibility",
           "diff_snapshots", "render_diff_text",
           "archive_snapshot", "list_history", "diff_latest",
           "history_trend", "render_trend_text", "trend_alerts",
           "trend_export_rows", "render_trend_export",
           "write_trend_export_file", "rotate_trend_export",
           "list_trend_exports",
           "EXPORT_DIR_ENV", "EXPORT_KEEP_ENV",
           "EXPORT_KEEP_DEFAULT",
           "HISTORY_DIR_ENV", "HISTORY_KEEP_ENV",
           "HISTORY_KEEP_DEFAULT",
           "DIFF_SCHEMA_VERSION", "TREND_SCHEMA_VERSION",
           "TREND_DEFAULT_LIMIT",
           "TREND_ALERT_DEFAULT_WORSENED_STEPS",
           "TREND_ALERT_DEFAULT_ERROR_STREAK",
           "TREND_EXPORT_SCHEMA_VERSION", "TREND_EXPORT_FORMATS",
           "SNAPSHOT_SCHEMA_VERSION",
           "render_text", "main",
           "CLI_USAGE", "CLI_BOOLEAN_FLAGS", "CLI_VALUE_FLAGS",
           "LEDGER_SCAN_WINDOW", "LEDGER_WARN_BYTES",
           "LEDGER_WARN_LINES", "PERF_WARN_MS",
           "AUDIT_ACTIONS", "AUDIT_RESULTS",
           "AUDIT_WHO_TARGET_CAP", "audit_who_target_counts"]

def _switch(name: str, env_name: str, raw: str, effective,
            default, note: str = "") -> dict:
    return {"name": name, "env": env_name, "raw": raw or None,
            "effective": effective, "default": default, "note": note}


def _switch_guardrails(e: dict, out: list) -> None:
    raw = _raw(e, "AGENT_STACK_GUARDRAILS").lower()
    if not raw:
        eff, note = "output,input", "默认开"
    elif raw == "off":
        eff, note = "off", "护栏全关，回到接线前行为"
    else:
        modes = {s.strip() for s in raw.split(",") if s.strip()}
        if modes - {"output", "input"}:
            eff, note = "output,input", "含不认识的词，按默认处理"
        else:
            eff, note = ",".join(sorted(modes)), ""
    out.append(_switch("guardrails", "AGENT_STACK_GUARDRAILS", raw,
                       eff, "output,input", note))


def _switch_panels(e: dict, out: list) -> None:
    for name, env_name in (
            ("checker_panel", "AGENT_STACK_CHECKER_PANEL"),
            ("f1_panel", "AGENT_STACK_F1_PANEL")):
        raw = _raw(e, env_name).lower()
        eff = raw if raw in _PANEL_MODES else "off"
        note = "" if not raw or raw == "off" or raw in _PANEL_MODES \
            else "写错词按 off"
        out.append(_switch(name, env_name, raw, eff, "off", note))


def _switch_truthy_flags(e: dict, out: list) -> None:
    # decision_gate 默认开（显式 off 关），单独报有效值。
    _dg_raw = _raw(e, "AGENT_STACK_DECISION_GATE")
    out.append(_switch(
        "decision_gate", "AGENT_STACK_DECISION_GATE", _dg_raw,
        _dg_raw.strip().lower() not in ("0", "off", "false", "no"),
        True, "gate 挡派发（默认开）"))
    for name, env_name, note in (
            ("orca_approve_pushback",
             "AGENT_STACK_ORCA_APPROVE_PUSHBACK", "裁决回推 Orca"),
            ("handoff_filter", "AGENT_STACK_HANDOFF_FILTER", "父级裁剪"),
            ("tool_approval", "AGENT_STACK_TOOL_APPROVAL", "工具审批"),
            ("a2a_delegate", "AGENT_STACK_A2A_DELEGATE", "A2A 远端委派"),
            ("a2a_push_hints", "AGENT_STACK_A2A_PUSH_HINTS",
             "push 账本轮询互斥提示")):
        out.append(_switch(name, env_name, _raw(e, env_name),
                           _truthy(e, env_name), False, note))


def _switch_comm_flows(e: dict, out: list) -> None:
    raw = _raw(e, "AGENT_STACK_COMM_FLOWS")
    edges = [s.strip() for s in raw.replace(";", ",").split(",")
             if s.strip()] if raw else []
    out.append(_switch("comm_flows", "AGENT_STACK_COMM_FLOWS", raw,
                       len(edges) if edges else False, False,
                       "声明边数" if edges else "未声明=不启用"))


def _switch_ast_fallback(e: dict, out: list) -> None:
    ast_on = _truthy(e, "AGENT_STACK_AST_FALLBACK")
    ack = _raw(e, "AGENT_STACK_AST_FALLBACK_ACK") == "not-a-sandbox"
    out.append(_switch(
        "ast_fallback", "AGENT_STACK_AST_FALLBACK+_ACK",
        f"switch={'on' if ast_on else 'off'},ack={'yes' if ack else 'no'}",
        ast_on and ack, False,
        "" if ast_on == ack else "双键只到位一键，未启用"))


def _switch_observability(e: dict, out: list) -> None:
    out.append(_switch("otel_endpoint", "AGENT_STACK_OTEL_ENDPOINT",
                       "set" if _raw(e, "AGENT_STACK_OTEL_ENDPOINT")
                       else "",
                       bool(_raw(e, "AGENT_STACK_OTEL_ENDPOINT")),
                       False, "不配不上报；值不回显"))
    out.append(_switch(
        "otel_metrics_endpoint", "AGENT_STACK_OTEL_METRICS_ENDPOINT",
        "set" if _raw(e, "AGENT_STACK_OTEL_METRICS_ENDPOINT") else "",
        bool(_raw(e, "AGENT_STACK_OTEL_METRICS_ENDPOINT")),
        False, "metrics 面独立开关；不配不上报；值不回显"))
    raw = _raw(e, "AGENT_STACK_A2A_CLIENT").lower()
    out.append(_switch("a2a_client", "AGENT_STACK_A2A_CLIENT", raw,
                       raw != "off", True,
                       "off=硬拉闸" if raw == "off" else "显式调用才联网"))
    raw = _raw(e, "AGENT_STACK_TOKENIZER").lower()
    out.append(_switch("tokenizer", "AGENT_STACK_TOKENIZER", raw,
                       raw or "chars", "chars",
                       "tiktoken 需装包，缺包降级字符口径"))
    card = bool(_raw(e, "AGENT_STACK_CARD_DESCRIPTION")) and \
        bool(_raw(e, "AGENT_STACK_CARD_URL"))
    out.append(_switch("agent_card",
                       "AGENT_STACK_CARD_DESCRIPTION/URL",
                       "set" if card else "partial" if (
                           _raw(e, "AGENT_STACK_CARD_DESCRIPTION")
                           or _raw(e, "AGENT_STACK_CARD_URL")) else "",
                       card, False, "缺任一则 well-known 路由 503"))


def _switch_ledgers(e: dict, out: list) -> None:
    raw = _raw(e, "AGENT_STACK_TRIGGER_LEDGER")
    ledger_off = raw.lower() in ("off", "none", "disabled")
    out.append(_switch(
        "trigger_ledger", "AGENT_STACK_TRIGGER_LEDGER",
        "off" if ledger_off else "set" if raw else "",
        not ledger_off, True,
        "受理账本默认开（受理/过滤/拒绝只追加）；off 关闭，"
        "设路径改落点；路径值不回显" if not ledger_off
        else "受理账本已关闭，dispatch 结果不落账"))
    raw = _raw(e, "AGENT_STACK_COMM_DENIAL_LEDGER")
    denial_off = raw.lower() in ("off", "none", "disabled")
    out.append(_switch(
        "comm_denial_ledger", "AGENT_STACK_COMM_DENIAL_LEDGER",
        "off" if denial_off else "set" if raw else "",
        not denial_off, True,
        "拒绝账本默认开（矩阵拒绝只追加落账、正文只存指纹）；"
        "off 关闭，设路径改落点；路径值不回显"
        if not denial_off else "拒绝账本已关闭，矩阵拒绝不落账"))
    from agent_stack.gateways.external import ledger_rotation as ROT
    rot = ROT.rotation_config(e)
    rot_raw = ",".join(
        f"{name}={_raw(e, name)}" for name in (
            ROT.ROTATION_ENV, ROT.MAX_LINES_ENV, ROT.MAX_BYTES_ENV,
            ROT.KEEP_SEGMENTS_ENV) if _raw(e, name))
    if rot["error"]:
        rot_note = (f"配置错误：{rot['error']}；本轮不轮转、"
                    "落账不挡，修 env 后恢复")
    elif not rot["enabled"]:
        rot_note = ("轮转已关闭，五本账只追加/整表重写会继续涨；"
                    "读面仍跨段读已有归档段")
    else:
        rot_note = (f"五本账共用：现役段 ≥{rot['max_lines']} 行或 "
                    f"≥{rot['max_bytes']} 字节写前归档、保留 "
                    f"{rot['keep_segments']} 段（0 维=该维不触发）")
    out.append(_switch("ledger_rotation", ROT.ROTATION_ENV, rot_raw,
                       rot["enabled"], True, rot_note))
    raw = _raw(e, "AGENT_STACK_SESSION_REPLAY_MAX_CHARS")
    out.append(_switch("session_replay_max_chars",
                       "AGENT_STACK_SESSION_REPLAY_MAX_CHARS", raw,
                       raw or "12000（默认额度）", "12000",
                       "回放本身仍需 session opts opt-in"))


def switch_states(env: dict | None = None) -> list[dict]:
    """开关清单逐项生效值。env 可注入（测试），默认读 os.environ。

    解析语义逐项对齐接线点：truthy 类写错词按关；面板写错词按
    off；guardrails 写错词按默认（output+input）——笔误不能悄悄
    关掉护栏；AST 双键缺一不开；OTel/card 只报设置与否不回显值。
    """
    e = dict(os.environ) if env is None else dict(env)
    out: list[dict] = []
    _switch_guardrails(e, out)
    _switch_panels(e, out)
    _switch_truthy_flags(e, out)
    _switch_comm_flows(e, out)
    _switch_ast_fallback(e, out)
    _switch_observability(e, out)
    _switch_ledgers(e, out)
    return out


def config_states(env: dict | None = None,
                  config_dir: Path | str | None = None) -> list[dict]:
    """三份可选配置：不存在=行为不变；存在真校验报条数；坏=error。"""
    e = dict(os.environ) if env is None else dict(env)
    cdir = Path(config_dir) if config_dir else None
    specs = (
        ("triggers", "AGENT_STACK_TRIGGERS_CONFIG", "triggers.json"),
        ("a2a_delegates", "AGENT_STACK_A2A_DELEGATES_CONFIG",
         "a2a-delegates.json"),
        ("tool_approval", "AGENT_STACK_TOOL_APPROVAL_CONFIG",
         "tool-approval.json"),
    )
    out = []
    for name, env_name, filename in specs:
        path = _config_path(e, env_name, filename, cdir)
        row = {"name": name, "path": str(path), "exists": path.exists(),
               "count": None, "level": "ok", "error": None}
        if not row["exists"]:
            row["note"] = "不存在=行为不变（样例见同名 .example.json）"
            out.append(row)
            continue
        try:
            if name == "triggers":
                from agent_stack.gateways.external.triggers import (
                    load_triggers)
                row["count"] = len(load_triggers(path))
                row["note"] = "enabled 触发源数"
            elif name == "a2a_delegates":
                from agent_stack.flow.a2a_delegate import load_delegates
                row["count"] = len(load_delegates(path))
                row["note"] = "delegate 声明数"
            else:
                from agent_stack.agents.tool_approval import load_policy
                policy = load_policy(path)
                row["count"] = (
                    len(policy.rules)
                    + sum(len(r) for r in policy.roles.values())
                    if policy else 0)
                row["note"] = "策略规则数（全局+角色）"
        except Exception as exc:  # noqa: swallow（坏配置是报告内容，不是 doctor 故障；原话进 error）
            row["level"] = "error"
            row["error"] = str(exc)
            row["note"] = "配置存在但校验失败，相关面会当场报错"
        out.append(row)
    return out


def _distribution_version(spec, dist_name: str) -> tuple[str | None, str]:
    """可选依赖版本只读发行元数据，不 import 包本体。

    spec 不在=未装，版本 None；spec 在但元数据读不到（源码
    checkout/手工塞路径）版本 None 明说未知，不拿猜的版本号
    冒充。形状面同理不探测：surfaces 写 None，真用时实测。
    """
    if spec is None:
        return None, "not_installed"
    try:
        from importlib.metadata import version as _dist_version
        found = _dist_version(dist_name)
    except Exception:  # noqa: swallow（元数据读不到=版本未知，不编造）
        return None, "unknown"
    if found and str(found).strip():
        return str(found).strip()[:64], "distribution"
    return None, "unknown"


def _agents_sdk_version(spec) -> tuple[str | None, str]:
    return _distribution_version(spec, "openai-agents")


# OTel 真管线要三个发行包齐备（pyproject extras otel 只声明
# sdk+exporter，api 是 sdk 的传递依赖）：只装 api 时
# find_spec("opentelemetry") 在场，但 otel_pipeline/otel_metrics
# 惰性 import sdk/exporter 会失败降级——doctor 须报 partial，
# 不能拿命名空间在场冒充管线可用（第四十八批）。
_OTEL_DISTRIBUTIONS = (
    ("api", "opentelemetry-api"),
    ("sdk", "opentelemetry-sdk"),
    ("exporter", "opentelemetry-exporter-otlp-proto-http"),
)


def _otel_shape_state(spec) -> dict:
    """OTel 三发行包元数据状态，不 import opentelemetry。

    installed 只认发行元数据：PackageNotFound=未装 False，
    其它读错=未知 None 不冒充未装。trace/metrics_ready 还要
    命名空间 spec 在场（元数据在但包找不着=坏安装，不就绪）。
    形状面（TracerProvider/MeterProvider/exporter 类）不
    import 探不到，surfaces 恒 None，flush 时惰性 import 实测。
    """
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as _dist_version
    dists: dict[str, dict] = {}
    for key, dist_name in _OTEL_DISTRIBUTIONS:
        try:
            found = _dist_version(dist_name)
        except PackageNotFoundError:  # noqa: swallow（未装该发行包，如实报）
            dists[key] = {"distribution": dist_name, "installed": False,
                          "version": None,
                          "version_source": "not_installed"}
            continue
        except Exception:  # noqa: swallow（元数据读错=未知，不冒充未装）
            dists[key] = {"distribution": dist_name, "installed": None,
                          "version": None, "version_source": "unknown"}
            continue
        text = str(found).strip()[:64] if found else ""
        dists[key] = {"distribution": dist_name, "installed": True,
                      "version": text or None,
                      "version_source": "distribution" if text
                      else "unknown"}
    installed = [d["installed"] for d in dists.values()]
    ready = spec is not None and all(v is True for v in installed)
    if all(v is False for v in installed) and spec is None:
        status = "not_installed"
    elif ready:
        status = "installed"
    elif any(v is None for v in installed):
        status = "unknown"
    else:
        status = "partial"
    return {"distributions": dists, "shape_status": status,
            "trace_ready": ready, "metrics_ready": ready,
            "surfaces": None}


_HERMES_VERSION_RE = re.compile(
    r"(?<![\d.])v?(\d+\.\d+(?:\.\d+)?(?:[-+][0-9A-Za-z.-]+)?)")


def _parse_hermes_version(text: str) -> str:
    """从 `hermes --version` 输出抠版本号，解析不出返回空串不猜。

    真 Hermes 输出形状未在本环境联调：认 JSON {"version":...}
    与裸 semver 两种通行形状，认不出调用方报 unknown 明说。
    """
    text = str(text or "").strip()
    if not text:
        return ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                data = json.loads(line)
            except ValueError:  # noqa: swallow（非 JSON 行走裸 semver 路径）
                data = None
            if isinstance(data, dict):
                value = data.get("version")
                if isinstance(value, str) and value.strip():
                    m = _HERMES_VERSION_RE.search(value)
                    return m.group(1) if m else value.strip()[:64]
    m = _HERMES_VERSION_RE.search(text)
    return m.group(1) if m else ""


def _hermes_runtime_settings(base: Path) -> tuple[str, str]:
    engine, cfg_bin = "hermes", ""
    try:
        data = json.loads((base / "runtime.json").read_text(
            encoding="utf-8"))
        if isinstance(data, dict):
            engine = str(data.get("engine") or "hermes").strip() \
                or "hermes"
            cfg_bin = str(data.get("bin") or "").strip()
    except Exception:  # noqa: swallow（配置缺/坏=出厂 hermes，同 execution.config 口径）
        pass
    return engine, cfg_bin


def _hermes_resolve_command(env: dict, cfg_bin: str) -> tuple[str, str]:
    home = _raw(env, "HOME") or str(Path.home())
    cmd, source = _raw(env, "HERMES_BIN"), "env"
    if not cmd and cfg_bin:
        cmd, source = cfg_bin, "config"
    if not cmd:
        cmd = str(Path(home) / ".local" / "bin" / "hermes")
        source = "default"
    if cmd.startswith("~/"):
        cmd = str(Path(home) / cmd[2:])
    return cmd, source


def _hermes_find_command(cmd: str, env: dict) -> str | None:
    if "/" in cmd or "\\" in cmd:
        p = Path(cmd)
        return str(p) if p.is_file() and os.access(p, os.X_OK) else None
    return shutil.which(cmd, path=env.get("PATH") or None)


def _hermes_probe_version(found: str) -> dict:
    try:
        _argv = [found, "--version"]
        if os.name == "nt" and found.lower().endswith((
                ".bat", ".cmd")):
            _argv = [os.environ.get("COMSPEC", "cmd.exe"),
                     "/c", *_argv]
        proc = subprocess.run(
            _argv, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=10.0)
        out = (proc.stdout or "") + (proc.stderr or "")
        detected = _parse_hermes_version(out) \
            if proc.returncode == 0 else ""
        from agent_stack.ports.obslog import redact
        raw = redact(out.strip().splitlines()[0][:120]) \
            if out.strip() else ""
        if detected:
            return {"detected_version": detected,
                    "status": "detected", "warning": "",
                    "raw": raw}
        return {
            "detected_version": None, "status": "unknown",
            "warning": ("hermes --version "
                        f"rc={proc.returncode}，版本探不到"
                        + (f"（输出：{raw}）" if raw else "")),
            "raw": raw}
    except Exception as exc:  # noqa: swallow（探测失败=版本未知明说，不砸 doctor）
        return {"detected_version": None, "status": "unknown",
                "warning": f"hermes --version 探测失败：{exc}",
                "raw": ""}


def _hermes_note(engine: str, found, cmd: str, source: str) -> str:
    if engine != "hermes":
        return (f"当前引擎 engine={engine}（argv 模板），Hermes "
                "非当前引擎；命令 " + cmd + f"（来源 {source}）")
    if found is not None:
        return f"默认执行引擎；命令 {cmd}（来源 {source}）"
    return (f"默认执行引擎缺失：{cmd}（来源 {source}）不存在"
            "或不可执行，CLI 会话必失败")


def _hermes_row(env: dict, config_dir: Path | None, *,
                probe: bool) -> dict:
    """Hermes CLI 在场/版本行（第四十九批）。

    命令解析同 agents/session 口径（core/execution.engine_bin）：
    env HERMES_BIN > config/runtime.json 的 bin >
    ~/.local/bin/hermes；HOME/PATH 取注入 env 保 hermetic。
    engine=command 时 Hermes 非当前引擎（argv 模板才是），
    缺失只明说；engine 缺省/坏配置按出厂 hermes。版本只跑
    带超时的 `--version`（recover.py 同口径只读探测，不起
    会话、不烧额度）；probe=False 只探在场绝不执行。
    """
    base = config_dir or _paths_config_dir()
    engine, cfg_bin = _hermes_runtime_settings(base)
    cmd, source = _hermes_resolve_command(env, cfg_bin)
    found = _hermes_find_command(cmd, env)
    if found is None:
        version = {"detected_version": None, "status": "unavailable",
                   "warning": "Hermes 命令不存在或不可执行，版本未知",
                   "raw": ""}
    elif not probe:
        version = {"detected_version": None, "status": "not_probed",
                   "warning": "未跑 hermes --version，版本未知",
                   "raw": ""}
    else:
        version = _hermes_probe_version(found)
    note = _hermes_note(engine, found, cmd, source)
    return {"name": "hermes_cli", "available": found is not None,
            "origin": found, "note": note, "engine": engine,
            "command": cmd, "command_source": source,
            "version": version}


def _dep_base_row(name: str, module: str,
                  note: str) -> tuple[dict, object]:
    try:
        spec = find_spec(module)
    except (ImportError, ValueError):  # noqa: swallow（探活失败=不可用，如实报）
        spec = None
    row = {"name": name, "available": spec is not None,
           "origin": getattr(spec, "origin", None) if spec
           else None, "note": note}
    return row, spec


def _otel_row_note(shape: dict) -> str:
    status = shape["shape_status"]
    if status == "installed":
        return ("OTel 真管线三发行包齐备；形状面未 "
                "import 不探测，flush 时惰性 import 实测")
    if status == "not_installed":
        return ("OTel 未装；配了 endpoint 也只降级"
                "不上报（pip install '.[otel]'）")
    if status == "partial":
        missing = [d["distribution"]
                   for d in shape["distributions"].values()
                   if d["installed"] is False]
        return ("OTel 部分安装，缺 " + "、".join(missing)
                + "；配了 endpoint 也只降级不上报"
                "（pip install '.[otel]'）")
    return ("OTel 发行元数据读不全，形状未知；"
            "flush 时惰性 import 实测，缺面降级")


def _apply_otel_dep(row: dict, spec) -> None:
    shape = _otel_shape_state(spec)
    row.update(shape)
    sdk_dist = shape["distributions"]["sdk"]
    row["version"] = sdk_dist["version"]
    row["version_source"] = sdk_dist["version_source"]
    row["note"] = _otel_row_note(shape)


def _apply_tiktoken_dep(row: dict, spec, e: dict) -> None:
    version, source = _distribution_version(spec, "tiktoken")
    row["version"] = version
    row["version_source"] = source
    row["surfaces"] = None
    row["encoding"] = (
        _raw(e, "AGENT_STACK_TOKENIZER_ENCODING")[:64]
        or "cl100k_base")
    row["note"] = (
        "真 token 计数；编码形状/数据未 import 不探测，"
        "真计数时降级留痕"
        if spec is not None else
        "真 token 计数；未装，开关开也降级字符口径"
        "（pip install '.[tokenizer]'）")


def _apply_agents_dep(row: dict, spec) -> None:
    version, source = _agents_sdk_version(spec)
    row["version"] = version
    row["version_source"] = source
    row["surfaces"] = None
    row["note"] = (
        "OpenAI Agents SDK driver；缺失选型时明确失败；"
        "形状面未 import 不探测，run 时核兼容矩阵"
        if spec is not None else
        "OpenAI Agents SDK driver；未装，选型时明确失败"
        "（pip install openai-agents）")


def _orca_version_state(cmd: str, found, pinned: str,
                        probe: bool) -> dict:
    if found is not None and probe:
        from agent_stack.agents.drivers.orca import probe_orca_version
        return probe_orca_version([found], pinned)
    if found is not None:
        return {"command": cmd,
                "pinned_version": pinned.lstrip("vV") or None,
                "detected_version": None,
                "status": "not_probed",
                "warning": "未跑 Orca --version，版本未知",
                "verified_command_surface": "2026-12-22",
                "raw": ""}
    return {"command": cmd,
            "pinned_version": pinned.lstrip("vV") or None,
            "detected_version": None,
            "status": "unavailable",
            "warning": "Orca 命令不在 PATH，版本未知",
            "verified_command_surface": "2026-12-22",
            "raw": ""}


def _orca_cli_row(e: dict, probe: bool) -> dict:
    cmd = _raw(e, "ORCA_CLI_COMMAND") or (
        "orca-ide" if sys.platform.startswith("linux") else "orca")
    found = shutil.which(cmd)
    if found is None and ("/" in cmd or "\\" in cmd) \
            and Path(cmd).is_file():
        found = cmd
    pinned = _raw(e, "AGENT_STACK_ORCA_PINNED_VERSION")
    version = _orca_version_state(cmd, found, pinned, probe)
    return {"name": "orca_cli", "available": found is not None,
            "origin": found, "note": f"命令 {cmd}（driver 解析口径）",
            "version": version}


def dependency_states(env: dict | None = None, *,
                      probe_orca_version: bool = True,
                      probe_hermes_version: bool | None = None,
                      config_dir: Path | str | None = None,
                      ) -> list[dict]:
    """可选依赖探活：find_spec/which 只探存在，不 import 包本体。

    agents_sdk 行另带 version/version_source/surfaces：版本读
    发行元数据，surfaces 恒 None（未 import 不探测形状面，
    driver run 时按兼容矩阵实测并进 meta）。otel_sdk 行另带
    三发行包 distributions/shape_status/trace_ready/
    metrics_ready（第四十八批，只装 api 报 partial 不冒充
    管线可用）；tiktoken 行另带 version/version_source 与
    配置编码名 encoding，形状面同恒 None。orca_cli 行另带
    version 块：默认跑 --version 探测与 pin 比对
    （probe_orca_version 单一事实源），未 pin/漂移/未知进
    warnings；probe_orca_version=False 时只 which 探命令
    在场、绝不执行 CLI，version.status 写 not_probed、
    detected 写 None（控制台查询开关关时走这条）。
    hermes_cli 行（第四十九批）同理带 version 块；
    probe_hermes_version 缺省跟随 probe_orca_version——
    控制台关探测时 Hermes 也不执行，doctor 默认两边都探。
    """
    e = dict(os.environ) if env is None else dict(env)
    out = []
    for name, module, note in (
            ("otel_sdk", "opentelemetry",
             "OTel 真管线；缺失时配了 endpoint 也只降级不上报"),
            ("tiktoken", "tiktoken",
             "真 token 计数；缺失降级字符口径"),
            ("agents_sdk", "agents",
             "OpenAI Agents SDK driver；缺失选型时明确失败")):
        row, spec = _dep_base_row(name, module, note)
        if name == "otel_sdk":
            _apply_otel_dep(row, spec)
        elif name == "tiktoken":
            _apply_tiktoken_dep(row, spec, e)
        elif name == "agents_sdk":
            _apply_agents_dep(row, spec)
        out.append(row)
    out.append(_orca_cli_row(e, probe_orca_version))
    probe_hermes = probe_orca_version if probe_hermes_version is None \
        else probe_hermes_version
    out.append(_hermes_row(
        e, Path(config_dir) if config_dir else None,
        probe=probe_hermes))
    return out


def ledger_isolation(store: TopicStore | None = None) -> dict:
    """账本隔离清单计数：坏 topic / 坏 unit（隔离留清单的那些）。

    扫描有界（最多 _MAX_TOPICS_SCAN 个 topic 查 unit 面），超限
    标 partial——抽样计数不冒充全量。store 根不存在时计数为
    None（读不到不写 0）。
    """
    store = store or TopicStore()
    if not store.root.exists():
        return {"topics_root": str(store.root), "corrupt_topics": None,
                "corrupt_units": None, "topics_scanned": None,
                "partial": None, "note": "topics 根不存在，未扫描"}
    topics = store.list()
    corrupt_topics = len(store.corrupt_topics)
    from agent_stack.store.quad import QuadStore
    scanned = topics[:_MAX_TOPICS_SCAN]
    corrupt_units = 0
    for topic in scanned:
        qs = QuadStore(store, topic.name)
        qs.list()
        corrupt_units += len(qs.corrupt_units)
    return {"topics_root": str(store.root),
            "corrupt_topics": corrupt_topics,
            "corrupt_units": corrupt_units,
            "topics_scanned": len(scanned),
            "topics_total": len(topics),
            "partial": len(topics) > len(scanned),
            "note": "隔离=坏账留清单不砖全表；>0 需人工看清单处置"}

# ── 拆分后的显式 re-export（保持原 doctor 模块公共/测试引用面）────
# 兼容锚点：_warnings_denial_trend 的告警 code 前缀
# "denial_category_surge" 现住在 doctor_snapshot.py；测试读取本文件
# 文本校验接线，故保留该标识串。
from agent_stack.apps.swarm.doctor_shared import (  # noqa: F401
    _TRUTHY, _PANEL_MODES, _MAX_TOPICS_SCAN,
    LEDGER_SCAN_WINDOW, LEDGER_WARN_BYTES, LEDGER_WARN_LINES,
    PERF_WARN_MS, _PERF_WARN_MS_MAX, SNAPSHOT_SCHEMA_VERSION,
    _BUILTIN_ARCHIVE_SUFFIX, _ARCHIVE_SUFFIX,
    _raw, _truthy, _config_path,
)
from agent_stack.apps.swarm.doctor_a2a import (  # noqa: F401
    _env_presence, _delegate_oauth_rows, _own_card_state,
    _push_ledger_state, a2a_states, _trigger_ledger_state,
    _trigger_platform_fields, _trigger_row, _trigger_issue,
    _trigger_signature_checks, _trigger_platform_checks,
    _trigger_apply_checks, trigger_states,
)
from agent_stack.apps.swarm.doctor_ledgers import (  # noqa: F401
    _DECISION_STATUSES, AUDIT_ACTIONS, AUDIT_RESULTS,
    _AUDIT_UNKNOWN_CAP, AUDIT_WHO_TARGET_CAP, _audit_label,
    audit_who_target_counts, _life_dir, _decision_ledger_state,
    _audit_ledger_state, _rotation_block, _ledger_archives,
    _ledger_issue, _ledger_missing_rotation, _apply_ledger_file_size,
    _ledger_row_extra_issues, _ledger_not_rotating_cause,
    _ledger_threshold_issues, _ledger_file_row, ledger_states,
    _session_items_path, _session_file_sizes, _session_precheck,
    _session_db_query, _session_apply_meta, _session_cap_issues,
    _session_pragma_issues, session_states,
)
from agent_stack.apps.swarm.doctor_gateway_providers import (  # noqa: F401
    _GATEWAY_PRESETS, _ENV_NAME_RE, _PLAINTEXT_SECRET_FIELDS,
    _PLAINTEXT_SECRET_HEADERS, _KNOWN_DRIVER_TYPES, _gw_issue,
    _gateway_config_file, _expand_injected_path, _secret_file_state,
    _secret_presence, _endpoint_precheck, _endpoint_path_shape,
    _endpoint_classify_host, _endpoint_component_problems,
    _endpoint_kind_problems, _endpoint_state, _endpoint_base_key,
    _plaintext_secret_fields, _key_file_state, _provider_basic_checks,
    _provider_models_checks, _provider_endpoint_checks, _provider_key_env,
    _provider_credential, _provider_fallback, _provider_rows,
    _provider_fallback_issues, _provider_fallback_cycles,
    _provider_route_usable, _provider_route_for, _provider_routes,
)
from agent_stack.apps.swarm.doctor_gateway import (  # noqa: F401
    _adr_entry, _adr_ref_name, _adr_selected_closure, _adr_parse_roles,
    _adr_role_overrides, _adr_driver_base, _adr_driver_endpoint,
    _adr_driver_credential, _adr_shell_refs, _adr_driver_row,
    _agent_driver_rows, _gw_duplicate_issues, _gw_secret_inputs,
    _gw_life_gateway, _gw_implicit_registry_issues, _gw_registry_default,
    _gw_registry_egress, _gw_registry, _gw_provider_checks,
    _gw_agents_state, _gw_cross_agent_row, _gw_cross_agents,
    _gw_find_gateway_url, _gw_gateway_missing_issue, _gw_life_url_issues,
    _gw_env_url_issues, _gw_key_env_issues, _gw_consistency,
    _gw_gateway_summary, _gw_magpie_checks, _gw_magpie_summary,
    gateway_states,
)
from agent_stack.apps.swarm.doctor_snapshot import (  # noqa: F401
    _warnings_switches, _warnings_denial_trend, _warnings_ledger_rows,
    _warnings_triggers_ledgers, _warnings, _PERF_FACES, _perf_threshold,
    _timed_face, _performance_profile, _perf_warnings, snapshot,
    _SNAPSHOT_LIST_KEYS, _SNAPSHOT_DICT_KEYS, _SNAPSHOT_LEVELS,
    validate_snapshot, schema_compatibility,
)
from agent_stack.apps.swarm.doctor_diff import (  # noqa: F401
    DIFF_SCHEMA_VERSION, _DIFF_FACES, _DIFF_FACE_LABELS,
    _DIFF_VOLATILE_KEYS, _DIFF_ENTRY_CAP, _DIFF_VALUE_LIMIT,
    _DIFF_SENSITIVE_KEY, _DIFF_PATH, _LEVEL_RANK, _diff_text,
    _diff_value, _diff_equal, _diff_walk, _diff_entry, _diff_keyed_rows,
    _diff_warnings, _diff_side, _diff_base, _diff_direction,
    _diff_has_new_error, _diff_face_entries, _diff_faces, _diff_verdict,
    diff_snapshots, _diff_fmt, render_diff_text,
)
from agent_stack.apps.swarm.doctor_render import (  # noqa: F401
    _dep_line_extras, _render_dependencies, _render_triggers,
    _ledger_audit_extra, _ledger_state_desc, _render_ledger_row,
    _render_ledgers, _render_gateway_line, _render_magpie_line,
    _render_provider_line, _gateway_driver_lines, _render_gateway,
    render_text,
)
from agent_stack.apps.swarm.doctor_history import (  # noqa: F401
    HISTORY_DIR_ENV, HISTORY_KEEP_ENV, HISTORY_KEEP_DEFAULT,
    _HISTORY_NAME, list_history, _keep_value, _history_keep,
    archive_snapshot, diff_latest, _load_snapshot_file,
)
from agent_stack.apps.swarm.doctor_trend import (  # noqa: F401
    TREND_SCHEMA_VERSION, TREND_DEFAULT_LIMIT, _TREND_CODE_CAP,
    TREND_ALERT_DEFAULT_WORSENED_STEPS,
    TREND_ALERT_DEFAULT_ERROR_STREAK, _HISTORY_STAMP, _history_stamp,
    _trend_number, _trend_median, _trend_point, _trend_level_summary,
    _trend_warning_summary, _trend_slow_summary, _trend_skipped,
    _trend_alert_threshold_errors, _trend_worsened_rule,
    _trend_error_code_row, _trend_error_code_rows, _trend_error_rule,
    trend_alerts, history_trend, render_trend_text,
)
from agent_stack.apps.swarm.doctor_export import (  # noqa: F401
    TREND_EXPORT_SCHEMA_VERSION, TREND_EXPORT_FORMATS, EXPORT_DIR_ENV,
    EXPORT_KEEP_ENV, EXPORT_KEEP_DEFAULT, _TREND_EXPORT_NAME,
    _TREND_EXPORT_LIST_CAP, _TREND_EXPORT_COLUMNS, _export_text,
    _export_join, _export_row, _trend_export_alert_fields,
    _trend_export_summary_row, _trend_export_point_row,
    _trend_export_skipped_row, trend_export_rows, render_trend_export,
    write_trend_export_file, list_trend_exports, _rotate_validate_inputs,
    _rotate_prepare_dir, _rotate_write_candidate, _rotate_write_failure,
    _rotate_prune, rotate_trend_export,
)
from agent_stack.apps.swarm.doctor_cli import (  # noqa: F401
    CLI_BOOLEAN_FLAGS, CLI_VALUE_FLAGS, _CLI_KNOWN_FLAGS,
    _SELF_ONLY_FLAGS, _TREND_ONLY_FLAGS, _flag_value_error,
    _trend_usage_error, _trend_parse_value_flag, _trend_parse_args,
    _trend_validate_stdout, _trend_validate_file_dir,
    _trend_resolve_options, _trend_emit, _trend_main, _diff_main,
    CLI_USAGE, _MAIN_USAGE, _main_parse_value_arg,
    _main_validate_opts, _main_resolve_keep, _parse_main_args,
    _configure_stdio_utf8, _main_early, _main_diff_latest,
    _main_emit_snapshot, _main_impl,
)


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：把本模块当前绑定的 snapshot 传给实现（测试替换可穿透）。"""
    return _main_impl(argv, snapshot_fn=snapshot)
