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

_TRUTHY = ("1", "on", "true", "yes")
_PANEL_MODES = ("majority", "mixture", "debate")
_MAX_TOPICS_SCAN = 80
# 账本文件面阈值（第三十七批）：扫描窗口与 trigger/push scan 默认
# 一致；警告阈值（10 MiB/50000 行）高于内置轮转阈值
# （8 MiB/10000 行，ledger_rotation），超警告阈说明轮转
# 未生效（被关/配置错误/阈值调得过大/轮转失败），doctor
# 只读不替人搬文件。
LEDGER_SCAN_WINDOW = 2000
LEDGER_WARN_BYTES = 10 * 1024 * 1024
LEDGER_WARN_LINES = 50000
# snapshot 耗时剖面慢面阈值（第五十二批）：依赖面含 Orca/Hermes
# --version 子进程（各 10 秒超时上限）、账本/session 面含文件
# 与 SQLite 扫描，正常应在 1 秒内；超阈逐面 warn 带 remedy，
# 不把慢静默。env AGENT_STACK_DOCTOR_PERF_WARN_MS 可调（慢机/
# 大账本部署放宽），写错/非正数/过大回默认并明说。
PERF_WARN_MS = 1000.0
_PERF_WARN_MS_MAX = 3600000.0
# snapshot JSON 契约版本（第五十三批）：同一版本内只做加法
# （新增面/键），已有键不删不改名不改类型；破坏性变更才升版。
# 无此字段的旧 snapshot 是版本化前遗留形状，见模块头口径。
SNAPSHOT_SCHEMA_VERSION = 1
# 内置轮转段名：.<14位时间戳>.<6位微秒>[-4位序号]，与
# ledger_rotation._ARCHIVE_SUFFIX 同口径（doctor 探测分开
# 计内置段与部署层手工归档）。
_BUILTIN_ARCHIVE_SUFFIX = re.compile(r"\.\d{14}\.\d{6}(-\d{4})?$")
_ARCHIVE_SUFFIX = re.compile(
    r"\.\d{14}\.\d{6}(-\d{4})?"
    r"|(\.\d+)+(\.(gz|bz2|xz|zst))?"
    r"|\.\d{4}-\d{2}-\d{2}([.-].*)?"
    r"|\.(gz|bz2|xz|zst)$")


def _raw(env: dict, name: str) -> str:
    return str(env.get(name) or "").strip()


def _truthy(env: dict, name: str) -> bool:
    return _raw(env, name).lower() in _TRUTHY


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
    for name, env_name, note in (
            ("decision_gate", "AGENT_STACK_DECISION_GATE", "gate 挡派发"),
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

def _config_path(env: dict, env_name: str, filename: str,
                 config_dir: Path | None) -> Path:
    raw = _raw(env, env_name)
    if raw:
        return Path(raw).expanduser()
    base = config_dir or _paths_config_dir()
    return base / filename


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
    home = _raw(env, "HOME") or str(Path.home())
    cmd, source = _raw(env, "HERMES_BIN"), "env"
    if not cmd and cfg_bin:
        cmd, source = cfg_bin, "config"
    if not cmd:
        cmd = str(Path(home) / ".local" / "bin" / "hermes")
        source = "default"
    if cmd.startswith("~/"):
        cmd = str(Path(home) / cmd[2:])
    if "/" in cmd or "\\" in cmd:
        p = Path(cmd)
        found = str(p) if p.is_file() and os.access(p, os.X_OK) \
            else None
    else:
        found = shutil.which(cmd, path=env.get("PATH") or None)
    version = {"detected_version": None, "status": "unavailable",
               "warning": "Hermes 命令不存在或不可执行，版本未知",
               "raw": ""}
    if found is not None and not probe:
        version = {"detected_version": None, "status": "not_probed",
                   "warning": "未跑 hermes --version，版本未知",
                   "raw": ""}
    elif found is not None:
        try:
            _argv = [found, "--version"]
            if os.name == "nt" and found.lower().endswith(
                    (".bat", ".cmd")):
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
                version = {"detected_version": detected,
                           "status": "detected", "warning": "",
                           "raw": raw}
            else:
                version = {
                    "detected_version": None, "status": "unknown",
                    "warning": ("hermes --version "
                                f"rc={proc.returncode}，版本探不到"
                                + (f"（输出：{raw}）" if raw else "")),
                    "raw": raw}
        except Exception as exc:  # noqa: swallow（探测失败=版本未知明说，不砸 doctor）
            version = {"detected_version": None, "status": "unknown",
                       "warning": f"hermes --version 探测失败：{exc}",
                       "raw": ""}
    if engine != "hermes":
        note = (f"当前引擎 engine={engine}（argv 模板），Hermes "
                "非当前引擎；命令 " + cmd + f"（来源 {source}）")
    elif found is not None:
        note = f"默认执行引擎；命令 {cmd}（来源 {source}）"
    else:
        note = (f"默认执行引擎缺失：{cmd}（来源 {source}）不存在"
                "或不可执行，CLI 会话必失败")
    return {"name": "hermes_cli", "available": found is not None,
            "origin": found, "note": note, "engine": engine,
            "command": cmd, "command_source": source,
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
        try:
            spec = find_spec(module)
        except (ImportError, ValueError):  # noqa: swallow（探活失败=不可用，如实报）
            spec = None
        row = {"name": name, "available": spec is not None,
               "origin": getattr(spec, "origin", None) if spec
               else None, "note": note}
        if name == "otel_sdk":
            shape = _otel_shape_state(spec)
            row.update(shape)
            sdk_dist = shape["distributions"]["sdk"]
            row["version"] = sdk_dist["version"]
            row["version_source"] = sdk_dist["version_source"]
            missing = [d["distribution"]
                       for d in shape["distributions"].values()
                       if d["installed"] is False]
            if shape["shape_status"] == "installed":
                row["note"] = ("OTel 真管线三发行包齐备；形状面未 "
                               "import 不探测，flush 时惰性 import 实测")
            elif shape["shape_status"] == "not_installed":
                row["note"] = ("OTel 未装；配了 endpoint 也只降级"
                               "不上报（pip install '.[otel]'）")
            elif shape["shape_status"] == "partial":
                row["note"] = ("OTel 部分安装，缺 "
                               + "、".join(missing)
                               + "；配了 endpoint 也只降级不上报"
                               "（pip install '.[otel]'）")
            else:
                row["note"] = ("OTel 发行元数据读不全，形状未知；"
                               "flush 时惰性 import 实测，缺面降级")
        if name == "tiktoken":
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
        if name == "agents_sdk":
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
        out.append(row)
    cmd = _raw(e, "ORCA_CLI_COMMAND") or (
        "orca-ide" if sys.platform.startswith("linux") else "orca")
    found = shutil.which(cmd)
    if found is None and ("/" in cmd or "\\" in cmd) \
            and Path(cmd).is_file():
        found = cmd
    pinned = _raw(e, "AGENT_STACK_ORCA_PINNED_VERSION")
    if found is not None and probe_orca_version:
        from agent_stack.agents.drivers.orca import probe_orca_version
        version = probe_orca_version([found], pinned)
    elif found is not None:
        version = {"command": cmd,
                   "pinned_version": pinned.lstrip("vV") or None,
                   "detected_version": None,
                   "status": "not_probed",
                   "warning": "未跑 Orca --version，版本未知",
                   "verified_command_surface": "2026-12-22",
                   "raw": ""}
    else:
        version = {"command": cmd,
                   "pinned_version": pinned.lstrip("vV") or None,
                   "detected_version": None,
                   "status": "unavailable",
                   "warning": "Orca 命令不在 PATH，版本未知",
                   "verified_command_surface": "2026-12-22",
                   "raw": ""}
    out.append({"name": "orca_cli", "available": found is not None,
                "origin": found, "note": f"命令 {cmd}（driver 解析口径）",
                "version": version})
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


def _env_presence(env: dict, name: str) -> dict:
    """环境变量存在性：只报设置与否，值永不进报告。"""
    return {"env": name, "set": bool(_raw(env, name))}


def _delegate_oauth_rows(env: dict, config_dir: Path | None) -> dict:
    """delegate 配置的 oauth/token 字段与凭据 env 存在性。

    显式点名的 env 缺失 = 意图明确但凭据没到位（远端 card 若声明
    oauth2，联网前必失败）；未点名走缺省 env，只报存在性不判错
    ——远端 card 是否声明 oauth2 doctor 不联网无从知道，行内明示。
    """
    from agent_stack.gateways.external.a2a_client import (
        OAUTH_CLIENT_ID_ENV, OAUTH_CLIENT_SECRET_ENV)
    path = _config_path(env, "AGENT_STACK_A2A_DELEGATES_CONFIG",
                        "a2a-delegates.json", config_dir)
    out: dict = {"config_path": str(path), "config_exists": path.exists(),
                 "delegates": None, "error": None,
                 "default_oauth_env": {
                     "client_id": _env_presence(env, OAUTH_CLIENT_ID_ENV),
                     "client_secret": _env_presence(
                         env, OAUTH_CLIENT_SECRET_ENV)},
                 "note": "远端 card securitySchemes 不联网核；"
                         "oauth 是否真走取决于远端声明"}
    if not path.exists():
        out["delegates"] = []
        return out
    try:
        from agent_stack.flow.a2a_delegate import load_delegates
        delegates = load_delegates(path)
    except Exception as exc:  # noqa: swallow（坏配置是报告内容；config 面已报 error，此处不重复造警告）
        out["error"] = str(exc)
        return out
    rows = []
    for cfg in delegates:
        id_env = cfg.oauth_client_id_env or OAUTH_CLIENT_ID_ENV
        secret_env = cfg.oauth_client_secret_env or OAUTH_CLIENT_SECRET_ENV
        declared = bool(cfg.oauth_client_id_env
                        or cfg.oauth_client_secret_env or cfg.oauth_scope)
        row = {
            "name": cfg.name,
            "oauth_declared": declared,
            "oauth_client_id": {
                **_env_presence(env, id_env),
                "named_in_config": bool(cfg.oauth_client_id_env)},
            "oauth_client_secret": {
                **_env_presence(env, secret_env),
                "named_in_config": bool(cfg.oauth_client_secret_env)},
            "oauth_scope_set": bool(cfg.oauth_scope),
            "token_env": ({**_env_presence(env, cfg.token_env),
                           "named_in_config": True}
                          if cfg.token_env else None),
            "issues": [],
        }
        row["oauth_ready"] = bool(row["oauth_client_id"]["set"]
                                  and row["oauth_client_secret"]["set"])
        if declared and not row["oauth_ready"]:
            missing = [r["env"] for r in (row["oauth_client_id"],
                                          row["oauth_client_secret"])
                       if not r["set"]]
            row["issues"].append({
                "code": "oauth_env_missing", "level": "warn",
                "message": f"delegate {cfg.name} 声明了 oauth 字段但"
                           f"凭据环境变量未设置：{', '.join(missing)}"
                           "（远端 card 声明 oauth2 时联网前必失败）",
                "remedy": "设置上述环境变量，或撤 oauth 字段声明"})
        if bool(cfg.oauth_client_id_env) != bool(cfg.oauth_client_secret_env):
            row["issues"].append({
                "code": "oauth_half_named", "level": "info",
                "message": f"delegate {cfg.name} oauth 凭据只点名一侧，"
                           "另一侧走缺省环境变量",
                "remedy": "确认是刻意共用缺省凭据，否则两侧都点名"})
        if cfg.token_env and not row["token_env"]["set"]:
            row["issues"].append({
                "code": "token_env_missing", "level": "warn",
                "message": f"delegate {cfg.name} token_env 点名的"
                           f"环境变量 {cfg.token_env} 未设置"
                           "（拉 card 前必失败）",
                "remedy": "设置该环境变量，或撤 token_env"})
        if cfg.token_env and declared:
            row["issues"].append({
                "code": "token_and_oauth", "level": "info",
                "message": f"delegate {cfg.name} 同时声明 token_env 与"
                           " oauth 字段：远端声明 oauth2 时任务面走"
                           " OAuth，token 只用于拉 card",
                "remedy": "确认双声明是有意的"})
        rows.append(row)
    out["delegates"] = rows
    return out


def _own_card_state(env: dict) -> dict:
    """本机 agent-card 的 security 声明一致性。

    用 client 侧 validate_card 验 gateway 将发出的 card（空描述符
    投影，形状面一致）：card 声明什么、gateway 实际要求什么
    （同鉴权 token/回环）、任务协议实现到哪，三者对不上就明说，
    不让远端 client 读 card 以为免鉴权。
    """
    from agent_stack.gateways.external import agent_card as CARD
    desc = _raw(env, "AGENT_STACK_CARD_DESCRIPTION")
    url = _raw(env, "AGENT_STACK_CARD_URL")
    out: dict = {"configured": bool(desc and url),
                 "partial": bool(desc) != bool(url),
                 "valid": None, "error": None,
                 "security_schemes": None, "security_requirements": None,
                 "declares_oauth": None, "supports_push": None,
                 "security_declared": [],
                 "supports_streaming": None, "issues": []}
    if not out["configured"]:
        out["note"] = "card 未配置完整，well-known 路由回 503（开关面已报）"
        return out
    # security 声明与 gateway 同源读 env（第二十二批并行面）；
    # 声明写错/oauth2 缺 token_url 当场报，不静默当未声明。
    declaration = None
    decl_from_env = getattr(CARD, "security_declaration_from_env", None)
    if decl_from_env is not None:
        try:
            declaration = decl_from_env(env)
        except Exception as exc:  # noqa: swallow（声明形状错是报告内容）
            out["valid"] = False
            out["error"] = str(exc)
            out["issues"].append({
                "code": "card_security_declaration_invalid",
                "level": "error",
                "message": f"card security 声明无效：{exc}",
                "remedy": "修 AGENT_STACK_CARD_SECURITY* 配置"})
            return out
    out["security_declared"] = sorted(declaration) if declaration else []
    try:
        card, missing = CARD.system_card(
            [], name=_raw(env, "AGENT_STACK_CARD_NAME") or "agent-stack",
            description=desc, url=url, security=declaration)
    except TypeError:  # system_card 尚无 security 参数（整合顺序差）
        card, missing = CARD.system_card(
            [], name=_raw(env, "AGENT_STACK_CARD_NAME") or "agent-stack",
            description=desc, url=url)
    except Exception as exc:  # noqa: swallow（声明建不出 schemes 是报告内容）
        out["valid"] = False
        out["error"] = str(exc)
        out["issues"].append({
            "code": "card_security_declaration_invalid", "level": "error",
            "message": f"card security 声明建不出 schemes：{exc}",
            "remedy": "修 AGENT_STACK_CARD_SECURITY* 配置"})
        return out
    consistency = getattr(CARD, "security_consistency_problems", None)
    if consistency is not None and declaration:
        external = getattr(CARD, "external_auth_attested", None)
        for problem in consistency(
                declaration,
                gateway_token_configured=bool(
                    _raw(env, "AGENT_STACK_GATEWAY_TOKEN")),
                external_auth=bool(external(env)) if external else False):
            out["issues"].append({
                "code": "card_security_inconsistent", "level": "error",
                "message": problem,
                "remedy": "配 gateway token、撤声明，或显式声明前置层终止鉴权"})
    if card is None:  # desc/url 都在时不应发生；发生了如实报
        out["valid"] = False
        out["error"] = f"system_card 缺 {missing}"
        return out
    try:
        from agent_stack.gateways.external.a2a_client import validate_card
        parsed = validate_card(card)
    except Exception as exc:  # noqa: swallow（自己发出的 card 过不了自家校验器=报告内容）
        out["valid"] = False
        out["error"] = str(exc)
        out["issues"].append({
            "code": "own_card_invalid", "level": "error",
            "message": f"本机 agent-card 过不了 client 校验器：{exc}",
            "remedy": "修 AGENT_STACK_CARD_* 配置（多半是 URL 形状）"})
        return out
    out["valid"] = True
    out["security_schemes"] = sorted(parsed.security_schemes)
    out["security_requirements"] = len(parsed.security)
    out["declares_oauth"] = parsed.declares_oauth
    out["supports_push"] = parsed.supports_push
    out["supports_streaming"] = parsed.supports_streaming
    if not parsed.security_schemes and not parsed.security:
        out["issues"].append({
            "code": "card_no_security_declaration", "level": "warn",
            "message": "本机 card 未声明 securitySchemes/security，"
                       "但 gateway 路由同鉴权（token/回环）：远端 "
                       "client 读 card 会以为免鉴权，任务协议本体"
                       "亦未实现",
            "remedy": "对外开放前给 card 补 security 声明，"
                      "或明确只作回环内发现面"})
    if url.lower().startswith("http://") and not any(
            h in url.lower() for h in ("127.0.0.1", "localhost", "[::1]")):
        out["issues"].append({
            "code": "card_url_plain_http", "level": "warn",
            "message": "AGENT_STACK_CARD_URL 是非回环 http 明文地址",
            "remedy": "对外 card 地址走 https"})
    return out


def _push_ledger_state(env: dict, *, env_injected: bool) -> dict:
    """push 回调账本计数（有界扫描，坏行计数不冒充没发生）。

    路径口径同 a2a_push.ledger_path，但读注入 env 而非 os.environ
    ——doctor 注入 env 时不许偷读真账本。注入 env 又没给 home 时
    计数写 null，不猜路径。
    """
    from agent_stack.gateways.external import a2a_push as PUSH
    raw = _raw(env, PUSH.LEDGER_ENV)
    if raw:
        path = Path(raw).expanduser()
    else:
        home = _raw(env, "AGENT_STACK_HOME") or _raw(env, "HOME")
        if not home and not env_injected:
            home = str(Path.home())
        if not home:
            return {"path": None, "exists": None, "total_lines": None,
                    "valid_rows": None, "bad_rows": None,
                    "truncated": None, "segments": None,
                    "archive_segments": None, "final_rows": None,
                    "distinct_tasks": None, "latest_state": None,
                    "latest_received_at": None, "error": None,
                    "note": "注入 env 未给 HOME/AGENT_STACK_HOME，"
                            "账本路径无从定位，计数 null"}
        path = Path(home) / "life" / "a2a-push-events.jsonl"
    out: dict = {"path": str(path), "error": None}
    try:
        scan = PUSH.scan_push_ledger(path=path)
    except OSError as exc:  # noqa: swallow（账本读不出来是报告内容，不冒充空账本）
        out.update({"exists": None, "total_lines": None,
                    "valid_rows": None, "bad_rows": None,
                    "truncated": None, "segments": None,
                    "archive_segments": None, "final_rows": None,
                    "distinct_tasks": None, "latest_state": None,
                    "latest_received_at": None, "error": str(exc)})
        return out
    rows = scan["rows"]
    out.update({
        "exists": scan["exists"], "total_lines": scan["total_lines"],
        "valid_rows": len(rows), "bad_rows": scan["bad_rows"],
        "truncated": scan["truncated"],
        "segments": scan.get("segments"),
        "archive_segments": scan.get("archive_segments"),
        "final_rows": sum(1 for r in rows if r.get("final") is True),
        "distinct_tasks": len({str(r.get("task_id") or "")
                                for r in rows}),
        "latest_state": (str(rows[-1].get("state") or "") or None)
        if rows else None,
        "latest_received_at": (str(rows[-1].get("received_at") or "")
                               or None) if rows else None,
        "note": "扫描尾部有界，truncated 时计数只覆盖窗口"
        if scan["truncated"] else "从未收到回调" if not scan["exists"]
        else ""})
    return out


def a2a_states(env: dict | None = None,
               config_dir: Path | str | None = None) -> dict:
    """A2A/OAuth 面：delegate oauth 字段+env 存在性、本机 card
    security 一致性、push 账本计数。只读、不联网、不回显凭据值。"""
    e = dict(os.environ) if env is None else dict(env)
    cdir = Path(config_dir) if config_dir else None
    return {
        "delegates": _delegate_oauth_rows(e, cdir),
        "own_card": _own_card_state(e),
        "push_ledger": _push_ledger_state(e, env_injected=env is not None),
        "push_hints_enabled": _truthy(e, "AGENT_STACK_A2A_PUSH_HINTS"),
    }


def _trigger_ledger_state(env: dict, *, env_injected: bool) -> dict:
    """受理账本计数（第三十四批，有界扫描，坏行计数不冒充）。

    路径口径同 trigger_ledger.ledger_path，但读注入 env 而非
    os.environ——doctor 注入 env 时不许偷读真账本；注入 env
    又没给 home 且未点名路径时计数写 null，不猜路径。
    env=off 是显式关闭：disabled 明示、计数 null，不写 0
    冒充没 dispatch 过。
    """
    from agent_stack.gateways.external import trigger_ledger as TLEDGER
    raw = _raw(env, TLEDGER.LEDGER_ENV)
    if raw.lower() in ("off", "none", "disabled"):
        summary = TLEDGER.ledger_summary(env=env)
        summary["note"] = "AGENT_STACK_TRIGGER_LEDGER=off，账本已关闭"
        return summary
    if raw:
        return TLEDGER.ledger_summary(path=Path(raw).expanduser())
    home = _raw(env, "AGENT_STACK_HOME") or _raw(env, "HOME")
    if not home and not env_injected:
        home = str(Path.home())
    if not home:
        return {"disabled": False, "path": None, "exists": None,
                "count": None, "bad_rows": None, "total_lines": None,
                "truncated": None, "segments": None,
                "archive_segments": None, "by_outcome": None,
                "by_entry_outcome": None, "entry_count": None,
                "dispatch_count": None,
                "by_reason_code": None, "by_trigger": None,
                "by_trigger_truncated": None, "recent": None,
                "latest_at": None, "error": None,
                "note": "注入 env 未给 HOME/AGENT_STACK_HOME，"
                        "账本路径无从定位，计数 null",
                "source": "trigger-dispatch-events.jsonl 受理账本"}
    summary = TLEDGER.ledger_summary(
        path=Path(home) / "life" / "trigger-dispatch-events.jsonl")
    summary["note"] = ("扫描尾部有界，truncated 时计数只覆盖窗口"
                       if summary.get("truncated")
                       else "从未 dispatch" if summary.get("exists")
                       is False else "")
    return summary


def _trigger_platform_fields(cfg, scheme: str, TR) -> dict:
    github_webhook = cfg.kind == TR.WEBHOOK and scheme == "github"
    slack = scheme == "slack"
    return {
        "slack_events": list(cfg.slack_events) if slack else None,
        "slack_events_disabled": [ev for ev in TR.SLACK_EVENT_TYPES
                                  if ev not in cfg.slack_events]
        if slack else None,
        "slack_slash_commands": list(cfg.slack_slash_commands)
        if slack else None,
        # slash 默认关：空白名单 = 未开启，明示不靠缺席猜；
        # 非 slack 源写 null（该面不适用，声明非空配置期已拒）。
        "slack_slash_enabled": bool(cfg.slack_slash_commands)
        if slack else None,
        # linear/github 事件开关同构：开启集、未开启集、默认关
        # 集合三列，默认关类型没开是明示事实不是缺席。不适用
        # 的源写 null（github 只认 webhook+github，github_issue
        # kind 声明非默认值配置期已拒）。
        "linear_events": list(cfg.linear_events)
        if scheme == "linear" else None,
        "linear_events_disabled": [
            ev for ev in TR.LINEAR_EVENT_TYPES
            if ev not in cfg.linear_events]
        if scheme == "linear" else None,
        "linear_default_off_events": [
            ev for ev in TR.LINEAR_EVENT_TYPES
            if ev not in TR.LINEAR_DEFAULT_EVENTS]
        if scheme == "linear" else None,
        "github_events": list(cfg.github_events)
        if github_webhook else None,
        "github_events_disabled": [
            ev for ev in TR.GITHUB_EVENT_TYPES
            if ev not in cfg.github_events]
        if github_webhook else None,
        "github_default_off_events": [
            ev for ev in TR.GITHUB_EVENT_TYPES
            if ev not in TR.GITHUB_DEFAULT_EVENTS]
        if github_webhook else None,
        "actions": list(cfg.actions)
        if cfg.kind == TR.GITHUB_ISSUE else None,
        "labels": list(cfg.labels)
        if cfg.kind == TR.GITHUB_ISSUE else None,
    }


def _trigger_row(cfg, e: dict, TR, payload_shapes: dict) -> dict:
    scheme = cfg.signature_scheme
    http_kind = cfg.kind in (TR.WEBHOOK, TR.GITHUB_ISSUE)
    return {
        "name": cfg.name,
        "kind": cfg.kind,
        "signature_scheme": scheme,
        "signature_scheme_label": scheme or "generic",
        "signature_headers": list(TR.SIGNATURE_HEADERS[scheme])
        if http_kind else [],
        "signature_required": bool(cfg.secret_env or scheme),
        "payload_shape": payload_shapes.get(
            (cfg.kind, scheme), "unknown"),
        "secret": ({**_env_presence(e, cfg.secret_env),
                    "named_in_config": True}
                   if cfg.secret_env else None),
        **_trigger_platform_fields(cfg, scheme, TR),
        "issues": [],
    }


def _trigger_issue(row: dict, code: str, level: str, message: str,
                   remedy: str) -> None:
    row["issues"].append({"code": code, "level": level,
                          "message": message, "remedy": remedy})


def _trigger_signature_checks(cfg, row: dict, scheme: str,
                              http_kind: bool, TR) -> None:
    if cfg.secret_env and not row["secret"]["set"]:
        _trigger_issue(row, "secret_env_missing", "warn",
                       f"触发源 {cfg.name} secret_env 点名的环境变量 "
                       f"{cfg.secret_env} 未设置（验签 fail-closed，"
                       "事件进来必被拒）",
                       "设置该环境变量（值与平台后台 secret 一致），"
                       "或撤 secret_env/signature_scheme 声明")
    if http_kind and not cfg.secret_env and not scheme:
        _trigger_issue(row, "unsigned_http_trigger", "warn",
                       f"触发源 {cfg.name} 是 {cfg.kind} 但未配 "
                       "secret_env/signature_scheme，不验签：知道地址"
                       "的人都能投事件建 topic",
                       "配 secret_env（平台源再声明 signature_scheme）；"
                       "确属回环内自用则确认 gateway 只绑回环")
    if not http_kind and cfg.secret_env:
        _trigger_issue(row, "secret_env_ignored", "warn",
                       f"触发源 {cfg.name} kind={cfg.kind} 不走 HTTP "
                       "签名，secret_env 声明不会生效（拒绝假装生效）",
                       "撤 secret_env，或改 kind 为 webhook/github_issue")
    if cfg.kind == TR.GITHUB_ISSUE and not scheme \
            and cfg.secret_env:
        _trigger_issue(row, "github_issue_generic_signature", "info",
                       f"触发源 {cfg.name} github_issue 走通用 HMAC"
                       "（认 sha256= 与裸 hex）；声明 "
                       "signature_scheme=github 可收紧为 GitHub 头形状",
                       "确认通用口径是有意的，或补 scheme 声明")
    if scheme == "slack" and "message" in cfg.slack_events:
        _trigger_issue(row, "slack_message_enabled", "info",
                       f"触发源 {cfg.name} slack_events 含 message："
                       "频道每条真人消息都会建 topic（bot/编辑类已过滤）",
                       "只想 @ 才受理时设 slack_events=[\"app_mention\"]")
    if scheme == "slack" and cfg.slack_slash_commands:
        _trigger_issue(row, "slack_slash_enabled", "info",
                       f"触发源 {cfg.name} slack slash 白名单已开启 "
                       f"{list(cfg.slack_slash_commands)}：白名单命令"
                       "每次调用建 topic（ephemeral 应答，"
                       "response_url 不回发）",
                       "确认白名单只含指到本端点的命令；"
                       "全关撤 slack_slash_commands")


def _trigger_platform_checks(cfg, row: dict, scheme: str, TR) -> None:
    if scheme == "linear":
        extra = [ev for ev in cfg.linear_events
                 if ev not in TR.LINEAR_DEFAULT_EVENTS]
        if extra:
            _trigger_issue(row, "linear_default_off_events_enabled", "info",
                           f"触发源 {cfg.name} linear_events 开启了"
                           f"默认关类型 {extra}：comment 每条新建评论"
                           "建 topic、project/cycle/document 变更"
                           "建 topic（cycle 只受理新建与已完成、"
                           "document 只受理新建），噪音高于 issue",
                           "确认是部署有意开启；收紧改 linear_events"
                           "（默认只 issue）")
    if cfg.kind == TR.WEBHOOK and scheme == "github":
        extra = [ev for ev in cfg.github_events
                 if ev not in TR.GITHUB_DEFAULT_EVENTS]
        if extra:
            _trigger_issue(row, "github_default_off_events_enabled", "info",
                           f"触发源 {cfg.name} github_events 开启了"
                           f"默认关类型 {extra}：这类事件配置开启才"
                           "受理（workflow_run 只受理 completed+"
                           "失败结论，CI 变红建 topic），事件频次高"
                           "时 topic 量随之涨",
                           "确认是部署有意开启；收紧改 github_events"
                           "（默认 issues/pull_request/push）")
    if cfg.kind == TR.SCHEDULE:
        row["interval_minutes"] = cfg.interval_minutes
        row["cron_set"] = bool(cfg.cron.strip())
        if cfg.interval_minutes <= 0 and not cfg.cron.strip():
            _trigger_issue(row, "schedule_no_slot", "warn",
                           f"触发源 {cfg.name} schedule 未配 "
                           "interval_minutes/cron，泵永不派发",
                           "配 interval_minutes 或五字段 cron")
        elif cfg.interval_minutes > 0 and cfg.cron.strip():
            _trigger_issue(row, "schedule_interval_and_cron", "info",
                           f"触发源 {cfg.name} interval 与 cron 都配了，"
                           "泵按 interval 优先、cron 不生效",
                           "确认是有意的，或撤其一")
    if cfg.kind == TR.FILE_DROP:
        directory = Path(cfg.directory).expanduser()
        row["directory"] = str(directory)
        row["directory_exists"] = directory.is_dir()
        if not row["directory_exists"]:
            _trigger_issue(row, "file_drop_directory_missing", "info",
                           f"触发源 {cfg.name} 投递目录 {directory} "
                           "不存在，扫描恒为空（部署层未建目录不是错误）",
                           "确认路径，或建目录后投递")


def _trigger_apply_checks(cfg, row: dict, scheme: str, http_kind: bool,
                          TR) -> None:
    _trigger_signature_checks(cfg, row, scheme, http_kind, TR)
    _trigger_platform_checks(cfg, row, scheme, TR)


def trigger_states(env: dict | None = None,
                   config_dir: Path | str | None = None) -> dict:
    """triggers 面：逐 enabled 源的签名/事件开关/平台形状一致性。

    真调 load_triggers 校验（配置期口径与生产一致：scheme 与
    kind 对不上、事件开关非法、非对应平台源声明事件开关/slash
    白名单等坏配置在此报 error，config 面已报的不重复造警告）。
    新增事件类型默认关明示：linear/github 行列开启集、未开启
    集与默认关集合，slack 行列 slash 白名单与开启标记；开启
    默认关类型记 info 噪音提示，不进 warnings。secret 只报
    env 名与设置与否，值永不回显。doctor 不联网：平台侧
    webhook 是否真指向本机、secret 是否与平台后台一致，无从
    核，行内明示。
    """
    from agent_stack.gateways.external import triggers as TR
    e = dict(os.environ) if env is None else dict(env)
    cdir = Path(config_dir) if config_dir else None
    path = _config_path(e, "AGENT_STACK_TRIGGERS_CONFIG",
                        "triggers.json", cdir)
    out: dict = {"config_path": str(path), "config_exists": path.exists(),
                 "sources": None, "error": None,
                 # 受理账本计数与配置无关：配置不存在/坏掉时
                 # 历史流水照常报，不因当前配置状态被藏起来。
                 "ledger": _trigger_ledger_state(
                     e, env_injected=env is not None),
                 "note": "只列 enabled 源（load_triggers 口径）；"
                         "平台侧投递地址与 secret 是否与后台一致"
                         "不联网核"}
    if not path.exists():
        out["sources"] = []
        return out
    try:
        configs = TR.load_triggers(path)
    except Exception as exc:  # noqa: swallow（坏配置是报告内容；config 面已报 error，此处不重复造警告）
        out["error"] = str(exc)
        return out
    payload_shapes = {
        ("webhook", "slack"): "slack_events_api",
        ("webhook", "linear"): "linear_issue",
        ("webhook", "github"): "github_webhook",
        ("webhook", ""): "generic",
        ("github_issue", "github"): "github_issue",
        ("github_issue", ""): "github_issue",
        ("schedule", ""): "schedule",
        ("file_drop", ""): "file_drop",
    }
    rows = []
    for cfg in configs:
        scheme = cfg.signature_scheme
        http_kind = cfg.kind in (TR.WEBHOOK, TR.GITHUB_ISSUE)
        row = _trigger_row(cfg, e, TR, payload_shapes)
        _trigger_apply_checks(cfg, row, scheme, http_kind, TR)
        rows.append(row)
    out["sources"] = rows
    return out



_DECISION_STATUSES = ("pending", "resolved", "cancelled", "expired")
# 审计账本词表（第四十二批）：写入方只有 human_actions 四动作
# 与 decision_gate 七个 gate 动作，result 为两边 _finish 的
# ok/already/error + gate_expire_rotation 的 expired +
# gate_orca_pushback 收据的 pushed/failed/unsupported
# （skipped 非 Orca 来源不落账，不在词表）。词表外值计
# unknown 并列原值明示，不静默并入已知类。
AUDIT_ACTIONS = ("resolve", "snooze", "retry", "recover",
                 "gate_create", "gate_message", "gate_resolve",
                 "gate_cancel", "gate_escalate",
                 "gate_expire_rotation", "gate_orca_pushback")
AUDIT_RESULTS = ("ok", "already", "error", "expired",
                 "pushed", "failed", "unsupported")
_AUDIT_UNKNOWN_CAP = 20  # 词表外原值清单封顶，超了明说截断
AUDIT_WHO_TARGET_CAP = 20  # who/target 分布清单封顶（第四十四批）


def _audit_label(value, limit: int) -> str:
    """who/target 分布标签：脱敏截断后的展示形（共用口径）。

    缺失/空字符串写 <missing> 不编造身份；非字符串写 JSON
    形状明示坏账；字符串过 obslog.redact 密钥打码再截断
    （who 60/target 120，同控制台最近行口径）。计数按展示
    形聚合：仅截断后同前缀的长值会并入同一标签，distinct
    数的是展示形个数，不是原文个数——明说不冒充。
    """
    from agent_stack.ports.obslog import redact
    if value is None or (isinstance(value, str)
                         and not value.strip()):
        return "<missing>"
    shown = value if isinstance(value, str) else \
        json.dumps(value, ensure_ascii=False)
    return redact(shown)[:limit]


def audit_who_target_counts(rows) -> dict:
    """审计 who/target 分布（第四十四批，doctor/控制台共用）。

    rows 是窗口内 valid 审计行（dict 迭代）。who/target 是
    自由文本无词表：按 _audit_label 脱敏截断形计数，清单
    按计数降序、标签升序封顶 AUDIT_WHO_TARGET_CAP，
    *_truncated 明说封顶、*_other_count 是封顶外合计数、
    *_distinct 是窗口内展示形真数——封顶清单 + other 之和
    = 窗口 valid 行数，不把抽样说全量。空 rows 给空清单
    与真零（数过为零）；读不出来由调用方写 null，不在此
    冒充。
    """
    rows = list(rows)
    out: dict = {}
    for field, limit in (("who", 60), ("target", 120)):
        counts: dict[str, int] = {}
        for row in rows:
            label = _audit_label(row.get(field), limit)
            counts[label] = counts.get(label, 0) + 1
        items = sorted(counts.items(),
                       key=lambda kv: (-kv[1], kv[0]))
        out[f"{field}_counts"] = \
            dict(items[:AUDIT_WHO_TARGET_CAP])
        out[f"{field}_distinct"] = len(counts)
        out[f"{field}_truncated"] = \
            len(items) > AUDIT_WHO_TARGET_CAP
        out[f"{field}_other_count"] = \
            sum(v for _, v in items[AUDIT_WHO_TARGET_CAP:])
    return out


def _life_dir(env: dict, *, env_injected: bool) -> Path | None:
    """life 目录定位：AGENT_STACK_LIFE_DIR > AGENT_STACK_HOME/
    life > HOME/life（同 runtime.paths.life_dir 与 decision_gate/
    human_actions 的落点口径），但读注入 env 而非 os.environ
    ——doctor 注入 env 时不许偷读真账本；注入 env 又没给
    上述任一时返回 None，计数写 null 不猜路径。"""
    life_raw = _raw(env, "AGENT_STACK_LIFE_DIR")
    if life_raw:
        return Path(life_raw).expanduser()
    home = _raw(env, "AGENT_STACK_HOME") or _raw(env, "HOME")
    if not home and not env_injected:
        home = str(Path.home())
    if not home:
        return None
    return Path(home).expanduser() / "life"


def _decision_ledger_state(env: dict, *, env_injected: bool) -> dict:
    """decision gate 账本计数（第三十九批，全保留段扫描）。

    路径口径同 decision_gate._gates_path（life 目录下
    decision-gates.jsonl），但读注入 env 而非 os.environ——
    doctor 注入 env 时不许偷读真账本；注入 env 又没给
    AGENT_STACK_LIFE_DIR/AGENT_STACK_HOME/HOME 时计数写
    null，不猜路径。不走 decision_gate.list_gates：它持锁
    读会落 .lock 文件（doctor 只读不落文件）且轮转配置读
    os.environ 与注入 env 对不上；此处用 ledger_rotation
    共用跨段读面无锁快照（段写是原子 replace，轮转改名
    交错时读不出来明说 error，不拿部分冒充全量）。

    状态账本口径：同 gate_id 最新段胜出（expired 墓碑胜出、
    原 pending 不复活），gate_counts 是去重后最新状态计数；
    total/valid/bad 是保留段原始行数（valid = 可解析且带
    gate_id 的行，坏 JSON/非对象/缺 gate_id 计 bad 不静默
    跳过），superseded_rows = 被更新段同 id 行覆盖的旧行数。
    status 缺失按 decision_gate.from_dict 口径算 pending；
    词表外 status 计 unknown 明示（这类 gate 既不阻塞也
    不在 pending 清单，须人看）。pending 可能在任一保留段，
    故全段扫描、truncated 恒 False（scan_window null）。
    """
    from agent_stack.gateways.external import ledger_rotation as ROT
    life = _life_dir(env, env_injected=env_injected)
    if life is None:
        return {"path": None, "exists": None, "total_lines": None,
                "valid_rows": None, "bad_rows": None,
                "truncated": None, "segments": None,
                "archive_segments": None, "gate_count": None,
                "gate_counts": None, "pending_count": None,
                "expired_count": None, "superseded_rows": None,
                "error": None,
                "note": "注入 env 未给 AGENT_STACK_LIFE_DIR/"
                        "AGENT_STACK_HOME/HOME，账本路径无从"
                        "定位，计数 null"}
    path = life / "decision-gates.jsonl"
    out: dict = {"path": str(path), "error": None}
    try:
        scan = ROT.read_ledger_lines(path)
    except OSError as exc:  # noqa: swallow（账本读不出来是报告内容，不冒充空账本）
        out.update({"exists": None, "total_lines": None,
                    "valid_rows": None, "bad_rows": None,
                    "truncated": None, "segments": None,
                    "archive_segments": None, "gate_count": None,
                    "gate_counts": None, "pending_count": None,
                    "expired_count": None, "superseded_rows": None,
                    "error": str(exc)})
        return out
    latest: dict[str, dict] = {}
    valid = 0
    for line in scan["lines"]:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:  # noqa: swallow（坏行计数明示，不因一行丢整账）
            continue
        if not isinstance(row, dict) or not row.get("gate_id"):
            continue
        valid += 1
        latest[str(row["gate_id"])] = row
    counts = {status: 0 for status in (*_DECISION_STATUSES, "unknown")}
    for row in latest.values():
        status = str(row.get("status") or "pending")
        counts[status if status in counts else "unknown"] += 1
    out.update({
        "exists": scan["exists"],
        "total_lines": len(scan["lines"]), "valid_rows": valid,
        "bad_rows": len(scan["lines"]) - valid, "truncated": False,
        "segments": scan["segments"],
        "archive_segments": scan["archive_segments"],
        "gate_count": len(latest), "gate_counts": counts,
        "pending_count": counts["pending"],
        "expired_count": counts["expired"],
        "superseded_rows": valid - len(latest),
        "note": "全保留段扫描，同 gate 最新段胜出；"
                "pending 在归档段照常计数"
        if scan["exists"] else "从未建过 gate"})
    return out


def _audit_ledger_state(env: dict, *, env_injected: bool) -> dict:
    """human-actions 审计账本计数（第四十一批，尾部窗口扫描）。

    路径口径同 human_actions.audit_path（life 目录下
    human-actions.jsonl），但读注入 env 而非 os.environ——
    doctor 注入 env 时不许偷读真账本；注入 env 又没给
    AGENT_STACK_LIFE_DIR/AGENT_STACK_HOME/HOME 时计数写
    null，不猜路径。不走 human_actions.read_audit_rows：
    它读不出返回空表、坏行静默跳过（幂等判定口径），doctor
    要坏行计数与读不出明说；此处用 ledger_rotation 共用
    跨段读面无锁快照（段写是原子 replace，轮转改名交错时
    读不出来明说 error，不拿部分冒充全量）。

    只追加账口径同 trigger/push：total_lines 是保留段内
    总行数，valid/bad 是尾部 LEDGER_SCAN_WINDOW 窗口内
    真数（valid = 可解析的 JSON 对象行，坏 JSON/非对象计
    bad 不静默跳过），truncated 明说窗口外还有。审计历史
    超保留窗口即被轮转清理，total 不是历史全量。

    action/result 分布（第四十二批）同窗口口径：只数窗口内
    valid 行，action_counts/result_counts 按 AUDIT_ACTIONS/
    AUDIT_RESULTS 词表补零（零是数过为零），另加 unknown
    桶；词表外原值在 unknown_actions/unknown_results 列出
    计数（缺失/非字符串写 <missing>/JSON 形状，清单封顶
    _AUDIT_UNKNOWN_CAP、超了 unknown_*_truncated 明说，
    unknown 总数仍是窗口真数）。action_result_counts 是
    非零交叉分布。坏行不进分布（已计 bad_rows）；分布三数
    之和 = valid_rows。路径无从定位/读不出来分布写 null，
    不写零分布冒充没发生过动作。who/target 分布（第四十四
    批）同窗口同 valid 行，口径见 audit_who_target_counts
    （脱敏截断、封顶明说、other/distinct 真数），控制台
    审计面共用同一函数不漂移。
    """
    from agent_stack.gateways.external import ledger_rotation as ROT
    life = _life_dir(env, env_injected=env_injected)
    if life is None:
        return {"path": None, "exists": None, "total_lines": None,
                "valid_rows": None, "bad_rows": None,
                "truncated": None, "segments": None,
                "archive_segments": None, "error": None,
                "action_counts": None, "result_counts": None,
                "action_result_counts": None,
                "unknown_actions": None, "unknown_results": None,
                "unknown_actions_truncated": None,
                "unknown_results_truncated": None,
                "who_counts": None, "who_distinct": None,
                "who_truncated": None, "who_other_count": None,
                "target_counts": None, "target_distinct": None,
                "target_truncated": None,
                "target_other_count": None,
                "note": "注入 env 未给 AGENT_STACK_LIFE_DIR/"
                        "AGENT_STACK_HOME/HOME，账本路径无从"
                        "定位，计数 null"}
    path = life / "human-actions.jsonl"
    out: dict = {"path": str(path), "error": None}
    try:
        scan = ROT.read_ledger_lines(path)
    except OSError as exc:  # noqa: swallow（账本读不出来是报告内容，不冒充空账本）
        out.update({"exists": None, "total_lines": None,
                    "valid_rows": None, "bad_rows": None,
                    "truncated": None, "segments": None,
                    "archive_segments": None, "error": str(exc),
                    "action_counts": None, "result_counts": None,
                    "action_result_counts": None,
                    "unknown_actions": None,
                    "unknown_results": None,
                    "unknown_actions_truncated": None,
                    "unknown_results_truncated": None,
                    "who_counts": None, "who_distinct": None,
                    "who_truncated": None,
                    "who_other_count": None,
                    "target_counts": None,
                    "target_distinct": None,
                    "target_truncated": None,
                    "target_other_count": None})
        return out
    window = scan["lines"][-LEDGER_SCAN_WINDOW:]
    valid = 0
    action_counts = {a: 0 for a in (*AUDIT_ACTIONS, "unknown")}
    result_counts = {r: 0 for r in (*AUDIT_RESULTS, "unknown")}
    cross: dict[str, dict[str, int]] = {}
    unknown_actions: dict[str, int] = {}
    unknown_results: dict[str, int] = {}
    valid_rows_list: list[dict] = []

    def _bucket(value, vocab, unknown: dict) -> str:
        if isinstance(value, str) and value in vocab:
            return value
        shown = "<missing>" if value is None else \
            value if isinstance(value, str) else \
            json.dumps(value, ensure_ascii=False)
        unknown[shown[:80]] = unknown.get(shown[:80], 0) + 1
        return "unknown"

    for line in window:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:  # noqa: swallow（坏行计数明示，不因一行丢整账）
            continue
        if isinstance(row, dict):
            valid += 1
            valid_rows_list.append(row)
            action = _bucket(row.get("action"), AUDIT_ACTIONS,
                             unknown_actions)
            result = _bucket(row.get("result"), AUDIT_RESULTS,
                             unknown_results)
            action_counts[action] += 1
            result_counts[result] += 1
            cross.setdefault(action, {})[result] = \
                cross.setdefault(action, {}).get(result, 0) + 1

    def _capped(unknown: dict) -> tuple[dict, bool]:
        items = sorted(unknown.items(),
                       key=lambda kv: (-kv[1], kv[0]))
        return (dict(items[:_AUDIT_UNKNOWN_CAP]),
                len(items) > _AUDIT_UNKNOWN_CAP)

    ua, ua_trunc = _capped(unknown_actions)
    ur, ur_trunc = _capped(unknown_results)
    out.update({
        "exists": scan["exists"],
        "total_lines": len(scan["lines"]), "valid_rows": valid,
        "bad_rows": len(window) - valid,
        "truncated": len(scan["lines"]) > LEDGER_SCAN_WINDOW,
        "segments": scan["segments"],
        "archive_segments": scan["archive_segments"],
        "action_counts": action_counts,
        "result_counts": result_counts,
        "action_result_counts": cross,
        "unknown_actions": ua, "unknown_results": ur,
        "unknown_actions_truncated": ua_trunc,
        "unknown_results_truncated": ur_trunc,
        **audit_who_target_counts(valid_rows_list),
        "note": "尾部窗口计数，保留段跨段读；超保留窗口的"
                "审计历史已被轮转清理"
        if scan["exists"] else "从未落过审计"})
    return out


def _rotation_block(env: dict, path: Path | None) -> dict:
    """轮转状态块：内置真值 + env 配置 + 段数（只 stat/列目录）。

    配置口径取 ledger_rotation.rotation_config（单一事实源）；
    path 为 None（无从定位）段数 null 不写 0，配置照常报。
    """
    from agent_stack.gateways.external import ledger_rotation as ROT
    state = ROT.rotation_state(path, env)
    return {"built_in_rotation": True,
            "enabled": state["enabled"],
            "max_lines": state["max_lines"],
            "max_bytes": state["max_bytes"],
            "keep_segments": state["keep_segments"],
            "config_error": state["error"] or None,
            "segments": state["segments"],
            "archive_segments": state["archive_segments"]}


def _ledger_archives(path: Path, env: dict) -> dict:
    """同目录归档探测：只 stat 不读取内容。

    内置轮转段（.<14位时间戳>.<6位微秒>[-序号]）与部署层
    手工归档（.1/.1.gz/.gz/.2026-12-22*）都认、分开计数；
    无关同名前缀文件不算。目录读不出来时计数 null 明示，
    不写 0 冒充从未轮转；轮转配置照常报。
    """
    out: dict = {**_rotation_block(env, path),
                 "archive_count": None, "archive_bytes": None,
                 "built_in_archive_count": None,
                 "manual_archive_count": None, "archives": None,
                 "note": "内置轮转写前归档、读面跨保留段计数；"
                         "手工归档只探测计数、不进读面"}
    if out["config_error"]:
        out["note"] += f"；轮转配置错误：{out['config_error']}"
    elif not out["enabled"]:
        out["note"] += "；轮转已被 env 关闭，只追加"
    try:
        siblings = list(path.parent.iterdir())
    except OSError as exc:  # noqa: swallow（目录读不出来是报告内容）
        out["note"] += f"；归档探测失败：{exc}"
        return out
    found = []
    total = 0
    unreadable = 0
    for sib in siblings:
        if sib.name == path.name or not sib.name.startswith(path.name):
            continue
        suffix = sib.name[len(path.name):]
        if not _ARCHIVE_SUFFIX.fullmatch(suffix):
            continue
        try:
            size = sib.stat().st_size
        except OSError:  # noqa: swallow（单个归档 stat 失败计数明示）
            unreadable += 1
            continue
        found.append({"name": sib.name, "size_bytes": size,
                      "built_in": bool(
                          _BUILTIN_ARCHIVE_SUFFIX.fullmatch(suffix))})
        total += size
    found.sort(key=lambda r: r["name"])
    built_in = sum(1 for r in found if r["built_in"])
    out.update({"archive_count": len(found), "archive_bytes": total,
                "built_in_archive_count": built_in,
                "manual_archive_count": len(found) - built_in,
                "archives": found})
    if unreadable:
        out["note"] += f"；{unreadable} 个归档 stat 失败未计入"
    return out


def _ledger_file_row(name: str, label: str, *, env: dict,
                     path: str | None,
                     disabled: bool, exists, total_lines,
                     valid_rows, bad_rows, truncated,
                     error, segments=None,
                     archive_segments=None,
                     scan_window=LEDGER_SCAN_WINDOW,
                     extra: dict | None = None) -> dict:
    """一本账的文件面：大小/行数/坏行/截断/轮转 + 阈值 issues。

    计数口径：total_lines 是保留段内非空行（跨段读，见
    ledger_rotation），valid/bad 默认是尾部 LEDGER_SCAN_WINDOW
    窗口内真数，truncated 明说窗口外还有；scan_window=None
    表示全保留段扫描（decision 状态账本，pending 可能在任一
    段），valid/bad 即全量真数。extra 是该账专属计数面
    （decision 的 gate 状态计数）原样并入行。读不到/路径无从
    定位/已关闭时大小与计数写 null，不写 0。坏行与读不出
    的 warn/error 已由第五/六面进 warnings，此处只记 info
    不重复造；大小/行数超警告阈是本面新增 warn——警告阈
    高于轮转阈，超阈即轮转未生效，文案按因明说。
    """
    row: dict = {
        "name": name, "label": label, "path": path,
        "disabled": disabled, "exists": exists,
        "size_bytes": None, "total_lines": total_lines,
        "valid_rows": valid_rows, "bad_rows": bad_rows,
        "scan_window": scan_window, "truncated": truncated,
        "segments": segments, "archive_segments": archive_segments,
        "error": error or None, "rotation": None, "issues": [],
        **(extra or {}),
    }

    def issue(code: str, level: str, message: str, remedy: str) -> None:
        row["issues"].append({"code": code, "level": level,
                              "message": message, "remedy": remedy})

    if disabled:
        issue("ledger_disabled", "info",
              f"{label}已关闭，不再落账（历史文件大小照常报）",
              "确认关闭是有意的；恢复删关闭 env")
    if path is None:
        row["rotation"] = {**_rotation_block(env, None),
                           "archive_count": None, "archive_bytes": None,
                           "built_in_archive_count": None,
                           "manual_archive_count": None,
                           "archives": None,
                           "note": "路径无从定位，未探测归档；"
                                   "内置轮转配置照常报"}
        return row
    target = Path(path)
    if exists is None and not error:
        # 关闭态汇总不报 exists；文件面按路径实探（只 stat）。
        exists = target.exists()
        row["exists"] = exists
    if exists:
        try:
            row["size_bytes"] = target.stat().st_size
        except FileNotFoundError:  # noqa: swallow（只有归档段、现役段还没写：现役大小真零）
            row["size_bytes"] = 0
        except OSError as exc:  # noqa: swallow（stat 失败大小写 null 明示）
            issue("ledger_stat_failed", "info",
                  f"{label} stat 失败，大小未知：{exc}",
                  f"查 {path} 权限/形状")
    elif exists is False:
        row["size_bytes"] = 0
    row["rotation"] = _ledger_archives(target, env)
    if row["segments"] is None:
        row["segments"] = row["rotation"]["segments"]
    if row["archive_segments"] is None:
        row["archive_segments"] = row["rotation"]["archive_segments"]
    if (bad_rows or 0) > 0:
        issue("ledger_bad_rows", "info",
              f"{label}窗口内坏行 {bad_rows}（warnings 面已报）",
              f"看 {path} 坏行处置")
    gate_counts = row.get("gate_counts") or {}
    if gate_counts.get("unknown"):
        issue("decision_gate_unknown_status", "info",
              f"{label}有 {gate_counts['unknown']} 个 gate 状态不在"
              " pending/resolved/cancelled/expired 词表内"
              "（既不阻塞也不在 pending 清单）",
              f"看 {path} 这些 gate 行处置")
    for field, label_zh in (("action_counts", "action"),
                            ("result_counts", "result")):
        counts = row.get(field) or {}
        if counts.get("unknown"):
            shown = row.get(f"unknown_{label_zh}s") or {}
            issue(f"audit_unknown_{label_zh}", "info",
                  f"{label}窗口内 {counts['unknown']} 行 {label_zh} "
                  f"不在词表内（原值 {shown}）",
                  f"看 {path} 这些行是新写入方还是坏账")
    if truncated:
        issue("ledger_scan_truncated", "info",
              f"{label}保留段总行数 {total_lines} 超扫描窗口 "
              f"{scan_window}，有效/坏行计数只覆盖尾部窗口",
              "窗口口径为设计；旧段由轮转保留策略清理，"
              "需要全量计数时调调用方 scan_limit")
    rot = row["rotation"]

    def _not_rotating_cause(dim: str, threshold: int,
                            warn_threshold: int) -> tuple[str, str]:
        """超警告阈的归因与 remedy：警告阈高于轮转阈，
        超阈只可能是轮转未生效，逐因明说不猜。"""
        if rot["config_error"]:
            return (f"轮转配置错误未生效（{rot['config_error']}）",
                    "修 AGENT_STACK_LEDGER_* env 后下次落账"
                    "自动轮转；急需瘦身可停写窗口内手工改名归档")
        if not rot["enabled"]:
            return ("轮转已被 AGENT_STACK_LEDGER_ROTATION 关闭、"
                    "只追加会继续涨",
                    "恢复轮转（删关闭 env）后下次落账自动归档；"
                    "或停写窗口内手工改名归档并确认可接受")
        if threshold == 0 or threshold >= warn_threshold:
            shown = "0（该维不触发）" if threshold == 0 \
                else f"{threshold}（不低于警告阈值）"
            return (f"轮转{dim}阈值 {shown}，轮转不会在警告前触发",
                    f"调小轮转{dim}阈值 env 到警告阈值以下，"
                    "或确认大账本可接受")
        return ("轮转阈值低于警告阈值却仍超阈，轮转可能失败"
                "（现役段符号链接/改名权限）或单行过大/手工塞入",
                "查现役段是否符号链接、目录写权限与落账返回的 "
                "rotation_error；急需瘦身可停写窗口内手工改名归档")

    if row["size_bytes"] is not None \
            and row["size_bytes"] >= LEDGER_WARN_BYTES:
        cause, remedy = _not_rotating_cause(
            "字节", rot["max_bytes"], LEDGER_WARN_BYTES)
        issue("ledger_size_over_threshold", "warn",
              f"{label}现役段大小 {row['size_bytes']} 字节 ≥ 警告"
              f"阈值 {LEDGER_WARN_BYTES} 字节（10 MiB），{cause}",
              remedy)
    if total_lines is not None and total_lines >= LEDGER_WARN_LINES:
        # 总行数是保留段合计：轮转正常时上限约
        # (keep+1)×max_lines，超警告阈同样按未生效归因，
        # 但保留段多/阈值大时合计可合法超阈，文案明说口径。
        if rot["enabled"] and not rot["config_error"] \
                and rot["max_lines"] \
                and (rot["keep_segments"] + 1) * rot["max_lines"] \
                >= LEDGER_WARN_LINES:
            cause = (f"保留 {rot['keep_segments']} 段 × "
                     f"{rot['max_lines']} 行的合计上限本就可超"
                     "警告阈值，轮转未必失效")
            remedy = ("确认保留段数/行数阈值与磁盘预算匹配；"
                      "想压总行数调小 "
                      "AGENT_STACK_LEDGER_KEEP_SEGMENTS 或 "
                      "_MAX_LINES")
        else:
            cause, remedy = _not_rotating_cause(
                "行数", rot["max_lines"], LEDGER_WARN_LINES)
        scan_desc = (f"扫描只覆盖尾部 {scan_window} 行窗口"
                     if scan_window else "全保留段扫描")
        issue("ledger_lines_over_threshold", "warn",
              f"{label}保留段总行数 {total_lines} ≥ 警告阈值 "
              f"{LEDGER_WARN_LINES} 行（{scan_desc}），{cause}",
              remedy)
    return row


def ledger_states(env: dict | None = None, *,
                  a2a: dict | None = None,
                  triggers: dict | None = None) -> dict:
    """账本文件面：trigger/push/decision/audit/denial 五本账大小/行数/轮转。

    复用 a2a_states/trigger_states 已算的账本汇总（snapshot
    传入时不重复扫描）；单独调用时自算。decision 行另带
    gate 状态计数（pending/expired 等，全保留段扫描、同
    gate 最新段胜出）；audit 行是 human-actions 审计账本
    （只追加，尾部窗口计数同 trigger/push）；denial 行是
    通信拒绝账本（第六十八批，与队列同根、尾部窗口计数，
    拒绝分类分布随行；注入 env 无队列根/家目录计数 null
    不偷读真队列）。只读：stat +
    同目录归档探测 + decision/audit 跨段读行计数，不建
    目录、不搬文件、不落 lock 文件。
    """
    e = dict(os.environ) if env is None else dict(env)
    env_injected = env is not None
    if a2a is None:
        a2a = a2a_states(e)
    if triggers is None:
        triggers = trigger_states(e)
    push = a2a.get("push_ledger") or {}
    tled = triggers.get("ledger") or {}
    # trigger 账本关闭时汇总 path=None；文件面仍要报历史文件
    # 大小，按默认口径定位（注入 env 无 home 则 null 不偷读）。
    tpath = tled.get("path")
    if tpath is None and tled.get("disabled"):
        home = _raw(e, "AGENT_STACK_HOME") or _raw(e, "HOME")
        if not home and not env_injected:
            home = str(Path.home())
        if home:
            tpath = str(Path(home) / "life"
                        / "trigger-dispatch-events.jsonl")
    rows = [
        _ledger_file_row(
            "trigger", "trigger 受理账本", env=e, path=tpath,
            disabled=bool(tled.get("disabled")),
            exists=tled.get("exists"),
            total_lines=tled.get("total_lines"),
            valid_rows=tled.get("count"),
            bad_rows=tled.get("bad_rows"),
            truncated=tled.get("truncated"),
            error=tled.get("error"),
            segments=tled.get("segments"),
            archive_segments=tled.get("archive_segments")),
        _ledger_file_row(
            "push", "A2A push 回调账本", env=e, path=push.get("path"),
            disabled=False, exists=push.get("exists"),
            total_lines=push.get("total_lines"),
            valid_rows=push.get("valid_rows"),
            bad_rows=push.get("bad_rows"),
            truncated=push.get("truncated"),
            error=push.get("error"),
            segments=push.get("segments"),
            archive_segments=push.get("archive_segments")),
    ]
    decision = _decision_ledger_state(e, env_injected=env_injected)
    rows.append(_ledger_file_row(
        "decision", "decision gate 账本", env=e,
        path=decision.get("path"), disabled=False,
        exists=decision.get("exists"),
        total_lines=decision.get("total_lines"),
        valid_rows=decision.get("valid_rows"),
        bad_rows=decision.get("bad_rows"),
        truncated=decision.get("truncated"),
        error=decision.get("error"),
        segments=decision.get("segments"),
        archive_segments=decision.get("archive_segments"),
        scan_window=None,
        extra={"gate_count": decision.get("gate_count"),
               "gate_counts": decision.get("gate_counts"),
               "pending_count": decision.get("pending_count"),
               "expired_count": decision.get("expired_count"),
               "superseded_rows": decision.get("superseded_rows"),
               "note": decision.get("note") or ""}))
    audit = _audit_ledger_state(e, env_injected=env_injected)
    rows.append(_ledger_file_row(
        "audit", "human-actions 审计账本", env=e,
        path=audit.get("path"), disabled=False,
        exists=audit.get("exists"),
        total_lines=audit.get("total_lines"),
        valid_rows=audit.get("valid_rows"),
        bad_rows=audit.get("bad_rows"),
        truncated=audit.get("truncated"),
        error=audit.get("error"),
        segments=audit.get("segments"),
        archive_segments=audit.get("archive_segments"),
        extra={"action_counts": audit.get("action_counts"),
               "result_counts": audit.get("result_counts"),
               "action_result_counts":
                   audit.get("action_result_counts"),
               "unknown_actions": audit.get("unknown_actions"),
               "unknown_results": audit.get("unknown_results"),
               "unknown_actions_truncated":
                   audit.get("unknown_actions_truncated"),
               "unknown_results_truncated":
                   audit.get("unknown_results_truncated"),
               "who_counts": audit.get("who_counts"),
               "who_distinct": audit.get("who_distinct"),
               "who_truncated": audit.get("who_truncated"),
               "who_other_count": audit.get("who_other_count"),
               "target_counts": audit.get("target_counts"),
               "target_distinct": audit.get("target_distinct"),
               "target_truncated": audit.get("target_truncated"),
               "target_other_count":
                   audit.get("target_other_count"),
               "note": audit.get("note") or ""}))
    from agent_stack.gateways.message import denial_ledger as DLEDGER
    denial = DLEDGER.denial_summary(
        env=e, scan_limit=LEDGER_SCAN_WINDOW)
    # 关闭时汇总 path=None；文件面仍要报历史文件大小，按
    # 队列根默认口径定位（注入 env 无队列根/家目录则 null）。
    dpath = denial.get("path")
    if dpath is None and denial.get("disabled"):
        qroot = _raw(e, "AGENT_STACK_QUEUE")
        home = _raw(e, "AGENT_STACK_HOME") or _raw(e, "HOME")
        if not home and not env_injected:
            home = str(Path.home())
        if qroot:
            dpath = str(Path(qroot) / DLEDGER.LEDGER_NAME)
        elif home:
            dpath = str(Path(home) / ".hermes" / "autonomous"
                        / "message_queue" / DLEDGER.LEDGER_NAME)
    rows.append(_ledger_file_row(
        "denial", "通信拒绝账本", env=e, path=dpath,
        disabled=bool(denial.get("disabled")),
        exists=denial.get("exists"),
        total_lines=denial.get("total_lines"),
        valid_rows=denial.get("count"),
        bad_rows=denial.get("bad_rows"),
        truncated=denial.get("truncated"),
        error=denial.get("error") or None,
        segments=denial.get("segments"),
        archive_segments=denial.get("archive_segments"),
        extra={"by_category": denial.get("by_category"),
               "directions": denial.get("directions"),
               "unconfigured": denial.get("unconfigured"),
               "latest_at": denial.get("latest_at"),
               "trend": denial.get("trend"),
               "note": ("拒绝账本已关闭，历史拒绝不落账"
                        if denial.get("disabled") else
                        "注入 env 未给队列根/家目录，计数 null"
                        if denial.get("unconfigured") else
                        "尾部窗口计数，保留段跨段读；落账失败/"
                        "关闭期间的拒绝不在账上，计数是下限")}))
    from agent_stack.gateways.external import ledger_rotation as ROT
    return {
        "ledgers": rows,
        "thresholds": {"warn_bytes": LEDGER_WARN_BYTES,
                       "warn_lines": LEDGER_WARN_LINES,
                       "scan_window": LEDGER_SCAN_WINDOW,
                       "rotation": ROT.rotation_config(e)},
        "note": "五本账共用内置轮转（trigger/push/audit/denial 写前、"
                "decision 创建时归档，保留段跨段读）；"
                "超警告阈说明轮转未生效，doctor 只读不搬文件",
    }


def _session_items_path(env: dict, *,
                        env_injected: bool) -> tuple[Path | None, str]:
    """session_items 库定位：AGENT_STACK_SESSION_ITEMS_DB >
    HOME/.agent-stack/session-items.db（同 session_history
    ._default_path 口径），但读注入 env 而非 os.environ——
    doctor 注入 env 时不许偷读真库；注入 env 又没给 DB 路径
    与 HOME 时返回 None，计数写 null 不猜路径。`~` 按注入
    HOME 展开（expanduser 会读真 HOME，注入时不能用）。"""
    home_raw = _raw(env, "HOME")
    if not home_raw and not env_injected:
        home_raw = str(Path.home())
    raw = _raw(env, "AGENT_STACK_SESSION_ITEMS_DB")
    if raw:
        if raw == "~" or raw.startswith("~/"):
            if not home_raw:
                return None, "env"
            return Path(home_raw) / raw[2:], "env"
        return Path(raw), "env"
    if not home_raw:
        return None, "default"
    return Path(home_raw) / ".agent-stack" / "session-items.db", \
        "default"


def _session_file_sizes(path, out: dict) -> dict:
    sizes: dict[str, int | None] = {}
    for key, suffix in (("size_bytes", ""), ("wal_bytes", "-wal"),
                        ("shm_bytes", "-shm"),
                        ("journal_bytes", "-journal")):
        try:
            sizes[key] = Path(str(path) + suffix).stat().st_size
        except FileNotFoundError:  # noqa: swallow（侧文件不存在是正常态，大小真零）
            sizes[key] = 0
        except OSError as exc:  # noqa: swallow（stat 失败大小写 null 明示）
            sizes[key] = None
            out["error"] = f"stat {path}{suffix} 失败：{exc}"
    return sizes


def _session_precheck(out: dict, path, sizes: dict, issue) -> bool:
    out.update(sizes)
    if all(sizes[k] is not None
           for k in ("size_bytes", "wal_bytes", "shm_bytes")):
        out["db_file_bytes"] = (sizes["size_bytes"] + sizes["wal_bytes"]
                                + sizes["shm_bytes"])
    out["exists"] = path.exists()
    if out["error"]:
        issue("session_items_unreadable", "error",
              f"session_items 库读不出来：{out['error']}"
              "（session 数/条数未知）",
              f"查 {path} 权限/形状")
        return True
    if not out["exists"]:
        if sizes["wal_bytes"] or sizes["shm_bytes"] \
                or sizes["journal_bytes"]:
            out["error"] = ("主库不存在但有 -wal/-shm/-journal "
                            "侧文件残留，计数未知")
            issue("session_items_unreadable", "error",
                  f"session_items 库读不出来：{out['error']}",
                  f"查 {path} 是否被误删/搬走，侧文件勿单独删")
            return True
        out.update({"sessions": 0, "total_items": 0,
                    "total_payload_bytes": 0,
                    "max_items_per_session": 0,
                    "max_payload_bytes_per_session": 0,
                    "sessions_over_default_max_items": 0,
                    "sessions_over_default_max_bytes": 0,
                    "bad_shape_rows": 0,
                    **{key: 0 for key in SESSION_COUNTER_KEYS},
                    "meta_table_exists": False,
                    "note": "库不存在（从未启用 session_items "
                            "或路径不对），计数真零"})
        return True
    if path.is_dir():
        out["error"] = "路径是目录不是 SQLite 库"
        out["size_bytes"] = None
        out["db_file_bytes"] = None
        issue("session_items_unreadable", "error",
              f"session_items 库读不出来：{out['error']}"
              "（session 数/条数未知）",
              f"查 {path} 形状，AGENT_STACK_SESSION_ITEMS_DB "
              "应指向 db 文件")
        return True
    wal, shm, journal = (sizes["wal_bytes"], sizes["shm_bytes"],
                         sizes["journal_bytes"])
    if journal:
        out["error"] = ("有非空 -journal 热日志，只读打开会"
                        "恢复/改写、immutable 会漏读，计数未知")
    elif wal and not Path(str(path) + "-shm").exists():
        out["error"] = ("有非空 -wal 但缺 -shm，只读打开会新建 "
                        "-shm、immutable 会漏读 WAL 数据，"
                        "计数未知")
    elif shm and not Path(str(path) + "-wal").exists():
        out["error"] = ("有 -shm 但缺 -wal，只读打开可能新建 "
                        "-wal，计数未知")
    if out["error"]:
        issue("session_items_unreadable", "error",
              f"session_items 库读不出来：{out['error']}",
              "先经正常 session 路径打开一次让 SQLite "
              "checkpoint/恢复，再跑 doctor；侧文件勿单独删")
        return True
    return False


def _session_db_query(path, read_mode: str, caps: dict) -> tuple[bool, dict]:
    header_wal = False
    try:
        with path.open("rb") as fh:
            header_wal = fh.read(20)[18:20] == b"\x02\x02"
    except OSError:  # noqa: swallow（头读不到后续 sqlite 打开会明说 error）
        pass
    uri = path.absolute().as_uri() + "?mode=ro" + (
        "&immutable=1" if read_mode == "immutable" else "")
    try:
        db = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA busy_timeout=1000")
            db.execute("BEGIN")
            cols = [str(r[1]) for r in db.execute(
                "PRAGMA table_info(session_items)").fetchall()]
            required = {"session_id", "seq", "payload", "sha256",
                        "created_at"}
            if not required.issubset(cols):
                raise sqlite3.DatabaseError(
                    "缺 session_items 表或列不全"
                    f"（现有列 {cols or '无'}）")
            total = db.execute(
                "SELECT COUNT(*), COUNT(DISTINCT session_id),"
                " COALESCE(SUM(LENGTH(CAST(payload AS BLOB))), 0),"
                " COALESCE(SUM(CASE WHEN"
                "  typeof(session_id) != 'text'"
                "  OR session_id = ''"
                "  OR typeof(seq) != 'integer'"
                "  OR typeof(payload) != 'text'"
                "  OR typeof(sha256) != 'text'"
                "  OR typeof(created_at) != 'text'"
                "  THEN 1 ELSE 0 END), 0),"
                " MIN(CASE WHEN typeof(created_at) = 'text'"
                "     THEN created_at END),"
                " MAX(CASE WHEN typeof(created_at) = 'text'"
                "     THEN created_at END)"
                " FROM session_items").fetchone()
            per = db.execute(
                "SELECT COALESCE(MAX(n), 0), COALESCE(MAX(b), 0),"
                " COALESCE(SUM(n > ?), 0),"
                " COALESCE(SUM(b > ?), 0) FROM ("
                " SELECT COUNT(*) AS n,"
                "  COALESCE(SUM(LENGTH(CAST(payload AS BLOB))), 0)"
                "   AS b FROM session_items GROUP BY session_id)",
                (caps["max_items"], caps["max_bytes"])).fetchone()
            meta_exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table'"
                " AND name='session_items_meta'").fetchone()
            meta = {}
            if meta_exists:
                meta = {str(k): v for k, v in db.execute(
                    "SELECT key, value FROM session_items_meta"
                ).fetchall()}
            pragmas = {}
            for name in ("journal_mode", "page_size", "page_count",
                         "freelist_count", "auto_vacuum"):
                row = db.execute(f"PRAGMA {name}").fetchone()
                pragmas[name] = row[0] if row else None
            db.execute("ROLLBACK")
        finally:
            db.close()
    except sqlite3.Error as exc:  # noqa: swallow（库读不出来是报告内容，不冒充空库）
        return False, {"error": str(exc)}
    return True, {"total": total, "per": per, "meta_exists": meta_exists,
                  "meta": meta, "pragmas": pragmas,
                  "header_wal": header_wal}


def _session_apply_meta(out: dict, path, meta: dict, meta_exists,
                        issue) -> None:
    out["meta_table_exists"] = bool(meta_exists)
    if not meta_exists:
        issue("session_items_counters_not_migrated", "info",
              "session_items 库无 meta 表（淘汰/裁剪计数未迁移），"
              "累计淘汰/裁剪数未知（不冒充 0）",
              "下次经正常 session 路径打开自动迁移建表，"
              "计数从迁移时点起算")
        return
    bad_counters = []
    for key in SESSION_COUNTER_KEYS:
        raw = meta.get(key)
        if isinstance(raw, int) and not isinstance(raw, bool) \
                and raw >= 0:
            out[key] = raw
        elif isinstance(raw, str) and raw.isdigit():
            out[key] = int(raw)
        else:
            bad_counters.append(key)
    since = meta.get("counters_since")
    out["counters_since"] = since if isinstance(since, str) \
        and since else None
    if bad_counters:
        issue("session_items_counter_bad_shape", "warn",
              "session_items meta 计数缺失/形状坏："
              + "、".join(bad_counters)
              + "（该计数写 null，不冒充 0）",
              f"看 {path} 的 session_items_meta 表处置，"
              "勿直接改库伪造计数")


def _session_cap_issues(out: dict, caps: dict, issue) -> None:
    over = []
    if out["sessions"] > caps["max_sessions"]:
        over.append(f"session 数 {out['sessions']} > 默认 "
                    f"{caps['max_sessions']}")
    if out["sessions_over_default_max_items"]:
        over.append(f"{out['sessions_over_default_max_items']} 个 "
                    f"session 条数 > 默认 {caps['max_items']}"
                    f"（最大 {out['max_items_per_session']} 条）")
    if out["sessions_over_default_max_bytes"]:
        over.append(f"{out['sessions_over_default_max_bytes']} 个 "
                    f"session payload > 默认 {caps['max_bytes']} "
                    f"字节（最大 "
                    f"{out['max_payload_bytes_per_session']} 字节）")
    if over:
        issue("session_items_over_default_caps", "warn",
              "session_items 超默认上限：" + "；".join(over)
              + "（per-driver opts 可覆盖/关闭，也可能是上限"
                "落地前存量，doctor 无从核实际值）",
              "确认驱动 opts 的 session_items_max_* 与预期一致；"
              "无覆盖时下次 add 会裁剪/淘汰")
        return
    near = []
    for label, value, cap in (
            ("session 数", out["sessions"], caps["max_sessions"]),
            ("单 session 最大条数",
             out["max_items_per_session"], caps["max_items"]),
            ("单 session 最大 payload",
             out["max_payload_bytes_per_session"],
             caps["max_bytes"])):
        if value >= cap * 0.9:
            near.append(f"{label} {value}/{cap}")
    if near:
        issue("session_items_near_default_caps", "info",
              "session_items 接近默认上限：" + "；".join(near)
              + "（per-driver opts 可覆盖/关闭）",
              "确认保留窗口预期；超限后 add 裁最旧/淘汰"
              "最久未更新 session")


def _session_pragma_issues(out: dict, issue) -> None:
    if out["auto_vacuum"] in (0, 1):
        issue("session_items_auto_vacuum_not_incremental", "info",
              f"session_items 存量库 auto_vacuum="
              f"{out['auto_vacuum']}（0=none/1=full），裁剪/淘汰"
              "删行后 incremental_vacuum 空转、文件只涨不缩",
              "停写窗口内跑 scripts/session-vacuum.py --yes "
              "显式迁移（先 dry-run 报告；默认备份+前后核对，"
              "系统不自动 VACUUM）")
    if (out["freelist_bytes"] or 0) >= LEDGER_WARN_BYTES:
        issue("session_items_freelist_large", "info",
              f"session_items 库空闲页 {out['freelist_bytes']} "
              f"字节（auto_vacuum={out['auto_vacuum']}，"
              "2=incremental 才自动回收）",
              "存量库停写窗口内跑 scripts/session-vacuum.py "
              "--yes 迁移启用增量回收")
    if (out["wal_bytes"] or 0) >= LEDGER_WARN_BYTES:
        issue("session_items_wal_large", "info",
              f"session_items 库 WAL {out['wal_bytes']} 字节未 "
              "checkpoint",
              "长连接未关/读事务未结束会挡 checkpoint，"
              "确认无僵尸进程")


def session_states(env: dict | None = None) -> dict:
    """session_items 库面（第四十三/四十四批）：大小/session 数/
    条数/上限 + meta 表累计淘汰/裁剪计数（无表未迁移写 null）。

    只读不落文件：不走 SessionItems 构造器（它建目录、建库、
    开 WAL、chmod）；直接 sqlite 只读打开。已 checkpoint
    （无非空 -wal/-journal）用 immutable=1 真只读——普通
    mode=ro 打开 WAL 模式库会新建 -wal/-shm；活跃 WAL
    （-wal/-shm 齐备）用 mode=ro 不新建文件（SQLite 可能
    更新 -shm 读标记，不改主库/WAL 内容）；非空 -wal 缺
    -shm（崩溃残留）时 mode=ro 会新建 -shm、immutable 会
    漏读 WAL 数据，两条路都违只读/真数，计数写 null 明说
    未知，大小照常报。

    上限口径：default_caps 是存储层默认（500 条/8 MiB/
    1000 session），per-driver opts 可覆盖或显式 None 关闭，
    doctor 无从核某个驱动的实际值；超默认上限只明说可能
    覆盖/opt-out/上限落地前存量，不冒充违规。不读 payload
    内容、不验 sha256（完整性由续跑读面逐条校验），
    bad_shape_rows 只数列类型形状不对的行（聚合 SQL，
    payload 不进 Python）。session 数是库内有行的 session
    数（空 session 无行不计数，同 SessionItems.stats 口径）。
    """
    e = dict(os.environ) if env is None else dict(env)
    env_injected = env is not None
    path, source = _session_items_path(e, env_injected=env_injected)
    caps = {"max_items": DEFAULT_MAX_ITEMS,
            "max_bytes": DEFAULT_MAX_BYTES,
            "max_sessions": DEFAULT_MAX_SESSIONS}
    out: dict = {
        "name": "session_items", "label": "session_items 库",
        "path": str(path) if path is not None else None,
        "path_source": source, "exists": None,
        "size_bytes": None, "wal_bytes": None, "shm_bytes": None,
        "journal_bytes": None, "db_file_bytes": None,
        "sessions": None, "total_items": None,
        "total_payload_bytes": None,
        "max_items_per_session": None,
        "max_payload_bytes_per_session": None,
        "sessions_over_default_max_items": None,
        "sessions_over_default_max_bytes": None,
        "bad_shape_rows": None,
        **{key: None for key in SESSION_COUNTER_KEYS},
        "counters_since": None, "meta_table_exists": None,
        "oldest_created_at": None, "latest_created_at": None,
        "journal_mode": None, "page_size": None,
        "page_count": None, "freelist_count": None,
        "freelist_bytes": None, "allocated_bytes": None,
        "auto_vacuum": None, "read_mode": None,
        "default_caps": caps,
        "caps_note": "默认上限口径；per-driver opts 可覆盖或"
                     "显式关闭，doctor 无从核实际值",
        "integrity_verified": False,
        "error": None, "issues": [], "note": "",
    }

    def issue(code: str, level: str, message: str, remedy: str) -> None:
        out["issues"].append({"code": code, "level": level,
                              "message": message, "remedy": remedy})

    if path is None:
        out["note"] = ("注入 env 未给 AGENT_STACK_SESSION_ITEMS_DB"
                       "/HOME，库路径无从定位，计数 null")
        issue("session_items_path_unknown", "info",
              "session_items 库路径无从定位，大小/session 数/"
              "条数未知",
              "给 AGENT_STACK_SESSION_ITEMS_DB 或 HOME")
        return out
    sizes = _session_file_sizes(path, out)
    if _session_precheck(out, path, sizes, issue):
        return out
    # 只按 -wal 是否真有字节决定打开方式：部分平台（macOS 实测）关闭最后
    # 一个连接后会留下 0 字节的 -wal/-shm 残留，拿 -shm 存在当"活跃 WAL"
    # 会误走 ro 并改写 -shm 读标记，破坏"只读字节不变"。wal 为 0 字节时
    # 没有帧可漏，immutable 直接读主库就是全量真数。
    out["read_mode"] = "ro" if sizes["wal_bytes"] else "immutable"
    ok, data = _session_db_query(path, out["read_mode"], caps)
    if not ok:
        out["error"] = data["error"]
        issue("session_items_unreadable", "error",
              f"session_items 库读不出来：{out['error']}"
              "（session 数/条数未知）",
              f"查 {path} 权限/形状/是否被独占锁定")
        return out
    total, per = data["total"], data["per"]
    pragmas = data["pragmas"]
    out.update({
        "total_items": int(total[0]), "sessions": int(total[1]),
        "total_payload_bytes": int(total[2]),
        "bad_shape_rows": int(total[3]),
        "oldest_created_at": total[4],
        "latest_created_at": total[5],
        "max_items_per_session": int(per[0]),
        "max_payload_bytes_per_session": int(per[1]),
        "sessions_over_default_max_items": int(per[2]),
        "sessions_over_default_max_bytes": int(per[3]),
        "journal_mode": ("wal" if data["header_wal"]
                         else pragmas["journal_mode"]),
        "page_size": pragmas["page_size"],
        "page_count": pragmas["page_count"],
        "freelist_count": pragmas["freelist_count"],
        "auto_vacuum": pragmas["auto_vacuum"],
        "note": "聚合计数真数；未读 payload 内容、未验 sha256"
                "（完整性由续跑读面逐条校验）",
    })
    _session_apply_meta(out, path, data["meta"], data["meta_exists"], issue)
    if isinstance(out["page_size"], int) \
            and isinstance(out["page_count"], int):
        out["allocated_bytes"] = out["page_size"] * out["page_count"]
    if isinstance(out["page_size"], int) \
            and isinstance(out["freelist_count"], int):
        out["freelist_bytes"] = out["page_size"] \
            * out["freelist_count"]
    if out["bad_shape_rows"]:
        issue("session_items_bad_shape_rows", "warn",
              f"session_items 库有 {out['bad_shape_rows']} 行列"
              "类型形状不对（续跑读到会明确失败）",
              f"看 {path} 这些行处置，勿直接改库伪造历史")
    _session_cap_issues(out, caps, issue)
    _session_pragma_issues(out, issue)
    return out

# ── 第九面：模型 gateway/magpie 配置一致性（第四十九批）────
# 只读互核 providers.json / agents.json / life.json / 密钥分区。
# 不 import gateways.model（冻结区且会读真实配置），路由语义按
# providers.Provider.endpoint 的公开口径在此复刻并由测试钉住；
# 不联网、不调 external_gateway.probe，preset 只作形状参照。
_GATEWAY_PRESETS = {
    "magpie": "http://127.0.0.1:3425/v1",
    "litellm": "http://127.0.0.1:4000/v1",
    "ollama": "http://127.0.0.1:11434/v1",
}
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PLAINTEXT_SECRET_FIELDS = {
    "api_key", "apikey", "key", "token", "access_token",
    "secret", "password", "authorization",
}
_PLAINTEXT_SECRET_HEADERS = {
    "authorization", "x-api-key", "api-key", "cookie",
}
_KNOWN_DRIVER_TYPES = {
    "cli", "hermes", "command", "http", "mailbox", "api", "orca",
    "scripted", "openai_agents", "agents_sdk", "shell",
}


def _gw_issue(issues: list[dict], code: str, level: str,
              message: str, remedy: str, scope: str = "") -> dict:
    issue = {"code": code, "level": level, "message": message,
             "remedy": remedy, "scope": scope}
    issues.append(issue)
    return issue


def _gateway_config_file(path: Path) -> dict:
    """读一份 JSON 配置：缺失/坏/重复键分开报，不冒充空配置。

    重复键用 object_pairs_hook 检出（json 默认后写覆盖先写，
    provider/driver 重名会被静默吞掉一份）；只记键名不记值。
    """
    out: dict = {"path": str(path), "exists": path.exists(),
                 "error": None, "data": None, "duplicate_keys": []}
    if not out["exists"]:
        return out
    duplicates: list[str] = []

    def _pairs(pairs):
        seen: set[str] = set()
        obj = {}
        for key, value in pairs:
            if key in seen and key not in duplicates:
                duplicates.append(str(key))
            seen.add(key)
            obj[key] = value
        return obj

    try:
        out["data"] = json.loads(path.read_text(encoding="utf-8"),
                                 object_pairs_hook=_pairs)
    except Exception as exc:  # noqa: swallow（坏配置是报告内容；只报异常类与解析位置，不回显内容）
        out["error"] = f"{type(exc).__name__}: {exc}"
    out["duplicate_keys"] = duplicates
    return out


def _expand_injected_path(raw: str, env: dict, *,
                          env_injected: bool) -> Path | None:
    """展开 ~：注入 env 时只认注入 HOME，不偷读真实 home。"""
    text = str(raw or "").strip()
    if not text:
        return None
    if text == "~" or text.startswith("~/"):
        home = _raw(env, "HOME") or _raw(env, "AGENT_STACK_HOME")
        if not home and not env_injected:
            home = str(Path.home())
        if not home:
            return None
        return Path(home) / text[2:] if text.startswith("~/") \
            else Path(home)
    return Path(text)


def _secret_file_state(path: Path | None) -> dict:
    """密钥文件只报键存在性；唯一保留值的是 GATEWAY_URL 端点。

    解析口径同 config._secret_from_files（空值=未设置、引号
    剥一层）；其余键的值读完即弃，永不进报告。
    """
    out: dict = {"path": str(path) if path else None,
                 "exists": None if path is None else path.exists(),
                 "error": None, "present": set(), "gateway_url": ""}
    if path is None or not out["exists"]:
        return out
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:  # noqa: swallow（密钥文件读不出=存在性未知，报类别不报内容）
        out["error"] = type(exc).__name__
        out["exists"] = None
        return out
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") \
                or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] \
                and value[0] in "\"'":
            value = value[1:-1]
        if key and value:
            out["present"].add(key)
            if key == "GATEWAY_URL" and not out["gateway_url"]:
                out["gateway_url"] = value
    return out


def _secret_presence(env: dict, name: str,
                     secret_files: list[tuple[str, dict]]) -> dict:
    """provider 密钥存在性：进程 env → private → stack.env。

    set 三态：True 已设置 / False 确认缺失 / None 有一处读不出
    无从确认（不冒充缺失）。只报来源类别，不报值。
    """
    if name and _raw(env, name):
        return {"set": True, "source": "process_env"}
    unknown = False
    for source, state in secret_files:
        if name and name in state["present"]:
            return {"set": True, "source": source}
        if state["exists"] is None or state["error"]:
            unknown = True
    if unknown:
        return {"set": None, "source": "unknown"}
    return {"set": False, "source": "none"}


def _endpoint_precheck(raw) -> tuple:
    state: dict = {"set": False, "valid": False, "scheme": None,
                   "host_kind": None, "loopback": None, "port": None,
                   "path_shape": None, "has_userinfo": False,
                   "has_query": False, "has_fragment": False}
    problems: list[tuple] = []
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return state, problems, None, None
    state["set"] = True
    if not isinstance(raw, str):
        problems.append(("endpoint_not_string", "error",
                         "endpoint 不是字符串",
                         "改成 http(s) URL 字符串"))
        return state, problems, None, None
    text = raw.strip()
    if any(ch.isspace() or ord(ch) < 32 for ch in text):
        problems.append(("endpoint_whitespace", "error",
                         "endpoint 含空白/控制字符",
                         "去掉空白，URL 里需要编码的字符做百分号编码"))
        return state, problems, None, None
    try:
        parts = urlsplit(text)
        parts.hostname
        parts.port
    except ValueError:  # noqa: swallow（非法 URL 形状是报告内容，不回显原文）
        problems.append(("endpoint_unparsable", "error",
                         "endpoint 不是可解析的 URL（主机/端口形状非法）",
                         "核对 scheme://host:port/path 形状"))
        return state, problems, None, None
    return state, problems, text, parts


def _endpoint_path_shape(path: str) -> str:
    segments = [s for s in path.split("/") if s]
    if not path:
        return "root"
    if segments[-2:] == ["chat", "completions"]:
        return "chat_completions"
    if path.endswith("/models"):
        return "models"
    if re.search(r"/v\d+$", path):
        return "versioned"
    return "other"


def _endpoint_classify_host(state: dict, host: str) -> None:
    host = host.lower()
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:  # noqa: swallow（非 IP 字面量按主机名分类）
        addr = None
    if host == "localhost" or host.endswith(".localhost") \
            or (addr is not None and addr.is_loopback):
        state["host_kind"] = "loopback"
        state["loopback"] = True
    elif addr is not None and (addr.is_private or addr.is_link_local):
        state["host_kind"] = "private"
        state["loopback"] = False
    elif addr is not None:
        state["host_kind"] = "public_ip"
        state["loopback"] = False
    else:
        state["host_kind"] = "hostname"
        state["loopback"] = False


def _endpoint_component_problems(state: dict, problems: list) -> None:
    if state["has_userinfo"]:
        problems.append(("endpoint_userinfo", "warn",
                         "endpoint URL 内嵌 userinfo 凭据",
                         "凭据移出 URL，改走 key_env/api_key_env"))
    if state["has_query"]:
        problems.append(("endpoint_query", "warn",
                         "endpoint 带 query（可能内嵌 token）",
                         "去掉 query，凭据改走环境变量"))
    if state["has_fragment"]:
        problems.append(("endpoint_fragment", "warn",
                         "endpoint 带 fragment（请求时不会发送，"
                         "多半是复制粘贴残留）",
                         "去掉 # 后面的部分"))


def _endpoint_kind_problems(state: dict, kind: str,
                            problems: list) -> None:
    if kind == "provider_base" and state["path_shape"] in (
            "chat_completions", "models"):
        problems.append(("provider_base_is_full_endpoint", "error",
                         "provider base_url 写成了完整请求路径："
                         "网关会再拼 chat 补全与 models 路径",
                         "base_url 只写到版本段（如 /v1）"))
    if kind == "agent_openai" \
            and state["path_shape"] != "chat_completions":
        problems.append(("agent_endpoint_not_chat_completions",
                         "warn",
                         "openai mode 驱动 endpoint 不是完整 "
                         "chat 补全请求 URL（驱动不拼接供应商"
                         "路径，会 POST 到所写地址）",
                         "endpoint 写全版本段后的 chat 补全路径"))


def _endpoint_state(raw, *, kind: str) -> tuple[dict, tuple | None,
                                                list[tuple]]:
    """endpoint 形状校验：只报摘要，原文永不进报告。

    kind: provider_base（拼 /chat/completions 与 /models）/
    agent_openai（完整请求 URL）/ agent_envelope / life。
    返回 (公开摘要, 内部规范化键, [(code, level, message,
    remedy), ...])；规范化键只供内部比对，不进 snapshot。
    """
    state, problems, text, parts = _endpoint_precheck(raw)
    if parts is None:
        return state, None, problems
    host = parts.hostname
    port = parts.port
    scheme = parts.scheme.lower()
    state["scheme"] = scheme or None
    state["has_userinfo"] = bool(parts.username or parts.password)
    state["has_query"] = bool(parts.query)
    state["has_fragment"] = bool(parts.fragment)
    path = parts.path.rstrip("/")
    state["path_shape"] = _endpoint_path_shape(path)
    if scheme not in ("http", "https"):
        problems.append(("endpoint_scheme", "error",
                         f"endpoint scheme 是 {scheme or '缺失'}，"
                         "不是 http/https",
                         "模型 endpoint 只认 http/https"))
    if not host:
        problems.append(("endpoint_no_host", "error",
                         "endpoint 缺主机名",
                         "补全 scheme://host:port/path"))
    else:
        _endpoint_classify_host(state, host)
    state["port"] = port
    _endpoint_component_problems(state, problems)
    _endpoint_kind_problems(state, kind, problems)
    state["valid"] = not any(level == "error"
                             for _c, level, _m, _r in problems) \
        and not state["has_userinfo"] and not state["has_query"] \
        and not state["has_fragment"]
    if not host or scheme not in ("http", "https"):
        return state, None, problems
    effective_port = port or (443 if scheme == "https" else 80)
    return state, (scheme, host, effective_port, path), problems

def _endpoint_base_key(key: tuple | None) -> tuple | None:
    """agent 完整 URL → provider base 键（剥 chat 补全后缀）。"""
    if key is None:
        return None
    scheme, host, port, path = key
    segments = [s for s in path.split("/") if s]
    if segments[-2:] == ["chat", "completions"]:
        path = "/" + "/".join(segments[:-2]) if len(segments) > 2 \
            else ""
    return scheme, host, port, path


def _plaintext_secret_fields(spec: dict) -> list[str]:
    """配置里明文凭据字段名（只报字段名，值永不回显）。"""
    found = []
    for key, value in spec.items():
        name = str(key).strip().lower()
        if name in _PLAINTEXT_SECRET_FIELDS \
                and isinstance(value, (str, int, float)) \
                and str(value).strip():
            found.append(str(key))
    headers = spec.get("headers")
    if isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).strip().lower() \
                    in _PLAINTEXT_SECRET_HEADERS \
                    and isinstance(value, str) and value.strip():
                found.append(f"headers.{key}")
    return found


def _key_file_state(spec: dict, env: dict, config_dir: Path, *,
                    env_injected: bool,
                    issues: list[dict], scope: str) -> dict:
    """key_file 凭据存在性：文件/JSON/字段三段，只报设置与否。

    运行时口径（providers.Provider.key）：key_file.path 在场
    时只读它、忽略 key_env——两者同声明时明说遮蔽关系。
    """
    raw = spec.get("key_file")
    out: dict = {"declared": bool(raw), "shape_valid": None,
                 "path_set": False, "exists": None, "field": None,
                 "field_set": None, "error": None}
    if not raw:
        return out
    if not isinstance(raw, dict):
        out["shape_valid"] = False
        _gw_issue(issues, "key_file_shape", "warn",
                  f"provider {scope} key_file 不是对象",
                  "key_file 写成 {path, field} 对象", scope)
        return out
    out["shape_valid"] = True
    field = raw.get("field") or "access_token"
    out["field"] = str(field) if isinstance(field, str) else None
    if not isinstance(field, str) or not field.strip():
        out["shape_valid"] = False
        _gw_issue(issues, "key_file_field_shape", "warn",
                  f"provider {scope} key_file.field 不是非空字符串",
                  "field 写 token 所在的 JSON 字段名", scope)
    path_raw = raw.get("path")
    out["path_set"] = isinstance(path_raw, str) \
        and bool(path_raw.strip())
    if not out["path_set"]:
        out["shape_valid"] = False
        _gw_issue(issues, "key_file_path_missing", "warn",
                  f"provider {scope} key_file 缺 path",
                  "补 token 文件路径，或撤 key_file 改 key_env",
                  scope)
        return out
    path = _expand_injected_path(path_raw, env,
                                 env_injected=env_injected)
    if path is None:
        out["error"] = "path_unresolvable"
        _gw_issue(issues, "key_file_path_unresolvable", "info",
                  f"provider {scope} key_file 路径含 ~ 但注入 env "
                  "未给 HOME，存在性未知",
                  "注入 HOME 或写绝对路径", scope)
        return out
    if not path.is_absolute():
        path = config_dir / path
    out["exists"] = path.exists()
    if not out["exists"]:
        _gw_issue(issues, "key_file_missing", "warn",
                  f"provider {scope} key_file 指向的文件不存在",
                  "确认 token 文件落点，或撤 key_file 改 key_env",
                  scope)
        out["field_set"] = False
        return out
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: swallow（token 文件坏形状是报告内容；只报类别不报内容）
        out["error"] = type(exc).__name__
        out["field_set"] = False
        _gw_issue(issues, "key_file_unreadable", "warn",
                  f"provider {scope} key_file 读不出/不是合法 JSON",
                  "修 token 文件（应为 JSON 对象）", scope)
        return out
    if not isinstance(data, dict):
        out["error"] = "not_object"
        out["field_set"] = False
        _gw_issue(issues, "key_file_not_object", "warn",
                  f"provider {scope} key_file 顶层不是 JSON 对象",
                  "token 文件应为 {字段: token} 对象", scope)
        return out
    value = data.get(str(field)) if out["field"] else None
    out["field_set"] = isinstance(value, str) and bool(value.strip())
    if not out["field_set"]:
        _gw_issue(issues, "key_file_field_missing", "warn",
                  f"provider {scope} key_file 字段 "
                  f"{out['field'] or '未知'} 缺失或为空",
                  "确认 token 刷新进程在写该字段", scope)
    return out


def _provider_basic_checks(name, spec, issues: list[dict]):
    if not isinstance(spec, dict):
        _gw_issue(issues, "provider_spec_shape", "error",
                  f"provider {name} 条目不是对象",
                  "条目写成 {kind, base_url, key_env, …} 对象",
                  name)
        spec = {}
    if not str(name).strip():
        _gw_issue(issues, "provider_name_empty", "error",
                  "provider 名为空字符串",
                  "给 provider 起非空名字", name)
    plain = _plaintext_secret_fields(spec)
    if plain:
        _gw_issue(issues, "plaintext_secret_in_config", "error",
                  f"provider {name} 配置含明文凭据字段 "
                  f"{', '.join(plain)}（值不回显）",
                  "凭据移入 private/secrets.env，配置只留 "
                  "key_env 名字", name)
    kind = spec.get("kind")
    if kind is not None and str(kind).strip().lower() != "openai":
        _gw_issue(issues, "provider_kind_unknown", "warn",
                  f"provider {name} kind={kind!r} 不是 openai："
                  "模型网关只按 OpenAI 兼容协议发请求",
                  "kind 改 openai，或确认该条目不走模型网关",
                  name)
    role_raw = str(spec.get("role") or "").strip().lower()
    role = role_raw or ("router" if spec.get("router")
                        else "provider")
    if role not in ("provider", "manager", "router"):
        _gw_issue(issues, "provider_role_unknown", "warn",
                  f"provider {name} role={role_raw!r} 不在 "
                  "provider/manager/router 词表",
                  "role 改词表内值（manager/router 不是模型源）",
                  name)
    flags = {}
    for flag in ("direct", "dynamic", "keyless", "router",
                 "allow_paid", "metered"):
        value = spec.get(flag)
        if value is not None and not isinstance(value, bool):
            _gw_issue(issues, "provider_flag_shape", "warn",
                      f"provider {name} {flag} 不是布尔值"
                      "（运行时按真值判，可能与意图相反）",
                      f"{flag} 写 true/false", name)
        flags[flag] = bool(value)
    priority = spec.get("priority")
    if priority is not None:
        try:
            int(priority)
            if isinstance(priority, bool):
                raise ValueError
        except (TypeError, ValueError):  # noqa: swallow（priority 形状错是报告内容，运行时回落 50）
            _gw_issue(issues, "provider_priority_shape", "warn",
                      f"provider {name} priority 不是整数"
                      "（运行时回落 50）",
                      "priority 写整数", name)
    return spec, kind, role, flags


def _provider_models_checks(name, spec: dict,
                            issues: list[dict]) -> int | None:
    models = spec.get("models")
    if models is None:
        return 0
    if not isinstance(models, list):
        _gw_issue(issues, "provider_models_shape", "warn",
                  f"provider {name} models 不是数组",
                  "models 写 [{id, …}] 数组，动态来源写 []"
                  " 并标 dynamic", name)
        return None
    ids = [str(m.get("id") or "") for m in models
           if isinstance(m, dict)]
    models_count = len([i for i in ids if i])
    if len(ids) != len(models) or models_count != len(ids):
        _gw_issue(issues, "provider_models_entries", "warn",
                  f"provider {name} models 含非对象/缺 id "
                  "条目（运行时跳过）",
                  "每条写 {id: 模型名}", name)
    if len(set(ids)) != len([i for i in ids if i]):
        _gw_issue(issues, "provider_models_duplicate", "info",
                  f"provider {name} models 含重复 id",
                  "去重模型表", name)
    return models_count


def _provider_endpoint_checks(name, spec: dict, critical: set[str],
                              issues: list[dict]):
    endpoint, key, problems = _endpoint_state(
        spec.get("base_url"), kind="provider_base")
    for code, level, message, remedy in problems:
        _gw_issue(issues, code, level,
                  f"provider {name} {message}", remedy, name)
    if not endpoint["set"]:
        _gw_issue(issues, "provider_endpoint_missing",
                  "error" if name in critical else "warn",
                  f"provider {name} 未声明 base_url",
                  "补 base_url（只到版本段，如 /v1）", name)
    elif endpoint["scheme"] == "http" \
            and endpoint["host_kind"] in ("public_ip", "hostname"):
        _gw_issue(issues, "provider_endpoint_plain_http", "warn",
                  f"provider {name} endpoint 是非回环/非私网 "
                  "http 明文（凭据与请求内容裸奔）",
                  "改 https，或确认是受信内网主机名", name)
    return endpoint, key


def _provider_key_env(name, spec: dict, issues: list[dict]) -> str:
    key_env_raw = spec.get("key_env")
    key_env = str(key_env_raw).strip() \
        if isinstance(key_env_raw, str) else ""
    if key_env_raw is not None and not key_env:
        _gw_issue(issues, "provider_key_env_shape", "warn",
                  f"provider {name} key_env 不是非空字符串",
                  "key_env 写环境变量名，或撤掉改 keyless/"
                  "key_file", name)
    elif key_env and not _ENV_NAME_RE.match(key_env):
        _gw_issue(issues, "provider_key_env_name", "warn",
                  f"provider {name} key_env 名形状非法："
                  f"{key_env}",
                  "环境变量名只用字母/数字/下划线且不以数字"
                  "开头", name)
        key_env = ""
    return key_env


def _provider_credential(name, spec: dict, env: dict, config_dir: Path, *,
                         env_injected: bool, critical: set[str],
                         endpoint: dict, flags: dict, key_env: str,
                         issues: list[dict], secret_files):
    key_file = _key_file_state(spec, env, config_dir,
                               env_injected=env_injected,
                               issues=issues, scope=name)
    keyless = flags["keyless"]
    needs_key = (not keyless) and bool(key_env
                                       or key_file["declared"])
    if keyless and (key_env or key_file["declared"]):
        _gw_issue(issues, "provider_keyless_conflict", "warn",
                  f"provider {name} 同时声明 keyless 与 "
                  "key_env/key_file（keyless 胜出，凭据声明"
                  "闲置）",
                  "二选一：免密钥删凭据声明，要鉴权删 keyless",
                  name)
    if key_file["declared"] and key_env and not keyless:
        _gw_issue(issues, "provider_key_file_shadows_key_env",
                  "info",
                  f"provider {name} key_file 与 key_env 同"
                  "声明：运行时只读 key_file，key_env 闲置",
                  "确认遮蔽是有意的，否则删一侧", name)
    if keyless:
        credential = {"required": False, "set": None,
                      "source": "keyless", "key_env": key_env
                      or None, "key_file": key_file}
    elif key_file["declared"]:
        credential = {"required": True,
                      "set": key_file["field_set"],
                      "source": "key_file"
                      if key_file["field_set"] else "none"
                      if key_file["field_set"] is False
                      else "unknown",
                      "key_env": key_env or None,
                      "key_file": key_file}
    elif key_env:
        presence = _secret_presence(env, key_env, secret_files)
        credential = {"required": True, "set": presence["set"],
                      "source": presence["source"],
                      "key_env": key_env, "key_file": key_file}
    else:
        credential = {"required": False, "set": None,
                      "source": "none", "key_env": None,
                      "key_file": key_file}
        if endpoint["set"] and not endpoint["loopback"]:
            _gw_issue(issues, "provider_no_auth_declared",
                      "info",
                      f"provider {name} 非回环 endpoint 未声明"
                      "任何凭据（keyless/key_env/key_file 皆无）",
                      "免密钥显式写 keyless，要鉴权补 key_env",
                      name)
    if needs_key and credential["set"] is False:
        _gw_issue(issues, "provider_credential_missing",
                  "warn" if name in critical else "info",
                  f"provider {name} 凭据未设置"
                  + (f"（{key_env} 在进程 env/private "
                     "secrets/stack.env 皆无）" if key_env
                     and not key_file["declared"] else
                     "（key_file 字段缺失）"),
                  "把凭据填进 private/secrets.env 或进程 env"
                  "（值不要写进 providers.json）", name)
    return key_file, keyless, needs_key, credential


def _provider_fallback(name, spec: dict, issues: list[dict]) -> str:
    fallback_raw = spec.get("fallback")
    fallback = str(fallback_raw).strip() \
        if isinstance(fallback_raw, str) else ""
    if fallback_raw is not None and not fallback:
        _gw_issue(issues, "provider_fallback_shape", "warn",
                  f"provider {name} fallback 不是非空字符串",
                  "fallback 写 provider 名或撤掉", name)
    return fallback


def _provider_rows(specs: dict, env: dict, config_dir: Path, *,
                   env_injected: bool,
                   secret_files: list[tuple[str, dict]],
                   critical: set[str]) -> tuple[list[dict], dict]:
    """逐 provider 行：形状/endpoint/凭据存在性（路由后填）。

    critical（default/egress/magpie）的 endpoint/凭据问题升
    warn/error；其余可选 provider 缺密钥只记 info——声明了
    不等于必须配齐，policy 会把没凭据的标死，不误报。
    """
    rows: list[dict] = []
    keys: dict[str, tuple | None] = {}
    for name in specs:
        spec = specs[name]
        issues: list[dict] = []
        spec, kind, role, flags = _provider_basic_checks(name, spec, issues)
        models_count = _provider_models_checks(name, spec, issues)
        endpoint, key = _provider_endpoint_checks(
            name, spec, critical, issues)
        keys[name] = key
        key_env = _provider_key_env(name, spec, issues)
        key_file, keyless, needs_key, credential = _provider_credential(
            name, spec, env, config_dir, env_injected=env_injected,
            critical=critical, endpoint=endpoint, flags=flags,
            key_env=key_env, issues=issues, secret_files=secret_files)
        fallback = _provider_fallback(name, spec, issues)
        rows.append({
            "name": name,
            "kind": str(kind).strip().lower() if kind else None,
            "role": role, "direct": flags["direct"],
            "dynamic": flags["dynamic"], "keyless": keyless,
            "needs_key": needs_key, "fallback": fallback or None,
            "models_count": models_count, "endpoint": endpoint,
            "credential": credential, "route": None,
            "issues": issues,
        })
    return rows, keys


def _provider_routes(rows: list[dict], egress: str | None,
                     issues: list[dict]) -> None:
    """按 egress→fallback 真实语义算每家实际路由与可用性。

    凭据未知（set=None）时 usable 写 None 不冒充可用/不可用；
    fallback 缺失/自指/成环逐项报（运行时保持原样由调用方
    报错，doctor 把原因点名）。
    """
    by_name = {r["name"]: r for r in rows}
    for row in rows:
        fallback = row["fallback"]
        if fallback and fallback not in by_name:
            _gw_issue(row["issues"], "provider_fallback_missing",
                      "warn",
                      f"provider {row['name']} fallback 指向未"
                      f"声明的 {fallback}",
                      "改指向已声明 provider 或撤 fallback",
                      row["name"])
        if fallback == row["name"]:
            _gw_issue(row["issues"], "provider_fallback_self",
                      "warn",
                      f"provider {row['name']} fallback 指向自己",
                      "fallback 改指向另一家或撤掉", row["name"])
    # fallback 成环检测（每环只报一次）
    reported: set[frozenset] = set()
    for row in rows:
        seen: list[str] = []
        cursor = row["name"]
        while cursor in by_name:
            if cursor in seen:
                cycle = frozenset(seen[seen.index(cursor):])
                if cycle not in reported and len(cycle) > 1:
                    reported.add(cycle)
                    _gw_issue(
                        issues, "provider_fallback_cycle", "warn",
                        "provider fallback 成环："
                        + " → ".join(sorted(cycle))
                        + "（凭据全缺时运行时停在环上报错）",
                        "断开环，fallback 指向环外可用 provider",
                        ",".join(sorted(cycle)))
                break
            seen.append(cursor)
            cursor = by_name[cursor]["fallback"] or ""
    for row in rows:
        target = row["name"]
        via: list[str] = []
        if egress and egress in by_name and target != egress \
                and row["role"] == "provider" and not row["direct"]:
            target = egress
            via.append("egress")
        seen = {target}
        while True:
            current = by_name[target]
            if not current["needs_key"] \
                    or current["credential"]["set"] is not False:
                break
            nxt = current["fallback"] or ""
            if nxt not in by_name or nxt in seen:
                break
            seen.add(nxt)
            target = nxt
            via.append("fallback")
        endpoint_row = by_name[target]
        if not endpoint_row["endpoint"]["valid"]:
            usable: bool | None = False
        elif endpoint_row["needs_key"] \
                and endpoint_row["credential"]["set"] is None:
            usable = None
        elif endpoint_row["needs_key"] \
                and endpoint_row["credential"]["set"] is False:
            usable = False
        else:
            usable = True
        row["route"] = {"endpoint_provider": target,
                        "via": via or ["self"], "usable": usable}


def _adr_entry(drivers: dict, name: str) -> dict:
    raw = drivers.get(name)
    if isinstance(raw, str):
        return {"type": raw}
    return raw if isinstance(raw, dict) else {}


def _adr_ref_name(ref) -> str:
    if isinstance(ref, str):
        return ref.strip()
    if isinstance(ref, dict):
        return str(ref.get("driver") or "").strip()
    return ""


def _adr_selected_closure(drivers: dict, default: str,
                          roles: dict) -> set[str]:
    selected: set[str] = set()
    queue = [n for n in [default, *roles.values()] if n]
    while queue:
        name = queue.pop()
        if name in selected or name not in drivers:
            continue
        selected.add(name)
        entry = _adr_entry(drivers, name)
        if str(entry.get("type") or name).strip().lower() == "shell":
            for field in ("agent", "api"):
                target = _adr_ref_name(entry.get(field))
                if target:
                    queue.append(target)
    return selected


def _adr_parse_roles(data: dict, drivers: dict, issues: list[dict],
                     summary: dict) -> tuple[dict, dict]:
    roles_raw = data.get("roles")
    roles: dict[str, str] = {}
    role_opts: dict[str, dict] = {}
    if roles_raw is not None and not isinstance(roles_raw, dict):
        _gw_issue(issues, "agents_roles_shape", "warn",
                  "agents.json roles 不是对象（运行时当空表）",
                  "roles 写 {角色: 驱动名或 {driver, …}}", "agents")
    elif isinstance(roles_raw, dict):
        for role, ref in roles_raw.items():
            if isinstance(ref, str):
                name = ref.strip()
                opts = {}
            elif isinstance(ref, dict):
                name = str(ref.get("driver") or "").strip()
                opts = {k: v for k, v in ref.items()
                        if k != "driver"}
            else:
                name, opts = "", {}
                _gw_issue(issues, "agents_role_ref_shape", "warn",
                          f"agents.json roles.{role} 引用形状非法",
                          "写驱动名字符串或 {driver: 名字} 对象",
                          "agents")
            if name:
                roles[str(role)] = name
                if opts:
                    role_opts[str(role)] = opts
                if name not in drivers and name not in (
                        "cli", "hermes", "command"):
                    _gw_issue(issues, "agents_role_missing",
                              "error",
                              f"agents.json roles.{role} 指向未"
                              f"声明驱动 {name}",
                              "补声明该驱动或改角色引用", "agents")
    summary["roles"] = roles
    return roles, role_opts


def _adr_role_overrides(role_opts: dict, roles: dict, env: dict,
                        issues: list[dict]) -> list[dict]:
    overrides: list[dict] = []
    for role, opts in sorted(role_opts.items()):
        override_issues: list[dict] = []
        endpoint = None
        if "endpoint" in opts:
            endpoint, _key, problems = _endpoint_state(
                opts.get("endpoint"), kind="agent_openai")
            for code, level, message, remedy in problems:
                _gw_issue(override_issues, code, level,
                          f"roles.{role} 覆盖 {message}", remedy,
                          f"role:{role}")
        key_env = str(opts.get("api_key_env") or "").strip() \
            if isinstance(opts.get("api_key_env"), str) else ""
        if key_env and not _raw(env, key_env):
            _gw_issue(override_issues, "agent_credential_missing",
                      "warn",
                      f"roles.{role} 覆盖 api_key_env={key_env} "
                      "但进程 env 未设置（驱动只读进程 env，"
                      "不读密钥文件）",
                      "在进程 env 设置该变量", f"role:{role}")
        plain = _plaintext_secret_fields(opts)
        if plain:
            _gw_issue(override_issues,
                      "plaintext_secret_in_config", "error",
                      f"roles.{role} 覆盖含明文凭据字段 "
                      f"{', '.join(plain)}（值不回显）",
                      "凭据改走 api_key_env", f"role:{role}")
        overrides.append({
            "role": role, "driver": roles.get(role),
            "endpoint": endpoint,
            "api_key_env": key_env or None,
            "api_key_set": bool(_raw(env, key_env))
            if key_env else None,
            "issues": override_issues})
        issues.extend(override_issues)
    return overrides


def _adr_driver_base(name: str, raw, is_selected: bool,
                     row_issues: list[dict]) -> tuple[dict, str]:
    if isinstance(raw, str):
        entry = {"type": raw}
    elif isinstance(raw, dict):
        entry = raw
    else:
        entry = {}
        _gw_issue(row_issues, "agent_driver_shape", "error",
                  f"驱动 {name} 条目不是对象/字符串",
                  "条目写 {type, endpoint, …} 对象", name)
    typ = str(entry.get("type") or name).strip().lower()
    if typ not in _KNOWN_DRIVER_TYPES:
        _gw_issue(row_issues, "agent_driver_type_unknown",
                  "error" if is_selected else "warn",
                  f"驱动 {name} type={typ!r} 未知（选中时"
                  " fail-closed 报错）",
                  "type 改 cli/http/mailbox/api/orca/"
                  "scripted/openai_agents/shell", name)
    plain = _plaintext_secret_fields(entry)
    if plain:
        _gw_issue(row_issues, "plaintext_secret_in_config",
                  "error",
                  f"驱动 {name} 配置含明文凭据字段 "
                  f"{', '.join(plain)}（值不回显）",
                  "凭据改走 api_key_env + 进程 env", name)
    headers = entry.get("headers")
    if headers is not None and not isinstance(headers, dict):
        _gw_issue(row_issues, "agent_headers_shape", "warn",
                  f"驱动 {name} headers 不是对象",
                  "headers 写 {头名: 值} 对象", name)
    return entry, typ


def _adr_driver_endpoint(name: str, typ: str, entry: dict,
                         is_selected: bool, row_issues: list[dict],
                         keys: dict):
    mode = None
    endpoint = None
    if typ not in ("api", "http"):
        return mode, endpoint
    mode = str(entry.get("mode") or
               ("openai" if typ == "api" else "envelope")
               ).strip().lower()
    if mode not in ("openai", "envelope"):
        _gw_issue(row_issues, "agent_mode_unknown", "warn",
                  f"驱动 {name} mode={mode!r} 不是 "
                  "openai/envelope（运行时按 envelope 发）",
                  "mode 改 openai 或 envelope", name)
    endpoint, key, problems = _endpoint_state(
        entry.get("endpoint"),
        kind="agent_openai" if mode == "openai"
        else "agent_envelope")
    keys[name] = key
    for code, level, message, remedy in problems:
        _gw_issue(row_issues, code, level,
                  f"驱动 {name} {message}", remedy, name)
    if not endpoint["set"]:
        _gw_issue(row_issues, "agent_endpoint_missing",
                  "error" if is_selected else "warn",
                  f"驱动 {name} 未声明 endpoint"
                  "（运行时当场报错）",
                  "补完整 endpoint URL", name)
    elif endpoint["scheme"] == "http" \
            and endpoint["host_kind"] in ("public_ip", "hostname"):
        _gw_issue(row_issues, "agent_endpoint_plain_http",
                  "warn",
                  f"驱动 {name} endpoint 是非回环/非私网 "
                  "http 明文",
                  "改 https，或确认是受信内网主机名", name)
    return mode, endpoint


def _adr_driver_credential(name: str, entry: dict, env: dict,
                           is_selected: bool,
                           row_issues: list[dict]) -> tuple[str, dict]:
    key_env_raw = entry.get("api_key_env")
    key_env = str(key_env_raw).strip() \
        if isinstance(key_env_raw, str) else ""
    if key_env_raw is not None and not key_env:
        _gw_issue(row_issues, "agent_key_env_shape", "warn",
                  f"驱动 {name} api_key_env 不是非空字符串",
                  "api_key_env 写环境变量名或撤掉", name)
    elif key_env and not _ENV_NAME_RE.match(key_env):
        _gw_issue(row_issues, "agent_key_env_name", "warn",
                  f"驱动 {name} api_key_env 名形状非法："
                  f"{key_env}",
                  "环境变量名只用字母/数字/下划线", name)
        key_env = ""
    credential = {"env": key_env or None,
                  "set": bool(_raw(env, key_env))
                  if key_env else None,
                  "source": "process_env" if key_env
                  and _raw(env, key_env) else "none"
                  if key_env else None}
    if key_env and not credential["set"]:
        critical = is_selected or name in (
            "magpie", "litellm", "api-model")
        _gw_issue(row_issues, "agent_credential_missing",
                  "warn" if critical else "info",
                  f"驱动 {name} api_key_env={key_env} 进程 "
                  "env 未设置（驱动只读进程 env，不读密钥"
                  "文件；请求将无 Authorization 头）",
                  "在进程 env 设置该变量（secrets.env 里有"
                  "也不算数）", name)
    return key_env, credential


def _adr_shell_refs(name: str, typ: str, entry: dict, drivers: dict,
                    row_issues: list[dict]) -> dict | None:
    if typ != "shell":
        return None
    refs: dict = {}
    for field in ("agent", "api"):
        target = _adr_ref_name(entry.get(field))
        refs[field] = target or None
        if target and target not in drivers \
                and target not in ("cli", "hermes", "command"):
            _gw_issue(row_issues, "shell_ref_missing",
                      "error",
                      f"壳 {name} {field} 指向未声明驱动 "
                      f"{target}",
                      "补声明目标驱动或改引用", name)
        elif target in drivers and str(
                _adr_entry(drivers, target).get("type") or target
                ).strip().lower() == "shell":
            _gw_issue(row_issues, "shell_nested", "error",
                      f"壳 {name} {field} 指向另一个壳 "
                      f"{target}（禁止嵌套）",
                      "壳里只放 agent/api 驱动", name)
    if not refs["agent"] and not refs["api"]:
        _gw_issue(row_issues, "shell_empty", "error",
                  f"壳 {name} 既没有 agent 也没有 api"
                  "（运行时拒绝起会话）",
                  "给壳指定 agent 或 api 驱动", name)
    elif refs["agent"] and refs["api"]:
        _gw_issue(row_issues, "shell_agent_wins", "info",
                  f"壳 {name} agent 与 api 同声明：运行时"
                  "只用 agent，api 闲置",
                  "确认闲置是有意的，否则删一侧", name)
    return refs


def _adr_driver_row(name: str, raw, drivers: dict, selected: set[str],
                    env: dict, issues: list[dict], keys: dict) -> dict:
    row_issues: list[dict] = []
    is_selected = name in selected
    entry, typ = _adr_driver_base(name, raw, is_selected, row_issues)
    mode, endpoint = _adr_driver_endpoint(
        name, typ, entry, is_selected, row_issues, keys)
    _key_env, credential = _adr_driver_credential(
        name, entry, env, is_selected, row_issues)
    refs = _adr_shell_refs(name, typ, entry, drivers, row_issues)
    row = {
        "name": name, "type": typ, "mode": mode,
        "selected": is_selected, "endpoint": endpoint,
        "model_set": bool(str(entry.get("model") or "")
                          .strip()),
        "credential": credential, "refs": refs,
        "provider_match": None,
        "endpoint_matches_provider": None,
        "endpoint_matches_route": None,
        "key_env_matches_provider": None,
        "issues": row_issues,
    }
    issues.extend(row_issues)
    return row


def _agent_driver_rows(data: dict | None, env: dict,
                       issues: list[dict]) -> tuple[dict, dict]:
    """agents.json endpoint 驱动行 + 引用一致性。

    只核 gateway 相关面：api/http endpoint 形状与 api_key_env
    进程 env 存在性（transport 只读 os.environ，不读密钥
    文件——与 provider 凭据口径不同，doctor 明说）、
    openai_agents 的 api_key_env、shell 的 agent/api 引用、
    default/roles 引用。selected = default/roles 实际会选到
    的驱动（含 shell 展开），其问题升 warn。
    """
    summary: dict = {"default": None, "roles": {}, "drivers": [],
                     "selected": [], "role_overrides": []}
    keys: dict[str, tuple | None] = {}
    if data is None:
        return summary, keys
    drivers = data.get("drivers")
    if not isinstance(drivers, dict) or not drivers:
        _gw_issue(issues, "agents_drivers_shape", "error",
                  "agents.json drivers 缺失/为空/不是对象"
                  "（运行时回落 CLI，声明的 endpoint 驱动永不"
                  "命中）",
                  "drivers 写 {名字: {type, endpoint, …}} 对象",
                  "agents")
        drivers = {}
    default_raw = data.get("default")
    default = str(default_raw).strip() \
        if isinstance(default_raw, str) else ""
    if default_raw is not None and not default:
        _gw_issue(issues, "agents_default_shape", "warn",
                  "agents.json default 不是非空字符串",
                  "default 写驱动名", "agents")
    summary["default"] = default or None
    if default and default not in drivers \
            and default not in ("cli", "hermes", "command"):
        _gw_issue(issues, "agents_default_missing", "error",
                  f"agents.json default 指向未声明驱动 {default}",
                  "补声明该驱动或改 default", "agents")
    roles, role_opts = _adr_parse_roles(data, drivers, issues, summary)
    selected = _adr_selected_closure(drivers, default, roles)
    summary["selected"] = sorted(selected)
    summary["role_overrides"] = _adr_role_overrides(
        role_opts, roles, env, issues)
    rows: list[dict] = []
    for name in drivers:
        rows.append(_adr_driver_row(
            name, drivers[name], drivers, selected, env, issues, keys))
    summary["drivers"] = rows
    return summary, keys


def _gw_duplicate_issues(issues, providers_file, agents_file, life_file):
    for label, state in (("providers.json", providers_file),
                         ("agents.json", agents_file),
                         ("life.json", life_file)):
        if state["duplicate_keys"]:
            _gw_issue(issues, "config_duplicate_keys", "warn",
                      f"{label} 含重复键 "
                      f"{', '.join(state['duplicate_keys'])}"
                      "（后写覆盖先写，一份声明被静默吞掉）",
                      "去重配置键", label)


def _gw_secret_inputs(e, base, env_injected, issues):
    # 密钥分区：private 可由 env 改址（config.private_dir 口径）
    private_raw = _raw(e, "AGENT_STACK_PRIVATE_DIR")
    if private_raw:
        private_dir = _expand_injected_path(
            private_raw, e, env_injected=env_injected)
    else:
        private_dir = base / "private"
    private_state = _secret_file_state(
        private_dir / "secrets.env" if private_dir else None)
    stack_state = _secret_file_state(base / "stack.env")
    secret_files = [("private_secrets", private_state),
                    ("stack_env", stack_state)]
    for source, state in secret_files:
        if state["error"]:
            _gw_issue(issues, "secret_file_unreadable", "warn",
                      f"密钥文件（{source}）读不出来，凭据存在性"
                      "未知",
                      "查文件权限/形状", source)
    if private_dir is None:
        _gw_issue(issues, "private_dir_unresolvable", "info",
                  "AGENT_STACK_PRIVATE_DIR 含 ~ 但注入 env 未给 "
                  "HOME，private 密钥存在性未知",
                  "注入 HOME 或写绝对路径", "private_secrets")
    return private_dir, secret_files


def _gw_life_gateway(life_file, issues):
    # life gateway_url（providers 缺失时的回落基址）
    life_data = life_file["data"] if isinstance(
        life_file["data"], dict) else None
    if life_file["exists"] and life_file["error"]:
        _gw_issue(issues, "life_config_unreadable", "warn",
                  "life.json 不可解析，gateway_url 回落默认回环",
                  "修 life.json JSON 形状", "life.json")
    elif life_file["exists"] and life_data is None:
        _gw_issue(issues, "life_config_shape", "warn",
                  "life.json 顶层不是对象，gateway_url 无从读取",
                  "life.json 写成对象", "life.json")
    life_url_raw = (life_data or {}).get("gateway_url")
    life_endpoint, life_key, life_problems = _endpoint_state(
        life_url_raw, kind="life")
    for code, level, message, remedy in life_problems:
        _gw_issue(issues, code, level, f"life gateway_url {message}",
                  remedy, "life.json")
    return life_url_raw, life_endpoint, life_key


def _gw_registry(providers_file, life_url_raw, issues):
    # providers 注册表：缺失/坏/空对象时运行时回落隐式 gateway
    reg_data = providers_file["data"]
    source = "registry"
    specs: dict = {}
    default_name: str | None = None
    egress_name: str | None = None
    if not providers_file["exists"] or providers_file["error"] \
            or not isinstance(reg_data, dict) or not reg_data:
        source = "implicit_fallback"
        fallback_base = life_url_raw if isinstance(
            life_url_raw, str) and life_url_raw.strip() \
            else "http://127.0.0.1:3001/v1"
        specs = {"gateway": {"kind": "openai",
                             "base_url": fallback_base,
                             "key_env": "GATEWAY_KEY", "models": []}}
        default_name = "gateway"
        if providers_file["error"]:
            _gw_issue(issues, "providers_config_unreadable",
                      "error",
                      "providers.json 不可解析，运行时回落隐式 "
                      "gateway（注册表声明全部失效）",
                      "修 providers.json JSON 形状",
                      "providers.json")
        elif providers_file["exists"]:
            _gw_issue(issues, "providers_registry_fallback",
                      "warn",
                      "providers.json 为空/顶层非对象，运行时回落"
                      "隐式 gateway",
                      "补 providers 注册表或删空文件明说回落",
                      "providers.json")
        else:
            _gw_issue(issues, "providers_registry_fallback",
                      "info",
                      "providers.json 不存在，运行时回落隐式 "
                      "gateway（base 取 life gateway_url 或默认"
                      "回环）",
                      "需要多供应商时补 providers.json",
                      "providers.json")
    else:
        raw_providers = reg_data.get("providers")
        if isinstance(raw_providers, dict) and raw_providers:
            specs = raw_providers
        else:
            source = "invalid"
            _gw_issue(issues, "providers_registry_empty", "error",
                      "providers.json 顶层非空但 providers 缺失/"
                      "为空（运行时不回落，模型供应表为空）",
                      "补 providers 对象，或删文件走隐式回落",
                      "providers.json")
        default_raw = reg_data.get("default")
        default_name = str(default_raw).strip() \
            if isinstance(default_raw, str) and default_raw.strip() \
            else "gateway"
        if default_raw is not None and not (
                isinstance(default_raw, str)
                and default_raw.strip()):
            _gw_issue(issues, "providers_default_shape", "warn",
                      "providers.json default 不是非空字符串"
                      "（运行时回落 gateway）",
                      "default 写 provider 名", "providers.json")
        egress_raw = reg_data.get("egress")
        if isinstance(egress_raw, str) and egress_raw.strip():
            egress_name = egress_raw.strip()
        elif egress_raw is not None and egress_raw != "":
            _gw_issue(issues, "providers_egress_shape", "warn",
                      "providers.json egress 不是非空字符串"
                      "（运行时当未声明）",
                      "egress 写 provider 名或撤掉",
                      "providers.json")
    if default_name and specs and default_name not in specs:
        _gw_issue(issues, "providers_default_missing", "error",
                  f"providers default 指向未声明的 {default_name}"
                  "（名字解析不到时无处可发）",
                  "补声明该 provider 或改 default",
                  "providers.json")
    if egress_name and egress_name not in specs:
        _gw_issue(issues, "providers_egress_missing", "error",
                  f"providers egress 指向未声明的 {egress_name}"
                  "（运行时当无出口、各家直连，与单一出口意图"
                  "相反）",
                  "补声明出口 provider 或撤 egress",
                  "providers.json")
        egress_name = None
    return source, specs, default_name, egress_name


def _gw_provider_checks(specs, e, base, env_injected, secret_files,
                        default_name, egress_name, issues):
    critical = {n for n in (default_name, egress_name, "gateway",
                            "magpie") if n}
    provider_rows, provider_keys = _provider_rows(
        specs, e, base, env_injected=env_injected,
        secret_files=secret_files, critical=critical)
    if egress_name:
        egress_row = next(r for r in provider_rows
                          if r["name"] == egress_name)
        if egress_row["role"] != "provider":
            _gw_issue(issues, "providers_egress_not_source",
                      "warn",
                      f"egress {egress_name} role="
                      f"{egress_row['role']} 不是模型源，全部请求"
                      "改发到管理器/路由器",
                      "egress 指向 role=provider 的聚合网关",
                      "providers.json")
    _provider_routes(provider_rows, egress_name, issues)
    for row in provider_rows:
        issues.extend(row["issues"])
    return provider_rows, provider_keys, {r["name"]: r for r in provider_rows}


def _gw_agents_state(agents_file, e, issues):
    # agents 驱动面
    agents_data = agents_file["data"] if isinstance(
        agents_file["data"], dict) else None
    if agents_file["exists"] and agents_file["error"]:
        _gw_issue(issues, "agents_config_unreadable", "error",
                  "agents.json 不可解析，驱动回落 CLI（声明的 "
                  "endpoint 驱动全部失效）",
                  "修 agents.json JSON 形状", "agents.json")
    elif agents_file["exists"] and agents_data is None:
        _gw_issue(issues, "agents_config_shape", "error",
                  "agents.json 顶层不是对象，驱动回落 CLI",
                  "agents.json 写成对象", "agents.json")
    agents_summary, agent_keys = _agent_driver_rows(agents_data, e, issues)
    return agents_summary, agent_keys


def _gw_cross_agent_row(row, match, provider, agent_keys, provider_keys,
                        issues):
    agent_base = _endpoint_base_key(agent_keys.get(row["name"]))
    provider_key = provider_keys.get(match)
    route_name = provider["route"]["endpoint_provider"]
    route_key = provider_keys.get(route_name)
    if agent_base is not None and provider_key is not None:
        row["endpoint_matches_provider"] = agent_base == provider_key
        if not row["endpoint_matches_provider"]:
            issue = _gw_issue(
                row["issues"], "agent_provider_endpoint_mismatch",
                "warn",
                f"驱动 {row['name']} endpoint 基址与 "
                f"provider {match} base_url 不一致（两条路"
                "发到不同网关）",
                "对齐 agents.json endpoint 与 providers.json "
                "base_url（agent 侧多 chat 补全后缀）",
                row["name"])
            issues.append(issue)
    if agent_base is not None and route_key is not None:
        row["endpoint_matches_route"] = agent_base == route_key
        if row["endpoint_matches_provider"] \
                and not row["endpoint_matches_route"]:
            issue = _gw_issue(
                row["issues"], "agent_route_endpoint_diverges",
                "info",
                f"驱动 {row['name']} 与 provider {match} "
                f"基址一致，但 provider 实际路由经 "
                f"{route_name} 出网（agent 直连、模型走出口）",
                "确认直连是有意的，否则给 provider 标 "
                "direct 或改 agent endpoint", row["name"])
            issues.append(issue)
    provider_env = provider["credential"]["key_env"]
    agent_env = row["credential"]["env"]
    if provider_env and agent_env:
        row["key_env_matches_provider"] = provider_env == agent_env
        if provider_env != agent_env:
            both_set = provider["credential"]["set"] is True \
                and row["credential"]["set"] is True
            issue = _gw_issue(
                row["issues"], "agent_provider_key_env_mismatch",
                "info" if both_set else "warn",
                f"驱动 {row['name']} api_key_env={agent_env} "
                f"与 provider {match} key_env={provider_env} "
                "名字不同"
                + ("（两侧都已设置，doctor 不比对值、无法确认"
                   "是同一凭据）" if both_set else
                   "（只设一侧时另一条路无凭据）"),
                "统一 key env 名，或确认是两把独立凭据且都已"
                "设置", row["name"])
            issues.append(issue)
        elif provider["credential"]["set"] is True \
                and row["credential"]["set"] is False:
            issue = _gw_issue(
                row["issues"], "agent_key_only_in_secret_file",
                "warn",
                f"驱动 {row['name']} 与 provider {match} 共用 "
                f"{agent_env}，但凭据只在密钥文件里：provider "
                "读得到、agent 驱动只读进程 env 读不到",
                "把该变量 export 到进程 env（systemd "
                "Environment/运行时 .env）", row["name"])
            issues.append(issue)


def _gw_cross_agents(agents_summary, agent_keys, provider_by_name,
                     provider_keys, issues):
    # provider ↔ 同名 agent 驱动互核（api-model 对 gateway）
    for row in agents_summary["drivers"]:
        if row["type"] not in ("api", "http"):
            continue
        match = row["name"] if row["name"] in provider_by_name \
            else "gateway" if row["name"] == "api-model" \
            and "gateway" in provider_by_name else None
        row["provider_match"] = match
        if not match:
            continue
        _gw_cross_agent_row(row, match, provider_by_name[match],
                            agent_keys, provider_keys, issues)


def _gw_find_gateway_url(e, secret_files):
    gateway_url_value = _raw(e, "GATEWAY_URL")
    gateway_url_source = "process_env" if gateway_url_value else None
    if not gateway_url_value:
        for source_name, state in secret_files:
            if state["gateway_url"]:
                gateway_url_value = state["gateway_url"]
                gateway_url_source = source_name
                break
    return gateway_url_value, gateway_url_source


def _gw_gateway_summary(provider_by_name, provider_keys, e, secret_files,
                        life_file, life_endpoint, life_key, agent_by_name,
                        source, issues):
    # gateway 四处声明汇总
    gateway_row = provider_by_name.get("gateway")
    gateway_issues: list[dict] = []
    if gateway_row is None:
        _gw_issue(gateway_issues, "gateway_provider_missing",
                  "warn",
                  "providers 注册表未声明 gateway（life/"
                  "GATEWAY_URL/api-model 指向的网关在模型供应表"
                  "里不存在）",
                  "补 gateway provider，或确认已全走其它出口",
                  "gateway")
        issues.extend(gateway_issues)
    gateway_key = provider_keys.get("gateway")
    life_matches = (life_key == gateway_key
                    if life_key is not None
                    and gateway_key is not None else None)
    if life_endpoint["set"] and life_matches is False:
        issue = _gw_issue(
            gateway_issues, "life_gateway_url_mismatch", "warn",
            "life.json gateway_url 与 provider gateway base_url "
            "不一致（life 只在 providers 缺失时回落生效，当前是"
            "陈旧声明；providers 一删就会切到另一网关）",
            "对齐 life gateway_url 与 providers gateway "
            "base_url，或删 life 声明", "gateway")
        issues.append(issue)
    gateway_url_value, gateway_url_source = _gw_find_gateway_url(e, secret_files)
    gw_url_endpoint, gw_url_key, gw_url_problems = \
        _endpoint_state(gateway_url_value or None, kind="life")
    for code, level, message, remedy in gw_url_problems:
        issue = _gw_issue(gateway_issues, code, level,
                          f"GATEWAY_URL {message}", remedy,
                          "gateway")
        issues.append(issue)
    gw_url_matches = (gw_url_key == gateway_key
                      if gw_url_key is not None
                      and gateway_key is not None else None)
    if gw_url_endpoint["set"] and gw_url_matches is False:
        issue = _gw_issue(
            gateway_issues, "gateway_url_env_mismatch", "warn",
            "GATEWAY_URL 与 provider gateway base_url 不一致"
            "（allocator/refresh 脚本走 GATEWAY_URL，模型供应"
            "走注册表，两条路发到不同网关）",
            "对齐 GATEWAY_URL 与 providers gateway base_url",
            "gateway")
        issues.append(issue)
    gateway_key_presence = _secret_presence(
        e, "GATEWAY_KEY", secret_files)
    if gateway_row is not None:
        provider_env = gateway_row["credential"]["key_env"]
        if provider_env and provider_env != "GATEWAY_KEY":
            both_set = gateway_row["credential"]["set"] is True \
                and gateway_key_presence["set"] is True
            issue = _gw_issue(
                gateway_issues, "gateway_key_env_diverges",
                "info" if both_set else "warn",
                f"provider gateway key_env={provider_env} 与 "
                "脚本面 GATEWAY_KEY 名字不同"
                + ("（两侧都已设置，不比对值）" if both_set
                   else "（只设一侧时另一条路无凭据）"),
                "统一为 GATEWAY_KEY，或确认两把独立凭据都已设置",
                "gateway")
            issues.append(issue)
    api_model_row = agent_by_name.get("api-model")
    gateway_related = gateway_issues + (
        gateway_row["issues"] if gateway_row else []) + (
        api_model_row["issues"] if api_model_row else [])
    gateway_usable = gateway_row["route"]["usable"] \
        if gateway_row else False
    gateway_consistent: bool | None
    if any(i["level"] in ("warn", "error") for i in gateway_related):
        gateway_consistent = False
    elif gateway_usable is None:
        gateway_consistent = None
    else:
        gateway_consistent = bool(gateway_usable)
    return {
        "provider_declared": gateway_row is not None,
        "provider_source": source if gateway_row else None,
        "usable": gateway_usable,
        "route": gateway_row["route"] if gateway_row else None,
        "endpoint": gateway_row["endpoint"] if gateway_row else None,
        "credential": gateway_row["credential"] if gateway_row else None,
        "life_gateway_url": {
            "config_exists": life_file["exists"],
            "set": life_endpoint["set"], "endpoint": life_endpoint,
            "matches_provider": life_matches},
        "gateway_url": {
            "set": gw_url_endpoint["set"],
            "source": gateway_url_source,
            "endpoint": gw_url_endpoint,
            "matches_provider": gw_url_matches},
        "gateway_key": {"env": "GATEWAY_KEY",
                        **gateway_key_presence},
        "agent_driver_declared": api_model_row is not None,
        "agent_endpoint_matches_provider":
            api_model_row["endpoint_matches_provider"]
            if api_model_row else None,
        "consistent": gateway_consistent,
        "issues": gateway_issues,
    }


def _gw_magpie_checks(magpie_row, magpie_agent, provider_preset_match,
                      magpie_issues, issues):
    if magpie_row is None and magpie_agent is not None:
        issue = _gw_issue(
            magpie_issues, "magpie_agent_without_provider", "warn",
            "agents.json 声明了 magpie 驱动但 providers 注册表"
            "无 magpie（agent 路能发、模型供应表不认识 magpie "
            "伪模型）",
            "补 magpie provider（direct+dynamic），或撤 agent "
            "驱动", "magpie")
        issues.append(issue)
    if magpie_row is None:
        return
    if not magpie_row["direct"]:
        issue = _gw_issue(
            magpie_issues, "magpie_not_direct", "warn",
            "magpie provider 未标 direct：有全局 egress 时"
            "请求会被改发出口，magpie 伪模型名在出口目录里"
            "不存在会 404",
            "magpie 条目加 direct: true", "magpie")
        issues.append(issue)
    if not magpie_row["dynamic"]:
        issue = _gw_issue(
            magpie_issues, "magpie_not_dynamic", "info",
            "magpie provider 未标 dynamic（模型表按静态表"
            "判，伪模型靠显式指定 provider 才可达）",
            "确认静态模型表是有意的，否则加 dynamic: true",
            "magpie")
        issues.append(issue)
    if magpie_row["role"] != "provider":
        issue = _gw_issue(
            magpie_issues, "magpie_role_not_provider", "info",
            f"magpie role={magpie_row['role']}：不进模型源"
            "清单（管理器口径）",
            "作主要模型供应商时 role 改 provider", "magpie")
        issues.append(issue)
    if provider_preset_match is False:
        issue = _gw_issue(
            magpie_issues, "magpie_endpoint_custom", "info",
            "magpie provider endpoint 与预设 "
            "127.0.0.1:3425/v1 不同（部署改端口/地址时"
            "正常，doctor 不联网探活）",
            "确认 magpie 真监听该地址", "magpie")
        issues.append(issue)
    if magpie_agent is None:
        issue = _gw_issue(
            magpie_issues, "magpie_agent_not_declared",
            "info",
            "providers 有 magpie 但 agents.json 未声明 magpie "
            "驱动（模型路可用，agent 路未接）",
            "需要 agent 直连 magpie 时补驱动声明", "magpie")
        issues.append(issue)


def _gw_magpie_summary(provider_by_name, provider_keys, agent_by_name,
                       agent_keys, issues):
    # magpie 汇总：provider + 同名 agent 驱动 + preset 参照
    magpie_row = provider_by_name.get("magpie")
    magpie_agent = agent_by_name.get("magpie")
    magpie_issues: list[dict] = []
    _preset_state, preset_key, _preset_problems = _endpoint_state(
        _GATEWAY_PRESETS["magpie"], kind="provider_base")
    magpie_key = provider_keys.get("magpie")
    magpie_agent_base = _endpoint_base_key(agent_keys.get("magpie"))
    provider_preset_match = (magpie_key == preset_key
                             if magpie_key is not None else None)
    agent_preset_match = (magpie_agent_base == preset_key
                          if magpie_agent_base is not None else None)
    _gw_magpie_checks(magpie_row, magpie_agent, provider_preset_match,
                      magpie_issues, issues)
    magpie_related = magpie_issues + (
        magpie_row["issues"] if magpie_row else []) + (
        magpie_agent["issues"] if magpie_agent else [])
    magpie_usable = magpie_row["route"]["usable"] \
        if magpie_row else False
    magpie_consistent: bool | None
    if magpie_row is None and magpie_agent is None:
        magpie_consistent = None
    elif any(i["level"] in ("warn", "error") for i in magpie_related):
        magpie_consistent = False
    elif magpie_usable is None:
        magpie_consistent = None
    else:
        magpie_consistent = bool(magpie_usable)
    return {
        "provider_declared": magpie_row is not None,
        "agent_declared": magpie_agent is not None,
        "direct": magpie_row["direct"] if magpie_row else None,
        "dynamic": magpie_row["dynamic"] if magpie_row else None,
        "usable": magpie_usable if magpie_row else None,
        "endpoint": magpie_row["endpoint"] if magpie_row else None,
        "credential": magpie_row["credential"] if magpie_row else None,
        "agent_endpoint": magpie_agent["endpoint"] if magpie_agent else None,
        "agent_credential": magpie_agent["credential"]
        if magpie_agent else None,
        "endpoint_match": magpie_agent[
            "endpoint_matches_provider"] if magpie_agent else None,
        "key_env_match": magpie_agent[
            "key_env_matches_provider"] if magpie_agent else None,
        "provider_preset_match": provider_preset_match,
        "agent_preset_match": agent_preset_match,
        "consistent": magpie_consistent,
        "issues": magpie_issues,
    }


def gateway_states(env: dict | None = None,
                   config_dir: Path | str | None = None) -> dict:
    """模型 gateway/magpie 配置一致性面（第九面，第四十九批）。

    只读互核 providers/agents/life/密钥分区四处声明，不联网、
    不探活：endpoint 只报形状摘要，密钥只报设置与否与来源。
    注入 env/config_dir 时 hermetic——只读注入的配置与密钥
    分区，~ 按注入 HOME 展开。
    """
    e = dict(os.environ) if env is None else dict(env)
    env_injected = env is not None
    base = Path(config_dir) if config_dir else _paths_config_dir()
    issues: list[dict] = []
    providers_file = _gateway_config_file(base / "providers.json")
    agents_file = _gateway_config_file(base / "agents.json")
    life_file = _gateway_config_file(base / "life.json")
    _gw_duplicate_issues(issues, providers_file, agents_file, life_file)
    _private_dir, secret_files = _gw_secret_inputs(e, base, env_injected, issues)
    life_url_raw, life_endpoint, life_key = _gw_life_gateway(life_file, issues)
    source, specs, default_name, egress_name = _gw_registry(
        providers_file, life_url_raw, issues)
    provider_rows, provider_keys, provider_by_name = _gw_provider_checks(
        specs, e, base, env_injected, secret_files, default_name,
        egress_name, issues)
    agents_summary, agent_keys = _gw_agents_state(agents_file, e, issues)
    agent_by_name = {r["name"]: r for r in agents_summary["drivers"]}
    _gw_cross_agents(agents_summary, agent_keys, provider_by_name,
                     provider_keys, issues)
    gateway_summary = _gw_gateway_summary(
        provider_by_name, provider_keys, e, secret_files, life_file,
        life_endpoint, life_key, agent_by_name, source, issues)
    magpie_summary = _gw_magpie_summary(
        provider_by_name, provider_keys, agent_by_name, agent_keys, issues)
    return {
        "config": {
            "providers": {k: providers_file[k] for k in
                          ("path", "exists", "error", "duplicate_keys")},
            "agents": {k: agents_file[k] for k in
                       ("path", "exists", "error", "duplicate_keys")},
            "life": {k: life_file[k] for k in
                     ("path", "exists", "error", "duplicate_keys")},
            "secrets": {
                source_name: {"path": state["path"],
                              "exists": state["exists"],
                              "error": state["error"]}
                for source_name, state in secret_files},
        },
        "registry": {"source": source, "default": default_name,
                     "egress": egress_name,
                     "provider_count": len(provider_rows)},
        "providers": provider_rows,
        "agents": agents_summary,
        "gateway": gateway_summary,
        "magpie": magpie_summary,
        "issues": issues,
        "note": "不联网、不探活：endpoint 只报形状摘要，密钥只报"
                "设置与否与来源；preset 只作参照",
    }


def _warnings_switches(sw: dict, cfg: dict, dep: dict, warn) -> None:
    """开关与依赖错配告警。"""
    if sw["guardrails"]["effective"] == "off":
        warn("guardrails_off", "guardrails 全关（output 密钥护栏不在岗）",
             "确认是有意关闭；恢复删 AGENT_STACK_GUARDRAILS 或设 output,input")
    if sw["a2a_delegate"]["effective"] and not cfg["a2a_delegates"]["exists"]:
        warn("a2a_delegate_no_config",
             "A2A 委派开关开但 a2a-delegates.json 不存在，委派永不命中",
             "由 config/a2a-delegates.example.json 复制声明，或关开关")
    if sw["tool_approval"]["effective"] and not cfg["tool_approval"]["exists"]:
        warn("tool_approval_no_policy",
             "工具审批开但无 tool-approval.json，只走动词分类（写/执行/外发/未知需审批）",
             "需要声明式 allow/deny/ask 时由 example 复制配置")
    otel_dep = dep.get("otel_sdk") or {}
    if sw["otel_endpoint"]["effective"] \
            and not otel_dep.get("trace_ready"):
        warn("otel_no_sdk",
             "配了 OTEL endpoint 但 OTel 管线未就绪"
             f"（{otel_dep.get('shape_status') or 'unknown'}），"
             "只降级不上报",
             "装可选依赖 extras（otel，sdk+exporter 齐备）或撤 endpoint")
    if sw["otel_metrics_endpoint"]["effective"] \
            and not otel_dep.get("metrics_ready"):
        warn("otel_metrics_no_sdk",
             "配了 OTEL metrics endpoint 但 OTel 管线未就绪"
             f"（{otel_dep.get('shape_status') or 'unknown'}），"
             "只降级不上报",
             "装可选依赖 extras（otel，sdk+exporter 齐备）"
             "或撤 AGENT_STACK_OTEL_METRICS_ENDPOINT")
    orca_dep = dep.get("orca_cli") or {}
    orca_ver = orca_dep.get("version") or {}
    if orca_dep.get("available") and orca_ver.get("status") in (
            "drift", "unpinned", "unknown"):
        warn(f"orca_version_{orca_ver['status']}",
             orca_ver.get("warning") or "Orca 版本状态未知",
             "实测通过 Orca 契约测试后把版本写进 "
             "AGENT_STACK_ORCA_PINNED_VERSION（或驱动 "
             "opts.pinned_version）；版本变更先跑契约测试再更新 pin")
    hermes_dep = dep.get("hermes_cli") or {}
    hermes_ver = hermes_dep.get("version") or {}
    if hermes_dep.get("engine") == "hermes" \
            and not hermes_dep.get("available"):
        warn("hermes_cli_missing",
             "默认执行引擎 Hermes 缺失"
             f"（{hermes_dep.get('command') or '未解析'} 不存在或"
             "不可执行），CLI 会话必失败",
             "安装 Hermes，或设 HERMES_BIN/config/runtime.json 的 "
             "bin 指向 agent CLI，或改 engine=command 模板/"
             "http/mailbox/api 驱动（已全走外部驱动可忽略）")
    elif hermes_dep.get("available") \
            and hermes_ver.get("status") == "unknown":
        warn("hermes_version_unknown",
             hermes_ver.get("warning") or "Hermes 版本探不到",
             "手工跑 hermes --version 核对；命令在场但版本未知，"
             "升级/排障时无从比对")
    if sw["tokenizer"]["effective"] == "tiktoken" \
            and not dep["tiktoken"]["available"]:
        warn("tokenizer_no_tiktoken",
             "AGENT_STACK_TOKENIZER=tiktoken 但未装 tiktoken，降级字符口径",
             "装 tiktoken 或撤该 env")
    if "双键只到位一键" in sw["ast_fallback"]["note"]:
        warn("ast_fallback_half_key",
             "AST 降级双键只到位一键，未启用（这是设计，不是故障）",
             "真要降级须同时设 AGENT_STACK_AST_FALLBACK=1 与 ACK=not-a-sandbox")
    if sw["ledger_rotation"]["note"].startswith("配置错误"):
        warn("ledger_rotation_config_error",
             "账本轮转配置错误，五本账本轮不轮转、只追加/整表"
             "重写会继续涨"
             f"（{sw['ledger_rotation']['note']}）",
             "修 AGENT_STACK_LEDGER_ROTATION/_MAX_LINES/"
             "_MAX_BYTES/_KEEP_SEGMENTS env")
    if sw["agent_card"]["raw"] == "partial":
        warn("agent_card_partial",
             "agent-card 只配了 DESCRIPTION/URL 之一，well-known 路由回 503",
             "两个都配或都撤")


def _warnings_a2a(sw: dict, a2a: dict, out: list, warn) -> None:
    """A2A 声明与委派/推送账本告警。"""
    if a2a:
        rows = a2a["delegates"].get("delegates") or []
        for row in rows:
            for issue in row["issues"]:
                if issue["level"] in ("warn", "error"):
                    out.append({"code": f"a2a_{issue['code']}:{row['name']}",
                                "level": issue["level"],
                                "message": issue["message"],
                                "remedy": issue["remedy"]})
        declared = [r for r in rows if r["oauth_declared"]]
        if declared and not sw["a2a_delegate"]["effective"]:
            warn("a2a_oauth_declared_delegate_off",
                 "delegate 声明了 oauth 字段但 AGENT_STACK_A2A_DELEGATE"
                 " 未开，委派永不命中、oauth 配置闲置",
                 "开委派开关，或撤 oauth 字段声明")
        if rows and not sw["a2a_client"]["effective"]:
            warn("a2a_delegates_client_off",
                 "已声明 delegate 但 AGENT_STACK_A2A_CLIENT=off 硬拉闸，"
                 "委派联网前必被拒",
                 "撤拉闸，或撤 delegate 声明")
        for issue in a2a["own_card"]["issues"]:
            if issue["level"] in ("warn", "error"):
                out.append({"code": f"a2a_{issue['code']}",
                            "level": issue["level"],
                            "message": issue["message"],
                            "remedy": issue["remedy"]})
        push = a2a["push_ledger"]
        if push.get("error"):
            out.append({"code": "a2a_push_ledger_unreadable",
                        "level": "error",
                        "message": f"push 账本读不出来：{push['error']}",
                        "remedy": f"查 {push['path']} 权限/形状"})
        elif (push.get("bad_rows") or 0) > 0:
            warn("a2a_push_ledger_bad_rows",
                 f"push 账本有 {push['bad_rows']} 行坏账（计数跳过，"
                 "未静默当没发生）",
                 f"看 {push['path']} 坏行处置")
        if a2a["push_hints_enabled"] and push.get("exists") is False:
            warn("a2a_push_hints_no_ledger",
                 "push hints 开但账本不存在（从未收到回调或路径不对），"
                 "互斥提示永不命中",
                 "确认 gateway push 回调真在收，或关 hints")


def _warnings_triggers_ledgers(triggers: dict | None, ledgers: dict | None,
                               out: list, warn) -> None:
    """触发源与各账本可读性/坏账/拒绝趋势告警。"""
    if triggers:
        for row in triggers.get("sources") or []:
            for issue in row["issues"]:
                if issue["level"] in ("warn", "error"):
                    out.append({
                        "code": f"trigger_{issue['code']}:{row['name']}",
                        "level": issue["level"],
                        "message": issue["message"],
                        "remedy": issue["remedy"]})
        tledger = triggers.get("ledger") or {}
        if tledger.get("error"):
            out.append({"code": "trigger_ledger_unreadable",
                        "level": "error",
                        "message": "受理账本读不出来："
                                   f"{tledger['error']}"
                                   "（dispatch 落账会明确失败）",
                        "remedy": f"查 {tledger.get('path')} "
                                  "权限/形状，或 "
                                  "AGENT_STACK_TRIGGER_LEDGER "
                                  "改路径/关闭"})
        elif (tledger.get("bad_rows") or 0) > 0:
            warn("trigger_ledger_bad_rows",
                 f"受理账本有 {tledger['bad_rows']} 行坏账"
                 "（计数跳过，未静默当没发生）",
                 f"看 {tledger.get('path')} 坏行处置")
    if ledgers:
        for row in ledgers.get("ledgers") or []:
            # decision/audit/denial 账本无其它面代报：读不出/
            # 坏行在本面直接进 warnings（trigger/push 已由
            # 各自面报，不重复）。
            if row["name"] in ("decision", "audit", "denial") \
                    and row.get("error"):
                tail = ("（pending 计数未知，阻塞面可能漏读）"
                        if row["name"] == "decision"
                        else "（审计历史计数未知）"
                        if row["name"] == "audit"
                        else "（历史拒绝计数未知，落账会挂 "
                             "ledger_error 明说）")
                out.append({
                    "code": f"{row['name']}_ledger_unreadable",
                    "level": "error",
                    "message": f"{row['label']}读不出来："
                               f"{row['error']}{tail}",
                    "remedy": f"查 {row.get('path')} 权限/形状"})
            elif row["name"] in ("decision", "audit", "denial") \
                    and (row.get("bad_rows") or 0) > 0:
                warn(f"{row['name']}_ledger_bad_rows",
                     f"{row['label']}有 {row['bad_rows']} 行"
                     "坏账（计数跳过，未静默当没发生）",
                     f"看 {row.get('path')} 坏行处置")
            if row["name"] == "denial":
                trend = row.get("trend") or {}
                cats = trend.get("categories") or {}
                for cat in trend.get("triggered_categories") or []:
                    c = cats.get(cat) or {}
                    warn(f"denial_category_surge:{cat}",
                         f"通信拒绝分类 {cat} 激增：近 "
                         f"{trend.get('window_minutes')} 分钟 "
                         f"{c.get('recent')} 次（基线每小时均值 "
                         f"{c.get('baseline_per_hour')}，"
                         f"{c.get('reason')}；锚点 "
                         f"{trend.get('anchor_at')}，阈值未实测"
                         "标定）",
                         "查发送方是否越权试探或矩阵声明漏边："
                         "控制台 handoff 面拒绝真账 recent/pairs，"
                         "确认后调 AGENT_STACK_COMM_FLOWS 或"
                         "AGENT_STACK_DENIAL_TREND_* 阈值")
                if trend.get("status") == "config_error":
                    warn("denial_trend_config_error",
                         "拒绝趋势阈值配置错误，激增判定未知："
                         + "；".join(trend.get("errors") or []),
                         "修正 AGENT_STACK_DENIAL_TREND_* env")
            for issue in row["issues"]:
                if issue["code"] in ("ledger_size_over_threshold",
                                     "ledger_lines_over_threshold"):
                    out.append({
                        "code": f"{issue['code']}:{row['name']}",
                        "level": issue["level"],
                        "message": issue["message"],
                        "remedy": issue["remedy"]})


def _warnings(switches: list[dict], configs: list[dict],
              deps: list[dict], a2a: dict | None = None,
              triggers: dict | None = None,
              ledgers: dict | None = None,
              session: dict | None = None,
              gateway: dict | None = None) -> list[dict]:
    """开关与配置/依赖错配：开了没配、配了没装、半开。"""
    sw = {s["name"]: s for s in switches}
    cfg = {c["name"]: c for c in configs}
    dep = {d["name"]: d for d in deps}
    out = []

    def warn(code: str, message: str, remedy: str) -> None:
        out.append({"code": code, "level": "warn",
                    "message": message, "remedy": remedy})

    _warnings_switches(sw, cfg, dep, warn)
    if a2a:
        _warnings_a2a(sw, a2a, out, warn)
    if triggers or ledgers:
        _warnings_triggers_ledgers(triggers, ledgers, out, warn)
    if session:
        for issue in session.get("issues") or []:
            if issue["level"] in ("warn", "error"):
                out.append({"code": issue["code"],
                            "level": issue["level"],
                            "message": issue["message"],
                            "remedy": issue["remedy"]})
    if gateway:
        for issue in gateway.get("issues") or []:
            if issue["level"] in ("warn", "error"):
                scope = issue.get("scope") or ""
                out.append({
                    "code": f"model_gateway_{issue['code']}"
                            + (f":{scope}" if scope else ""),
                    "level": issue["level"],
                    "message": issue["message"],
                    "remedy": issue["remedy"]})
    for c in configs:
        if c["level"] == "error":
            out.append({"code": f"config_error:{c['name']}",
                        "level": "error",
                        "message": f"{c['name']} 配置校验失败：{c['error']}",
                        "remedy": f"修 {c['path']}（loader 当场报错口径）"})
    return out

# 九面耗时剖面的面名/中文名与慢面 remedy（第五十二批）：面名与
# snapshot 键同名，定位时对得上；remedy 只指本面最常见的慢因，
# 不替人下结论。
_PERF_FACES = (
    ("switches", "开关面",
     "纯 env 解析，慢说明机器负载异常，先看系统负载再怀疑本面"),
    ("configs", "配置面",
     "三份可选配置 loader 校验，慢看配置体积与文件系统延迟"),
    ("dependencies", "可选依赖面",
     "含 Orca/Hermes --version 子进程等待（各 10 秒超时上限），"
     "慢多半是 CLI 启动慢/卡住，手工跑 --version 核对"),
    ("ledger", "账本隔离面",
     "topic/unit 隔离扫描（有界），慢看 topic 数与 store 所在"
     "文件系统"),
    ("a2a", "A2A/OAuth 面",
     "delegate 配置校验 + push 账本窗口扫描，慢看账本大小与"
     "轮转状态（账本文件面）"),
    ("triggers", "triggers 面",
     "触发源配置校验 + 受理账本窗口扫描，慢看账本大小与轮转"
     "状态（账本文件面）"),
    ("ledgers", "账本文件面",
     "五本账文件扫描（decision 全保留段），慢看各账大小/段数，"
     "轮转未生效先修轮转（本面 issues 有归因）"),
    ("session_items", "session_items 库面",
     "SQLite 聚合计数，慢看库大小/session 数，存量库可跑"
     " scripts/session-vacuum.py 维护入口"),
    ("model_gateway", "模型 gateway/magpie 面",
     "四处配置只读互核不联网，慢看配置体积与密钥文件读取延迟"),
)


def _perf_threshold(env: dict | None) -> tuple[float, str, str | None]:
    """慢面阈值：env 覆盖 > 默认；写错回默认并带错误说明。"""
    e = dict(os.environ) if env is None else dict(env)
    raw = _raw(e, "AGENT_STACK_DOCTOR_PERF_WARN_MS")
    if not raw:
        return PERF_WARN_MS, "default", None
    try:
        value = float(raw)
    except ValueError:
        return PERF_WARN_MS, "default_after_config_error", \
            f"AGENT_STACK_DOCTOR_PERF_WARN_MS={raw!r} 不是数字"
    if not 0 < value <= _PERF_WARN_MS_MAX:
        return PERF_WARN_MS, "default_after_config_error", \
            (f"AGENT_STACK_DOCTOR_PERF_WARN_MS={raw!r} 不在"
             f" (0, {_PERF_WARN_MS_MAX:g}] ms 内")
    return value, "env", None


def _timed_face(rows: list[dict], name: str, label: str,
                threshold_ms: float, fn):
    """跑一面并记墙钟耗时；面内异常照旧上抛，不吞不改语义。"""
    start = time.perf_counter()
    result = fn()
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    rows.append({"name": name, "label": label,
                 "elapsed_ms": round(elapsed_ms, 3),
                 "slow": elapsed_ms > threshold_ms})
    return result


def _performance_profile(rows: list[dict], total_ms: float,
                         threshold_ms: float, threshold_source: str,
                         threshold_error: str | None) -> dict:
    slowest = max(rows, key=lambda r: r["elapsed_ms"]) if rows \
        else None
    return {
        "faces": rows,
        "total_ms": round(total_ms, 3),
        "faces_total_ms": round(
            sum(r["elapsed_ms"] for r in rows), 3),
        "slowest_face": slowest["name"] if slowest else None,
        "slowest_ms": slowest["elapsed_ms"] if slowest else None,
        "warn_threshold_ms": threshold_ms,
        "threshold_source": threshold_source,
        "threshold_error": threshold_error,
        "slow_faces": [r["name"] for r in rows if r["slow"]],
        "note": "单次运行墙钟实测（含子进程 --version 等待），"
                "受机器负载影响，只作定位慢面的证据；"
                "total_ms 含 warnings 汇总，faces_total_ms "
                "为九面之和",
    }


def _perf_warnings(profile: dict) -> list[dict]:
    out = []
    if profile["threshold_error"]:
        out.append({
            "code": "doctor_perf_threshold_config_error",
            "level": "warn",
            "message": f"慢面阈值配置错误：{profile['threshold_error']}，"
                       f"已回默认 {PERF_WARN_MS:g} ms",
            "remedy": "把 AGENT_STACK_DOCTOR_PERF_WARN_MS 设为"
                      "正数毫秒或撤掉用默认"})
    remedies = {name: remedy for name, _label, remedy in _PERF_FACES}
    for row in profile["faces"]:
        if row["slow"]:
            out.append({
                "code": f"doctor_slow_face:{row['name']}",
                "level": "warn",
                "message": f"doctor {row['label']}耗时 "
                           f"{row['elapsed_ms']:g} ms，超慢面阈值 "
                           f"{profile['warn_threshold_ms']:g} ms",
                "remedy": remedies.get(
                    row["name"],
                    "看 performance 剖面定位慢面；慢机/大账本可调"
                    " AGENT_STACK_DOCTOR_PERF_WARN_MS 放宽")})
    return out


def snapshot(store: TopicStore | None = None,
             env: dict | None = None,
             config_dir: Path | str | None = None) -> dict:
    """九面汇总 + warnings + performance 剖面 + schema_version。只读。"""
    total_start = time.perf_counter()
    threshold_ms, threshold_source, threshold_error = \
        _perf_threshold(env)
    rows: list[dict] = []
    labels = {name: label for name, label, _r in _PERF_FACES}

    def timed(name, fn):
        return _timed_face(rows, name, labels[name],
                           threshold_ms, fn)

    switches = timed("switches", lambda: switch_states(env))
    configs = timed("configs",
                    lambda: config_states(env, config_dir))
    deps = timed("dependencies",
                 lambda: dependency_states(env,
                                           config_dir=config_dir))
    ledger = timed("ledger", lambda: ledger_isolation(store))
    a2a = timed("a2a", lambda: a2a_states(env, config_dir))
    triggers = timed("triggers",
                     lambda: trigger_states(env, config_dir))
    ledgers = timed("ledgers",
                    lambda: ledger_states(env, a2a=a2a,
                                          triggers=triggers))
    session = timed("session_items", lambda: session_states(env))
    gateway = timed("model_gateway",
                    lambda: gateway_states(env, config_dir))
    warnings = _warnings(switches, configs, deps, a2a, triggers,
                         ledgers, session, gateway)
    if (ledger.get("corrupt_topics") or 0) > 0 \
            or (ledger.get("corrupt_units") or 0) > 0:
        warnings.append({
            "code": "ledger_isolation_nonempty", "level": "warn",
            "message": f"隔离清单非空：坏 topic {ledger['corrupt_topics']}、"
                       f"坏 unit {ledger['corrupt_units']}"
                       f"（扫描 {ledger['topics_scanned']} topic）",
            "remedy": "看 store corrupt_topics/corrupt_units 清单逐个处置"})
    profile = _performance_profile(
        rows, (time.perf_counter() - total_start) * 1000.0,
        threshold_ms, threshold_source, threshold_error)
    warnings.extend(_perf_warnings(profile))
    level = "error" if any(w["level"] == "error" for w in warnings) \
        else "warn" if warnings else "ok"
    return {"schema_version": SNAPSHOT_SCHEMA_VERSION,
            "level": level, "switches": switches, "configs": configs,
            "dependencies": deps, "ledger": ledger, "a2a": a2a,
            "triggers": triggers, "ledgers": ledgers,
            "session_items": session, "model_gateway": gateway,
            "performance": profile,
            "warnings": warnings}


# snapshot 契约的顶层形状（第五十三批）：list 面与 dict 面分开
# 钉类型；未知新键允许（同版本加法演进，消费方忽略不认识的
# 键），已有键缺失/改类型是契约破坏，校验当场报。
_SNAPSHOT_LIST_KEYS = ("switches", "configs", "dependencies",
                       "warnings")
_SNAPSHOT_DICT_KEYS = ("ledger", "a2a", "triggers", "ledgers",
                       "session_items", "model_gateway",
                       "performance")
_SNAPSHOT_LEVELS = ("ok", "warn", "error")


def validate_snapshot(snap, *, allow_legacy: bool = False) -> list:
    """校验 snapshot 是否符合当前 JSON 契约，返回错误清单（空=过）。

    allow_legacy=True 时无 schema_version 的版本化前遗留形状
    不因缺版本报错（核心键仍全查）；默认严格，缺版本即报错。
    高于支持版本的 snapshot 明确报错不硬读——新契约可能已
    改语义，消费方须先升级。JSON 不可序列化同样是契约破坏
    （--json 发不出去），一并报。
    """
    errors: list[str] = []
    if not isinstance(snap, dict):
        return [f"snapshot 不是 dict（{type(snap).__name__}）"]
    version = snap.get("schema_version")
    if version is None:
        if not allow_legacy:
            errors.append(
                "缺 schema_version（版本化前遗留形状，"
                "不能假装当前契约；尽力读核心键用 allow_legacy）")
    elif isinstance(version, bool) or not isinstance(version, int):
        errors.append(f"schema_version 不是整数（{version!r}）")
    elif version < 1:
        errors.append(f"schema_version 非法（{version}）")
    elif version > SNAPSHOT_SCHEMA_VERSION:
        errors.append(
            f"schema_version={version} 高于本模块支持的 "
            f"{SNAPSHOT_SCHEMA_VERSION}，先升级消费方再读")
    if snap.get("level") not in _SNAPSHOT_LEVELS:
        errors.append(f"level 非法（{snap.get('level')!r}，"
                      f"应在 {_SNAPSHOT_LEVELS} 内）")
    for key in _SNAPSHOT_LIST_KEYS:
        if not isinstance(snap.get(key), list):
            errors.append(f"{key} 缺失或不是 list")
    for key in _SNAPSHOT_DICT_KEYS:
        if not isinstance(snap.get(key), dict):
            errors.append(f"{key} 缺失或不是 dict")
    warnings = snap.get("warnings")
    if isinstance(warnings, list):
        for i, w in enumerate(warnings):
            if not isinstance(w, dict) or any(
                    not isinstance(w.get(k), str)
                    for k in ("code", "level", "message", "remedy")):
                errors.append(
                    f"warnings[{i}] 形状坏（须含字符串 "
                    "code/level/message/remedy）")
            elif w["level"] not in ("warn", "error"):
                errors.append(f"warnings[{i}].level 非法"
                              f"（{w['level']!r}）")
    perf = snap.get("performance")
    if isinstance(perf, dict) and not isinstance(
            perf.get("faces"), list):
        errors.append("performance.faces 缺失或不是 list")
    try:
        json.dumps(snap, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        errors.append(f"JSON 不可序列化：{exc}")
    return errors


def schema_compatibility(snap) -> dict:
    """消费方判 snapshot 契约状态：current/legacy/newer/invalid。

    只判版本面不查全形状（全查用 validate_snapshot）；legacy
    是无 schema_version 但带核心键的版本化前遗留形状，只能
    尽力读、不能假装当前契约。
    """
    base = {"supported_schema_version": SNAPSHOT_SCHEMA_VERSION}
    if not isinstance(snap, dict):
        return {**base, "status": "invalid", "schema_version": None,
                "note": "snapshot 不是 dict"}
    version = snap.get("schema_version")
    if version is None:
        core = ("level", "switches", "configs", "dependencies",
                "ledger", "warnings")
        if all(k in snap for k in core):
            return {**base, "status": "legacy_unversioned",
                    "schema_version": None,
                    "note": "版本化前遗留形状，只能尽力读核心键，"
                            "新面/新键可能缺席"}
        return {**base, "status": "invalid", "schema_version": None,
                "note": "缺 schema_version 且核心键不全"}
    if isinstance(version, bool) or not isinstance(version, int) \
            or version < 1:
        return {**base, "status": "invalid",
                "schema_version": version,
                "note": "schema_version 不是正整数"}
    if version > SNAPSHOT_SCHEMA_VERSION:
        return {**base, "status": "newer",
                "schema_version": version,
                "note": "高于本模块支持版本，先升级消费方再读，"
                        "不硬读新契约"}
    return {**base, "status": "current", "schema_version": version,
            "note": "当前契约；同版本只做加法，未知键忽略"}


# snapshot diff（第五十四批）：两份 snapshot 的状态变化摘要。
# diff 自身形状带版本，同 snapshot 契约口径：同版本只做加法。
DIFF_SCHEMA_VERSION = 1
# snapshot 历史存档（第五十六批）：显式 opt-in 才写盘，默认
# 只读不变。保留份数默认 20，须 ≥1（至少留最新一份给
# --diff-latest 作上一份）。
HISTORY_DIR_ENV = "AGENT_STACK_DOCTOR_HISTORY_DIR"
HISTORY_KEEP_ENV = "AGENT_STACK_DOCTOR_HISTORY_KEEP"
HISTORY_KEEP_DEFAULT = 20
# doctor 历史趋势（第五十七批）：趋势形状带版本，同 diff
# 口径同版本只做加法；默认最多读最近 100 份存档（keep 默认
# 20，100 已覆盖放大保留的部署），截断时省略数明说不静默。
TREND_SCHEMA_VERSION = 1
TREND_DEFAULT_LIMIT = 100
_TREND_CODE_CAP = 50
# doctor 趋势告警（第五十八批）：连续 worsened 默认 ≥1 步
# （ok→warn 即触发；设 2 则须 ok→warn→error），新 error
# code 持续默认 ≥3 份相邻存档。阈值是口径选择非实测标定，
# 部署方按存档频率调（存档越密，持续份数应越大）。
TREND_ALERT_DEFAULT_WORSENED_STEPS = 1
TREND_ALERT_DEFAULT_ERROR_STREAK = 3
# doctor 趋势导出（第五十九批）：导出行形状带版本，同 trend
# 口径同版本只做加法；CSV/JSONL 同行同列，列序即 CSV 表头。
TREND_EXPORT_SCHEMA_VERSION = 1
TREND_EXPORT_FORMATS = ("csv", "jsonl")
# doctor 趋势导出周期轮转（第六十二批）：目录显式 opt-in
# （flag 或 env）才创建/写盘；保留份数默认 20 同历史存档，
# 须 ≥1（至少留最新一份导出）。轮转按格式分开计：csv 与
# jsonl 各留 keep 份，互不挤占。
EXPORT_DIR_ENV = "AGENT_STACK_DOCTOR_EXPORT_DIR"
EXPORT_KEEP_ENV = "AGENT_STACK_DOCTOR_EXPORT_KEEP"
EXPORT_KEEP_DEFAULT = 20
_TREND_EXPORT_NAME = re.compile(
    r"^trend-export-\d{8}T\d{6}\.\d{6}Z-\d{4}\.(csv|jsonl)$")
_TREND_EXPORT_LIST_CAP = 50
_TREND_EXPORT_COLUMNS = (
    "export_schema_version", "kind", "index", "name",
    "timestamp", "schema_version", "compatibility", "level",
    "warnings_total", "warnings_warn", "warnings_error",
    "warnings_malformed", "warning_codes", "error_codes",
    "slow_faces", "slowest_face", "total_ms",
    "warn_threshold_ms", "skipped_code", "skipped_reason",
    "archives_total", "included", "skipped_count",
    "omitted_older", "legacy_count", "direction",
    "latest_level", "alerts_triggered", "alert_reasons",
    "errors")
_HISTORY_NAME = re.compile(
    r"^snapshot-\d{8}T\d{6}\.\d{6}Z(-\d{4})?\.json$")
_DIFF_FACES = tuple(name for name, _label, _r in _PERF_FACES) \
    + ("performance",)
_DIFF_FACE_LABELS = {name: label for name, label, _r in _PERF_FACES}
_DIFF_FACE_LABELS["performance"] = "耗时剖面"
# 墙钟抖动键：单次实测噪声，进 diff 只会每次全红，排除并明说。
_DIFF_VOLATILE_KEYS = frozenset(
    ("elapsed_ms", "total_ms", "faces_total_ms", "slowest_ms"))
_DIFF_ENTRY_CAP = 200
_DIFF_VALUE_LIMIT = 120
_DIFF_SENSITIVE_KEY = re.compile(
    r"secret|token|password|passwd|credential|api[_-]?key"
    r"|authorization|private[_-]?key", re.IGNORECASE)
_DIFF_PATH = re.compile(r"(?:~|/[\w.\-]+)(?:/[\w.\-]+)+/?")
_LEVEL_RANK = {"ok": 0, "warn": 1, "error": 2}


def _diff_text(value: str) -> str:
    """diff 自由文本脱敏：密钥打码 + 绝对路径只留末段 + 截断。"""
    from agent_stack.ports.obslog import redact
    out = redact(str(value))
    out = _DIFF_PATH.sub(
        lambda m: "…/" + m.group(0).rstrip("/").rsplit("/", 1)[-1],
        out)
    if len(out) > _DIFF_VALUE_LIMIT:
        out = out[:_DIFF_VALUE_LIMIT] + "…[截断]"
    return out


def _diff_value(key: str, value):
    """diff 条目里的值：标量脱敏后给，容器只报形状不回显。"""
    if isinstance(value, bool) or value is None \
            or isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        if _DIFF_SENSITIVE_KEY.search(key) and not key.endswith(
                ("_env", "_name")):
            return "[已脱敏]"
        return _diff_text(value)
    if isinstance(value, dict):
        return {"type": "dict", "keys": len(value)}
    if isinstance(value, list):
        return {"type": "list", "items": len(value)}
    return _diff_text(str(value))


def _diff_equal(before, after) -> bool:
    # bool 是 int 子类：1 与 True 不是同一状态，类型不同即变化。
    if isinstance(before, bool) != isinstance(after, bool):
        return False
    return before == after


def _diff_walk(path: str, key: str, before, after,
               entries: list, state: dict) -> None:
    if _diff_equal(before, after):
        return
    if len(entries) >= _DIFF_ENTRY_CAP:
        state["omitted"] += 1
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for k in sorted(set(before) | set(after), key=str):
            if k in _DIFF_VOLATILE_KEYS:
                continue
            child = f"{path}.{k}" if path else str(k)
            if k not in before:
                _diff_entry(entries, state, child, "added",
                            None, _diff_value(str(k), after[k]))
            elif k not in after:
                _diff_entry(entries, state, child, "removed",
                            _diff_value(str(k), before[k]), None)
            else:
                _diff_walk(child, str(k), before[k], after[k],
                           entries, state)
        return
    if isinstance(before, list) and isinstance(after, list):
        keyed_b = _diff_keyed_rows(before)
        keyed_a = _diff_keyed_rows(after)
        if keyed_b is not None and keyed_a is not None:
            for name in sorted(set(keyed_b) | set(keyed_a)):
                child = f"{path}[{_diff_text(name)}]"
                if name not in keyed_b:
                    _diff_entry(entries, state, child, "added",
                                None, _diff_value(key, keyed_a[name]))
                elif name not in keyed_a:
                    _diff_entry(entries, state, child, "removed",
                                _diff_value(key, keyed_b[name]), None)
                else:
                    _diff_walk(child, key, keyed_b[name],
                               keyed_a[name], entries, state)
            return
        if len(before) == len(after):
            for i, (b, a) in enumerate(zip(before, after)):
                _diff_walk(f"{path}[{i}]", key, b, a, entries, state)
            return
    _diff_entry(entries, state, path, "changed",
                _diff_value(key, before), _diff_value(key, after))


def _diff_entry(entries: list, state: dict, path: str, kind: str,
                before, after) -> None:
    if len(entries) >= _DIFF_ENTRY_CAP:
        state["omitted"] += 1
        return
    entries.append({"path": path, "kind": kind,
                    "before": before, "after": after})


def _diff_keyed_rows(rows: list) -> dict | None:
    """list 行全带唯一字符串 name 时按 name 键匹配，否则 None。"""
    if not rows:
        return {}
    out = {}
    for row in rows:
        if not isinstance(row, dict) \
                or not isinstance(row.get("name"), str) \
                or row["name"] in out:
            return None
        out[row["name"]] = row
    return out


def _diff_warnings(before: list, after: list) -> dict:
    def group(rows):
        out: dict[str, list] = {}
        for w in rows:
            if isinstance(w, dict) and isinstance(w.get("code"), str):
                out.setdefault(w["code"], []).append(w)
        return out

    gb, ga = group(before), group(after)
    added, resolved, persisting = [], [], []
    for code in sorted(set(gb) | set(ga)):
        rows_b, rows_a = gb.get(code, []), ga.get(code, [])
        levels_b = sorted(str(w.get("level")) for w in rows_b)
        levels_a = sorted(str(w.get("level")) for w in rows_a)
        if not rows_b:
            added.append({
                "code": code, "count": len(rows_a),
                "levels": levels_a,
                "message": _diff_text(
                    str(rows_a[0].get("message") or ""))})
        elif not rows_a:
            resolved.append({
                "code": code, "count": len(rows_b),
                "levels": levels_b,
                "message": _diff_text(
                    str(rows_b[0].get("message") or ""))})
        else:
            persisting.append({
                "code": code,
                "count_before": len(rows_b),
                "count_after": len(rows_a),
                "levels_before": levels_b,
                "levels_after": levels_a,
                "level_changed": levels_b != levels_a})
    return {"added": added, "resolved": resolved,
            "persisting": persisting}


def _diff_side(snap) -> tuple[dict, list]:
    """一侧可比性：current 严查契约，legacy 尽力，余者不可比。"""
    compat = schema_compatibility(snap)
    side = {"schema_version": compat["schema_version"],
            "compatibility": compat["status"],
            "level": snap.get("level") if isinstance(snap, dict)
            else None}
    if compat["status"] == "current":
        return side, validate_snapshot(snap)
    if compat["status"] == "legacy_unversioned":
        return side, []
    return side, [f"{compat['status']}：{compat['note']}"]


def diff_snapshots(before, after) -> dict:
    """对比两份 doctor snapshot，返回脱敏变化摘要（只读纯函数）。

    comparable=False 时 errors 明说原因、faces/warnings 不
    硬比（空面不冒充无变化）。verdict：worsened（level 升档
    或新增/升级 error 警告）/ improved / changed（面有变化
    但 level 与 error 面未变差）/ unchanged / incomparable。
    """
    side_b, errors_b = _diff_side(before)
    side_a, errors_a = _diff_side(after)
    errors = [f"before {e}" for e in errors_b] \
        + [f"after {e}" for e in errors_a]
    notes = ["performance 墙钟耗时键（elapsed/total 等）不进 "
             "diff：单次实测噪声；slow_faces/阈值变化照报",
             "自由文本已脱敏（密钥打码、路径只留末段、敏感键"
             "整值脱敏），容器只报形状"]
    for tag, side in (("before", side_b), ("after", side_a)):
        if side["compatibility"] == "legacy_unversioned":
            notes.append(f"{tag} 是未版本化遗留形状：尽力比核心"
                         "键，缺席面按新增报")
    base = {"diff_schema_version": DIFF_SCHEMA_VERSION,
            "before": side_b, "after": side_a,
            "comparable": not errors, "errors": errors,
            "notes": notes}
    if errors:
        return {**base, "level": None, "warnings": None,
                "faces": {}, "summary": {"verdict": "incomparable",
                                         "faces_changed": [],
                                         "entries_total": 0,
                                         "omitted_total": 0}}
    rank_b = _LEVEL_RANK.get(before.get("level"), 0)
    rank_a = _LEVEL_RANK.get(after.get("level"), 0)
    direction = "worsened" if rank_a > rank_b else \
        "improved" if rank_a < rank_b else "same"
    warnings = _diff_warnings(before.get("warnings") or [],
                               after.get("warnings") or [])
    new_error = any("error" in w["levels"]
                    for w in warnings["added"]) or any(
        w["level_changed"] and "error" in w["levels_after"]
        and "error" not in w["levels_before"]
        for w in warnings["persisting"])
    faces: dict[str, dict] = {}
    state = {"omitted": 0}
    entries_total = 0
    for face in _DIFF_FACES:
        entries: list = []
        omitted_before = state["omitted"]
        if face not in before and face not in after:
            faces[face] = {"label": _DIFF_FACE_LABELS[face],
                           "changed": False, "entries": [],
                           "omitted": 0, "absent_both": True}
            continue
        if face not in before or face not in after:
            kind = "added" if face in after else "removed"
            present = after.get(face) if face in after \
                else before.get(face)
            _diff_entry(entries, state, face, kind,
                        None if kind == "added"
                        else _diff_value(face, present),
                        _diff_value(face, present)
                        if kind == "added" else None)
        else:
            _diff_walk(face, face, before[face], after[face],
                       entries, state)
        entries_total += len(entries)
        faces[face] = {"label": _DIFF_FACE_LABELS[face],
                       "changed": bool(entries)
                       or state["omitted"] > omitted_before,
                       "entries": entries,
                       "omitted": state["omitted"] - omitted_before}
    faces_changed = [f for f in _DIFF_FACES if faces[f]["changed"]]
    if direction == "worsened" or new_error:
        verdict = "worsened"
    elif direction == "improved":
        verdict = "improved"
    elif faces_changed or warnings["added"] \
            or warnings["resolved"]:
        verdict = "changed"
    else:
        verdict = "unchanged"
    return {**base,
            "level": {"before": before.get("level"),
                      "after": after.get("level"),
                      "direction": direction},
            "warnings": warnings, "faces": faces,
            "summary": {"verdict": verdict,
                        "faces_changed": faces_changed,
                        "entries_total": entries_total,
                        "omitted_total": state["omitted"],
                        "entry_cap": _DIFF_ENTRY_CAP}}


def _diff_fmt(value) -> str:
    if isinstance(value, dict) and set(value) == {"type", "keys"}:
        return f"<dict {value['keys']} 键>"
    if isinstance(value, dict) and set(value) == {"type", "items"}:
        return f"<list {value['items']} 项>"
    return json.dumps(value, ensure_ascii=False)


def render_diff_text(diff: dict) -> str:
    """diff_snapshots 结果的文本形态（已脱敏，可直接贴报告）。"""
    if not diff.get("comparable"):
        lines = ["swarm doctor diff: 不可比"]
        lines += [f"  - {e}" for e in diff.get("errors") or []]
        return "\n".join(lines)
    level = diff["level"]
    lines = [f"swarm doctor diff: {diff['summary']['verdict']}"
             f"（level {level['before']} → {level['after']}，"
             f"{level['direction']}）"]
    warnings = diff["warnings"]
    for tag, rows in (("新增警告", warnings["added"]),
                      ("消失警告", warnings["resolved"])):
        for w in rows:
            lines.append(f"  {tag} [{','.join(w['levels'])}] "
                         f"{w['code']} ×{w['count']}：{w['message']}")
    for w in warnings["persisting"]:
        if w["level_changed"] or w["count_before"] != w["count_after"]:
            lines.append(
                f"  持续警告 {w['code']}：×{w['count_before']}→"
                f"×{w['count_after']}，等级 "
                f"{','.join(w['levels_before'])}→"
                f"{','.join(w['levels_after'])}")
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
        lines.append("  无变化（墙钟耗时抖动不计）")
    return "\n".join(lines)


def _endpoint_desc(endpoint: dict | None) -> str:
    if not endpoint or not endpoint.get("set"):
        return "未设置"
    port = endpoint.get("port")
    return (f"{endpoint.get('scheme') or '未知scheme'}://"
            f"{endpoint.get('host_kind') or '未知host'}"
            + (f":{port}" if port else "")
            + f"/{endpoint.get('path_shape') or '未知path'}"
            + ("" if endpoint.get("valid") else "（形状非法）"))


def _credential_desc(credential: dict | None) -> str:
    if not credential:
        return "未知"
    if not credential.get("required"):
        return "免密钥" if credential.get("source") == "keyless" \
            else "未声明凭据"
    state = credential.get("set")
    label = "已设置" if state is True else "缺失" \
        if state is False else "未知"
    return f"{label}（来源 {credential.get('source')}）"


def _render_dependencies(snap: dict, lines: list[str]) -> None:
    lines.append("可选依赖:")
    for d in snap["dependencies"]:
        line = (f"  {d['name']}: "
                f"{'可用' if d['available'] else '未装/不在 PATH'}")
        if d["name"] == "agents_sdk" and d["available"]:
            line += (f"（版本 {d.get('version') or '未知'}"
                     "；形状面未 import 不探测，run 时核）")
        if d["name"] == "otel_sdk":
            dists = d.get("distributions") or {}
            parts = []
            for key in ("api", "sdk", "exporter"):
                dist = dists.get(key) or {}
                if dist.get("installed") is True:
                    parts.append(f"{key} {dist.get('version') or '未知'}")
                elif dist.get("installed") is False:
                    parts.append(f"{key} 未装")
                else:
                    parts.append(f"{key} 未知")
            line += (f"（{'、'.join(parts)}；状态 "
                     f"{d.get('shape_status') or '未知'}"
                     "；形状面未 import 不探测，flush 时核）")
        if d["name"] == "tiktoken" and d["available"]:
            line += (f"（版本 {d.get('version') or '未知'}"
                     f"、编码 {d.get('encoding') or '未知'}"
                     "；编码形状未 import 不探测）")
        ver = d.get("version") if d["name"] == "orca_cli" else None
        if isinstance(ver, dict):
            line += (f"（版本 {ver.get('detected_version') or '未知'}"
                     f"、pin {ver.get('pinned_version') or '未 pin'}"
                     f"、状态 {ver.get('status')}"
                     f"、命令面核实 {ver.get('verified_command_surface')}）")
        if d["name"] == "hermes_cli":
            hver = d.get("version") or {}
            line += (f"（引擎 {d.get('engine') or '未知'}"
                     f"、命令来源 {d.get('command_source') or '未知'}"
                     f"、版本 {hver.get('detected_version') or '未知'}"
                     f"、状态 {hver.get('status') or '未知'}）")
        lines.append(line)


def _render_a2a(snap: dict, lines: list[str]) -> None:
    a2a = snap.get("a2a") or {}
    if a2a:
        lines.append("A2A/OAuth:")
        d = a2a["delegates"]
        if d["error"]:
            lines.append(f"  delegates: 配置校验失败（{d['error']}）")
        elif not d["config_exists"]:
            lines.append("  delegates: 未声明")
        else:
            for r in d["delegates"]:
                lines.append(
                    f"  delegate {r['name']}: oauth "
                    f"{'已声明' if r['oauth_declared'] else '未声明'}、"
                    f"凭据 env {'齐' if r['oauth_ready'] else '缺'}"
                    "（只报存在性）")
        card = a2a["own_card"]
        lines.append(
            "  本机 card: " + (
                f"security 声明 {card['security_schemes'] or '无'}、"
                f"oauth {'声明' if card['declares_oauth'] else '未声明'}"
                if card["configured"] and card["valid"]
                else "校验失败" if card["configured"] else "未配置完整"))
        push = a2a["push_ledger"]
        lines.append(
            f"  push 账本: 有效 {push['valid_rows']}、坏行 "
            f"{push['bad_rows']}、终态 {push['final_rows']}、"
            f"task {push['distinct_tasks']}"
            + ("（窗口截断）" if push.get("truncated") else "")
            + f"，hints {'开' if a2a['push_hints_enabled'] else '关'}")


def _render_triggers(snap: dict, lines: list[str]) -> None:
    triggers = snap.get("triggers") or {}
    if triggers:
        lines.append("触发源:")
        if triggers["error"]:
            lines.append(f"  配置校验失败（{triggers['error']}）")
        elif not triggers["config_exists"]:
            lines.append("  未声明（无 triggers.json，行为不变）")
        elif not triggers["sources"]:
            lines.append("  无 enabled 源")
        else:
            for r in triggers["sources"]:
                secret = ("未配" if r["secret"] is None else
                          "已设置" if r["secret"]["set"] else "缺失")
                line = (f"  {r['name']}: {r['kind']}、签名 "
                        f"{r['signature_scheme_label']}、secret {secret}"
                        "（只报存在性）、payload "
                        f"{r['payload_shape']}")
                if r["slack_events"] is not None:
                    line += f"、slack_events {r['slack_events']}"
                    if r.get("slack_slash_enabled"):
                        line += ("、slack_slash_commands "
                                 f"{r['slack_slash_commands']}"
                                 "（ephemeral 应答，"
                                 "response_url 不回发）")
                    else:
                        line += "、slack slash 未开启（默认关）"
                if r.get("linear_events") is not None:
                    line += f"、linear_events {r['linear_events']}"
                    off = [ev for ev in r["linear_default_off_events"]
                           if ev in r["linear_events_disabled"]]
                    if off:
                        line += f"（默认关未开启 {off}）"
                if r.get("github_events") is not None:
                    line += f"、github_events {r['github_events']}"
                    off = [ev for ev in r["github_default_off_events"]
                           if ev in r["github_events_disabled"]]
                    if off:
                        line += f"（默认关未开启 {off}）"
                lines.append(line)
        tledger = triggers.get("ledger") or {}
        if tledger.get("disabled"):
            lines.append("  受理账本: 已关闭"
                         "（AGENT_STACK_TRIGGER_LEDGER=off，"
                         "dispatch 结果不落账）")
        elif tledger.get("error"):
            lines.append(f"  受理账本: 读不出来（{tledger['error']}）")
        elif tledger.get("count") is None:
            lines.append("  受理账本: 计数未知"
                         f"（{tledger.get('note') or '路径无从定位'}）")
        else:
            by = tledger.get("by_outcome") or {}
            entry = tledger.get("by_entry_outcome") or {}
            entry_n = tledger.get("entry_count") or 0
            lines.append(
                f"  受理账本: 共 {tledger['count']} 行"
                f"（dispatch 受理 {by.get('accepted', 0)}、"
                f"过滤 {by.get('filtered', 0)}、"
                f"拒绝 {by.get('rejected', 0)}"
                + (f"；入口层 {entry_n}：未知源 "
                   f"{entry.get('unknown_trigger', 0)}、配置坏 "
                   f"{entry.get('config_error', 0)}、challenge "
                   f"{entry.get('challenge', 0)}" if entry_n else "")
                + f"）、坏行 {tledger['bad_rows']}"
                + ("（窗口截断）" if tledger.get("truncated")
                   else ""))


def _render_ledgers(snap: dict, lines: list[str]) -> None:
    ledgers = snap.get("ledgers") or {}
    if ledgers:
        th = ledgers["thresholds"]
        rot_cfg = th.get("rotation") or {}
        if rot_cfg.get("error"):
            rot_desc = f"内置轮转配置错误（{rot_cfg['error']}）"
        elif rot_cfg.get("enabled"):
            rot_desc = (f"内置轮转开（≥{rot_cfg.get('max_lines')} 行/"
                        f"≥{rot_cfg.get('max_bytes')} 字节归档、保留 "
                        f"{rot_cfg.get('keep_segments')} 段）")
        else:
            rot_desc = "内置轮转已关闭（env）"
        lines.append(
            f"账本文件（{rot_desc}；警告阈值 大小≥{th['warn_bytes']} "
            f"字节/行数≥{th['warn_lines']}，扫描窗口 "
            f"{th['scan_window']} 行）:")
        for r in ledgers["ledgers"]:
            if r["path"] is None:
                lines.append(f"  {r['label']}: 路径无从定位，"
                             "大小/行数未知")
                continue
            size = ("未知" if r["size_bytes"] is None
                    else f"{r['size_bytes']} 字节")
            if r["disabled"]:
                state = "已关闭"
            elif r["error"]:
                state = f"读不出来（{r['error']}）"
            elif r["exists"] is False:
                state = "不存在（从未落账）"
            else:
                state = (f"总行 {r['total_lines']}、"
                         + ("窗口" if r.get("scan_window") else "")
                         + f"有效 {r['valid_rows']}、坏行 "
                           f"{r['bad_rows']}"
                         + ("、窗口截断" if r["truncated"] else ""))
                if r["name"] == "decision" \
                        and r.get("gate_counts") is not None:
                    gc = r["gate_counts"]
                    state += (f"、gate {r['gate_count']}（pending "
                              f"{gc['pending']}、expired "
                              f"{gc['expired']}、resolved "
                              f"{gc['resolved']}、cancelled "
                              f"{gc['cancelled']}"
                              + (f"、unknown {gc['unknown']}"
                                 if gc.get("unknown") else "")
                              + "，全保留段扫描）")
                if r["name"] == "audit" \
                        and r.get("action_counts") is not None:
                    def _dist(counts: dict) -> str:
                        shown = "、".join(
                            f"{k} {v}" for k, v in counts.items()
                            if v)
                        return shown or "无（窗口内数过为零）"
                    state += (f"、action 分布 "
                              f"{_dist(r['action_counts'])}"
                              f"；result 分布 "
                              f"{_dist(r['result_counts'])}"
                              "（尾部窗口）")
                    for field in ("who", "target"):
                        counts = r.get(f"{field}_counts")
                        if counts is not None:
                            state += (
                                f"；{field} 分布 {_dist(counts)}"
                                f"（distinct "
                                f"{r.get(f'{field}_distinct')}"
                                + (f"，清单封顶、其余 "
                                   f"{r.get(f'{field}_other_count')} 行"
                                   if r.get(f"{field}_truncated")
                                   else "")
                                + "）")
                    for field, zh in (("unknown_actions", "action"),
                                      ("unknown_results", "result")):
                        if r.get(field):
                            state += (f"；词表外 {zh} "
                                      f"{r[field]}"
                                      + ("（清单截断）" if r.get(
                                          f"{field}_truncated")
                                         else ""))
            if r["name"] == "denial" and r.get("trend"):
                tr_ = r["trend"]
                cats = tr_.get("categories") or {}
                top = max(cats.items(),
                          key=lambda kv: kv[1].get("recent") or 0,
                          default=(None, {}))
                state += (f"；拒绝趋势 {tr_.get('status')}"
                          + (f"（激增分类 "
                             f"{tr_.get('triggered_categories')}）"
                             if tr_.get("triggered") else
                             f"（近窗最多 {top[0]} "
                             f"{top[1].get('recent')} 次，锚点 "
                             f"{tr_.get('anchor_at')}）"
                             if top[0] else ""))
            rot = r["rotation"] or {}
            arch = ("归档探测未知" if rot.get("archive_count") is None
                    else f"归档 {rot['archive_count']} 个/"
                         f"{rot['archive_bytes']} 字节"
                         f"（内置段 {rot.get('built_in_archive_count')}、"
                         f"手工 {rot.get('manual_archive_count')}）")
            lines.append(f"  {r['label']}: {size}、{state}、{arch}"
                         f"（{r['path']}）")


def _render_session_items(snap: dict, lines: list[str]) -> None:
    session = snap.get("session_items") or {}
    if session:
        caps = session.get("default_caps") or {}
        cap_desc = (f"默认上限 {caps.get('max_items')} 条/"
                    f"{caps.get('max_bytes')} 字节/"
                    f"{caps.get('max_sessions')} session"
                    "（per-driver opts 可覆盖/关闭）")
        if session.get("path") is None:
            lines.append("session_items 库: 路径无从定位，"
                         f"大小/session 数/条数未知，{cap_desc}")
        elif session.get("error"):
            size = ("未知" if session.get("db_file_bytes") is None
                    else f"{session['db_file_bytes']} 字节")
            lines.append(
                f"session_items 库: 大小 {size}、读不出来"
                f"（{session['error']}），session 数/条数未知，"
                f"{cap_desc}（{session['path']}）")
        elif session.get("exists") is False:
            lines.append(
                "session_items 库: 不存在（从未启用或路径不对），"
                f"大小 0 字节、session 0、条目 0，{cap_desc}"
                f"（{session['path']}）")
        else:
            if session.get("evicted_sessions_total") is None:
                counter_desc = ("累计淘汰/裁剪未知"
                                "（meta 表未迁移或计数形状坏）")
            else:
                counter_desc = (
                    f"累计淘汰 {session['evicted_sessions_total']} "
                    f"session/{session['evicted_items_total']} 条、"
                    f"裁剪 {session['trimmed_items_total']} 条/"
                    f"{session['trimmed_payload_bytes_total']} 字节"
                    + (f"（自 {session['counters_since']} 起算）"
                       if session.get("counters_since") else ""))
            lines.append(
                f"session_items 库: 大小 "
                f"{session['db_file_bytes']} 字节"
                f"（主库 {session['size_bytes']}、WAL "
                f"{session['wal_bytes']}、SHM "
                f"{session['shm_bytes']}）、session "
                f"{session['sessions']}、条目 "
                f"{session['total_items']}、payload "
                f"{session['total_payload_bytes']} 字节、"
                f"单 session 最大 "
                f"{session['max_items_per_session']} 条/"
                f"{session['max_payload_bytes_per_session']} "
                f"字节、坏形状 {session['bad_shape_rows']} 行、"
                f"{counter_desc}、"
                f"journal {session['journal_mode']}、空闲页 "
                f"{session['freelist_bytes']} 字节，{cap_desc}"
                f"（{session['path']}）")


def _render_gateway(snap: dict, lines: list[str]) -> None:
    gateway = snap.get("model_gateway") or {}
    if gateway:
        registry = gateway.get("registry") or {}
        lines.append(
            "模型 gateway/magpie（不联网，endpoint 只报形状、"
            "密钥只报设置与否）:")
        lines.append(
            f"  providers: 来源 {registry.get('source')}、"
            f"default {registry.get('default') or '无'}、"
            f"egress {registry.get('egress') or '无'}、"
            f"共 {registry.get('provider_count')} 家")
        gw = gateway.get("gateway") or {}
        life = gw.get("life_gateway_url") or {}
        gw_url = gw.get("gateway_url") or {}
        lines.append(
            f"  gateway: provider "
            f"{'已声明' if gw.get('provider_declared') else '未声明'}"
            f"、endpoint {_endpoint_desc(gw.get('endpoint'))}"
            f"、凭据 {_credential_desc(gw.get('credential'))}"
            f"、可用 {gw.get('usable')}"
            f"、life gateway_url "
            f"{'已设置' if life.get('set') else '未设置'}"
            f"（与 provider 一致 {life.get('matches_provider')}）"
            f"、GATEWAY_URL "
            f"{'已设置' if gw_url.get('set') else '未设置'}"
            f"（来源 {gw_url.get('source') or '无'}、一致 "
            f"{gw_url.get('matches_provider')}）"
            f"、api-model 驱动 "
            f"{'已声明' if gw.get('agent_driver_declared') else '未声明'}"
            f"、一致性 {gw.get('consistent')}")
        magpie = gateway.get("magpie") or {}
        lines.append(
            f"  magpie: provider "
            f"{'已声明' if magpie.get('provider_declared') else '未声明'}"
            f"、direct {magpie.get('direct')}"
            f"、dynamic {magpie.get('dynamic')}"
            f"、endpoint {_endpoint_desc(magpie.get('endpoint'))}"
            f"、凭据 {_credential_desc(magpie.get('credential'))}"
            f"、agent 驱动 "
            f"{'已声明' if magpie.get('agent_declared') else '未声明'}"
            f"、endpoint 一致 {magpie.get('endpoint_match')}"
            f"、key env 一致 {magpie.get('key_env_match')}"
            f"、preset 一致 {magpie.get('provider_preset_match')}"
            f"、一致性 {magpie.get('consistent')}")
        for row in gateway.get("providers") or []:
            route = row.get("route") or {}
            lines.append(
                f"  provider {row['name']}: {row.get('role')}"
                f"、endpoint {_endpoint_desc(row.get('endpoint'))}"
                f"、凭据 {_credential_desc(row.get('credential'))}"
                f"、路由 {route.get('endpoint_provider')}"
                f"（{'/'.join(route.get('via') or [])}）"
                f"、可用 {route.get('usable')}")
        for row in (gateway.get("agents") or {}).get("drivers") \
                or []:
            if row.get("type") not in ("api", "http",
                                       "openai_agents",
                                       "agents_sdk"):
                continue
            cred = row.get("credential") or {}
            lines.append(
                f"  驱动 {row['name']}: {row.get('type')}"
                f"/{row.get('mode') or '-'}"
                f"、endpoint {_endpoint_desc(row.get('endpoint'))}"
                f"、api_key_env {cred.get('env') or '未声明'}"
                f"（进程 env {'已设置' if cred.get('set') else '缺失' if cred.get('set') is False else '不适用'}）"
                f"、选中 {row.get('selected')}")
        info_count = sum(1 for i in gateway.get("issues") or []
                         if i.get("level") == "info")
        if info_count:
            lines.append(f"  gateway 面 info 提示 {info_count} 条"
                         "（只记行内，不进 warnings）")


def _render_performance(snap: dict, lines: list[str]) -> None:
    perf = snap.get("performance") or {}
    if perf:
        lines.append(
            f"耗时剖面（单次墙钟，慢面阈值 "
            f"{perf['warn_threshold_ms']:g} ms"
            f"（{perf['threshold_source']}），总计 "
            f"{perf['total_ms']:g} ms、最慢 "
            f"{perf['slowest_face']} {perf['slowest_ms']:g} ms）:")
        for row in perf["faces"]:
            lines.append(
                f"  {row['name']}（{row['label']}）: "
                f"{row['elapsed_ms']:g} ms"
                + ("（慢，超阈值）" if row["slow"] else ""))
        if perf.get("threshold_error"):
            lines.append(f"  阈值配置错误：{perf['threshold_error']}，"
                         "已回默认")


def render_text(snap: dict) -> str:
    compat = schema_compatibility(snap)
    if compat["status"] == "current":
        schema_desc = f"schema v{compat['schema_version']}"
    elif compat["status"] == "legacy_unversioned":
        schema_desc = "schema 未版本化（遗留形状）"
    elif compat["status"] == "newer":
        schema_desc = (f"schema v{compat['schema_version']} "
                       "高于本模块支持版本")
    else:
        schema_desc = "schema 非法"
    lines = [f"swarm doctor: {snap['level']}（{schema_desc}）"]
    lines.append("开关:")
    for s in snap["switches"]:
        lines.append(f"  {s['name']}: {s['effective']}"
                     f"（默认 {s['default']}）"
                     + (f" — {s['note']}" if s["note"] else ""))
    lines.append("配置:")
    for c in snap["configs"]:
        state = f"{c['count']} 条" if c["exists"] and c["level"] == "ok" \
            else "校验失败" if c["exists"] else "不存在"
        lines.append(f"  {c['name']}: {state}（{c['path']}）")
    _render_dependencies(snap, lines)
    led = snap["ledger"]
    lines.append(f"账本隔离: 坏 topic {led['corrupt_topics']}、"
                 f"坏 unit {led['corrupt_units']}"
                 + ("（partial 扫描）" if led.get("partial") else ""))
    _render_a2a(snap, lines)
    _render_triggers(snap, lines)
    _render_ledgers(snap, lines)
    _render_session_items(snap, lines)
    _render_gateway(snap, lines)
    _render_performance(snap, lines)
    if snap["warnings"]:
        lines.append("警告:")
        for w in snap["warnings"]:
            lines.append(f"  [{w['level']}] {w['message']}"
                         f" → {w['remedy']}")
    return "\n".join(lines)


# snapshot 历史存档（第五十六批）：显式 opt-in 写盘。存档内容
# 就是 snapshot 原文（可直接喂 --diff），文件名带 UTC 时间戳
# 定序（不靠 mtime，拷贝/恢复不乱序）。原子落盘：先写同目录
# 临时文件 fsync，再 os.link 到唯一终名（已存在则换序号，
# 永不覆盖旧存档），最后删临时名。轮转只删严格命名存档，
# 外来文件永不碰。并发两进程同存：唯一命名不互覆，轮转
# 删已不存在文件忽略；不另加锁，与账本轮转纪律一致。


def list_history(history_dir: Path | str) -> list[Path]:
    """存档目录里严格命名的存档，旧→新（文件名时间序）。

    目录不存在返回空（还没存过档）；目录是文件/读不出抛
    OSError 由调用方明说，不冒充空历史。
    """
    root = Path(history_dir)
    if not root.exists():
        return []
    return sorted(
        (p for p in root.iterdir()
         if p.is_file() and _HISTORY_NAME.match(p.name)),
        key=lambda p: p.name)


def _keep_value(value, source: str,
                floor_note: str) -> tuple[int | None, str | None]:
    try:
        keep = int(str(value).strip())
    except (TypeError, ValueError):
        return None, f"{source} 不是整数（{value!r}）"
    if keep < 1:
        return None, f"{source} 须 ≥1（{keep}）；{floor_note}"
    return keep, None


def _history_keep(value, source: str) -> tuple[int | None, str | None]:
    return _keep_value(
        value, source, "至少保留最新一份给 --diff-latest 作上一份")


def archive_snapshot(snap, history_dir: Path | str,
                     keep: int = HISTORY_KEEP_DEFAULT,
                     now: datetime | None = None) -> dict:
    """把 snapshot 存进历史目录并轮转保留最近 keep 份。

    返回报告 dict（archived/name/pruned/kept/errors）；契约
    校验不过不存档（坏 snapshot 不进历史当基线）。写盘失败
    errors 明说、archived=False；轮转删失败不回滚已存档，
    errors 明说哪份没删掉。
    """
    result = {"archived": False, "name": None, "pruned": [],
              "kept": None, "keep": keep, "errors": []}
    keep_ok, err = _history_keep(keep, "keep")
    if err is not None:
        result["errors"].append(err)
        return result
    errors = validate_snapshot(snap)
    if errors:
        result["errors"].append(
            "snapshot 契约校验失败，不存档：" + "；".join(errors))
        return result
    root = Path(history_dir)
    stamp = (now or datetime.now(timezone.utc)).astimezone(
        timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    try:
        root.mkdir(parents=True, exist_ok=True)
        if not root.is_dir():
            raise NotADirectoryError(f"{root} 不是目录")
        payload = json.dumps(snap, ensure_ascii=False, indent=2)
        tmp = root / f".snapshot-{stamp}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                     0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            name = None
            for seq in range(10000):
                candidate = (f"snapshot-{stamp}.json" if seq == 0
                             else f"snapshot-{stamp}-{seq:04d}.json")
                try:
                    os.link(tmp, root / candidate)
                except FileExistsError:  # noqa: swallow（同名存档已在，换序号重试，永不覆盖）
                    continue
                name = candidate
                break
            if name is None:
                raise OSError("同时间戳存档序号耗尽，未存档")
        finally:
            try:
                tmp.unlink()
            except FileNotFoundError:  # noqa: swallow（临时名已被清理，存档本体已落盘）
                pass
    except OSError as exc:
        result["errors"].append(
            f"存档失败（{root}）：{exc.strerror or exc}")
        return result
    result["archived"] = True
    result["name"] = name
    try:
        entries = list_history(root)
    except OSError as exc:
        result["errors"].append(
            f"已存档 {name}，但列历史失败未轮转："
            f"{exc.strerror or exc}")
        return result
    excess = entries[:-keep] if len(entries) > keep else []
    for old in excess:
        try:
            old.unlink()
            result["pruned"].append(old.name)
        except FileNotFoundError:  # noqa: swallow（并发轮转已删，保留目的已达）
            pass
        except OSError as exc:
            result["errors"].append(
                f"轮转删 {old.name} 失败：{exc.strerror or exc}")
    result["kept"] = len(entries) - len(result["pruned"])
    return result


def diff_latest(snap, history_dir: Path | str,
                keep: int = HISTORY_KEEP_DEFAULT,
                now: datetime | None = None) -> dict:
    """新 snapshot 与存档中最新一份比，对比成立才存档新一份。

    返回 {"diff": diff|None, "history": {...}}：无上一份时
    diff=None、history.first=True 并存档作基线；上一份坏
    JSON/不可比时不存档（不把坏证据埋掉），history.errors
    明说、archived=False。变差照常存档（真实状态要留痕）。
    """
    history = {"dir": str(history_dir), "previous": None,
               "first": False, "archived": False, "name": None,
               "pruned": [], "kept": None, "keep": keep,
               "errors": []}
    keep_ok, err = _history_keep(keep, "keep")
    if err is not None:
        history["errors"].append(err)
        return {"diff": None, "history": history}
    try:
        entries = list_history(history_dir)
    except OSError as exc:
        history["errors"].append(
            f"列历史存档失败（{history_dir}）："
            f"{exc.strerror or exc}")
        return {"diff": None, "history": history}
    if not entries:
        history["first"] = True
        archived = archive_snapshot(snap, history_dir, keep, now)
        history.update({k: archived[k] for k in
                        ("archived", "name", "pruned", "kept")})
        history["errors"].extend(archived["errors"])
        return {"diff": None, "history": history}
    previous = entries[-1]
    history["previous"] = previous.name
    before, load_err = _load_snapshot_file(str(previous))
    if load_err is not None:
        history["errors"].append(
            f"上一份存档 {previous.name} 读不出，未存档新一份"
            f"（先人工处置坏存档）：{load_err}")
        return {"diff": None, "history": history}
    diff = diff_snapshots(before, snap)
    if not diff["comparable"]:
        history["errors"].append(
            f"上一份存档 {previous.name} 与新 snapshot 不可比"
            "（见 diff notes），未存档新一份，先人工处置")
        return {"diff": diff, "history": history}
    archived = archive_snapshot(snap, history_dir, keep, now)
    history.update({k: archived[k] for k in
                    ("archived", "name", "pruned", "kept")})
    history["errors"].extend(archived["errors"])
    return {"diff": diff, "history": history}


def _render_history_lines(history: dict) -> list[str]:
    lines = []
    if history.get("first"):
        lines.append("历史存档：无上一份，本次存档作基线"
                     + (f"（{history['name']}）"
                        if history.get("name") else ""))
    elif history.get("previous"):
        lines.append(f"历史存档：上一份 {history['previous']}")
    if history.get("archived") and not history.get("first"):
        lines.append(f"历史存档：已存档 {history['name']}"
                     f"（保留 {history['kept']}/{history['keep']} 份"
                     + (f"，轮转删 {len(history['pruned'])} 份"
                        if history.get("pruned") else "") + "）")
    for err in history.get("errors") or []:
        lines.append(f"历史存档错误：{err}")
    return lines


def _load_snapshot_file(path: str) -> tuple[object, str | None]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"读不到 {path}：{exc.strerror or exc}"
    try:
        return json.loads(text), None
    except ValueError as exc:
        return None, f"{path} 不是合法 JSON：{exc}"


# doctor 历史趋势（第五十七批）：多份存档的只读趋势摘要。
# 坏存档逐份跳过并明说原因——一份坏档不拖垮整份趋势，也不
# 冒充正常样本混进统计。legacy 遗留形状尽力读 level/
# warnings；performance 缺席时慢面为 null 未知，不写 0 冒充
# 「不慢」。耗时是各次运行的墙钟实测，受负载影响，趋势只
# 作定位慢面/状态走向的证据，不作性能结论。
_HISTORY_STAMP = re.compile(
    r"^snapshot-(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})"
    r"\.(\d{6})Z(?:-\d{4})?\.json$")


def _history_stamp(name: str) -> str | None:
    m = _HISTORY_STAMP.match(name)
    if not m:
        return None
    y, mo, d, h, mi, sec, micro = m.groups()
    return f"{y}-{mo}-{d}T{h}:{mi}:{sec}.{micro}Z"


def _trend_number(value) -> float | None:
    if isinstance(value, bool) \
            or not isinstance(value, (int, float)):
        return None
    return float(value)


def _trend_median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return round(ordered[mid], 3)
    return round((ordered[mid - 1] + ordered[mid]) / 2, 3)


def _trend_point(index: int, path: Path, snap: dict,
                 compat: dict) -> tuple[dict | None, str | None]:
    """一份存档 → 趋势样本点；读不出核心面返回跳过原因。"""
    level = snap.get("level")
    if level not in _SNAPSHOT_LEVELS:
        return None, f"level 非法（{level!r}）"
    warnings = snap.get("warnings")
    if not isinstance(warnings, list):
        return None, "warnings 缺失或不是 list"
    by_code: dict[str, dict] = {}
    warn_count = error_count = malformed = 0
    for w in warnings:
        if not isinstance(w, dict) \
                or not isinstance(w.get("code"), str) \
                or w.get("level") not in ("warn", "error"):
            malformed += 1
            continue
        if w["level"] == "error":
            error_count += 1
        else:
            warn_count += 1
        row = by_code.setdefault(
            w["code"], {"count": 0, "levels": set()})
        row["count"] += 1
        row["levels"].add(w["level"])
    perf = snap.get("performance")
    perf_point = None
    face_rows: list[dict] = []
    if isinstance(perf, dict):
        for row in perf.get("faces") or []:
            if isinstance(row, dict) \
                    and isinstance(row.get("name"), str):
                face_rows.append({
                    "name": row["name"],
                    "elapsed_ms": _trend_number(
                        row.get("elapsed_ms")),
                    "slow": row.get("slow") is True})
        slow_faces = perf.get("slow_faces")
        if isinstance(slow_faces, list) and all(
                isinstance(x, str) for x in slow_faces):
            slow_list = list(slow_faces)
        else:
            slow_list = [r["name"] for r in face_rows if r["slow"]]
        slowest = perf.get("slowest_face")
        perf_point = {
            "slow_faces": slow_list,
            "slowest_face": slowest if isinstance(slowest, str)
            else None,
            "total_ms": _trend_number(perf.get("total_ms")),
            "warn_threshold_ms": _trend_number(
                perf.get("warn_threshold_ms"))}
    point = {
        "index": index, "name": path.name,
        "timestamp": _history_stamp(path.name),
        "schema_version": compat["schema_version"],
        "compatibility": compat["status"],
        "level": level,
        "warnings": {
            "total": warn_count + error_count,
            "warn": warn_count, "error": error_count,
            "malformed": malformed,
            "codes": {code: {"count": row["count"],
                             "levels": sorted(row["levels"])}
                      for code, row in sorted(by_code.items())}},
        "performance": perf_point}
    return {"point": point, "face_rows": face_rows}, None


def _trend_level_summary(points: list[dict]) -> dict:
    counts = {level: 0 for level in _SNAPSHOT_LEVELS}
    for p in points:
        counts[p["level"]] += 1
    if not points:
        return {"counts": counts, "first": None, "latest": None,
                "worst": None, "direction": "insufficient_data",
                "latest_step": None, "latest_streak": 0,
                "transitions": []}
    transitions = []
    for prev, cur in zip(points, points[1:]):
        if prev["level"] == cur["level"]:
            continue
        rank_b = _LEVEL_RANK[prev["level"]]
        rank_a = _LEVEL_RANK[cur["level"]]
        transitions.append({
            "from_level": prev["level"], "to_level": cur["level"],
            "direction": "worsened" if rank_a > rank_b
            else "improved",
            "at": cur["name"], "timestamp": cur["timestamp"],
            # 中间跳过的坏存档数：>0 时这步跨了未知样本，
            # 明说不假装相邻两次运行的直接变化。
            "skipped_between": cur["index"] - prev["index"] - 1})
    streak = 1
    for prev, cur in zip(reversed(points[:-1]),
                         reversed(points[1:])):
        if prev["level"] != points[-1]["level"] \
                or cur["index"] - prev["index"] != 1:
            break
        streak += 1
    first, latest = points[0]["level"], points[-1]["level"]
    if len(points) < 2:
        direction = "insufficient_data"
    elif _LEVEL_RANK[latest] > _LEVEL_RANK[first]:
        direction = "worsened"
    elif _LEVEL_RANK[latest] < _LEVEL_RANK[first]:
        direction = "improved"
    else:
        direction = "same_level"
    latest_step = None
    if len(points) >= 2:
        rank_b = _LEVEL_RANK[points[-2]["level"]]
        rank_a = _LEVEL_RANK[latest]
        latest_step = "worsened" if rank_a > rank_b else \
            "improved" if rank_a < rank_b else "same"
    worst = max((p["level"] for p in points),
                key=lambda lv: _LEVEL_RANK[lv])
    return {"counts": counts, "first": first, "latest": latest,
            "worst": worst, "direction": direction,
            "latest_step": latest_step, "latest_streak": streak,
            "transitions": transitions}


def _trend_warning_summary(points: list[dict]) -> dict:
    codes: dict[str, dict] = {}
    for pos, p in enumerate(points):
        for code, row in p["warnings"]["codes"].items():
            agg = codes.setdefault(code, {
                "code": code, "appearances": 0, "occurrences": 0,
                "first_seen": None, "last_seen": None,
                "max_count": 0, "levels": set(),
                "_last_pos": -1})
            agg["appearances"] += 1
            agg["occurrences"] += row["count"]
            agg["max_count"] = max(agg["max_count"], row["count"])
            agg["levels"].update(row["levels"])
            seen = {"name": p["name"],
                    "timestamp": p["timestamp"]}
            if agg["first_seen"] is None:
                agg["first_seen"] = seen
                agg["_first_pos"] = pos
            agg["last_seen"] = seen
            agg["_last_pos"] = pos
    latest_pos = len(points) - 1
    rows = []
    for agg in codes.values():
        latest_count = 0
        if points and agg["_last_pos"] == latest_pos:
            latest_count = points[-1]["warnings"]["codes"][
                agg["code"]]["count"]
        rows.append({
            "code": agg["code"],
            "appearances": agg["appearances"],
            "occurrences": agg["occurrences"],
            "first_seen": agg["first_seen"],
            "last_seen": agg["last_seen"],
            "latest_count": latest_count,
            "max_count": agg["max_count"],
            "levels": sorted(agg["levels"]),
            "status": "active_latest" if latest_count
            else "resolved",
            "new_in_latest": len(points) > 1
            and agg["_first_pos"] == latest_pos,
            "persistent_all": bool(points)
            and agg["appearances"] == len(points)})
    rows.sort(key=lambda r: (r["latest_count"] == 0,
                             -r["appearances"], -r["occurrences"],
                             r["code"]))
    return {
        "codes": rows[:_TREND_CODE_CAP],
        "codes_total": len(rows),
        "codes_omitted": max(0, len(rows) - _TREND_CODE_CAP),
        "active_latest": [r["code"] for r in rows
                          if r["latest_count"]],
        "new_in_latest": [r["code"] for r in rows
                          if r["new_in_latest"]],
        "resolved": [r["code"] for r in rows
                     if not r["latest_count"]],
        "persistent_all": [r["code"] for r in rows
                           if r["persistent_all"]]}


def _trend_slow_summary(samples: list[dict]) -> dict:
    labels = {name: label for name, label, _r in _PERF_FACES}
    faces: dict[str, dict] = {}
    totals: list[float] = []
    thresholds: set[float] = set()
    perf_samples = 0
    latest_total = None
    for pos, sample in enumerate(samples):
        perf = sample["point"]["performance"]
        if perf is None:
            continue
        perf_samples += 1
        if perf["total_ms"] is not None:
            totals.append(perf["total_ms"])
            if pos == len(samples) - 1:
                latest_total = perf["total_ms"]
        if perf["warn_threshold_ms"] is not None:
            thresholds.add(perf["warn_threshold_ms"])
        slow_set = set(perf["slow_faces"])
        seen = set()
        for row in sample["face_rows"]:
            agg = faces.setdefault(row["name"], {
                "face": row["name"],
                "label": labels.get(row["name"], row["name"]),
                "samples": 0, "slow_count": 0, "_elapsed": [],
                "latest_slow": None, "latest_elapsed_ms": None})
            agg["samples"] += 1
            if row["slow"] or row["name"] in slow_set:
                agg["slow_count"] += 1
            if row["elapsed_ms"] is not None:
                agg["_elapsed"].append(row["elapsed_ms"])
            seen.add(row["name"])
            if pos == len(samples) - 1:
                agg["latest_slow"] = bool(
                    row["slow"] or row["name"] in slow_set)
                agg["latest_elapsed_ms"] = row["elapsed_ms"]
        for name in slow_set - seen:
            # slow_faces 声明了慢但 faces 行缺席：慢次数照记，
            # samples 不冒充读到过该面耗时。
            agg = faces.setdefault(name, {
                "face": name, "label": labels.get(name, name),
                "samples": 0, "slow_count": 0, "_elapsed": [],
                "latest_slow": None, "latest_elapsed_ms": None})
            agg["slow_count"] += 1
            if pos == len(samples) - 1:
                agg["latest_slow"] = True
    rows = []
    for agg in faces.values():
        elapsed = agg.pop("_elapsed")
        rows.append({**agg,
                     "slow_rate": round(
                         agg["slow_count"] / agg["samples"], 3)
                     if agg["samples"] else None,
                     "median_elapsed_ms": _trend_median(elapsed),
                     "max_elapsed_ms": round(max(elapsed), 3)
                     if elapsed else None})
    rows.sort(key=lambda r: (-r["slow_count"],
                             -(r["max_elapsed_ms"] or -1),
                             r["face"]))
    return {"faces": rows, "performance_samples": perf_samples,
            "latest_total_ms": latest_total,
            "median_total_ms": _trend_median(totals),
            "max_total_ms": round(max(totals), 3) if totals
            else None,
            "warn_thresholds_ms": sorted(thresholds)}


def _trend_skipped(path: Path, code: str, reason: str,
                   schema_version=None) -> dict:
    """坏存档跳过条目：稳定 code 供消费方（控制台历史面
    第五十八批）按类渲染，reason 给人看，两者同源不另判。"""
    return {"name": path.name,
            "timestamp": _history_stamp(path.name),
            "code": code, "reason": reason,
            "schema_version": schema_version}


def trend_alerts(points: list[dict], *,
                 worsened_steps: int =
                 TREND_ALERT_DEFAULT_WORSENED_STEPS,
                 error_code_streak: int =
                 TREND_ALERT_DEFAULT_ERROR_STREAK,
                 omitted_older: int = 0) -> dict:
    """趋势告警判定（第五十八批，纯函数只读 points）。

    两条规则（任一触发即 triggered）：
    - consecutive_worsened：从最新一份往回，相邻存档（index
      连续、中间无跳过坏档）level 逐份升档的步数 ≥ 阈值。
      level 三档封顶，步数最多 2；error→error 是饱和持续
      不是 worsened，步数归零（持续面由另一条规则与最新
      level=error 退出码口径覆盖）。
    - new_error_code_persistent：某 warning code 在窗口内
      首次以 error 出现（此前缺席或只有 warn），且从某份起
      到最新一份连续相邻存档都以 error 在场，持续份数 ≥
      阈值。窗口首份已是 error 的 code 不算新；omitted_older
      >0 时其新旧未知、持续份数只是下限，明说不冒充。
    阈值非法进 errors 且不触发——调用方（CLI 闸门）须把
    errors 当不可判处理，不静默放行。
    """
    errors = []
    for name, value in (("worsened_steps", worsened_steps),
                        ("error_code_streak", error_code_streak)):
        if isinstance(value, bool) or not isinstance(value, int) \
                or value < 1:
            errors.append(f"{name} 须为 ≥1 的整数（{value!r}）")
    base = {"triggered": False,
            "thresholds": {"worsened_steps": worsened_steps,
                           "error_code_streak": error_code_streak},
            "errors": errors, "reasons": [], "rules": []}
    if errors:
        return base
    pts = [p for p in points if isinstance(p, dict)
           and p.get("level") in _LEVEL_RANK
           and isinstance(p.get("index"), int)]
    if len(pts) != len(points):
        base["errors"].append(
            "points 含形状非法的样本点，告警不可判")
        return base

    # 规则一：连续 worsened 步数（最新往回，相邻 index）。
    steps = []
    broken_by_skipped = False
    for prev, cur in zip(reversed(pts[:-1]), reversed(pts[1:])):
        if _LEVEL_RANK[cur["level"]] <= _LEVEL_RANK[prev["level"]]:
            break
        if cur["index"] - prev["index"] != 1:
            # 升档步跨了跳过的坏存档：中间状态未知，不算连续。
            broken_by_skipped = True
            break
        steps.append({"from_level": prev["level"],
                      "to_level": cur["level"],
                      "at": cur.get("name"),
                      "timestamp": cur.get("timestamp")})
    steps.reverse()
    worsened_rule = {
        "rule": "consecutive_worsened",
        "triggered": len(steps) >= worsened_steps,
        "observed_steps": len(steps),
        "threshold": worsened_steps,
        "steps": steps,
        "broken_by_skipped": broken_by_skipped,
        "note": "level 只有 ok/warn/error 三档，连续 worsened "
                "最多 2 步；error 饱和持续不算 worsened"
                + ("；阈值 >2 永不触发" if worsened_steps > 2
                   else "")}
    base["rules"].append(worsened_rule)
    if worsened_rule["triggered"]:
        base["reasons"].append(
            f"连续 worsened {len(steps)} 步 ≥ 阈值 "
            f"{worsened_steps}（"
            + " → ".join([steps[0]["from_level"]]
                         + [st["to_level"] for st in steps])
            + "）")

    # 规则二：新 error code 持续份数（只看最新仍 error 在场）。
    code_rows = []
    if pts:
        latest_codes = pts[-1].get("warnings", {}).get(
            "codes", {})
        for code in sorted(latest_codes):
            if "error" not in latest_codes[code].get(
                    "levels", []):
                continue
            streak = 0
            for pos in range(len(pts) - 1, -1, -1):
                row = pts[pos].get("warnings", {}).get(
                    "codes", {}).get(code)
                if row is None or "error" not in row.get(
                        "levels", []):
                    break
                if pos < len(pts) - 1 and \
                        pts[pos + 1]["index"] \
                        - pts[pos]["index"] != 1:
                    break
                streak += 1
            first_error_pos = next(
                pos for pos, p in enumerate(pts)
                if "error" in p.get("warnings", {}).get(
                    "codes", {}).get(code, {}).get("levels", []))
            is_new = first_error_pos > 0
            code_rows.append({
                "code": code,
                "streak": streak,
                "threshold": error_code_streak,
                "is_new_error": is_new,
                "new_unknown_due_truncation":
                    not is_new and omitted_older > 0,
                "streak_is_lower_bound":
                    streak == len(pts) and omitted_older > 0,
                "previously_seen_as_warn": any(
                    "warn" in p.get("warnings", {}).get(
                        "codes", {}).get(code, {}).get(
                        "levels", [])
                    for p in pts[:first_error_pos]),
                "first_error_seen": {
                    "name": pts[first_error_pos].get("name"),
                    "timestamp": pts[first_error_pos].get(
                        "timestamp")},
                "latest_count": latest_codes[code].get("count"),
                "triggered": is_new
                and streak >= error_code_streak})
    code_rows.sort(key=lambda r: (not r["triggered"],
                                  -r["streak"], r["code"]))
    error_rule = {
        "rule": "new_error_code_persistent",
        "triggered": any(r["triggered"] for r in code_rows),
        "threshold": error_code_streak,
        "codes": code_rows[:_TREND_CODE_CAP],
        "codes_total": len(code_rows),
        "codes_omitted": max(0, len(code_rows)
                             - _TREND_CODE_CAP),
        "note": "窗口首份已是 error 的 code 不算新；持续份数"
                "只数相邻存档，中间跳过坏档或 code 缺席即断"}
    base["rules"].append(error_rule)
    for row in code_rows:
        if row["triggered"]:
            base["reasons"].append(
                f"新 error code {row['code']} 持续 "
                f"{row['streak']} 份 ≥ 阈值 {error_code_streak}"
                f"（首次 error @ "
                f"{row['first_error_seen']['timestamp']}）")
    base["triggered"] = bool(base["reasons"])
    return base


def history_trend(history_dir: Path | str,
                  limit: int = TREND_DEFAULT_LIMIT, *,
                  alert_worsened_steps: int =
                  TREND_ALERT_DEFAULT_WORSENED_STEPS,
                  alert_error_streak: int =
                  TREND_ALERT_DEFAULT_ERROR_STREAK) -> dict:
    """多份历史存档的趋势摘要（只读，不生成新 snapshot）。

    最近 limit 份严格命名存档逐份读：current 严查契约、
    legacy 尽力读核心面，坏 JSON/newer/invalid/契约不过
    逐份进 skipped 明说原因（带稳定 code：unreadable/
    bad_json/newer_schema/invalid_schema/contract_invalid/
    bad_shape，第五十八批控制台历史面同口径消费）。目录
    不存在 = 无存档（included 0 明说，不建目录）；目录读
    不出进 errors，不冒充空历史。
    """
    base = {"trend_schema_version": TREND_SCHEMA_VERSION,
            "dir": str(history_dir), "limit": limit,
            "archives_total": 0, "considered": 0,
            "omitted_older": 0, "included": 0, "legacy_count": 0,
            "skipped": [], "errors": [], "points": [],
            "range": None, "level": _trend_level_summary([]),
            "warnings": _trend_warning_summary([]),
            "slow_faces": _trend_slow_summary([]),
            "alerts": trend_alerts(
                [], worsened_steps=alert_worsened_steps,
                error_code_streak=alert_error_streak),
            "notes": ["耗时为各次运行墙钟实测，受机器负载影响，"
                      "只作定位慢面证据，不作性能结论",
                      "坏存档逐份跳过并明说，不进统计也不冒充"
                      "正常样本"]}
    if isinstance(limit, bool) or not isinstance(limit, int) \
            or limit < 1:
        base["errors"].append(
            f"limit 须为 ≥1 的整数（{limit!r}）")
        return base
    if base["alerts"]["errors"]:
        base["errors"].extend(base["alerts"]["errors"])
        return base
    try:
        entries = list_history(history_dir)
    except OSError as exc:
        base["errors"].append(
            f"列历史存档失败（{history_dir}）："
            f"{exc.strerror or exc}")
        return base
    base["archives_total"] = len(entries)
    considered = entries[-limit:]
    base["considered"] = len(considered)
    base["omitted_older"] = len(entries) - len(considered)
    if base["omitted_older"]:
        base["notes"].append(
            f"只读最近 {limit} 份，更早 {base['omitted_older']} "
            "份未纳入趋势")
    samples: list[dict] = []
    offset = base["omitted_older"]
    for pos, path in enumerate(considered):
        try:
            snap = json.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            base["skipped"].append(_trend_skipped(
                path, "unreadable",
                f"读不到：{exc.strerror or exc}"))
            continue
        except ValueError as exc:
            base["skipped"].append(_trend_skipped(
                path, "bad_json", f"不是合法 JSON：{exc}"))
            continue
        compat = schema_compatibility(snap)
        if compat["status"] == "current":
            errors = validate_snapshot(snap)
            if errors:
                base["skipped"].append(_trend_skipped(
                    path, "contract_invalid",
                    "契约校验失败：" + "；".join(errors),
                    compat["schema_version"]))
                continue
        elif compat["status"] != "legacy_unversioned":
            code = ("newer_schema" if compat["status"] == "newer"
                    else "invalid_schema")
            base["skipped"].append(_trend_skipped(
                path, code,
                f"{compat['status']}：{compat['note']}",
                compat["schema_version"]))
            continue
        sample, reason = _trend_point(offset + pos, path, snap,
                                      compat)
        if sample is None:
            base["skipped"].append(_trend_skipped(
                path, "bad_shape", reason,
                compat["schema_version"]))
            continue
        samples.append(sample)
    points = [s["point"] for s in samples]
    base["points"] = points
    base["included"] = len(points)
    base["legacy_count"] = sum(
        1 for p in points
        if p["compatibility"] == "legacy_unversioned")
    if base["legacy_count"]:
        base["notes"].append(
            f"{base['legacy_count']} 份 legacy 遗留形状尽力读"
            " level/warnings，performance 缺席时慢面未知")
    if points:
        base["range"] = {
            "first": {"name": points[0]["name"],
                      "timestamp": points[0]["timestamp"]},
            "latest": {"name": points[-1]["name"],
                       "timestamp": points[-1]["timestamp"]}}
    base["level"] = _trend_level_summary(points)
    base["warnings"] = _trend_warning_summary(points)
    base["slow_faces"] = _trend_slow_summary(samples)
    base["alerts"] = trend_alerts(
        points, worsened_steps=alert_worsened_steps,
        error_code_streak=alert_error_streak,
        omitted_older=base["omitted_older"])
    return base


def render_trend_text(trend: dict) -> str:
    """history_trend 结果的文本形态（坏存档跳过明说）。"""
    lines = [f"swarm doctor trend: {trend['included']} 份可用 / "
             f"{trend['archives_total']} 份存档"
             + (f"（跳过 {len(trend['skipped'])} 份坏存档）"
                if trend["skipped"] else "")
             + (f"（更早 {trend['omitted_older']} 份未纳入）"
                if trend["omitted_older"] else "")]
    for err in trend["errors"]:
        lines.append(f"  错误：{err}")
    if not trend["points"]:
        lines.append("  无可用存档，趋势不可判（先用 "
                     "--archive-dir/--diff-latest 存档）")
    else:
        rng = trend["range"]
        lines.append(f"  范围 {rng['first']['timestamp']} → "
                     f"{rng['latest']['timestamp']}")
        level = trend["level"]
        counts = level["counts"]
        lines.append(
            f"  level ok×{counts['ok']} warn×{counts['warn']} "
            f"error×{counts['error']}；首 {level['first']} → "
            f"最新 {level['latest']}（{level['direction']}），"
            f"最新连续 {level['latest']} ×"
            f"{level['latest_streak']}")
        for t in level["transitions"]:
            lines.append(
                f"  level 变化 {t['from_level']} → "
                f"{t['to_level']} @ {t['timestamp']}"
                + (f"（中间跳过 {t['skipped_between']} 份坏存档）"
                   if t["skipped_between"] else ""))
        warnings = trend["warnings"]
        latest_w = trend["points"][-1]["warnings"]
        lines.append(
            f"  warnings 最新 {latest_w['total']} 条"
            f"（warn {latest_w['warn']} / error "
            f"{latest_w['error']}）；持续 "
            f"{', '.join(warnings['persistent_all']) or '无'}；"
            f"最新新增 "
            f"{', '.join(warnings['new_in_latest']) or '无'}；"
            f"已消失 {', '.join(warnings['resolved']) or '无'}")
        if warnings["codes_omitted"]:
            lines.append(
                f"  warnings code 共 {warnings['codes_total']} 个，"
                f"明细省略 {warnings['codes_omitted']} 个")
        slow = [r for r in trend["slow_faces"]["faces"]
                if r["slow_count"]]
        if slow:
            for r in slow:
                lines.append(
                    f"  慢面 {r['label']}（{r['face']}）慢 "
                    f"{r['slow_count']}/{r['samples']} 次，中位 "
                    f"{r['median_elapsed_ms']} ms，最大 "
                    f"{r['max_elapsed_ms']} ms，最新 "
                    f"{r['latest_elapsed_ms']} ms"
                    + ("（慢）" if r["latest_slow"] else ""))
        elif trend["slow_faces"]["performance_samples"]:
            lines.append("  慢面 无（纳入样本均未超阈值）")
        else:
            lines.append("  慢面 未知（样本无 performance 面）")
    alerts = trend.get("alerts")
    if not isinstance(alerts, dict):
        lines.append("  趋势告警 未知（旧形状 trend 无 alerts 面）")
    elif alerts.get("errors"):
        lines.append("  趋势告警 不可判："
                     + "；".join(alerts["errors"]))
    elif alerts.get("triggered"):
        for reason in alerts["reasons"]:
            lines.append(f"  趋势告警 触发：{reason}")
    else:
        rules = {r["rule"]: r for r in alerts.get("rules", [])}
        worsened = rules.get("consecutive_worsened", {})
        error_rule = rules.get("new_error_code_persistent", {})
        longest_new = max(
            (r["streak"] for r in error_rule.get("codes", [])
             if r["is_new_error"]), default=0)
        lines.append(
            f"  趋势告警 未触发（连续 worsened "
            f"{worsened.get('observed_steps', 0)}/"
            f"{worsened.get('threshold')} 步"
            + ("，升档步跨坏存档断开"
               if worsened.get("broken_by_skipped") else "")
            + f"；新 error code 持续最长 {longest_new}/"
            f"{error_rule.get('threshold')} 份）")
    for skipped in trend["skipped"]:
        lines.append(f"  跳过坏存档 {skipped['name']}："
                     f"{skipped['reason']}")
    for note in trend["notes"]:
        lines.append(f"  注：{note}")
    return "\n".join(lines)


def _export_text(value) -> str | None:
    """导出自由文本脱敏：同 diff 口径（密钥打码/路径末段/截断）。"""
    if value is None:
        return None
    return _diff_text(str(value))


def _export_join(values) -> str | None:
    """清单压成 ; 分隔一格：逐项脱敏、封顶省略明说。

    None（未知）与空清单（真无）分开：前者写 null，后者写
    空串，CSV 里同为空格、JSONL 里可分辨。
    """
    if values is None:
        return None
    items = [_diff_text(str(v)) for v in values]
    if len(items) > _TREND_EXPORT_LIST_CAP:
        omitted = len(items) - _TREND_EXPORT_LIST_CAP
        items = items[:_TREND_EXPORT_LIST_CAP] \
            + [f"…(+{omitted} omitted)"]
    return ";".join(items)


def _export_number(value):
    if isinstance(value, bool) \
            or not isinstance(value, (int, float)):
        return None
    return value


def _export_row(kind: str, **fields) -> dict:
    row = {col: None for col in _TREND_EXPORT_COLUMNS}
    row["export_schema_version"] = TREND_EXPORT_SCHEMA_VERSION
    row["kind"] = kind
    row.update(fields)
    return row


def trend_export_rows(trend: dict) -> list[dict]:
    """趋势 → 同列摘要行（第五十九批，纯函数只读 trend）。

    首行 summary，其后 point/skipped 按存档名定序合并——坏
    存档也占一行（skipped_code/reason 明说），时间轴不假装
    连续。存档目录路径（trend["dir"]）不进导出；未知写
    None 不写 0（performance 缺席的慢面、旧形状无 alerts 的
    告警触发、skipped 的 index/level 计数）。旧形状 trend
    缺面尽力导出，不冒充当前契约（缺的计数写 null）。
    """
    if not isinstance(trend, dict):
        raise ValueError(
            f"trend 须为 dict（{type(trend).__name__}）")
    points = [p for p in trend.get("points") or []
              if isinstance(p, dict)]
    skipped = [x for x in trend.get("skipped") or []
               if isinstance(x, dict)]
    level = trend.get("level") \
        if isinstance(trend.get("level"), dict) else {}
    alerts = trend.get("alerts") \
        if isinstance(trend.get("alerts"), dict) else None
    if alerts is None or alerts.get("errors"):
        # 无 alerts 面（旧形状）或告警不可判：触发写未知，
        # 不写 False 冒充未触发。
        triggered = None
        reasons = None
    else:
        triggered = alerts.get("triggered") is True
        reasons = _export_join(alerts.get("reasons") or [])
    errors = trend.get("errors")
    rows = [_export_row(
        "summary",
        archives_total=_export_number(trend.get("archives_total")),
        included=_export_number(trend.get("included")),
        skipped_count=len(skipped),
        omitted_older=_export_number(trend.get("omitted_older")),
        legacy_count=_export_number(trend.get("legacy_count")),
        direction=_export_text(level.get("direction")),
        latest_level=_export_text(level.get("latest")),
        alerts_triggered=triggered,
        alert_reasons=reasons,
        errors=_export_join(errors)
        if isinstance(errors, list) else None)]
    merged = []
    for p in points:
        warnings = p.get("warnings") \
            if isinstance(p.get("warnings"), dict) else {}
        codes = warnings.get("codes") \
            if isinstance(warnings.get("codes"), dict) else None
        perf = p.get("performance") \
            if isinstance(p.get("performance"), dict) else None
        merged.append(_export_row(
            "point",
            index=_export_number(p.get("index")),
            name=_export_text(p.get("name")),
            timestamp=_export_text(p.get("timestamp")),
            schema_version=_export_number(p.get("schema_version")),
            compatibility=_export_text(p.get("compatibility")),
            level=_export_text(p.get("level")),
            warnings_total=_export_number(warnings.get("total")),
            warnings_warn=_export_number(warnings.get("warn")),
            warnings_error=_export_number(warnings.get("error")),
            warnings_malformed=_export_number(
                warnings.get("malformed")),
            warning_codes=_export_join(sorted(codes))
            if codes is not None else None,
            error_codes=_export_join(sorted(
                code for code, row in codes.items()
                if isinstance(row, dict)
                and "error" in (row.get("levels") or [])))
            if codes is not None else None,
            slow_faces=_export_join(perf.get("slow_faces"))
            if perf is not None
            and isinstance(perf.get("slow_faces"), list) else None,
            slowest_face=_export_text(perf.get("slowest_face"))
            if perf is not None else None,
            total_ms=_export_number(perf.get("total_ms"))
            if perf is not None else None,
            warn_threshold_ms=_export_number(
                perf.get("warn_threshold_ms"))
            if perf is not None else None))
    for x in skipped:
        merged.append(_export_row(
            "skipped",
            name=_export_text(x.get("name")),
            timestamp=_export_text(x.get("timestamp")),
            schema_version=_export_number(x.get("schema_version")),
            skipped_code=_export_text(x.get("code")),
            skipped_reason=_export_text(x.get("reason"))))
    merged.sort(key=lambda r: (r["name"] or "",
                               0 if r["kind"] == "point" else 1))
    return rows + merged


def _export_csv_cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    # 公式注入防护：表格软件会把 =/+/-/@/|/% 或制表/回车
    # 起头的单元格当公式/命令执行，加单引号前缀按文本读。
    if text[:1] in ("\t", "\r") or text.lstrip()[:1] in (
            "=", "+", "-", "@", "|", "%"):
        return "'" + text
    return text


def render_trend_export(trend: dict, fmt: str = "csv") -> str:
    """趋势导出文本（第五十九批）：csv 带表头 / jsonl 逐行。

    两形态同行同列（trend_export_rows 单一事实源）；fmt
    非法抛 ValueError 不静默猜。CSV null 写空、bool 写
    true/false、公式起头单元格加单引号前缀；JSONL 保留
    null/bool 原值、每行一个 JSON 对象。
    """
    if fmt not in TREND_EXPORT_FORMATS:
        raise ValueError(
            f"导出格式须为 {'/'.join(TREND_EXPORT_FORMATS)}"
            f"（{fmt!r}）")
    rows = trend_export_rows(trend)
    if fmt == "jsonl":
        return "".join(
            json.dumps(row, ensure_ascii=False) + "\n"
            for row in rows)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(_TREND_EXPORT_COLUMNS)
    for row in rows:
        writer.writerow([_export_csv_cell(row[col])
                         for col in _TREND_EXPORT_COLUMNS])
    return buf.getvalue()


def write_trend_export_file(trend: dict, fmt: str,
                            path: Path | str) -> dict:
    """趋势导出原子落文件（第六十一批），返回报告 dict。

    同目录临时文件 0600 写满、flush+fsync 后 os.link 到
    终名：终名已存在（普通文件/目录/符号链接含断链）时
    link 原子失败，绝不覆盖、不跟随链接，并发同写也只有
    一份能落。父目录不存在不创建（路径写错不静默落别
    处）；fmt 非法/trend 非 dict 在动文件系统前就失败。
    报告只带文件名不带完整路径（同导出脱敏纪律）；目录
    fsync 失败时 written=True 但 errors 明说耐久性未确认，
    不冒充已耐久。临时文件任何结局都清理。
    """
    result = {"written": False, "name": None, "format": fmt,
              "bytes": None, "rows": None, "errors": []}
    try:
        text = render_trend_export(trend, fmt)
    except ValueError as exc:
        result["errors"].append(str(exc))
        return result
    if not str(path).strip():
        result["errors"].append("导出文件路径不能为空")
        return result
    target = Path(path)
    result["name"] = target.name
    result["rows"] = len(trend_export_rows(trend))
    if os.path.lexists(target):
        result["errors"].append(
            f"导出文件已存在，不覆盖：{target.name}")
        return result
    parent = target.parent
    if not parent.is_dir():
        result["errors"].append(
            f"导出文件父目录不存在，不创建：{parent.name or parent}")
        return result
    payload = text.encode("utf-8")
    tmp = None
    try:
        fd = None
        for seq in range(100):
            candidate = parent / (
                f".{target.name}.{os.getpid()}.{seq}.tmp")
            try:
                fd = os.open(candidate,
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                             0o600)
            except FileExistsError:  # noqa: swallow（临时名撞车，换序号重试）
                continue
            tmp = candidate
            break
        if fd is None:
            raise OSError("导出临时文件序号耗尽，未落盘")
        with os.fdopen(fd, "wb") as fh:
            # umask 可能再削权限位，显式钉回 0600。Windows 无
            # fchmod 也无 POSIX 权限位（ACL 口径），跳过不崩。
            if os.name == "posix":
                os.fchmod(fh.fileno(), 0o600)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(tmp, target)
        except FileExistsError:
            result["errors"].append(
                f"导出文件已存在，不覆盖：{target.name}")
            return result
        result["written"] = True
        result["bytes"] = len(payload)
        if os.name == "posix":
            # 终名目录项耐久：文件 fsync 只保内容，link 的
            # 目录项要靠父目录 fsync（Windows 无此口径）。
            dir_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except OSError as exc:
        if result["written"]:
            result["errors"].append(
                "导出已落盘但目录 fsync 失败，耐久性未确认："
                f"{exc.strerror or exc}")
        else:
            result["errors"].append(
                f"导出落文件失败（{target.name}）："
                f"{exc.strerror or exc}")
    finally:
        if tmp is not None:
            try:
                tmp.unlink()
            except FileNotFoundError:  # noqa: swallow（临时名已被清理，终名已落盘或已放弃）
                pass
            except OSError as exc:
                result["errors"].append(
                    f"导出临时文件清理失败（{tmp.name}）："
                    f"{exc.strerror or exc}")
    return result


def list_trend_exports(export_dir: Path | str,
                       fmt: str | None = None) -> list[Path]:
    """导出目录里严格命名的趋势导出，旧→新（文件名时间序）。

    fmt 给定时只列该格式（轮转按格式分开保留）；目录不存在
    返回空（还没导出过）；符号链接不算导出（轮转永不删
    链接，链接占名时落盘换序号）；目录是文件/读不出抛
    OSError 由调用方明说，不冒充空目录。
    """
    if fmt is not None and fmt not in TREND_EXPORT_FORMATS:
        raise ValueError(
            f"导出格式须为 {'/'.join(TREND_EXPORT_FORMATS)}"
            f"（{fmt!r}）")
    root = Path(export_dir)
    if not root.exists():
        return []
    return sorted(
        (p for p in root.iterdir()
         if p.is_file() and not p.is_symlink()
         and _TREND_EXPORT_NAME.match(p.name)
         and (fmt is None or p.name.endswith(f".{fmt}"))),
        key=lambda p: p.name)


def rotate_trend_export(trend: dict, fmt: str,
                        export_dir: Path | str,
                        keep: int = EXPORT_KEEP_DEFAULT,
                        now: datetime | None = None) -> dict:
    """趋势导出周期轮转落目录（第六十二批），返回报告 dict。

    目录显式 opt-in（调用本函数即 opt-in）才创建；文件名
    trend-export-<UTC时间戳>-<序号>.<fmt> 恒带序号——无
    序号名与序号名混排时 '-' < '.' 会让序号份排到无序号
    份前面，文件名序就不是时间序。落盘复用
    write_trend_export_file 原子写（0600/fsync/不覆盖/
    不跟随链接），同名（含外来文件/链接占名）换序号。
    写成功后轮转：同格式严格命名导出只留最近 keep 份，
    外来文件、另一格式、符号链接永不删；轮转删失败不
    回滚已落导出，errors 明说。fmt 非法/trend 非 dict/
    keep 非法在动文件系统前失败，不建目录。报告只带文件
    名不带完整路径（同导出脱敏纪律）。
    """
    result = {"written": False, "name": None, "format": fmt,
              "bytes": None, "rows": None, "pruned": [],
              "kept": None, "keep": keep, "errors": []}
    keep_ok, err = _keep_value(
        keep, "keep", "至少保留最新一份导出")
    if err is not None:
        result["errors"].append(err)
        return result
    try:
        render_trend_export(trend, fmt)
    except ValueError as exc:
        result["errors"].append(str(exc))
        return result
    if not str(export_dir).strip():
        result["errors"].append("导出目录不能为空")
        return result
    root = Path(export_dir)
    stamp = (now or datetime.now(timezone.utc)).astimezone(
        timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    try:
        root.mkdir(parents=True, exist_ok=True)
        if not root.is_dir():
            raise NotADirectoryError(f"{root.name} 不是目录")
    except OSError as exc:
        result["errors"].append(
            f"导出目录不可用（{root.name or root}）："
            f"{exc.strerror or exc}")
        return result
    outcome = None
    for seq in range(10000):
        candidate = f"trend-export-{stamp}-{seq:04d}.{fmt}"
        if os.path.lexists(root / candidate):
            continue
        outcome = write_trend_export_file(
            trend, fmt, root / candidate)
        if outcome["written"]:
            break
        if any("已存在，不覆盖" in e
               for e in outcome["errors"]):
            continue  # noqa: swallow（并发同名刚落，换序号重试）
        break
    if outcome is None or not outcome["written"]:
        if outcome is not None and outcome["errors"] and not any(
                "已存在，不覆盖" in e
                for e in outcome["errors"]):
            result["errors"].extend(outcome["errors"])
        else:
            result["errors"].append(
                "同时间戳导出序号耗尽，未落盘")
        return result
    result.update({"written": True, "name": outcome["name"],
                   "bytes": outcome["bytes"],
                   "rows": outcome["rows"]})
    result["errors"].extend(outcome["errors"])
    try:
        entries = list_trend_exports(root, fmt)
    except OSError as exc:
        result["errors"].append(
            f"已落导出 {result['name']}，但列导出目录失败"
            f"未轮转：{exc.strerror or exc}")
        return result
    excess = entries[:-keep_ok] if len(entries) > keep_ok else []
    for old in excess:
        try:
            old.unlink()
            result["pruned"].append(old.name)
        except FileNotFoundError:  # noqa: swallow（并发轮转已删，保留目的已达）
            pass
        except OSError as exc:
            result["errors"].append(
                f"轮转删 {old.name} 失败：{exc.strerror or exc}")
    result["kept"] = len(entries) - len(result["pruned"])
    return result


# CLI 参数表单一事实源（第六十四批）：薄入口
# scripts/swarm-doctor.py 引用这两张表放行已知参数形状，
# 不再各存一份。布尔开关重复给出幂等；带值参数重复给出
# 是用法错（静默 last-wins 会把存档/导出悄悄改到第二个
# 目的地）。--diff/--help/-h 是模式/说明词，不进两表，
# 但同样不许被当作带值参数的值吞掉。
CLI_BOOLEAN_FLAGS = ("--json", "--no-archive", "--diff-latest",
                     "--trend", "--trend-alert",
                     "--trend-export-stdout")
CLI_VALUE_FLAGS = ("--archive-dir", "--history-keep",
                   "--trend-limit", "--trend-alert-worsened",
                   "--trend-alert-error-streak", "--trend-export",
                   "--trend-export-file", "--trend-export-dir",
                   "--trend-export-keep")
_CLI_KNOWN_FLAGS = frozenset(
    CLI_BOOLEAN_FLAGS + CLI_VALUE_FLAGS
    + ("--diff", "--help", "-h"))
# 模式专属参数：用错模式时明说模式不符，不报笼统未知参数。
_SELF_ONLY_FLAGS = ("--no-archive", "--diff-latest",
                    "--history-keep")
_TREND_ONLY_FLAGS = ("--trend-limit", "--trend-alert",
                     "--trend-alert-worsened",
                     "--trend-alert-error-streak",
                     "--trend-export", "--trend-export-stdout",
                     "--trend-export-file", "--trend-export-dir",
                     "--trend-export-keep")


def _flag_value_error(flag: str, value: str) -> str | None:
    """带值参数的值若是已知参数词，判缺参数值（第六十四批）。

    --archive-dir --trend 此前把 --trend 当目录名并劫持到
    trend 模式跑出 rc=1 的假趋势；目录真叫 --trend 请写
    ./--trend。未知 --词不拦（可能是部署方目录名）。
    """
    if value in _CLI_KNOWN_FLAGS:
        return (f"{flag} 缺参数值（下一项 {value} 是参数，"
                f"不是值）")
    return None


def _trend_usage_error(message: str) -> int:
    print(f"swarm doctor trend: {message}\n{_MAIN_USAGE}", file=sys.stderr)
    return 2


def _trend_parse_value_flag(arg: str, value: str, opts: dict):
    if arg == "--trend-export":
        if value not in TREND_EXPORT_FORMATS:
            return _trend_usage_error(
                "--trend-export 须为 " + "/".join(TREND_EXPORT_FORMATS)
                + f"（{value!r}）")
        opts["export"] = value
    elif arg == "--trend-export-file":
        if not value.strip():
            return _trend_usage_error("--trend-export-file 不能是空路径")
        opts["export_file"] = value
    elif arg == "--archive-dir":
        if not value.strip():
            return _trend_usage_error("--archive-dir 不能是空路径")
        opts["archive_dir"] = value
    elif arg == "--trend-export-dir":
        if not value.strip():
            return _trend_usage_error("--trend-export-dir 不能是空路径")
        opts["export_dir"] = value
        opts["export_dir_flag"] = True
    elif arg == "--trend-export-keep":
        keep, err = _keep_value(value, "--trend-export-keep",
                                "至少保留最新一份导出")
        if err is not None:
            return _trend_usage_error(err)
        opts["export_keep"] = keep
    else:
        limit, err = _history_keep(value, arg)
        if err is not None:
            return _trend_usage_error(err)
        if arg == "--trend-limit":
            opts["limit"] = limit
        elif arg == "--trend-alert-worsened":
            opts["alert_worsened"] = limit
            opts["alert_gate"] = True
        else:
            opts["alert_error_streak"] = limit
            opts["alert_gate"] = True
    return None


def _trend_parse_args(args: list[str]):
    opts = {"json": False, "archive_dir": None, "limit": None,
            "alert_gate": False, "alert_worsened": None,
            "alert_error_streak": None, "export": None,
            "export_file": None, "export_dir": None,
            "export_dir_flag": False, "export_keep": None,
            "export_stdout": False}
    seen_value_flags: set[str] = set()
    value_flags = ("--archive-dir", "--trend-limit",
                   "--trend-alert-worsened",
                   "--trend-alert-error-streak",
                   "--trend-export", "--trend-export-file",
                   "--trend-export-dir", "--trend-export-keep")
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--trend":
            pass
        elif arg == "--json":
            opts["json"] = True
        elif arg == "--trend-alert":
            opts["alert_gate"] = True
        elif arg == "--trend-export-stdout":
            opts["export_stdout"] = True
        elif arg in _SELF_ONLY_FLAGS:
            return None, _trend_usage_error(
                f"{arg} 是自检模式参数，不能与 --trend 同用")
        elif arg in value_flags:
            if arg in seen_value_flags:
                return None, _trend_usage_error(
                    f"{arg} 重复给出（带值参数只给一次，不静默取最后一个）")
            seen_value_flags.add(arg)
            if i + 1 >= len(args):
                return None, _trend_usage_error(f"{arg} 缺参数值")
            value = args[i + 1]
            value_err = _flag_value_error(arg, value)
            if value_err is not None:
                return None, _trend_usage_error(value_err)
            i += 1
            rc = _trend_parse_value_flag(arg, value, opts)
            if rc is not None:
                return None, rc
        else:
            return None, _trend_usage_error(f"未知参数 {arg}")
        i += 1
    return opts, None


def _trend_validate_stdout(opts: dict):
    checks = [
        (opts["json"] and opts["export"],
         "--json 与 --trend-export 不能同用（两种 stdout 形态）"),
        (opts["export_stdout"] and not opts["export"],
         "--trend-export-stdout 须配 --trend-export csv|jsonl 明示格式（不猜格式）"),
        (opts["export_stdout"] and opts["export_file"],
         "--trend-export-stdout 与 --trend-export-file 不能同用（stdout 与单份落文件二选一）"),
        (opts["export_stdout"] and opts["export_dir_flag"],
         "--trend-export-stdout 与 --trend-export-dir 不能同用（stdout 与轮转落目录二选一）"),
        (opts["export_stdout"] and opts["export_keep"] is not None,
         "--trend-export-stdout 与 --trend-export-keep 不能同用（keep 只对轮转落目录有意义）"),
    ]
    for bad, message in checks:
        if bad:
            return _trend_usage_error(message)
    return None


def _trend_validate_file_dir(opts: dict):
    checks = [
        (opts["export_file"] and not opts["export"],
         "--trend-export-file 须配 --trend-export csv|jsonl 明示格式（不按文件后缀猜）"),
        (opts["export_dir_flag"] and not opts["export"],
         "--trend-export-dir 须配 --trend-export csv|jsonl 明示格式（不按目录猜）"),
        (opts["export_dir_flag"] and opts["export_file"],
         "--trend-export-dir 与 --trend-export-file 不能同用（轮转落目录与单份落文件二选一）"),
        (opts["export_keep"] is not None
         and (not opts["export"] or opts["export_file"]),
         "--trend-export-keep 须配 --trend-export 与轮转目录"
         f"（--trend-export-dir 或 env {EXPORT_DIR_ENV}）"),
    ]
    for bad, message in checks:
        if bad:
            return _trend_usage_error(message)
    return None


def _trend_resolve_options(opts: dict):
    env_export_suppressed = False
    if not opts["export_dir"] and not opts["export_file"]:
        env_export_dir = os.environ.get(EXPORT_DIR_ENV, "").strip()
        if env_export_dir and opts["export_stdout"]:
            env_export_suppressed = True
        elif env_export_dir:
            opts["export_dir"] = env_export_dir
    if opts["export_keep"] is not None and not opts["export_dir"]:
        return False, env_export_suppressed, _trend_usage_error(
            "--trend-export-keep 需要轮转目录：给 --trend-export-dir 或设 env "
            f"{EXPORT_DIR_ENV}")
    rotating = bool(opts["export"] and opts["export_dir"]
                    and not opts["export_file"]
                    and not opts["export_stdout"])
    if rotating and opts["export_keep"] is None:
        env_keep = os.environ.get(EXPORT_KEEP_ENV, "").strip()
        if env_keep:
            keep, err = _keep_value(env_keep, EXPORT_KEEP_ENV,
                                    "至少保留最新一份导出")
            if err is not None:
                return False, env_export_suppressed, _trend_usage_error(err)
            opts["export_keep"] = keep
        else:
            opts["export_keep"] = EXPORT_KEEP_DEFAULT
    if not opts["archive_dir"]:
        env_dir = os.environ.get(HISTORY_DIR_ENV, "").strip()
        if env_dir:
            opts["archive_dir"] = env_dir
    if not opts["archive_dir"]:
        return False, env_export_suppressed, _trend_usage_error(
            f"需要存档目录：给 --archive-dir 或设 env {HISTORY_DIR_ENV}")
    return rotating, env_export_suppressed, None


def _trend_emit(trend: dict, opts: dict, rotating: bool, gate_note: str,
                alert_triggered: bool, env_export_suppressed: bool) -> bool:
    export_failed = False
    if rotating:
        outcome = rotate_trend_export(
            trend, opts["export"], opts["export_dir"], opts["export_keep"])
        if outcome["written"]:
            print(f"  趋势导出已轮转落文件 {outcome['name']}"
                  f"（{outcome['format']}，{outcome['rows']} 行，"
                  f"{outcome['bytes']} 字节，保留 "
                  f"{outcome['kept']}/{outcome['keep']} 份"
                  + (f"，轮转删 {len(outcome['pruned'])} 份"
                     if outcome["pruned"] else "")
                  + "，0600、不覆盖）", file=sys.stderr)
        for err in outcome["errors"]:
            print(f"swarm doctor trend: {err}", file=sys.stderr)
        export_failed = bool(outcome["errors"])
        print(gate_note, file=sys.stderr)
    elif opts["export"] and opts["export_file"]:
        outcome = write_trend_export_file(
            trend, opts["export"], opts["export_file"])
        if outcome["written"]:
            print(f"  趋势导出已原子落文件 {outcome['name']}"
                  f"（{outcome['format']}，{outcome['rows']} 行，"
                  f"{outcome['bytes']} 字节，0600、不覆盖）",
                  file=sys.stderr)
        for err in outcome["errors"]:
            print(f"swarm doctor trend: {err}", file=sys.stderr)
        export_failed = bool(outcome["errors"])
        print(gate_note, file=sys.stderr)
    elif opts["export"]:
        sys.stdout.write(render_trend_export(trend, opts["export"]))
        if env_export_suppressed:
            print("  显式 --trend-export-stdout 压过 env "
                  f"{EXPORT_DIR_ENV} 轮转目录：本次只打 "
                  "stdout，不建目录、不落文件、不轮转",
                  file=sys.stderr)
        print(gate_note, file=sys.stderr)
    elif opts["json"]:
        payload = dict(trend)
        payload["alert_gate"] = {
            "enabled": opts["alert_gate"],
            "triggered": alert_triggered,
            "note": "闸开启时告警触发退出 1；只加严不放松"
                    "无可用/坏存档/最新 error 的既有口径"
                    if opts["alert_gate"] else
                    "闸未开启，告警只报告不影响退出码"}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(render_trend_text(trend))
        print(gate_note)
    return export_failed


def _trend_main(args: list[str]) -> int:
    """--trend [--archive-dir <dir>] [--trend-limit <N>] [--json]
    [--trend-alert] ...（只读已有存档，不生成新 snapshot、不存档、
    不轮转；退出码 0 正常，1 无可用/坏存档/最新 error/告警触发/
    导出失败，2 用法错）。"""
    opts, rc = _trend_parse_args(args)
    if rc is not None:
        return rc
    rc = _trend_validate_stdout(opts)
    if rc is not None:
        return rc
    rc = _trend_validate_file_dir(opts)
    if rc is not None:
        return rc
    rotating, env_export_suppressed, rc = _trend_resolve_options(opts)
    if rc is not None:
        return rc
    trend = history_trend(
        opts["archive_dir"],
        opts["limit"] if opts["limit"] is not None
        else TREND_DEFAULT_LIMIT,
        alert_worsened_steps=opts["alert_worsened"]
        if opts["alert_worsened"] is not None
        else TREND_ALERT_DEFAULT_WORSENED_STEPS,
        alert_error_streak=opts["alert_error_streak"]
        if opts["alert_error_streak"] is not None
        else TREND_ALERT_DEFAULT_ERROR_STREAK)
    alert_triggered = bool(trend["alerts"]["triggered"])
    gate_note = ("  趋势告警闸 "
                 + ("已开启：" + ("触发，退出 1" if alert_triggered
                                   else "未触发")
                    if opts["alert_gate"] else
                    "未开启（告警只报告不影响退出码；"
                    "--trend-alert 开启）"))
    export_failed = _trend_emit(
        trend, opts, rotating, gate_note, alert_triggered,
        env_export_suppressed)
    if trend["errors"] or trend["skipped"] \
            or not trend["included"] \
            or trend["level"]["latest"] == "error" \
            or (opts["alert_gate"] and alert_triggered) \
            or export_failed:
        return 1
    return 0


def _diff_main(args: list[str]) -> int:
    """--diff before.json after.json [--json]（第五十四批）。

    退出码：0 未变差（含 improved/changed/unchanged），1 变差
    或不可比，2 用法/读文件/JSON 错误。不跑新 snapshot，只比
    两份已存报告（部署前后各存一份 --json 即可作回归闸）。
    """
    as_json = "--json" in args
    rest = [a for a in args if a != "--json"]
    if len(rest) != 3 or rest[0] != "--diff":
        print("用法: swarm-doctor.py --diff <before.json> "
              "<after.json> [--json]", file=sys.stderr)
        return 2
    before, err = _load_snapshot_file(rest[1])
    if err is None:
        after, err = _load_snapshot_file(rest[2])
    if err is not None:
        print(f"swarm doctor diff: {err}", file=sys.stderr)
        return 2
    diff = diff_snapshots(before, after)
    if as_json:
        print(json.dumps(diff, ensure_ascii=False, indent=2))
    else:
        print(render_diff_text(diff))
    verdict = diff["summary"]["verdict"]
    return 1 if verdict in ("worsened", "incomparable") else 0


# usage 单一事实源（第六十四批）：薄入口直接引用 CLI_USAGE，
# 不再各存一份。--help 只独立给出（详细说明在薄脚本
# docstring），与其它参数同用是用法错。
CLI_USAGE = ("用法: swarm-doctor.py [--json] "
             "[--archive-dir <dir> | --no-archive] "
             "[--history-keep <N>] [--diff-latest] | "
             "--diff <before.json> <after.json> [--json] | "
             "--trend [--archive-dir <dir>] "
             "[--trend-limit <N>] [--trend-alert] "
             "[--trend-alert-worsened <N>] "
             "[--trend-alert-error-streak <N>] "
             "[--trend-export csv|jsonl "
             "[--trend-export-stdout | "
             "--trend-export-file <path> | "
             "--trend-export-dir <dir> "
             "[--trend-export-keep <N>]]] [--json] | --help")
_MAIN_USAGE = CLI_USAGE


def _parse_main_args(args: list[str]):
    """解析自检模式参数，返回 (opts, error)。

    存档显式 opt-in：--archive-dir 优先于 env
    AGENT_STACK_DOCTOR_HISTORY_DIR，--no-archive 压过 env。
    --diff-latest 必须有存档目录（没有上一份可比的来源）。
    未知参数/缺值/冲突一律 error（退出 2），不静默忽略。
    """
    opts = {"json": False, "archive_dir": None, "no_archive": False,
            "keep": None, "diff_latest": False}
    seen_value_flags: set[str] = set()
    keep_explicit = False
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--json":
            opts["json"] = True
        elif arg == "--no-archive":
            opts["no_archive"] = True
        elif arg == "--diff-latest":
            opts["diff_latest"] = True
        elif arg in ("--archive-dir", "--history-keep"):
            if arg in seen_value_flags:
                return None, (f"{arg} 重复给出（带值参数只给"
                              f"一次，不静默取最后一个）")
            seen_value_flags.add(arg)
            if i + 1 >= len(args):
                return None, f"{arg} 缺参数值"
            value = args[i + 1]
            value_err = _flag_value_error(arg, value)
            if value_err is not None:
                return None, value_err
            i += 1
            if arg == "--archive-dir":
                if not value.strip():
                    return None, "--archive-dir 不能是空路径"
                opts["archive_dir"] = value
            else:
                keep, err = _history_keep(value, "--history-keep")
                if err is not None:
                    return None, err
                opts["keep"] = keep
                keep_explicit = True
        else:
            return None, f"未知参数 {arg}"
        i += 1
    if opts["no_archive"] and opts["archive_dir"]:
        return None, "--archive-dir 与 --no-archive 冲突"
    if opts["no_archive"] and opts["diff_latest"]:
        return None, "--diff-latest 需要存档目录，不能配 --no-archive"
    if not opts["archive_dir"] and not opts["no_archive"]:
        env_dir = os.environ.get(HISTORY_DIR_ENV, "").strip()
        if env_dir:
            opts["archive_dir"] = env_dir
    if keep_explicit and not opts["archive_dir"]:
        # 第六十四批：显式 keep 却无存档目的地此前静默忽略
        # 跑完自检，写错命令假装生效；env keep 无存档时仍
        # 不咨询（部署级 env 不因本次不存档报错）。
        return None, ("--history-keep 须配存档目录"
                      "（--archive-dir 或 env "
                      f"{HISTORY_DIR_ENV}）；无存档时保留份数"
                      "无意义，不静默忽略")
    if opts["diff_latest"] and not opts["archive_dir"]:
        return None, ("--diff-latest 需要存档目录：给 --archive-dir "
                      f"或设 env {HISTORY_DIR_ENV}")
    if opts["keep"] is None:
        env_keep = os.environ.get(HISTORY_KEEP_ENV, "").strip()
        if env_keep and opts["archive_dir"]:
            keep, err = _history_keep(env_keep, HISTORY_KEEP_ENV)
            if err is not None:
                return None, err
            opts["keep"] = keep
        else:
            opts["keep"] = HISTORY_KEEP_DEFAULT
    return opts, None


def main(argv: list[str] | None = None) -> int:
    # 中文报告/闸注走 stdout/stderr：Windows 管道默认 cp1252
    # 会 UnicodeEncodeError，入口钉 UTF-8（同 run-local 口径）。
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    args = list(sys.argv[1:] if argv is None else argv)
    if args in (["--help"], ["-h"]):
        # 与薄脚本同口径（第六十四批）：独立 --help/-h 退出
        # 0；详细说明在薄脚本 docstring，模块入口给 usage
        # 并指过去，不报未知参数。与其它参数同用仍用法错。
        print(CLI_USAGE)
        print("详细说明: scripts/swarm-doctor.py --help")
        return 0
    for flag in _TREND_ONLY_FLAGS:
        if flag in args and "--trend" not in args:
            print(f"swarm doctor: {flag} 是 trend 模式参数，"
                  f"须配 --trend\n{_MAIN_USAGE}",
                  file=sys.stderr)
            return 2
    if "--diff" in args and "--trend" in args:
        print(f"swarm doctor: --diff 与 --trend 不能同用\n"
              f"{_MAIN_USAGE}", file=sys.stderr)
        return 2
    if "--diff" in args:
        return _diff_main(args)
    if "--trend" in args:
        return _trend_main(args)
    opts, parse_err = _parse_main_args(args)
    if parse_err is not None:
        print(f"swarm doctor: {parse_err}\n{_MAIN_USAGE}",
              file=sys.stderr)
        return 2
    snap = snapshot()
    errors = validate_snapshot(snap)
    if opts["diff_latest"]:
        outcome = diff_latest(snap, opts["archive_dir"],
                              opts["keep"])
        diff, history = outcome["diff"], outcome["history"]
        if opts["json"]:
            payload = dict(diff) if diff is not None else {
                "diff_schema_version": DIFF_SCHEMA_VERSION,
                "comparable": False, "summary": None}
            payload["history"] = history
            print(json.dumps(payload, ensure_ascii=False, indent=2,
                             default=str))
        else:
            if diff is not None:
                print(render_diff_text(diff))
            for line in _render_history_lines(history):
                print(line)
        if errors:
            print("swarm doctor: snapshot 契约校验失败："
                  + "；".join(errors), file=sys.stderr)
            return 1
        if history["errors"]:
            return 1
        if diff is not None and diff["summary"]["verdict"] in (
                "worsened", "incomparable"):
            return 1
        return 1 if snap["level"] == "error" else 0
    history = None
    if opts["archive_dir"] and not errors:
        history = archive_snapshot(snap, opts["archive_dir"],
                                   opts["keep"])
    if opts["json"]:
        # 发射前自校验（第五十三批）：坏契约不静默当正常报告
        # 发出去——JSON 仍打 stdout 供诊断，stderr 明说校验
        # 失败并以退出 1 信号（doctor 自身坏了，不是 level 口径）。
        # 存档结果走 stderr，不污染 stdout 的 snapshot 契约。
        print(json.dumps(snap, ensure_ascii=False, indent=2,
                         default=str))
        if history is not None:
            for line in _render_history_lines(
                    {**history, "first": False, "previous": None}):
                print(line, file=sys.stderr)
    else:
        print(render_text(snap))
        if history is not None:
            for line in _render_history_lines(
                    {**history, "first": False, "previous": None}):
                print(line)
    if errors:
        print("swarm doctor: snapshot 契约校验失败："
              + "；".join(errors), file=sys.stderr)
        return 1
    if history is not None and history["errors"]:
        return 1
    return 1 if snap["level"] == "error" else 0


if __name__ == "__main__":
    raise SystemExit(main())
