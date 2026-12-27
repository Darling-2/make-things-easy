#!/usr/bin/env python3
"""swarm-doctor.py — swarm 面自检薄入口（第十九批）。

为什么不接 `agent-stack doctor --swarm`：`bin/agent-stack` 在
冻结区（config/frozen.json），自主线不许自动落地它；doctor 本体
又是近千行 bash 自检，塞子段的撞车面远大于收益。本脚本只做
参数校验 + 转调 apps.swarm.doctor.main（B7 起迁入 apps/swarm/），报告逻辑全在模块里
（开关/配置/可选依赖/账本隔离四面，只读）。

用法
----
    swarm-doctor.py            文本报告（level=error 时退出 1）
    swarm-doctor.py --json     JSON 报告（带 schema_version，
                               发射前自校验契约；校验失败
                               stderr 明说并退出 1）
    swarm-doctor.py --diff <before.json> <after.json> [--json]
                               对比两份已存 snapshot（level/
                               warnings/九面变化，脱敏摘要）；
                               变差或不可比退出 1，可作部署
                               前后回归闸
    swarm-doctor.py --archive-dir <dir> [--history-keep <N>]
                               显式 opt-in 历史存档（第五十六批）：
                               本次 snapshot 原子存进目录并轮转
                               保留最近 N 份（默认 20）；也可设
                               env AGENT_STACK_DOCTOR_HISTORY_DIR
                               / AGENT_STACK_DOCTOR_HISTORY_KEEP，
                               --no-archive 压过 env 关闭。
                               默认不写盘，只读纪律不变
    swarm-doctor.py --diff-latest --archive-dir <dir> [--json]
                               新 snapshot 与存档中最新一份比，
                               对比成立才存档新一份；首次无上一
                               份明说并存档作基线；变差/不可比/
                               上一份坏存档退出 1
    swarm-doctor.py --trend [--archive-dir <dir>] [--json]
                               只读多份历史存档趋势（第五十七
                               批）：level 分布/走向、warnings
                               按 code 频次/首末见/最新状态、慢
                               面频次与耗时中位/最大；坏存档逐
                               份明说跳过；不生成新 snapshot、
                               不存档；无可用存档/含坏存档/最新
                               level=error 退出 1。存档目录也可
                               由 env 历史目录给，--trend-limit
                               <N> 限读最近 N 份。趋势告警常算
                               （连续 worsened 默认 ≥1 步、新
                               error code 持续默认 ≥3 份，第五
                               十八批）；--trend-alert 开启退出
                               码闸（触发退出 1，只加严不放松），
                               --trend-alert-worsened <N> /
                               --trend-alert-error-streak <N>
                               调阈值且同样开启闸。
                               --trend-export csv|jsonl 把
                               趋势压成同列摘要行打到
                               stdout（summary 首行 + 每份
                               存档一行，坏存档 skipped 行
                               不丢；脱敏、CSV 防公式注入；
                               与 --json 同用退出 2，告警
                               闸注走 stderr 不污染导出流，
                               退出码同 --trend 口径）。
                               --trend-export-file <path>
                               改原子落文件（第六十一批：
                               0600、不覆盖含符号链接、
                               fsync、父目录不创建；须配
                               --trend-export 明示格式不按
                               后缀猜；落盘失败退出 1 且
                               不回退打 stdout，趋势退出
                               码口径不变）。
                               --trend-export-dir <dir>
                               改周期轮转落目录（第六十
                               二批：带 UTC 时间戳+序号
                               命名、保留最近 keep 份默
                               认 20，--trend-export-keep
                               <N>/env
                               AGENT_STACK_DOCTOR_EXPORT_KEEP
                               可调；目录 opt-in 才创建，
                               env AGENT_STACK_DOCTOR_EXPORT_DIR
                               配 --trend-export 同样触发，
                               显式 --trend-export-file 压
                               过 env；只删同格式严格命名
                               导出，外来文件/另一格式/
                               符号链接永不删）。
                               --trend-export-stdout 显式
                               把目的地钉回 stdout（第六
                               十三批：压过 env 轮转目录，
                               不建目录、不落文件、不咨询
                               env keep，stderr 明说；须配
                               --trend-export 明示格式，与
                               --trend-export-file/
                               --trend-export-dir/
                               --trend-export-keep/--json
                               同用退出 2）
    swarm-doctor.py --help / -h
                               本说明（只独立给出，与其它
                               参数同用退出 2）
参数面统一口径（第六十四批审计）：布尔开关重复给出幂等
（--json/--trend/--trend-export-stdout 等，含 --diff
模式的 --json）；带值参数重复给出退出 2（不静默取最后
一个，--archive-dir 写两次不会悄悄存进第二个目录）；
带值参数的下一项是已知参数词（如 --archive-dir
--trend）判缺参数值退出 2，不把模式词当目录名；
--history-keep 显式给出却无存档目录退出 2，不静默
忽略；trend 专属参数缺 --trend、自检专属参数配
--trend 明说模式不符退出 2。等号形（--archive-dir=
<dir>）与 `--` 终止符不支持。
未知参数退出 2 并打印用法，不静默忽略（写错词不能假装跑了自检）。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from agent_stack.apps.swarm.doctor import (  # noqa: E402
    CLI_BOOLEAN_FLAGS, CLI_USAGE, CLI_VALUE_FLAGS, main)

# 参数表与 usage 单一事实源在模块（第六十四批），薄入口
# 只引用不复制，防两处漂移。
_USAGE = CLI_USAGE
_KNOWN = CLI_BOOLEAN_FLAGS + CLI_VALUE_FLAGS


def run(argv: list[str] | None = None) -> int:
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    args = list(sys.argv[1:] if argv is None else argv)
    if args in (["--help"], ["-h"]):
        print(__doc__)
        return 0
    if "--diff" in args:
        # --json 是布尔开关，重复给出幂等（第六十四批与
        # 其它模式对齐，此前 diff 模式独严）。
        rest = [a for a in args if a != "--json"]
        if not (len(rest) == 3 and rest[0] == "--diff"):
            print(_USAGE, file=sys.stderr)
            return 2
        return main(args)
    # 自检模式：只放行已知参数形状，细校验（缺值/冲突/env
    # 口径）由 main 单一事实源判，薄入口不复制一份逻辑。
    i = 0
    while i < len(args):
        if args[i] not in _KNOWN:
            print(_USAGE, file=sys.stderr)
            return 2
        i += 2 if args[i] in CLI_VALUE_FLAGS else 1
    return main(args)


if __name__ == "__main__":
    raise SystemExit(run())
