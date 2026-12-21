#!/usr/bin/env python3
"""life.py — 自主循环：观察 → 提议 → 实现 → 盲审 → 集成 → 归档

它解决什么问题
--------------
原来的 rsi_loop 是个"监工"：每 6 小时写一份复盘文档，每 1 小时从 4 个写死的
目标里挑一个派活。产出的 27 个任务全是 self_review / llm_plan 这类**自我元任务**，
没有一条改动过系统。而且它一停，task_runtime 的队列就永远是 0。

真正的自主需要闭环，缺的是三样东西：
  1. **可验证的产物** —— 不是"我建议优化"，而是"这里有个能跑的东西"
  2. **独立裁判** —— 自己说没问题不算数（LLM 有 self-preference bias，
     实测论文 2410.21819：模型给自家文本打分系统性偏高）
  3. **档案** —— 试过什么、为什么失败，否则会反复撞同一面墙

六个阶段
--------
    observe   收集客观事实（服务/内存/容器/日志/任务），用规则挑出"值得动"的点
    propose   LLM 出方案：问题、假设、动作、目标文件、验收标准、风险、回滚
    implement 独立会话（life profile）在 sandbox 里做出产物 + 自测输出
    audit     **另一个模型、全新会话、只看产物与验收标准**，不给过程文档
    integrate 只有审计通过 + 路径在白名单 + 今日未超限，才落地（git 可回滚）
    archive   记录结论，喂给下一轮避免重复

为什么审计用 HTTP 直连而不是再起一个 agent
-------------------------------------------
起 agent 意味着给它工具，它就能读到 attempts/ 里的过程文档——"不提交过程文档"
就变成了口头约定。直连模型 API 没有工具、没有文件系统，**物理上看不到**
过程，只能看到我们塞进 prompt 的那几段。这是用架构保证盲审，不是用提示词。

**2026-11-02 已变更**：盲审优先走带工具的会话（裁判要能核对"这个函数
到底存不存在"），但 `attempts/` **根本不挂进沙箱**——"看不到过程"
这条保证没变，只是从"没有工具"换成了"工具看得见仓库、看不见 attempts"。
会话不可用时仍退回这条无工具的 HTTP 直连路径。

用法
----
    life.py status              当前阶段、计数、最近一次结论
    life.py observe             只观察，打印发现
    life.py run [--dry-run]     跑一个完整周期
    life.py audit <id>          对某次尝试重新盲审
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, date
from pathlib import Path

import priv as PRIV
from agent_stack import llm as LLM  # 模型中间件（唯一模型入口）
from agent_stack import config as STACKCONF  # noqa: E402  密钥/敏感分区唯一入口
from agent_stack.core import capabilities as CAP  # noqa: E402  角色能力唯一来源
from agent_stack.core.jsonx import extract_json  # 纯 JSON 解析，住 core 层
from agent_stack.core import outcome as OUT  # noqa: E402  "成功"的唯一定义
from agent_stack.ports import exec as PEXEC  # 唯一执行实现
from agent_stack.ports import gitcmd as GITCMD  # 宿主 git 硬化入口
from agent_stack.ports import filelock as FILELOCK  # 跨平台文件锁
from agent_stack.ports import process as PPROC  # 跨平台负载/判活
from agent_stack.ports import state as PSTATE  # 唯一状态实现
from agent_stack.runtime import shutdown as SHUTDOWN  # 进程级停止旗（v2/v3 同一面）
import fitness as FITNESS  # noqa: E402  每次尝试的分数（可比较）
import liveness as LIVE  # noqa: E402  会话结束/卡死的真实状态判定（不靠墙钟）
import manager as MGR_IO  # noqa: E402  系统级管理者（全局影响审查）
import sandbox as SANDBOX  # noqa: E402  特权动作唯一通路（docker 组已摘）

HOME = Path.home()
HERMES = HOME / ".hermes"
# 状态根可被 AGENT_STACK_LIFE_DIR 覆盖：测试和沙箱验证必须能写到别处。
# 默认值不变（~/life），生产行为不受影响。
LIFE = Path(os.environ.get("AGENT_STACK_LIFE_DIR") or (HOME / "life"))
STACK = Path(os.environ.get("AGENT_STACK_ROOT")
             or Path(__file__).resolve().parent.parent)
CONFIG = STACK / "config" / "life.json"
STATE = LIFE / "state.json"
FINDINGS = LIFE / "findings"
PROPOSALS = LIFE / "proposals"
ATTEMPTS = LIFE / "attempts"
ARCHIVE = LIFE / "archive"
MEMORY = LIFE / "memory"
NEEDS_HUMAN = LIFE / "needs-human.jsonl"

DEFAULTS = {
    "gateway_url": "http://127.0.0.1:3001/v1",
    "proposer_model": "openai/gpt-oss-120b",
    "auditor_model": "qwen/qwen3.8-27b",
    "implementer_profile": "life",
    # 出厂值只有 config/limits.json 的 SAFE_FALLBACK 一份。这里原来另写了一套更严的
    # （每日 1 次落地），于是 life.json 读不通的那一天，限制从最里层自己回来了。
    # 这一层只该在两个文件都读不到时生效，所以它必须和面板的出厂值口径一致。
    "max_integrations_per_day": 0,
    "auto_integrate": False,
    "allowed_paths": ["scripts/", "hooks/", "skills/", "docs/", "config/sections/"],
    # **时间预算**，不是杀手：用来在开工前挑一个"算得过账"的模型。
    # 会话是否还活着由 liveness 读 state.db 判定（ended/active/orphaned）。
    "implement_timeout": 1800,
    # 显式运维上限（0 = 不设）。只有它会让实现会话被墙钟打断，
    # 日志会写明"运维显式指定"；正常路径没有秒表。
    "implement_operator_timeout": 0,
    "audit_timeout": 180,
}


# ── 基础 ──────────────────────────────────────────────────────
def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def cfg() -> dict:
    c = dict(DEFAULTS)
    if CONFIG.exists():
        try:
            c.update(json.loads(CONFIG.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001  # noqa: swallow（config.json 是半截 JSON 就退回出厂默认，人下次改设置会重写它）
            pass
    # 节流面板覆盖。所有"一天几次 / 冷却多久 / 预算几秒"只在一个地方定义
    # （config/limits.json，网页端限额面板直接读写），不在这里再存一份。
    # 面板读不到就退回 life.json——一次坏写入绝不能让自主循环停摆。
    try:
        from agent_stack import limits as _LIMITS
        c.update(_LIMITS.overlay_life())
    except Exception:  # noqa: BLE001  # noqa: swallow（面板不可用时保持旧行为）
        pass
    return c


def gateway_key() -> str:
    try:
        return STACKCONF.secret("GATEWAY_KEY")
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到密钥返回空串：调用方按"没配网关"处理，在这里抛会让整轮体检中断）
        return ""


def sh(cmd: list[str], timeout: int = 20) -> str:
    """走 ExecPort（唯一执行实现）。失败返回空串是历史语义，新代码请用 PEXEC.run 取 rc。"""
    return PEXEC.run(cmd, timeout=timeout).out


def _gitrun(args: list[str], cwd=None, timeout=None, **kw):  # noqa: dup（各脚本独立入口共用同一容错口径；共享落点应是 gitcmd 的容错变体，src 不在本批文件面，下沉后删此副本）
    """宿主 git 唯一入口（ports/gitcmd 硬化）。STACK 是 agent 可写仓库，
    预置 hooksPath/fsmonitor/filter 不能借控制面之手执行。危险配置
    拒绝转成 rc=127 的普通失败，调用方原有 rc 判定/回滚口径不变，
    拒绝理由打到 stderr 留痕，不静默。"""
    try:
        return GITCMD.run(args, cwd=cwd, timeout=timeout, **kw)
    except GITCMD.GitConfigDanger as exc:
        print(f"! {exc}", file=sys.stderr)
        return PEXEC.ExecResult(127, "", str(exc))


def _git_out(args: list[str], timeout: int = 20) -> str:
    """只读 git 查询的 sh 形态：失败/被拒返回空串（历史语义）。"""
    return _gitrun(args, cwd=STACK, timeout=timeout).out


def _sp():
    """按当前 STATE 路径构造端口。

    每次都现算而不是缓存：测试会改 `life.STATE` 指向临时目录，
    缓存实例会写到真实文件去（fitness 就踩过这个坑）。
    """
    return PSTATE.JsonState(STATE.parent)


def load_state() -> dict:
    d = _sp().read(STATE.name, None)
    return d if isinstance(d, dict) else {"cycles": 0, "integrated": [],
                                          "last_run": None}


def save_state(s: dict) -> None:
    # 原子写（tmp + replace）：原来直接 write_text，写到一半断电/被 kill
    # 就留下半截 JSON，下一轮 load 失败后当成"首次运行"，历史全丢。
    _sp().write(STATE.name, s)


def write_json(p: Path, d: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")


# `extract_json` 已迁到 `agent_stack.core.jsonx`（顶部 import 进来）。
#
# 为什么搬走：它原来就住在这个位置，于是 curiosity / idle / hypotheses
# 想解析一次 JSON 就得 `import life`——而 life 反过来要 import 这三个模块
# 做阶段调度，形成 6 个导入环。环是用「函数内延迟 import」遮住的：
# 运行时不出错，但没人能靠读 import 头看懂依赖方向，改 life 的导入时机
# 就可能踩到半初始化的模块。
#
# 纯函数（只依赖 re/json）没有理由待在 2828 行的 god module 里。搬走后
# 依赖图变成单向：life → {curiosity, idle, hypotheses} → core.jsonx。
# `life.extract_json` 这个名字仍然可用（就是上面 import 进来的那个对象），
# 所以老调用点一个都不用改。


def chat(model: str, prompt: str, timeout: int, system: str = "",
         max_tokens: int = 2000) -> str:
    """兼容壳：真正的实现在 `agent_stack.llm.gateway`。

    为什么留这个壳：life 内部还有 6 处调它，一次性全改会把这次重构的
    风险面从"模型层"扩散到"整个自改循环"。壳很薄（一行委托），
    行为完全一致；等 life 整体迁进 apps/ 时再统一换成 llm.complete。

    注意：**这条直连 HTTP 的兜底路径**没有工具、没有文件系统——这是盲审的
    物理基础之一。2026-11-02 起，角色会话（role_json）**有**工具，所以
    盲审的第一道选择是会话；只有会话不可用时才退回这条无工具路径。

    停止中**这条路也关门**：`role_json` 拿不到会话结果时调用方退回 `chat()`，
    只在 `agent_session` 设闸等于把"别起会话"变成"改花一次直连 HTTP"，
    最坏等满 `timeout` 秒——那正是把优雅停止拖过 `TimeoutStopSec` 的东西。
    返回 `ERR` 前缀沿用这里既有的失败语汇，调用方本来就会把它当"上游没给结果"。
    """
    if SHUTDOWN.requested():
        return f"{LLM.ERR} 停止中：不发模型调用（{SHUTDOWN.reason()}）"
    out = LLM.chat_as(model, prompt, timeout, system, max_tokens,
                      agent=f"life:{model}")
    if not out.startswith(LLM.ERR) and out.strip():
        return out
    # 指定模型挂了（429/502/超时）→ **走策略换一个**。
    #
    # 为什么必须兜这一层：调用方大多写死了一个模型名（proposer_model 等），
    # 而策略知道谁在冷却、谁还活着、谁属于哪家供应商。不兜的话，
    # 网关一耗尽（实测 2026-10-31 01:46 "All models exhausted: 4 routes
    # checked"）整个自主循环就卡死在这个名字上，明明 AMD / nous 还有空闲模型。
    #
    # **空回复也走这条兜底**：推理模型（gpt-oss-120b 等）会把 token 全花在
    # 思考上，正文为空。原来 `out.startswith(ERR)` 判不出这种情况，
    # 于是 "" 被当成成功往下传，调用方看到"没有产出"却不知道为什么——
    # 实测 2026-10-31 02:03/02:05 好奇连续两轮就这么空转，日志只写
    # 「上游没给结果：」后面是空白。
    alt = LLM.complete(prompt, kind="code", system=system,
                       max_tokens=max_tokens, timeout=timeout,
                       agent=f"life:{model}")
    if not alt.startswith(LLM.ERR) and alt.strip():
        return alt
    # 两条路都没给出内容：返回 ERR 而不是空串，让调用方看见真实原因。
    if out.startswith(LLM.ERR):
        return out
    return f"{LLM.ERR} 上游返回空内容（{model}；推理模型可能把 token 花在思考上）"


# ── 1. observe ────────────────────────────────────────────────
def _docker_stats() -> list[dict]:
    out = sh(PRIV.docker(["docker", "stats"]), timeout=25)
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        m = re.match(r"([\d.]+)([KMG]i?B)", parts[1])
        mb = 0.0
        if m:
            v = float(m.group(1))
            mb = {"B": v / 1e6, "KB": v / 1e3, "KIB": v / 1e3,
                  "MB": v, "MIB": v, "GB": v * 1000, "GIB": v * 1000}.get(
                      m.group(2).upper(), v)
        rows.append({"name": parts[0], "mem_mb": round(mb), "cpu": parts[2]})
    return rows


def _upstream_usage(hours: int = 24) -> list[dict]:
    """各上游近 N 小时的调用量——判断"占着内存但不干活"。"""
    db = HOME / "free-llm-stack" / "flm-data" / "freeapi.db"
    if not db.exists():
        return []
    import sqlite3
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
        rows = c.execute(
            "select k.platform, coalesce(nullif(k.label,''),'-') lbl, count(r.id) n, "
            "sum(case when r.status='success' then 1 else 0 end) ok "
            "from api_keys k left join requests r on r.key_id=k.id "
            f"and r.created_at >= datetime('now', '-{hours} hours') "
            "group by k.id order by n desc"
        ).fetchall()
        c.close()
        return [{"platform": r[0], "label": r[1], "calls": r[2], "ok": r[3] or 0} for r in rows]
    except Exception:  # noqa: BLE001
        return []


def observe() -> dict:
    facts: dict = {"ts": now()}

    facts["mem"] = {}
    try:
        from agent_stack.runtime.platform_resources import memory_status
        reading = memory_status()
        if reading.known:
            if reading.total_mb is not None:
                facts["mem"]["MemTotal"] = int(reading.total_mb)
            facts["mem"]["MemAvailable"] = int(reading)
    except Exception:  # noqa: BLE001  # noqa: swallow（内存遥测读不出就留空 dict，下游 .get() 显示未知而不是编一个数）
        pass

    du = shutil.disk_usage("/")
    facts["disk"] = {"total_gb": round(du.total / 1e9), "used_pct": round(du.used / du.total * 100, 1)}
    try:
        facts["temp_c"] = round(int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000, 1)
    except Exception:  # noqa: BLE001
        facts["temp_c"] = None
    la = PPROC.loadavg()
    facts["load"] = [round(x, 2) for x in la] if la else None

    units = ["hermes-gateway", "hermes-dashboard",
             "agent-bridge.path", "agent-dashboard", "bot-desktop", "bot-novnc"]
    facts["services"] = {u: (sh(["systemctl", "--user", "is-active", u]) or "inactive") for u in units}
    facts["failed_user"] = [l.split()[0] for l in sh(
        ["systemctl", "--user", "list-units", "--state=failed", "--no-legend", "--plain"]).splitlines() if l.strip()]
    facts["failed_system"] = [l.split()[0] for l in sh(
        ["systemctl", "list-units", "--state=failed", "--no-legend", "--plain"]).splitlines() if l.strip()]

    facts["containers"] = _docker_stats()
    facts["upstreams"] = _upstream_usage()

    tdir = HOME / ".hermes" / "autonomous" / "tasks"
    facts["tasks"] = {s: len(list((tdir / s).glob("*.json")))
                      for s in ("queued", "running", "completed", "failed") if (tdir / s).is_dir()}

    # 近 24h 的错误行数（只数不读内容，够判断趋势）
    err = 0
    for lg in (HOME / ".hermes" / "autonomous" / "logs").glob("*.log"):
        try:
            with lg.open(encoding="utf-8", errors="replace") as f:
                for line in f:
                    if "ERROR" in line or "Traceback" in line:
                        err += 1
        except Exception:  # noqa: BLE001  # noqa: swallow（单个日志文件读不动就跳过它，错误计数少算这一个）
            pass
    facts["log_errors"] = err
    return facts


def derive_findings(facts: dict, persist: bool = False) -> list[dict]:
    """规则挑问题，不花模型 token。每条都带证据，能被验证。

    persist=False 时**不写状态**：`life.py observe` 是只读诊断命令
    （functest 会跑它），不该因为"看了一眼"就改写静音计时。
    """
    out: list[dict] = []
    mem = facts.get("mem") or {}
    total = mem.get("MemTotal") or 1
    avail = mem.get("MemAvailable") or 0
    swap_total = mem.get("SwapTotal") or 0
    swap_used = swap_total - (mem.get("SwapFree") or 0)

    # 1) 大内存低使用：容器占内存但近 24h 几乎没被调用
    usage = {u["label"]: u for u in facts.get("upstreams") or []}
    for c in facts.get("containers") or []:
        if c["mem_mb"] < 250:
            continue
        key = {"omniroute": "omniroute-ddgw", "freellmapi": "g4f-keyless"}.get(c["name"], "")
        calls = usage.get(key, {}).get("calls", None) if key else None
        if calls is not None and calls < 20:
            out.append({
                "id": f"mem-{c['name']}",
                # 2026-11-01 更正：原注释写「白名单只允许重启容器」，是错的。
                # `priv-exec docker-update-memory <容器> <字节>` 自 10-30 起就存在、
                # 免密、有界（128MiB..2GiB，容器限定 freellmapi/g4f/magpie/
                # omniroute/omniroute-shim）、记 /var/log/priv-exec.log。
                # 实测：`sudo -n /usr/local/bin/priv-exec docker-update-memory
                # nosuchcontainer 134217728` → 拒绝（rc=3，通道通、只是拒绝非法参数）。
                #
                # 那为什么仍然判 manual：**实现者在 bwrap 沙箱里跑不了 sudo**
                # （no_new_privs 会挡住，rc=1），而现在没有「特权执行器」这一层。
                # 所以卡点不是权限，是缺一条非沙箱、只允许调 priv-exec 的执行通道。
                # 详见 docs/PRIVILEGE-NOTES.md 与 docs/ARCHITECTURE.md §10。
                "needs": "docker-resize",
                "severity": "medium",
                "title": f"{c['name']} 占 {c['mem_mb']}MB，近 24h 仅 {calls} 次调用",
                "evidence": f"docker stats mem={c['mem_mb']}MB；FreeLLMAPI 记录该上游 24h 调用 {calls} 次"
                            f"（成功 {usage.get(key, {}).get('ok', 0)}）；整机可用内存 {avail}MB/{total}MB",
                "measurable": "停止或降配后，整机可用内存应上升 ≥200MB，且主链路成功率不变",
            })

    # 2) 失败单元
    #
    # **要排除"结构性必然失败"的单元。** 实测 2026-11-02：这台机器是 headless
    # 的，`xdg-desktop-portal{,-gtk}` 每次开机都会失败（没有 D-Bus 会话总线），
    # 和 agent 系统毫无关系。但它每轮都被报成"2 个单元处于 failed 状态"，
    # 分类成 manual（需要 sudo），白烧一轮——而且永远修不好，因为那是环境属性
    # 不是故障。一份永远为红的报告等于没有报告。
    IGNORE_UNITS = {
        "xdg-desktop-portal.service",
        "xdg-desktop-portal-gtk.service",
    }
    bad = [u for u in (facts.get("failed_user") or []) + (facts.get("failed_system") or [])
           if u and not u.startswith("●") and u.strip() not in IGNORE_UNITS]
    if bad:
        out.append({
            "id": "failed-units",
            "needs": "sudo",
            "severity": "low",
            "title": f"{len(bad)} 个单元处于 failed 状态",
            "evidence": ", ".join(bad[:6]),
            "measurable": "处理后可 `systemctl list-units --state=failed` 为空或只剩已知无害项",
        })

    # 3) 服务掉线
    down = [k for k, v in (facts.get("services") or {}).items() if v != "active"]
    if down:
        out.append({
            "id": "services-down",
            "severity": "high",
            "title": f"{len(down)} 个服务不在 active",
            "evidence": ", ".join(f"{k}={v}" for k, v in facts["services"].items() if v != "active"),
            "measurable": "全部恢复 active，且 dashboard /api/state 能正常返回",
        })

    # 4) swap 压力
    #
    # **判据从"用了多少 swap"改成"是不是真的在换页"。**
    # 原来只要 swap 用量 > 25% 就报 medium + needs sudo。这台 4GB 机器跑
    # 多个 agent 会话，swap 常年 40%——那是内核把冷页停在那儿，不是故障。
    # 结果每轮都报一条"swap 已用 1228MB"，而修它需要 root，只能标 manual。
    # 一条永远为真、又永远做不了的报告，等于噪音。
    #
    # 真压力的特征是：swap 用得多 **且** 可用内存已经很低（马上要开始换页）。
    # 只看 swap 用量会把"安静停着的冷页"误判成"内存不够"。
    _mem_low = avail * 5 < total          # MemAvailable < 20%
    if swap_total and _mem_low and swap_used / swap_total > 0.5:
        out.append({
            "id": "swap-pressure",
            # swapoff/swapon 需要 root，不在白名单里
            "needs": "sudo",
            "severity": "medium",
            "title": f"swap 已用 {swap_used}MB / {swap_total}MB",
            "evidence": f"可用内存 {avail}MB；负载 {facts.get('load') or '未知'}",
            "measurable": "释放常驻进程后 swap 使用下降，或可用内存上升 ≥150MB",
        })

    # 5) 任务失败堆积
    t = facts.get("tasks") or {}
    if (t.get("failed") or 0) > 0:
        out.append({
            "id": "task-failures",
            "severity": "medium",
            "title": f"{t['failed']} 个任务处于 failed",
            "evidence": f"queued={t.get('queued')} completed={t.get('completed')}",
            "measurable": "失败任务归零或全部归档，且失败原因有记录",
        })

    # 5b) 组织级：从未被用过的 skill（占了上下文，却从没帮上忙）
    try:
        import importlib.util as _iu
        spec = _iu.spec_from_file_location("mx", STACK / "scripts" / "metrics.py")
        mx = _iu.module_from_spec(spec); spec.loader.exec_module(mx)
        sm = mx.skill_metrics()
        dead = sm.get("dead_skills") or []
        if len(dead) >= 3:
            out.append({
                "id": "dead-skills",
                "severity": "low",
                "title": f"{len(dead)} 个 skill 从未被使用",
                "evidence": f"用过 {sm.get('skills_used')} 个，从未用过 {len(dead)} 个："
                            + ", ".join(dead[:6]),
                "measurable": "处理后可让 skills 索引里不再有长期零使用的条目，"
                              "且 `hermes skills list --enabled-only` 仍能正常加载",
            })
    except Exception:  # noqa: BLE001  # noqa: swallow（这条"skill 从未使用"的证据算不出就少一条建议，不该拖垮整轮提案）
        pass

    # 5c) 组织级：提议模型失败率过高（说明模型选得不对，不是任务太难）
    try:
        import importlib.util as _iu2
        spec2 = _iu2.spec_from_file_location("mx2", STACK / "scripts" / "metrics.py")
        mx2 = _iu2.module_from_spec(spec2); spec2.loader.exec_module(mx2)
        # 只看最近 N 轮：历史失败（修复前的）不该一直压着指标
        win = int((cfg().get("metrics_window_rounds") or 5))
        recs = mx2.archive_records(0)[-win:]
        lm = mx2.loop_metrics(recs)
        # 只有"最近一轮也失败"才报：否则修复完成后这个指标会一直压着，
        # 每轮都去修同一处，修不动又失败，形成自我强化。
        #
        # 归因必须诚实：之前把「实现阶段失败」写成「提议模型失败率」，
        # 于是每轮都去修提议器（它本来没问题），修完照样失败 →
        # 同一条假诊断重复出现，一天 12 次额度里 8 次浪费在这上面。
        last_failed = bool(recs) and recs[-1].get("verdict") == "error"
        rate = lm.get("implement_error_rate", 0) or 0
        if last_failed and lm.get("rounds", 0) >= 4 and rate > 0.3:
            sig = ""
            try:
                sig = last_impl_error_signature() or ""
            except Exception:  # noqa: BLE001
                sig = ""
            out.append({
                "id": "implement-unreliable",
                "severity": "medium",
                "title": "实现阶段反复失败（不是提议模型的问题）",
                "evidence": f"最近 {lm['rounds']} 轮里 {int(rate * lm['rounds'])} 轮"
                            f"实现阶段没产出产物；最近一次的报错：{sig or '（无记录）'}",
                "measurable": "连续 3 轮实现阶段 rc=0 且有产物；"
                              "若报错含 'too long for auto:'，说明回退链里还有窗口过小的档位",
            })
    except Exception:  # noqa: BLE001  # noqa: swallow（实现阶段失败率那条建议：算不出就少这一条，其余提案照走）
        pass

    # 5d) 静音与自动静音：反复被判 manual 的问题不要再试
    #
    # **静音必须有期限，且证据一变就解除。**
    # 原来 muted_findings 里的 id 是**永久**跳过（`if f["id"] in muted: continue`），
    # 连证据都不看。后果：某个服务长期 failed，被静音后再也不会被提出来——
    # 自主循环看起来一切正常，而故障一直存在。这与"静音是为了不重复提同一个
    # 已判 manual 的问题"的本意不符：状态变了就不是同一个问题了。
    #
    # 现在：静音记 (证据哈希, 静音时间)。证据变了 → 立即解除；
    # 超过 muted_ttl_hours → 也解除，重新评估一次。
    try:
        c = cfg()
        muted = set(c.get("muted_findings") or [])
        limit_manual = int(c.get("mute_after_manual", 2))
        ttl_h = float(c.get("muted_ttl_hours", 24))
        st_m = load_state()
        mute_rec: dict = st_m.get("muted") or {}
        now_ts = time.time()

        def _ev(text: str) -> str:
            return hashlib.sha1((text or "").strip().encode("utf-8")).hexdigest()[:12]

        def _still_muted(fid: str, ev: str) -> bool:
            rec = mute_rec.get(fid) or {}
            if not rec:
                return False
            age_h = (now_ts - float(rec.get("at") or 0)) / 3600
            return rec.get("ev") == ev and age_h < ttl_h

        def _mark_muted(fid: str, ev: str) -> None:
            if not fid or not persist:
                return
            rec = mute_rec.get(fid) or {}
            if rec.get("ev") != ev:      # 证据变了就重新计时
                mute_rec[fid] = {"ev": ev, "at": now_ts}

        manual_titles: dict[str, int] = {}
        if limit_manual > 0 and out:
            for f in sorted(ARCHIVE.glob("*.jsonl"))[-10:]:
                for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                    try:
                        r = json.loads(line)
                    except Exception:  # noqa: BLE001  # noqa: swallow（归档里的坏行跳过，其余记录照样进 manual 计数）
                        continue
                    if r.get("verdict") != "manual":
                        continue
                    # 用发现的原标题统计，不用提案改写后的 problem——
                    # 否则"同一个问题判了 2 次 manual"永远数不到一起。
                    k = re.sub(r"\d+(\.\d+)?", "#",
                               str(r.get("finding_title") or r.get("problem") or ""))[:20]
                    manual_titles[k] = manual_titles.get(k, 0) + 1

        kept = []
        for f in out:
            fid = f.get("id") or ""
            ev = _ev(f.get("evidence") or "")
            if fid in muted:
                if _still_muted(fid, ev):
                    continue
                # 证据变了或静音到期：**放出来评估一次**，然后按新证据重新计时。
                # 不这么做的话，被静音的 id 会每轮都放出来（配置里那条永远在）。
                was = fid in mute_rec
                _mark_muted(fid, ev)
                if was:
                    print(f"[unmute] {fid}：证据已变化或静音到期，本轮重新评估")
                kept.append(f)
                continue
            k = re.sub(r"\d+(\.\d+)?", "#", f.get("title") or "")[:20]
            if limit_manual > 0 and manual_titles.get(k, 0) >= limit_manual:
                key = f"manual:{k}"
                if _still_muted(key, ev):
                    continue
                _mark_muted(key, ev)
                continue      # 本轮先不提；证据变了或过了 TTL 会重新出现
            kept.append(f)
        out = kept

        st_m["muted"] = mute_rec
        if persist:
            save_state(st_m)
    except Exception:  # noqa: BLE001  # noqa: swallow（降噪/静音整段跑挂就不降噪：宁可这轮多提几条，也别因状态读不出而不提）
        pass

    # 5e) 架构自审：每 N 轮一次；**没有别的可做时也做一次**
    # 空转是纯浪费，自审至少能读自己的代码和指标找改进点。
    try:
        c2 = cfg()
        every = int(c2.get("self_review_every", 0))
        st2 = load_state()
        cyc = st2.get("cycles", 0)
        actionable_left = [f for f in out if f.get("actionable", True)]
        idle = not actionable_left
        periodic = every > 0 and cyc > 0 and cyc % every == 0
        # 空闲触发也要限频：至少隔 2 轮才允许一次空闲自审
        last_sr = int(st2.get("last_self_review_cycle", -99))
        idle_ok = idle and (cyc - last_sr) >= 2
        # 自审必须建立在**真实不一致**上。宽泛指令会让模型编造，
        # 实测编出过"文档里写了 --config"（实际没有，evidence 为空）。
        real = docs_mismatches()
        if every > 0 and (periodic or idle_ok) and real:
            out.insert(0, real[0])
            st2["last_self_review_cycle"] = cyc
            save_state(st2)
            return out
    except Exception:  # noqa: BLE001  # noqa: swallow（文档核对那条 finding 拿不到就少它一条，后面的常规提案照走）
        pass

    # 6) 循环停滞：很久没有真正落地过改动
    # 这条只作为健康指标展示，不参与选任务——让循环去"修循环本身"是自我指涉，
    # 只会产出一堆关于循环的元讨论，不产生任何实际改动。
    st = load_state()
    last = st.get("last_integrated_at")
    if not last:
        out.append({
            "id": "loop-stalled",
            "severity": "high",
            "actionable": False,
            "title": "自主循环从未真正落地过任何改动",
            "evidence": f"累计 {st.get('cycles', 0)} 轮；integrated 记录为空",
            "measurable": "至少有一条改动通过审计并进入 git 历史",
        })
    return out


# ── 2. propose ────────────────────────────────────────────────
PROPOSE_SYS = (
    "你是一个严谨的系统工程师。你只输出 JSON，不输出任何解释性文字。"
    "你的方案必须小、可验证、可回滚。宁可少改，不要大改。"
)


MISSION = STACK / "config" / "mission.md"


def docs_mismatches(limit: int = 6) -> list[dict]:
    """文档里写的、实际不成立的命令/参数。实现在 `scripts/docscheck.py`。

    为什么抽出去：`explorer.py` 的 docs-drift 规则也要用它，而 explorer 一旦
    `import life`，`life → idle → explorer → life` 就成了导入环
    （`tests/test-architecture.py` 的「导入图无环」会红）。
    docscheck 是叶子模块（只依赖标准库 + ports），两边都能安全依赖。
    """
    import docscheck
    return docscheck.docs_mismatches(limit, stack=STACK)


def mission() -> str:
    """常驻使命。每一轮都注入，让它围绕长期目标而不是随机发现做决策。"""
    try:
        t = MISSION.read_text(encoding="utf-8").strip()
        return t[:3500]
    except Exception:  # noqa: BLE001
        return ""


def repo_inventory(limit: int = 90) -> str:
    """真实存在的文件清单。

    没有这个，提议模型会编出不存在的路径（实测：它发明了
    `config/sections/omniroute.yaml` 和一个 `worker_threads` 参数，
    结果实现者在文件系统里找不到东西，白跑四分钟）。
    把事实摆在它面前，比事后审计驳回便宜得多。
    """
    out = _git_out(["ls-files"], timeout=10)
    files = [f for f in out.splitlines()
             if any(f.startswith(p) for p in cfg()["allowed_paths"])]
    if len(files) > limit:
        files = files[:limit]
    return "\n".join(f"  {f}" for f in files) or "  （空）"


def skills_inventory(limit: int = 45) -> str:
    """已有 skill 清单。

    实测教训：做"交叉验证"这件事时，机器里早就有个 agent 自建的
    `multi-agent-verification` skill 写着同样的流程，但提议阶段看不到它，
    于是从零又设计了一遍。查的成本是 0.2 秒，没查的成本是一整轮返工。
    """
    rows = []
    base = HOME / ".hermes" / "skills"
    for p in sorted(base.rglob("SKILL.md")):
        try:
            head = p.read_text(encoding="utf-8", errors="replace")[:800]
        except Exception:  # noqa: BLE001  # noqa: swallow（单个 SKILL.md 读不到就跳过它：清单里少这一条比整轮失败好）
            continue
        m = re.search(r"^name:\s*(.+)$", head, re.M)
        if not m:
            continue
        d = re.search(r"^description:\s*(.+)$", head, re.M)
        rows.append(f"  {m.group(1).strip()} — {(d.group(1).strip() if d else '')[:88]}")
    return "\n".join(rows[:limit]) or "  （无）"


def _tokens(text: str) -> set[str]:
    """粗分词：中文按 3 字切片，英文按单词。只用来判「有没有交集」。

    为什么是 3 字不是 2 字：2 字切片会被「缺少」「没有」这类高频词制造假交集——
    实测「缺少用于同步用户配置的脚本」和「docs 缺少常用命令速查」共享「缺少」，
    于是完全跑偏的提案被判成"同一题"。3 字切片基本消除这种碰撞。
    """
    t = str(text or "").lower()
    words: set[str] = set()
    for w in re.findall(r"[a-z][a-z0-9_-]{2,}", t):
        words.add(w)
        # 连字符词也要拆开：OPS-CHEATSHEET 和 "ops cheatsheet" 是同一个意思，
        # 不拆的话合法改写会被误判成"跑偏"，白白多跑一轮。
        if "-" in w or "_" in w:
            words.update(x for x in re.split(r"[-_]", w) if len(x) >= 3)
    zh = re.sub(r"[^\u4e00-\u9fff]", "", t)
    n = 3 if len(zh) >= 3 else 2
    grams = {zh[i:i + n] for i in range(len(zh) - n + 1)}
    return words | grams


def drifted(proposal: dict, finding: dict) -> bool:
    """提案是不是换了个题目。

    光靠提示词约束不住——实测给了「补文档速查」，模型提成了「创建 sync-profile.py」。
    这里做确定性检查：提案的 problem 必须和 finding 的 title 有词/字交集。
    没有交集就是跑偏，宁可重试一次也不要浪费十分钟实现一个无关的东西。
    """
    a = _tokens(proposal.get("problem") or "")
    b = _tokens(finding.get("title") or "") | _tokens(finding.get("evidence") or "")
    if not a or not b:
        return False          # 判不了就不拦
    return not (a & b)


def _write_last_failure(integ: dict) -> None:
    """把这次落地失败的可执行证据存下来，给下一次提案看。"""
    try:
        LIFE.mkdir(parents=True, exist_ok=True)
        (LIFE / "last-failure.json").write_text(json.dumps({
            "at": datetime.now().isoformat(timespec="seconds"),
            "why": str(integ.get("why") or "")[:600],
            "checks": [str(x)[:300] for x in (integ.get("checks") or [])][:6],
        }, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        # 这份证据是给下一次提案看的；丢了它，循环会重提同一个已经失败过的改动。
        print(f"! 落地失败证据没存下（下一次提案会重犯同一个错）："
              f"{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


def last_failure_note(max_age_h: float = 6.0) -> str:
    """最近一次落地失败的**可执行证据**，拼成给提案看的段落。

    为什么要喂回提案：失败后的"重试"如果不带证据，就是重新掷一次骰子——
    同一个模型、同一个提示词，大概率写出同一个 bug，三次之后推进器红灯，
    而系统从头到尾不知道"上次是 `--dry-run` 抛了 KeyError"。

    实测（2026-10-31 01:56）：盲审给了 pass conf=0.97，是**可执行验证**
    抓到 `KeyError: slice(-20, None, None)`。那条 traceback 比任何审查
    意见都值钱，但它当时只进了日志，下一次提案看不见。

    超过 max_age_h 就不带了：陈旧的失败证据会和当前任务无关，
    带上去只是给提示词加噪音。
    """
    p = LIFE / "last-failure.json"
    if not p.exists():
        return ""
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        at = datetime.fromisoformat(str(d.get("at") or ""))
        if (datetime.now() - at).total_seconds() > max_age_h * 3600:
            return ""
    except Exception:  # noqa: BLE001  # noqa: swallow（读不出就当没有）
        return ""
    checks = "\n".join(f"  {c}" for c in (d.get("checks") or [])) or "  （无）"
    return (
        "## 上一轮落地失败的证据（可能是同类工作，也可能无关）\n"
        "上一轮有改动**没通过验证、已回滚**。如果这次要做的是同一类事，"
        "**必须避免同样的错**；如果无关，忽略这段。\n"
        f"- 原因：{d.get('why') or '（无）'}\n"
        f"- 各条验证命令的真实结果：\n{checks}\n"
    )


def propose(finding: dict, note: str = "") -> dict:
    """让模型提一个方案。`note` 是"上一版哪里不对"的纠正意见。

    为什么要这个参数：提案模型有两条常见的偷懒路径——拿"我在这个会话里
    没法执行命令"当理由判 manual、或者编一个不存在的 skill 说"已经覆盖了"。
    这两种都该**带着纠正重提一次**，而不是直接把它记成"需要人决定"。
    """
    c = cfg()
    inv = repo_inventory()
    skills = skills_inventory()
    # 过程记忆检索（MUSE 的 Memorize → 下一轮 Reuse）
    mem = recall_similar(f"{finding.get('title', '')} {finding.get('evidence', '')}")
    prompt = f"""## 你的常驻使命

{mission()}

---

## 本轮任务

**这一轮只做下面这一个问题。** 不要换成别的问题，不要顺手做别的改动。

如果你认为这个问题不存在、已经解决、或者不该做，输出 `kind=manual`，
在 reason 里说明理由——但**不要自己另找一个题目**。
（实测教训：给了「补一份文档速查」的任务，模型改成了「创建 sync-profile.py」，
完全跑偏，还发明了一个已有功能的脚本。）

问题：{finding['title']}
证据：{finding['evidence']}{note}
可验证的验收标准：{finding['measurable']}

{last_failure_note()}
{mem}{FITNESS.best_context(f"{finding.get('title', '')} {finding.get('evidence', '')}")}
已有的 skill（已经沉淀好的方法，**先看有没有覆盖这个问题**）：
{skills}

可改动的文件（这是真实清单，**只能引用这里已有的路径**）：
{inv}

硬性约束：
- **你有 terminal / file 工具**：可以读仓库、`grep` 一下、跑只读命令来核对事实；
  需要留草稿就写 `~/life/notes/propose/`（目录可写）。但**证据里的行号与
  「出现 N 次」以机器核过的事实为准**——不要编造文件名、行号、数字；
  查不到就写查不到。**不要**用「无法执行命令 / 无法运行 / 缺少实测数据 /
  需要先确认」当理由判 manual：那不是"需要人"，那是没干活。
  实测 2026-11-02：这类借口让 6 个本来能做的问题进了人的待办清单。
- **如果上面清单里确实有一个 skill 覆盖了这个问题，就按它的方法做**，
  把它的名字写进 action 里（例如「按 skill `agent-ops` 的做法…」）。
  **不要**因为"有个 skill 能处理这类事"就判 manual —— 那等于把活推给人，
  而 skill 存在的意义正是让系统自己做。实测 2026-11-02：`agent-ops` /
  `codex` / `claude-code` 都被拿来当"这事有人管"的理由，8 条待办里 3 条
  是这么来的，而它们本来都能自己做完。
- 只能改上面清单里的文件，或在这些目录下新建文件：{', '.join(c['allowed_paths'])}
- 不允许改 ~/.hermes/config.yaml，不允许 sudo，不允许动容器、systemd 单元、docker
- **一项改造 = 一个文件 + 一条能跑的命令**。这条比"5 分钟"有用得多：
  实测实现阶段一次要 7.5 分钟（成功的）到 15 分钟以上（超时的），
  写"5 分钟内做完"只是在骗自己——系统自己的实测数据就不支持它。
  所以判断标准换成**形状**：产物是一个文件、验证是一条命令。
  需要建临时目录、造夹具、连跑几步才能验的题目，先拆小再来。
- **acceptance 必须是可执行的断言**：能跑一条命令验证真假
  （例：`python3 scripts/life.py status` 输出里出现「循环轮次」）。
  不要写「包含关键词 X」这种表面条件——它放过内容错误但关键词齐全的产物，
  实测中就是这样让一份全是错误的文档过了审计。
- **acceptance 里不许出现"举例式"的具体标识符**。
  写「包含至少一个指标名（如 cpu_usage）」会被实现者当成事实照抄，
  最后产出一份列出不存在指标的文档，而审计也看不出问题——实测发生过。
  要么写「每个指标名都能在 scripts/metrics.py 源码里找到」，
  要么不写具体名字。**你举的例子会被当成事实。**
- 如果问题需要动容器 / 系统服务，优先考虑 **kind=system**：
  给出 commands（要执行的命令）、verify_commands（怎么证明生效）、
  rollback_commands（失败怎么退回去）、asserts（数值断言，见下）。
  命令必须是 `config/actions.json` 白名单里的形式，否则会被拒绝。
  能用的动作：重启本项目用户服务、daemon-reload、logrotate、journal vacuum、
  重启本项目容器、改容器内存上限，
  **以及装系统包**：`/usr/local/bin/priv-exec apt-install <包名>`
  （回滚用 `apt-remove <包名>`，看装过什么用 `apt-list`）。
  装包是 2026-11-02 用户明确要求的权限，**不要再因为"缺个库"就判 manual**。
  边界只有一条：内核 / glibc / init / sudo / ssh / docker 这一类会动到系统底座
  的包会被 priv-exec 直接拒（装了这台机器可能起不来），其余都放行。
  所以 kind=system 提 apt-install 时，**commands 和 rollback_commands 都要写全**：
  装了什么，就写清 `apt-remove` 什么。
- **能写成数值就用 `asserts`，别只靠 verify_commands。**
  `verify_commands` 只能表达"退出码 0"，而 `docker inspect` 无论值是多少都返回 0。
  asserts 的每条形如
  `{{"cmd": "<白名单里的只读命令>", "path": "[0].HostConfig.Memory",
    "op": "==|!=|>|>=|<|<=|contains", "value": 536870912}}`，
  path 用点号 + `[序号]` 取 JSON 字段。有 asserts 时 verify_commands 可以为空。
- **只有白名单覆盖不了、或者需要人决策的，才输出 kind=manual**。
- **`verify_commands` 对 kind=code 也是必填，不是可选。**
  这是落地闸门：命令跑完退出码全是 0 才允许合并，否则自动回滚。
  要求：
    · 必须是能在仓库根目录直接 `bash -c` 跑的完整命令（不要写"人工检查"）
    · 要真的验证**行为**，不是验证"文件存在"。反例：`test -f scripts/x.py`。
      正例：`python3 scripts/x.py status | grep -q 循环轮次`、
            `python3 -c "import ast,sys; ast.parse(open('scripts/x.py').read())"`、
            `grep -q '新加的函数名' scripts/x.py`
    · 最多 6 条，每条 120 秒内能跑完
    · 只改文档时给 `grep -q '<新加的小标题>' <文件路径>` 这类即可

输出 JSON：
{{
  "kind": "code" | "system" | "manual",
  "problem": "一句话",
  "hypothesis": "为什么这样改会有效",
  "action": "具体做什么（给实现者看的指令，要能直接执行）",
  "targets": [{{"artifact": "产出文件名", "dest": "agent-stack 下的相对路径（必须在清单里或属于允许目录）"}}],
  "acceptance": ["可机器判断的验收项 1", "..."],
  "risk": "low|medium|high",
  "rollback": "怎么撤回",
  "commands": ["kind=system 时要执行的命令"],
  "verify_commands": ["kind=code 和 system 都要有：能直接跑的命令，退出码 0 才算过；有 asserts 时可为空"],
  "rollback_commands": ["kind=system 时验证失败要跑的命令"],
  "asserts": [{{"cmd": "白名单里的只读命令", "path": "[0].HostConfig.Memory", "op": "==", "value": 536870912}}],
  "reason": "kind=manual 时说明为什么"
}}"""
    # **带工具提案**：它原来只能猜——"curiosity.py 里有没有 web_search"
    # 这种问题，一次纯模型调用是没法回答的，于是它把"我没法验证"当理由推给人
    # （实测 8 条待办全是这么来的）。给它 terminal+file，它自己 grep 一下就行。
    # 会话失败（模型不支持工具/超时）自动退回单次调用，不让能力变成故障点。
    # 会话本身不设秒表：等慢模型不算卡死（见 liveness.py 的判据）。
    d0 = role_json("propose", prompt)
    if d0 and not drifted(d0, finding):
        return d0
    if d0:
        # 会话跑偏（做了别的事）→ 仍然走下面的重提流程，别直接采信
        print("            ! 带工具提案跑偏，按单次调用重来一次")
    raw = chat(c["proposer_model"], prompt,
               int(c.get("propose_timeout") or 120), PROPOSE_SYS)
    if raw.startswith("__ERROR__"):
        return {"kind": "error", "reason": raw}
    d = extract_json(raw)
    if d and not drifted(d, finding):
        return d

    # 走到这里有两种情况：解析失败，或者解析成功但**换了题目**。
    # 实测：给了「补文档速查」，模型提成了「创建 sync-profile.py」，完全跑偏。
    # 两种都重试一次——放弃等于白跑一轮，跑偏等于白花十分钟实现无关的东西。
    why = "上一次你的输出不是合法 JSON" if not d else (
        f"你换了题目：本轮任务是「{finding.get('title')}」，"
        f"你却提出了「{d.get('problem')}」。**只做给定的那个问题**")
    retry_prompt = (
        f"{why}。\n\n"
        "现在只输出一个 JSON 对象，不要 markdown 代码块，不要任何解释文字，"
        "第一个字符必须是 {，最后一个必须是 }。\n"
        f"必须解决这个问题：{finding.get('title')}\n\n"
        + prompt[-1500:]
    )
    raw2 = chat(c["proposer_model"], retry_prompt,
                int(c.get("propose_timeout") or 120),
                "只输出 JSON 对象，不要任何其他内容。")
    if raw2.startswith("__ERROR__"):
        return {"kind": "error", "reason": f"{raw2}（首次不可用，重试也失败）"}
    d2 = extract_json(raw2)
    if d2 and not drifted(d2, finding):
        return d2
    if d2:
        # 两次都跑偏：不要硬做。记为 manual，让下一轮换个问题。
        return {"kind": "manual",
                "problem": d2.get("problem") or "",
                "reason": f"提议连续两次跑偏（本轮任务：{finding.get('title')}），"
                          f"不做无关改动，等下一轮"}
    return {"kind": "error", "reason": "提议模型两次都没有返回可解析的 JSON",
            "raw": (raw or "")[:300]}


# ── 模型分配（按任务类型 + 错峰）────────────────────────────
ALLOCATOR = STACK / "scripts" / "model-allocator.py"
MODELS_CFG = STACK / "config" / "models.json"


def alloc_model(task_type: str, agent: str, priority: str = "background",
                budget_s: float = 0) -> str:
    """给自主循环分配一个模型。**走 policy 引擎，不走 model-allocator。**

    为什么换掉（2026-11-02）：`model-allocator.py` 只读 `config/models.json`
    里的静态链，**完全不知道** `policy.py` 那套东西——能力榜、实测成功率、
    额度、`free_only`、延迟，一个都没经过它。后果有三个，都实测到了：

      1. **free_only 在这条路径上是空的。** 用户明确要求"只跑免费模型，
         因为以后可能加付费的"。`policy.free_only()` 做了 fail-closed
         拦截，但实现者这条路径根本不问 policy——将来 models.json 的链里
         一旦出现付费模型，这里会照用不误，而且**不会报错**。
      2. **挑到 900s 装不下的模型。** 实测 2026-11-02 02:54 挑了
         `nvidia/nemotron-3-ultra-550b-a55b`（p95 47s/次），实现是多回合
         任务，第 20 次调用就超时 → rc=124 → 产物为空 → 审计判 error →
         进三振冷却。看起来像"模型不行"，其实是选型时没算总账。
      3. **稳定性数据白记了。** 账本里 27% 成功率的模型照样能被租出去。

    `budget_s` 是这一轮实现的时间预算：传了就按"单次调用不超过预算 5%"压位，
    把"单次就要 47 秒"的模型排到后面。**不是超时就杀**——是在开工前
    就挑一个算得过账的模型，而不是开工后拿秒表当判据。

    `priority` 保留只为兼容调用点：用户在用的时候整轮已经 defer 了
    （`defer_when_user_busy`），没必要在这里再让一次链头。
    """
    try:
        e = LLM.acquire(agent=agent, hermes_only=True,
                        max_p95_ms=int(budget_s * 1000) if budget_s else 0)
        return str((e or {}).get("model") or "")
    except Exception as exc:  # noqa: BLE001
        # 退回旧分配器：policy 读不到排序表时，至少还有一条能用的链。
        print(f"[warn] policy 选型失败（{type(exc).__name__}），退回 model-allocator")
    try:
        r = PEXEC.run(
            [sys.executable, str(ALLOCATOR), "alloc", task_type,
             "--agent", agent, "--priority", priority],
            capture_output=True, text=True, timeout=15,
        )
        out = (r.stdout or "").strip()
        return out.splitlines()[-1].strip() if out else ""
    except Exception:  # noqa: BLE001
        return ""


def release_model(agent: str) -> None:
    try:
        LLM.release(agent)
        return
    except Exception:  # noqa: BLE001  # noqa: swallow（policy 不可用时退回旧租约）
        pass
    try:
        PEXEC.run([sys.executable, str(ALLOCATOR), "release", agent],
                       capture_output=True, timeout=10)
    except Exception:  # noqa: BLE001  # noqa: swallow（退回旧租约脚本 release；再失败也放行——租约本来就会到期回收）
        pass


def review_model(exclude: str = "") -> str:
    """审计用的模型：从 review 链里挑，且必须和实现者不同。

    同一个模型给自己写的东西打分系统性偏高（self-preference bias），
    所以"不同"不是偏好，是有效性前提。
    """
    try:
        c = json.loads(MODELS_CFG.read_text(encoding="utf-8"))
        chain = ((c.get("task_types") or {}).get("review") or {}).get("chain") or []
    except Exception:  # noqa: BLE001
        chain = []
    for m in chain:
        if m and m != exclude:
            return m
    return cfg().get("auditor_model", "")


# ── 3. implement ──────────────────────────────────────────────
# ── 角色会话：**任何角色都能用工具** ────────────────────────────
#
# 用户 2026-11-02：「让所有 agent 都能调用工具和修改文件，不限制他的能力。
# 比如探索者等也可以写探索报告，这是例子，需要泛化理解。」
#
# 原来的分层是"实现者有工具，其余角色只有一次模型调用"——理由是省钱、省时间，
# 以及"盲审的物理基础是审查者不能自己去翻文件"。前两条是真的，第三条站不住：
# 盲审要挡的是**看见提案者/实现者的推理过程**，不是"看见仓库"。
# 反过来，让裁判能读文件，它才能核对"这个函数到底存不存在"，而不是靠猜。
#
# 所以统一成一层：任何角色都能起一个带工具的会话，差别只在**写到哪**：
#   · propose  可写 `~/life/notes/propose/`（草稿、核对记录）
#   · audit    可写 `~/life/notes/audit/` + **把 attempts 目录遮掉**
#              （可写是为了让它能记核对过程；遮 attempts 才是盲审的边界）
#   · explore  可写 `~/life/notes`（探索报告）
#   · implement 可写 attempts/<id>/artifact（原有的那条）
#
# **工具集不再写在角色表里。** 2026-11-02 起统一由
# `agent_stack.core.capabilities.role_toolsets()` 提供（所有角色同一套）；
# 这张表只保留每个角色的**超时**与**可写目录**——那是事务边界，不是能力限制。
# 会话失败（模型不支持工具、超时、没候选）一律**退回单次调用**，
# 不让"给了能力"变成"多了一个故障点"。

ROLE_SESSIONS: dict[str, dict] = {
    # role: (可写目录, 要遮掉的路径)
    #
    # **这里不再有"超时"。** 角色的生与死由 `liveness.py` 读 Hermes 自己的
    # `state.db`（ended_at / lease holder / expires_at）判定，不靠我们数秒。
    # 实测 2026-11-02：propose=300s / audit=300s 连续把正在等慢模型的会话
    # 砍成空产物——"还没回包"和"再也不会回包"从进程外面看一模一样。
    # 需要强制上限时走 `AGENT_STACK_OPERATOR_TIMEOUT_S`（显式运维开关，
    # 日志会写明），不再有按角色写死的秒表。
    "propose": {"writable": LIFE / "notes" / "propose", "hide": ()},
    "audit":   {"writable": LIFE / "notes" / "audit",
                # **遮掉 attempts**：里面有提案和实现者的完整输出，
                # 让裁判看见就等于把盲审拆了。遮掉之后它仍能读仓库。
                "hide": (ATTEMPTS,)},
    "explore": {"writable": LIFE / "notes",   # 调用方也可以显式传
                "hide": ()},
}


def _profile_dir(profile: str) -> Path | None:
    """hermes profile 目录（真实可写点），建不出来返回 None。

    为什么要单独可写：沙箱对 `~/.hermes` 用 overlay——写入进临时层，
    进程退出即消失。这对配置是好事（会话改不了真实配置），对**会话库**
    却是灾难：state.db 里的历史和 `--resume` 每轮都丢，"会话记忆"只剩下
    提示词里的一句话。实测：同一角色每次都在新会话里重新 prime，慢且贵。
    只把 profiles/<name> 这一个子目录真实可写，其余 `~/.hermes` 仍然
    overlay——配置依旧改不动，其它 profile 由 `_session_hide` 遮掉。

    建不出来就返回 None：宁可丢会话记忆，也不让一次 mkdir 失败拖垮整轮。
    """
    if not profile:
        return None
    p = HERMES / "profiles" / profile
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return p


def _session_hide(profile: str) -> tuple[Path, ...]:
    """显式挂载树内要遮掉的：仓库密钥分区 + 其它 hermes profile。

    最小可见下没点名的宿主路径不存在，但仓库与 `~/.hermes` 是显式
    overlay 进来的，树内的密钥分区和**别的角色的会话库**会跟着进来
    ——盲审审计若能读实现者 profile 的 state.db，attempts 遮得再严
    也白搭。hide 在树内把它们换成空 tmpfs / /dev/null。
    """
    hide = list(SANDBOX.secret_partition_paths(STACK))
    try:
        hide += [p for p in (HERMES / "profiles").iterdir()
                 if p.name != profile]
    except OSError:  # noqa: swallow（profiles 还不存在就没有别的会话库可遮）
        pass
    return tuple(hide)


def _provider_env() -> dict[str, str]:
    """模型出口密钥（hermes_env 口径）：沙箱 env 显式声明清单。

    沙箱 argv 带 --clearenv，只带安全白名单 + 这里声明的出口密钥；
    宿主 env 其它密钥不进会话。拿不到返回空——会话靠 profile
    配置或显式降级，不回退全量 os.environ。
    """
    try:
        return {str(k): str(v)
                for k, v in (LLM.providers.hermes_env() or {}).items()}
    except Exception:  # noqa: swallow（拿不到出口密钥就空声明，不全量继承）
        return {}


def _pydeps_env() -> tuple[Path | None, dict[str, str]]:
    """pip 可写点 `~/life/pydeps` + 环境。建不出来返回 (None, {})。

    PYTHONPATH 只保留沙箱里真可见的条目（相对路径、仓库与 pydeps
    之下）；指向宿主其它位置的条目在最小可见下本就不存在，留着
    只会误导 import 失败的排查。
    """
    pydeps = HOME / "life" / "pydeps"
    try:
        pydeps.mkdir(parents=True, exist_ok=True)
    except OSError:  # noqa: swallow（建不出来就不挂，pip 自然装不了，不是致命错）
        return None, {}
    _pp = str(pydeps)
    _roots = (_pp, str(STACK))
    _old = os.environ.get("PYTHONPATH") or ""
    _keep = [e for e in (_old.split(":") if _old else [])
             if e and e != _pp
             and (not e.startswith("/")
                  or any(e == r or e.startswith(r + "/") for r in _roots))]
    return pydeps, {
        "PYTHONPATH": ":".join([_pp, *_keep]),
        # PIP_TARGET 让 `pip install x` 直接落到 pydeps，不用记 --target；
        # 关掉缓存和版本检查，否则会去写只读的 ~/.cache 而报错。
        "PIP_TARGET": _pp,
        "PIP_NO_CACHE_DIR": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        # Debian/Ubuntu 的 pip 会以 PEP 668（externally-managed-environment）
        # 拒绝一切安装，**哪怕已经设了 PIP_TARGET**。而 PIP_TARGET 指向的
        # 是我们自己的 `~/life/pydeps`，根本没碰系统 site-packages——
        # 这个检查在这里保护的是"别改系统 python"，而我们要改的不是它。
        # 不放开的话，提示词写着"可以 pip install"、沙箱也挂好了可写目录，
        # 实际一条都装不进去（实测 2026-11-02 14:5x）。
        "PIP_BREAK_SYSTEM_PACKAGES": "1",
    }


def agent_session(prompt: str, *, role: str, model: str = "",
                  writable: Path | None = None,
                  hide: tuple[Path, ...] = (), timeout: float = 0,
                  workdir: Path | None = None) -> tuple[str, int]:
    """起一个**带工具**的会话，返回 (输出, rc)。rc<0 表示没跑起来。

    沙箱和实现者那条一样（默认拒绝最小可见 + 显式 overlay，见
    `sandbox.wrap_overlay_session`），差别只在多挂一个可写目录、
    以及遮掉不该看的路径（attempts、密钥分区、其它 profile）。

    `timeout` **不是存活判据**，只是显式运维上限（默认 0 = 不设）。
    正常结束 / 卡死由 `liveness.wait_session` 读会话账本判定。

    停止中一个进程都不起。**通路层 `liveness.wait_session` 也会查同一面旗**，
    这里拦的是更早的一步：不建可写目录（角色默认那个也要建）、不拼几百字节的
    提示词、不进 bwrap 参数拼装。模型租约不在这一层占，由调用方与
    Quad 执行壳各自管。
    rc 用 `runtime/shutdown.STOPPED_RC`，`rc<0 = 没跑起来` 的既有语义正好接得住。
    """
    if SHUTDOWN.requested():
        return (f"停止中：不起 {role} 会话（{SHUTDOWN.reason()}）",
                SHUTDOWN.STOPPED_RC)
    spec = ROLE_SESSIONS.get(role) or {}
    # **工具集只有一份来源**：所有角色同一套完整工具（见 capabilities）。
    # 角色表里不再有 "toolsets"，想临时调就走 AGENT_STACK_TOOLSETS。
    toolsets = CAP.role_toolsets(role)
    hide = tuple(hide or spec.get("hide") or ())
    # 可写目录：调用方显式给优先，否则用角色默认（propose/audit/explore）。
    # 目录先建出来：bwrap 的 `--bind` 要求目标存在，不存在会直接失败。
    target = writable if writable is not None else spec.get("writable")
    if target is not None:
        try:
            target = Path(target)
            target.mkdir(parents=True, exist_ok=True)
        except OSError:
            target = None

    hermes = str(HOME / ".local" / "bin" / "hermes")
    # **盲审不能和实现者共用一个 profile。**
    # 实现者用 `life` profile，`state.db` 里存着完整执行会话；审计带工具后
    # 如果也绑 `profiles/life`，它可以直接读那个库，`attempts/` 不挂载
    # 就白遮了（其它 profile 另由 _session_hide 在树内遮掉）。
    # 审计改用 worker profile（任务线执行者用的那个），它看不到
    # life 实现者的历史；每条审计都是 `-z` 新会话，也不续审计自己的历史。
    profile = ("worker" if role == "audit"
               else str(cfg().get("implementer_profile") or "life"))
    inner = [hermes, "--profile", profile]
    if toolsets:
        inner += ["-t", toolsets]
    inner += ["-z", prompt]
    if model:
        inner += ["-m", model]

    # **cwd 一律是仓库根**，不是可写目录。
    #
    # 实测 2026-11-02 15:28：探索者第一版报告开头写「`ls scripts/` 报 No such
    # file，`tests/` 也不存在，`flow-check.py` 在全盘找不到」——它说的是真话，
    # 因为 cwd 被设成了 `~/life/notes`。仓库是显式 overlay 挂着的，绝对路径能读，
    # 但相对路径全废。**给了工具却给错工作目录，等于工具没用。**
    # 可写目录靠 `--bind` 单独挂，不靠 cwd。
    wd = workdir or STACK
    try:
        wd.mkdir(parents=True, exist_ok=True)
    except OSError:
        wd = LIFE

    pydeps, sandbox_env = _pydeps_env()
    writable_paths = tuple(
        p for p in (_profile_dir(profile), target, pydeps) if p is not None)
    # 角色要读的宿主路径显式点名只读挂入，不再靠全盘只读顺带可见：
    # 探索者读归档与 needs-human，提案者读 attempts 历史；盲审审计
    # 恰恰相反，attempts 不挂载（沙箱里不存在，见 ROLE_SESSIONS）。
    _role_read = {"explore": (LIFE / "archive", NEEDS_HUMAN),
                  "propose": (ATTEMPTS,)}.get(role, ())
    read_only = tuple(p for p in _role_read if p.exists())
    argv, note = SANDBOX.wrap_overlay_session(
        inner, wd=wd,
        overlay_paths=(HERMES, STACK),
        read_only_paths=read_only,
        writable_paths=writable_paths,
        hide_paths=(*hide, *_session_hide(profile)),
        env={**sandbox_env, **_provider_env()},
        enabled=bool(cfg().get("sandbox", True)),
        label=f"life-{role}")
    if "降级" in note or "未隔离" in note:
        print(f"            ! {role} 会话沙箱{note}")
    t_start = time.time()
    try:
        rc, out = LIVE.wait_session(
            argv, STACK, env={**os.environ, "AGENT_STACK_DEPTH": "1",
                              "AGENT_STACK_SELF": "life"},
            profile=profile, since=t_start, session_cwd=str(wd),
            operator_timeout=float(timeout or 0))
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}", -1
    if rc == 124 and out:
        # 走到这里只有两种：会话账本判定为 orphaned（没有合法持有者），
        # 或者运维显式设了上限。原因由 liveness 写在 out 里，原样带出去。
        return out, rc
    return (out or "").strip(), rc


EXPLORE_NOTES = LIFE / "notes"


def explore_report(aid: str = "") -> str:
    """**探索者也能写报告**——用户 2026-11-02 举的例子。

    为什么要在"没事可做"的时候写：空转是纯浪费。而探索者手里有 115 条候选、
    一份代码体检结果、一份失败历史——这些信息现在只用来排序，用完就丢。
    让它带着工具把"我看了什么、为什么这些都不能做、下一步该动哪块"写成
    一份人可读的报告，比睡 30 分钟有价值。

    边界：只写 `~/life/notes/`，不动仓库（最小可见 + 仓库 overlay）。
    频率由 `explore_note_hours` 控制（默认 6 小时一次），否则每个空转轮次
    都会写一份，把额度烧在"总结自己没事做"上。
    """
    h = float(cfg().get("explore_note_hours", 6) or 0)
    if h <= 0:
        return ""
    try:
        EXPLORE_NOTES.mkdir(parents=True, exist_ok=True)
        newest = max((p.stat().st_mtime for p in EXPLORE_NOTES.glob("explore-*.md")),
                     default=0.0)
    except OSError:
        return ""
    if newest and (time.time() - newest) < h * 3600:
        return ""

    out_path = EXPLORE_NOTES / f"explore-{time.strftime('%Y%m%d-%H%M')}.md"
    prompt = f"""你现在没有可执行的任务（候选都在冷却里）。用这轮时间做一次**探索**，
并把结论写成一份报告。

要求：
1. 用 terminal / file 工具**真的去看**：`ls scripts/ tests/`、
   读 `~/life/archive/` 最近几天的记录、看 `~/life/needs-human.jsonl`、
   跑 `python3 scripts/flow-check.py --n 5 --quiet` 之类的只读命令。
2. 把结论写到 `{out_path}`（这个目录**可写**；仓库只读，写不进去也别试）。
3. 报告写四段：**看到什么**（带具体文件名/数字）、**哪里在漏**、
   **下一步该动哪一块**、**什么不该动**（附理由）。
   **每条结论后面带证据**：`文件:行号` 或一条命令的输出摘录；
   区分「已证实 / 推测 / 未验证」，查不到就写查不到，不要编。
4. 报告里不要有客套话，不要复述我这段话。写给人看，一页以内。

只写这一个文件，不要改仓库里的任何东西。做完用一句话说明报告在哪。"""
    out, rc = agent_session(prompt, role="explore", writable=EXPLORE_NOTES)
    if rc != 0 or not out_path.exists():
        print(f"            ! 探索报告没写出来（rc={rc}）")
        return ""
    print(f"            + 探索报告：{out_path.name}（{out_path.stat().st_size} 字节）")
    return out_path.name


def role_json(role: str, prompt: str, *, model: str = "",
              timeout: float = 0) -> dict:
    """带工具地要一个 JSON。拿不到就返回 `{}`，由调用方退回单次调用。

    为什么返回空 dict 而不是抛异常：这条路上"有工具"是**加分项**，不是必需。
    模型不支持工具、会话被判 orphaned、输出里没 JSON——都该安静地退回老路，
    而不是让整轮失败。

    `timeout` 只是显式运维上限，默认 0；会话是否还活着由 liveness 判定，
    不再用"这个角色给 300 秒"这种秒表。
    """
    out, rc = agent_session(prompt, role=role, model=model,
                            timeout=float(timeout or 0))
    if rc != 0 or not out.strip():
        return {}
    d = extract_json(out)
    return d if isinstance(d, dict) else {}


def implement_prompt(proposal: dict, aid: str) -> str:
    """给实现者的任务书。

    **抽成独立函数是为了能测。** 上一版把这段 f-string 留在 `implement()` 里，
    里面引用了一个还没赋值的局部变量（`attempt_dir` 在 60 行之后才赋值），
    一跑就 `UnboundLocalError`——而它只在"真起会话"时才求值，
    `py_compile` 和静态检查都看不见。实测 2026-11-02 14:55 连撞三次三振。

    现在有测试直接调这个函数，路径、包名、验收标准都在里面。
    """
    sandbox = ATTEMPTS / aid / "artifact"
    mapping = []
    for t in proposal.get("targets") or []:
        dest = str(t.get("dest") or "")
        name = str(t.get("artifact") or "") or Path(dest).name
        mapping.append(f"- 最终落盘 `{dest}` → 你在当前目录创建 `{name}`")

    # 提案里说的路径是"最终落盘位置"，由外层脚本搬运；实现者只需要在当前目录
    # 产出同名文件。不把这件事说清楚，模型会因为"要写 ~/agent-stack 但沙箱禁止"
    # 而礼貌拒绝，rc=0 却零产物——实测发生过。
    mapping = []
    for t in proposal.get("targets") or []:
        dest = str(t.get("dest") or "")
        name = str(t.get("artifact") or "") or Path(dest).name
        mapping.append(f"- 最终落盘 `{dest}` → 你在当前目录创建 `{name}`")

    return (
        f"在一个隔离目录里完成一项改造。\n\n"
        f"当前工作目录：{sandbox}\n\n"
        f"要做的事：\n{proposal.get('action', '')}\n\n"
        f"验收标准（必须全部满足）：\n" +
        "\n".join(f"- {a}" for a in (proposal.get("acceptance") or [])) +
        f"\n\n**路径对照表（重要，按这个来）**\n"
        + ("\n".join(mapping) if mapping else "- （没有声明目标，按要做的事自己定文件名）")
        + f"\n\n提案里出现的 `~/agent-stack/...`、`docs/...` 这类路径是**最终落盘位置**，"
          f"由外层脚本负责搬运，**不需要你写过去**（也写不进去）。\n"
          f"你只要在当前目录产出上表右边的文件名即可。\n"
          f"**不要因为路径看起来越界就拒绝执行**——按对照表写就行；"
          f"拒绝产出等于这一轮完全白费。\n\n"
        f"要求：\n"
        f"1. 产物文件放当前目录，文件名严格按对照表\n"
        f"2. 写完后自己跑一遍验证，把**执行的命令和完整输出**写到 "
          f"{ATTEMPTS / aid / 'selftest.txt'}\n"
        f"3. 不要修改当前目录之外的任何文件，不要 sudo，不要重启服务\n"
        f"4. 最后用一句话说明产物是什么\n\n"
        f"环境说明：你在只读沙箱里运行，仓库和系统配置都不可写（写了也不生效）。"
        f"**但你可以装 Python 包**：`pip install <包名>` 会落到 ~/life/pydeps，"
        f"装完直接 import 就能用（PYTHONPATH 已经配好），不污染系统 python，"
        f"删掉那个目录就完全回退。不要加 --user，也不要 sudo。\n"
        f"需要**系统级**的包（apt）时，沙箱里 sudo 必然失败（no_new_privs）："
        f"不要硬试，把包名一行一个写进 `{ATTEMPTS / aid}/apt-request.txt`，"
        f"外层会走 priv-exec 装好后**再给你一次机会**（同一次尝试，接着做）。\n"
        f"  边界：内核 / glibc / init / sudo / ssh / docker 这一类会被直接拒"
        f"（装了这台机器可能起不来），其余都行。\n"
        f"不要改系统配置、不要重启服务。"
    )


def _salvage_cap() -> int:
    """零产物抢救几次——跟着面板 `pipeline.max_rework` 走，但硬顶 2 次。

    任务线的返工可以放很宽（波内是若干小任务）；这里是 life 自己的改造路径，
    一次会话就是几十分钟加一串模型调用，同一个 attempt 里连试 7 次不叫"更努力"，
    叫把整条链路堵死。所以取 `max_rework - 1` 与 2 的较小值：
    「不限量」给 2 次，「安静」给 1 次，预设真的会改变这里的行为。
    """
    try:
        from agent_stack import limits as _L
        return max(0, min(2, int(_L.overlay_pipeline().get("max_rework") or 2) - 1))
    except Exception:  # noqa: BLE001
        return 1


def implement(proposal: dict, aid: str) -> dict:
    c = cfg()
    sandbox = ATTEMPTS / aid / "artifact"
    sandbox.mkdir(parents=True, exist_ok=True)
    (ATTEMPTS / aid).mkdir(parents=True, exist_ok=True)
    write_json(ATTEMPTS / aid / "proposal.json", proposal)

    prompt = implement_prompt(proposal, aid)

    # 挑模型：只有在**用户真的在用**时才让出链头。
    #
    # 原来 life 一律按 background 处理，永远从链的第二个模型开始——
    # 用户半夜不在，最强模型也空着不用，等于白接。现在看活跃度：
    #   用户在用 → background（让出链头，保证他随时有额度）
    #   没人用   → agent（可以用最强的）
    # 挑模型：把**这一轮的时间预算**一起传下去。
    #
    # 原来这里按"用户忙不忙"决定让不让出链头（background/agent）。那个思路
    # 在 policy 接管后是多余的：用户真在用的时候整轮已经 defer 了
    # （`defer_when_user_busy`），而额度/冷却/`free_only` 由 policy 自己管。
    # 现在真正要传的是预算——多回合任务的单次延迟会乘上回合数，
    # 不传预算就必然挑到"单次 47 秒、20 回合撑爆 900 秒"的模型。
    model = alloc_model("code", "life", budget_s=float(c["implement_timeout"]))
    if model:
        print(f"            model={model}")

    attempt_dir = ATTEMPTS / aid

    def _run(profile: str) -> tuple[int, str]:
        """沙箱里跑一次实现会话，等它**真的结束**。

        `implement_timeout` 不在这里当杀手：它是给选模型用的"这一轮大概做
        多久"的预算（单次调用不能吃掉预算的 5%）。会话是否还活着由
        `liveness` 读 state.db 判定；需要强制上限时显式配
        `implement_operator_timeout`（默认 0 = 不设）。
        """
        cmd = sandboxed_cmd(profile, prompt, model, attempt_dir)
        t0 = time.time()
        return LIVE.wait_session(
            cmd, STACK,
            env={**os.environ, "AGENT_STACK_DEPTH": "1",
                 "AGENT_STACK_SELF": "life"},
            profile=profile, since=t0,
            session_cwd=str(attempt_dir / "artifact"),
            operator_timeout=float(c.get("implement_operator_timeout", 0) or 0),
            log_fn=print)

    def _note_artifacts(text: str, rc: int) -> str:
        """被判定 orphaned / 显式上限结束时，写清产物到了哪一步。

        零产物 = 空转或题目太大；有产物 = 卡在验证那一步。只写"超时"三个字，
        两种情况看起来一模一样，处置却完全不同。
        """
        if rc != 124:
            return text
        made = sorted(p.name for p in (attempt_dir / "artifact").rglob("*")
                      if p.is_file()) if (attempt_dir / "artifact").exists() else []
        return f"{text}｜结束时" + (f"产物：{made[:5]}" if made else "零产物")

    try:
        rc, out = _run(c["implementer_profile"])
    except Exception as exc:  # noqa: BLE001
        out, rc = f"{type(exc).__name__}: {exc}", 1
    out = _note_artifacts(out, rc)

    # ── 它申请了系统包？装好再给它一次机会 ──────────────────
    #
    # 只在**真的装上了**才重试：包名被 denylist 拒了、或者本来就装过，
    # 重试一次只是白烧 6-30 分钟。
    if rc != 0 or not (attempt_dir / "artifact").exists() or \
            not any((attempt_dir / "artifact").rglob("*")):
        _req = read_apt_request(attempt_dir)
        if _req:
            print(f"            · 实现者申请系统包：{_req}（沙箱里装不了，外层代劳）")
            _done = apt_install(_req)
            if _done:
                print(f"            ↻ 已装 {len(_done)} 个，再给它一次机会（同一模型）")
                try:
                    rc, out = _run(c["implementer_profile"])
                    out = _note_artifacts(out, rc)
                except Exception as exc:  # noqa: BLE001
                    out, rc = f"{type(exc).__name__}: {exc}", 1

    # 模型侧失败（限速 / 上游全挂）→ 换一个模型重试一次。
    # 免费额度本来就会抖，因为一次 429 浪费一整轮不划算。
    MODEL_FAIL = ("every provider", "rate limit", "429", "No reply",
                  "temporarily unavailable", "overloaded")
    if rc != 0 and any(k.lower() in out.lower() for k in MODEL_FAIL):
        release_model("life")
        # **重试也要带预算**。这里原来漏了 budget_s，于是"换一个模型重试"
        # 会退回不判延迟的选法——正好在最需要快模型的时刻把约束丢掉。
        alt = alloc_model("code", "life",
                          budget_s=float(c["implement_timeout"]))
        if alt and alt != model:
            print(f"            ! {model} 失败，换 {alt} 重试")
            model = alt
            try:
                rc, out = _run(c["implementer_profile"])
                out = _note_artifacts(out, rc)
            except Exception as exc:  # noqa: BLE001
                out, rc = f"{type(exc).__name__}: {exc}", 1

    # 降级：专用 profile 的上下文预算比主 profile 小，稍长的指令会被判
    # "conversation too large" 而秒退（实测 rc=2，10 秒内失败）。
    # 与其卡在这里，不如退回主 profile 再试一次——身份标识靠环境变量保留。
    if rc != 0 and ("grown too large" in out or "too large to send" in out):
        fallback = "default"
        if c["implementer_profile"] != fallback:
            print(f"            ! profile={c['implementer_profile']} 上下文不足，回退到 {fallback} 重试")
            try:
                rc, out = _run(fallback)
                out = _note_artifacts(out, rc)
            except Exception as exc:  # noqa: BLE001
                out, rc = f"{type(exc).__name__}: {exc}", 1

    # ── 零产物抢救：把题**缩小**再试，而不是拿同一份指令再跑一遍 ──
    #
    # 这条链路最常见的死法是 rc=0 + 零产物：审计被跳过、记一次 error、
    # 连续三振、冷却 900 秒，然后**下一轮用完全相同的提示词再来一次**——
    # 于是同样的三振每周重演。空转的真实原因通常是题目太大：一个会话要在
    # 只读沙箱里先把仓库读明白再动手，预算全花在探索上，一个字没写就到期。
    # 所以第二次必须换要求：先交最小的那一件，剩下的说明清楚。
    # 有产物之后再走原有的归位/收产物逻辑，一行都不动。
    def _empty() -> bool:
        return not any(p.is_file() for p in sandbox.rglob("*"))

    _salvage = 0
    while _empty() and _salvage < _salvage_cap():
        _salvage += 1
        print(f"            ↻ 零产物，第 {_salvage} 次抢救：缩题后重跑"
              f"（rc={rc}，上一轮最后 200 字：{(out or '').strip()[-200:]}）")
        prompt = (prompt +
                  "\n\n## 上一轮的结果：一个文件都没写出来\n"
                  "上一轮 rc=" + str(rc) + " 且**零产物**。这几乎不是因为做不到，"
                  "而是把题目理解成了「先把整个仓库读明白再动手」——"
                  "探索吃光了预算，交付没开始。\n"
                  "这一轮请倒过来做：\n"
                  "1. 先按对照表写**第一个**文件的最小可用版本（几十行也算交付，"
                  "能跑就行，别追求完整）\n"
                  "2. 写完立刻自测，把命令与完整输出写进 selftest.txt\n"
                  "3. 有余力再补其余文件；没有余力就停在这里，"
                  "并在最后一行写清剩下该做什么、为什么没做\n")
        try:
            rc, out = _run(c["implementer_profile"])
            out = _note_artifacts(out, rc)
        except Exception as exc:  # noqa: BLE001
            out, rc = f"{type(exc).__name__}: {exc}", 1

    # 模型经常把 `docs/HEALTH.md` 写成 `HEALTH.md`（丢了目录），
    # 或者反过来多套一层。按 basename 兜底找一次，归位到声明的路径，
    # 否则审计会按声明路径找不到文件，直接判 reject。
    for t in proposal.get("targets") or []:
        name = (t.get("artifact") or "").strip()
        if not name:
            continue
        want = sandbox / name
        if want.exists():
            continue
        base = Path(name).name
        # 先在本目录搜，再往上一层（attempt 目录）搜。
        # 后者是给"cwd 和提示词不一致"那类事故兜底的：文件建在了
        # `<attempt>/tests/x.py`，而这里期待 `<attempt>/artifact/tests/x.py`。
        _cands = list(sandbox.rglob(base))
        if not any(c.is_file() for c in _cands):
            _cands = [c for c in (ATTEMPTS / aid).rglob(base) if "artifact" not in c.parts]
        for cand in _cands:
            if cand.is_file() and cand != want:
                try:
                    want.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(cand), str(want))
                except Exception:  # noqa: BLE001  # noqa: swallow（候选产物搬不回原位就算了，break 之后仍按当前路径继续用）
                    pass
                break

    # **只收"声明过的产物"，不把沙箱目录里的一切都算产物。**
    #
    # 实测 2026-11-02 05:01：实现者为了跑通测试，把 `build-model-catalog.py`
    # 复制进了工作目录（连字符文件名必须按路径加载，这是对的），还留下一个
    # `build-model-catalog.cpython-314.pyc`。而这里原来把目录里**所有**文件
    # 都当产物，日志就成了：
    #     产物=['build-model-catalog.cpython-314.pyc', 'build-model-catalog.py',
    #           'test-gen-kind_of.py']
    # 真正做出来的那个文件和两个草稿混在一起，读日志的人分不出哪个是成果。
    #
    # 对照表已经把"该产出什么"说清楚了（`最终落盘 X → 你在当前目录创建 Y`），
    # 照着收就够；其余是它自己的草稿，不该参与落地判定，也不该出现在报告里。
    _want = set()
    for _t in proposal.get("targets") or []:
        for _k in ("artifact", "dest"):
            _v = str(_t.get(_k) or "").strip()
            if _v:
                _want.add(Path(_v).name)

    def _scratch(p: Path) -> bool:
        return "__pycache__" in p.parts or p.suffix in (".pyc", ".pyo")

    _all = [p for p in sandbox.rglob("*") if p.is_file() and not _scratch(p)]
    if _want:
        _picked = [p for p in _all if p.name in _want]
        _left = sorted(p.name for p in _all if p.name not in _want)
        if _left:
            print(f"            （另有 {len(_left)} 个非声明文件，是草稿，不计入产物："
                  f"{_left[:3]}）")
    else:
        _picked = _all
    files = sorted(p.name for p in _picked)
    selftest = ATTEMPTS / aid / "selftest.txt"
    # 实现者的完整输出必须落盘：失败时只有 rc 码根本查不出原因
    try:
        (ATTEMPTS / aid / "impl_output.txt").write_text(
            f"rc={rc}\nmodel={model}\n\n{out}", encoding="utf-8")
        (ATTEMPTS / aid / "model.txt").write_text(model or "", encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        # 不静默：这份输出是"失败时唯一能查出原因的东西"，写不下必须让人知道，
        # 否则下一轮只剩一个 rc，跟以前一样查不动。
        print(f"! 实现输出落盘失败（{aid}）：{type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
    release_model("life")
    return {
        "rc": rc,
        "output": out[-2000:],
        "files": files,
        "salvage": _salvage,
        "has_selftest": selftest.exists() and selftest.stat().st_size > 0,
    }


# ── 4. audit（盲审）───────────────────────────────────────────
AUDIT_SYS = (
    "你是一名独立审计员。你没有看到提案者的推理过程，也没有看到实现者的对话记录；"
    "`attempts/` 目录**不在沙箱里**（你不是靠自律不看）——这是刻意的，避免被说服。"
    "2026-11-02 起你有 file/terminal 工具：可以读仓库核对事实，"
    "但仍**必须只依据产物与验证证据判断**，不许去翻提案/实现过程，"
    "也不得以「我无法访问文件系统」为由驳回。"
    "你只输出 JSON。宁可判 reject，也不要放过一个说不清的产物。"
    "\n\n最重要的一条：**关键词齐全不等于内容正确**。"
    "如果产物里的任何陈述与「事实基线」冲突（命令写错、参数不存在、"
    "配置项张冠李戴、机制描述与实现不符），必须判 reject 并指出具体冲突，"
    "即使验收标准里的每一条表面条件都满足了。"
)


def ground_truth() -> str:
    """审计需要事实基线，否则只能核对关键词。

    实测教训：一份把 life.py 三个子命令全说错、编造了不存在的环境变量、
    还把盲审机制描述成"调备用模型重新生成再比评分"的文档，
    因为"包含 run/status/observe 关键词"被判 pass（置信度 1.0）。
    把真实的 CLI 输出和配置摆在审计员面前，这类错误才抓得住。
    """
    help_out = sh(["python3", str(STACK / "scripts" / "life.py"), "--help"], timeout=15)

    def _read(rel: str, cap: int) -> str:
        try:
            return (STACK / rel).read_text(encoding="utf-8")[:cap]
        except Exception:  # noqa: BLE001
            return ""

    cfg_txt = _read("config/life.json", 900)
    # models.json 必须给全：它是"任务类型→模型链 / background_reserve"的唯一事实来源。
    # 实测审计因为只拿到文件清单，放过了一份把 background_reserve 解释成
    # "每个模型的后台并发槽位数"的文档——完全说错，却没有任何依据能反驳它。
    models_txt = _read("config/models.json", 2600)
    # 动作白名单只给名字、风险级别和用途——不把完整命令塞进提示词（省 token）。
    # 用 actions_whitelist() 而不是在这里再 json.loads 一遍：能力边界只能有一份解析，
    # 否则"模型看到的能力"和"defer_reason 判定的能力"会是两份会漂移的副本。
    acts = "\n".join(f"- {k}（risk={v.get('risk')}）：{str(v.get('why') or '')[:60]}"
                     for k, v in actions_whitelist().items())

    # **文件清单必须是完整的，不能截断。**
    #
    # 原来这里是 `git ls-files ... | files[:700]`，而 700 字符连 `bin/` 和
    # 几个 `config/` 条目都放不下——`scripts/` 一条都进不去。于是审计员
    # 面对任何"给 scripts/xxx.py 补测试"的产物，只能得出同一个结论：
    # 「产物依赖一个事实基线中不存在的 scripts/arch-scan.py」。
    # 实测 2026-11-02 06:29：`rc=0`、自测有、名字对、裁判 conf=0.88 驳回，
    # 理由就是"基线里没有这个文件"——它确实没看到，因为我们没给它。
    #
    # 完整清单 244 行 / 约 6KB，比一份被截断的清单有用得多：截断的清单会让
    # 审计员**系统性地**把真文件判成编造。这里也补上 tests/ 和 src/，
    # 否则"改了 tests/x.py"同样无从核对。
    files = _git_out(["ls-files",
                "scripts/", "docs/", "config/", "hooks/", "skills/", "bin/",
                "tests/", "src/"], timeout=10)
    return (
        f"--- life.py --help 的真实输出 ---\n{help_out[:1000]}\n\n"
        f"--- config/models.json 的真实内容（模型链与 background_reserve 的唯一依据）---\n"
        f"{models_txt}\n\n"
        f"--- config/life.json 的真实内容 ---\n{cfg_txt}\n\n"
        f"--- 系统动作白名单（名字 / 风险级别 / 用途）---\n{acts[:900]}\n\n"
        f"--- 仓库里真实存在的文件（**完整清单**）---\n"
        f"判定口径：产物里引用的路径如果**不在**这份清单里，才算编造；"
        f"在清单里的就是真文件，不能判成「不存在」。\n{files}"
    )


def review_text(payload: str, model: str, timeout: int = 180,
                max_tokens: int = 3000) -> dict:
    """通用的盲审调用：把一段**已经组装好的**材料交给另一个模型判。

    抽出来的原因：控制面其他路径也要盲审，但它的产物不在 attempts/ 目录里，
    不能直接调 audit(aid)。复制一份审计逻辑会有两份会漂移的提示词——
    所以只抽"调用 + 解析 + 重试一次"这层，材料由调用方组装。

    调用方负责：材料里必须包含验收标准与客观证据（见 audit() 的 ground_truth）。
    """
    raw = chat(model, payload, timeout, "只输出 JSON 对象，不要任何其他内容。",
               max_tokens=max_tokens)
    if raw.startswith("__ERROR__"):
        return {"verdict": "error", "reasons": [raw]}
    v = extract_json(raw)
    if v:
        v["auditor_model"] = model
        v["audited_at"] = now()
        return v
    # 解析失败重试一次（只重试"格式"，不重试"判断"）
    retry = ("上一次的输出不是合法 JSON。现在只输出一个 JSON 对象，"
             "第一个字符必须是 {，最后一个必须是 }。\n\n" + payload[-2500:])
    raw2 = chat(model, retry, timeout, "只输出 JSON 对象，不要任何其他内容。",
                max_tokens=max_tokens)
    if not raw2.startswith("__ERROR__"):
        v2 = extract_json(raw2)
        if v2:
            v2["auditor_model"] = model
            v2["audited_at"] = now()
            return v2
    return {"verdict": "error", "reasons": ["审计模型两次都没有返回可解析的 JSON"],
            "raw": raw[:400]}


_INPUT_MISSING_RE = re.compile(r"输入[^。]{0,24}(缺|不全|仅含)")


def judge_lost_input(verdict: dict, parts: list[str]) -> bool:
    """裁判是不是"没看到产物"，而不是"产物不行"？

    实测 2026-11-02 05:34：产物 6398 字节就在 `artifact/test_daily_review.py`，
    而裁判（Qwen3.5-397B，账本里 27% 成功率）的驳回理由是
    「本次输入仅含 1、2，缺 3」。它没看到产物正文——这不是对内容的判断。

    判定要**看证据，不能只看措辞**：`parts` 里有没有「（缺失）」是我们自己
    算得出来的事实。所以分三种：
      · 产物真的缺 → 裁判说得对，`False`（照 reject）
      · 产物在、裁判说不在 → 裁判没干活，`True`（归 infra，不算驳回）
      · 其他驳回理由 → `False`

    只认很窄的一种说法：「输入…缺/不全/仅含」。宽泛的"产物未提供…"不在此列
    ——那多半是裁判对范围的理解错了，属于另一类问题，不该被这条吞掉。
    """
    if str((verdict or {}).get("verdict") or "") != "reject":
        return False
    if any("（缺失）" in p for p in parts or []):
        return False
    rs = " ".join([str(x) for x in ((verdict or {}).get("reasons") or [])]
                  + [str(x) for x in ((verdict or {}).get("defects") or [])])
    return bool(_INPUT_MISSING_RE.search(rs))


# 改这些文件等于**改审计标准本身**，所以要多审两道。
#
# 为什么允许改：用户 2026-11-02 明确要求"允许他修改 life.py，但要跟 topic 的
# 最终检查一样，双重盲审，最后用高 rank 模型审查"。原来冻结它虽然挡住了
# "给自己松绑"，也挡住了它修自己的主循环——而修主循环正是它最该做的事。
# 所以不是拆闸，是**换更重的闸**。
CRITICAL_TARGETS = (
    "scripts/life.py",                      # 自主循环的审计器 + 落地器
    "src/agent_stack/flow/plan_check.py",   # 任务线的闸门（toothless_verify / check_plan）
    "src/agent_stack/ops/checker.py",       # **选裁判的人**——改它就能给自己挑软裁判
)


def is_critical(proposal: dict) -> bool:
    """这次改动是不是动到了门控本体。"""
    for t in proposal.get("targets") or []:
        if rel_dest(t.get("dest") or "") in CRITICAL_TARGETS:
            return True
    return False


# 提案模型"把活推给人"时用的借口。**这些都不是"系统缺权限"**：
#   · "无法在当前会话执行命令" —— **2026-11-02 起提案会话已有 terminal/file**，
#     这句话连"设计如此"都算不上了；证据里的行号/出现次数是机器核过的。
#   · "缺少实测数据 / 需要先确认 / 无法验证" —— 同上，换个说法而已。
#   · "已有 skill xxx 能完成" —— 得那个 skill 真的在清单里，否则是编的。
#
# 实测 2026-11-02：`needs-human.jsonl` 8 条里 6 条是这类借口。
# 它们看起来像"系统在等用户拍板"，实际是模型没干活——而用户每看到一次
# 就得判断一次，这比它自己失败一次贵得多。
_EXCUSE_RE = re.compile(
    # 「无法在当前会话中执行…」「无法直接运行…」——动词前面常插一截话，
    # 所以不能要求紧邻：`无法[^，。]{0,14}(执行|运行|…)`。
    r"无法[^，。；]{0,14}(执行|运行|访问|读取|确认|验证|检查)"
    r"|缺少[^，。；]{0,10}(输出|数据|证据|信息)"
    r"|需要[^，。；]{0,6}(先)?(执行|运行|确认|验证|检查)"
    r"|没有[^，。；]{0,10}(命令)?(输出|数据)"
    r"|无法保证|无法安全")

# 「有个 skill 能管这事」→ 把活推给人。skill 存在的意义是让系统自己做，
# 所以这类理由**一律**算推诿，不管那个 skill 是真是假。
_SKILL_PUNT_RE = re.compile(
    r"已有[^，。；]{0,24}skill"
    r"|skill[^，。；]{0,16}(已覆盖|覆盖了|可直接|能完成|即可|直接使用)"
    r"|直接使用(该|这个|上述)?skill")

# 这些理由才算"真的需要人"
_REAL_HUMAN_RE = re.compile(
    r"需要(人|你|用户)(来)?(决定|拍板|确认|授权|批准)"
    r"|冻结区|白名单外|权限不足|需要(管理员|root|sudo)"
    r"|问题不存在|已经解决|重复(问题|提案)")


def manual_verdict(prop: dict, skills_text: str = "") -> tuple[str, str]:
    """提案模型判 manual 时，这个 manual 是真的吗？返回 (类别, 说明)。

    类别：
      · `"ok"`         —— 真需要人（需要决策 / 权限 / 冻结区 / 问题不存在）
      · `"excuse"`     —— 拿"我没有工具"当理由。**2026-11-02 起提案会话
                         有工具**，这个理由不仅无效，而且是在说假话。
      · `"skill-punt"` —— 拿"有个 skill 能管这事"把活推给人。skill 存在的
                         意义就是让系统自己做，所以这条**不论真假**都算推诿。
      · `"no-reason"`  —— 压根没写理由。

    为什么必须由机器判：这是**唯一**能挡住"把活推给人"的地方。让模型自己判
    自己有没有偷懒，它永远觉得自己有道理；而这三类借口是可以用正则认出来的。
    """
    if str((prop or {}).get("kind") or "") != "manual":
        return "ok", ""
    reason = str((prop or {}).get("reason") or "").strip()
    if not reason:
        return "no-reason", ""

    # 先看是不是"真需要人"——这类理由里也可能出现"无法"字样
    if _REAL_HUMAN_RE.search(reason):
        return "ok", ""

    # 「有 skill 能管这事」→ 推诿。**不管那个 skill 是真是假都算**：
    # 真的存在就该按它的方法做（那是它存在的意义），不存在就是编的。
    if _SKILL_PUNT_RE.search(reason):
        return "skill-punt", reason[:120]

    if _EXCUSE_RE.search(reason):
        return "excuse", reason[:120]
    return "ok", ""


def merge_audit_rounds(rounds: list[dict], last: dict, fallback_auditor: str) -> dict:
    """把多道盲审的结论合成一个。**任何一道不是 pass，就按最坏的那道定。**

    为什么不"多数通过"：三道里有 2 pass 1 reject，说明有一个裁判明确说了
    "这东西不行"，而且它看的是同一份材料。门控宁严勿松——这里判错的代价是
    一个坏改动进了主循环，而重来一次的代价只是几分钟。

    为什么 `error` 优先于 `reject`：`error` 是"裁判没做出判断"（上游挂、
    返回不可解析）。把它当 reject 会让这个问题进退避、记一次失败、
    还长出一颗假教训种子——全都建立在"没判"上。

    抽成纯函数是为了能测：真跑三道盲审要三分钟和三次模型调用，
    而这段合并逻辑才是最容易写错的地方。
    """
    bad = [r for r in (rounds or []) if r.get("verdict") != "pass"]
    if not bad:
        return dict(last or {})
    keep = last or {}
    return {
        "verdict": "error" if any(r.get("verdict") == "error" for r in bad) else "reject",
        "infra": any(r.get("verdict") == "error" for r in bad),
        "reasons": [f"{r.get('tag')}（{r.get('model')}）判 {r.get('verdict')}"
                    for r in bad]
                   + [str(x) for x in (keep.get("reasons") or [])][:3],
        "defects": [str(x) for x in (keep.get("defects") or [])][:5],
        "auditor_model": keep.get("auditor_model") or fallback_auditor,
        "auditor_family": keep.get("auditor_family") or "",
    }


def audit(aid: str) -> dict:
    """只把「产物 + 自测 + 验收标准 + 客观证据」交给另一个模型。

    2026-11-01 起两件事交给 `agent_stack.ops.checker`：

    · **选谁判**：按 rank 档位 + 跨家族 + 跨厂商挑，不再"按模型名排除"。
      原来排除的只是**字符串**，而 `gpt-oss-120b` 与 `openai/gpt-oss-120b`
      是同一个底座模型的两个别名（默认 proposer 就是后者、review 链首是前者），
      实测被当成两个人 → 盲审成了自审，self-preference bias 原样回来。
    · **失败怎么归类**：上游故障 / 无候选 / 两次都不是 JSON，一律 `infra`。
      原来只有"解析失败"打标记，"上游 __ERROR__"不打，于是归档里 14 次审计
      故障全部写成 `审计未通过：error`，进三振、进 12 小时冷却、还长出一颗
      假教训种子——而它们其实一次判断都没做出来。
    """
    c = cfg()
    d = ATTEMPTS / aid
    proposal = json.loads((d / "proposal.json").read_text(encoding="utf-8"))

    # 延迟导入，不放模块级：worktree 里跑测试时 `agent_stack` 可能解析到主仓库
    # （editable 安装），那里还没有 ops/checker.py——模块级 import 会让整个
    # life.py 加载失败，连带 test-core 全红。功能只在这里用，就没必要绑在加载期。
    from agent_stack.ops import checker as CHECKER

    # 审计模型必须和实现者不同家族——同模型给自己打分系统性偏高
    impl_model = ""
    try:
        impl_model = (d / "model.txt").read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到就留空串：后面按"不知道实现者是谁"选审计家族，不会给自己打分）
        pass
    # 选谁判放到 `_once()` 里：关键改动要跑三次，每次换一个家族。

    parts = []
    for t in proposal.get("targets") or []:
        name = t.get("artifact") or ""
        p = d / "artifact" / name
        if p.exists() and p.is_file():
            body = p.read_text(encoding="utf-8", errors="replace")
            parts.append(f"### 产物 {name}\n```\n{body[:8000]}\n```")
        else:
            parts.append(f"### 产物 {name}\n（缺失）")

    st = d / "selftest.txt"
    selftest = st.read_text(encoding="utf-8", errors="replace")[:4000] if st.exists() else "（实现者没有留下自测输出）"

    # 目标文件的性质：新建还是覆盖。这决定了"基线里没有它"是否算缺陷。
    kind_lines = target_kinds(proposal)

    # 确定性检查（语法/格式/二进制/路径）由程序做，不让模型猜。
    try:
        vok, vprobs = verify_artifacts(proposal, aid)
        det = "全部通过" if vok else "；".join(vprobs[:5])
    except Exception as exc:  # noqa: BLE001
        det = f"（检查本身失败：{type(exc).__name__}）"

    # 证据强度必须说出来：实测 27 份提案里 11 份（41%）根本没声明验证命令，
    # 而 run_checks([]) 直接返回 True —— 不告诉裁判，等于默许它当没看见。
    _vcmds = proposal.get("verify_commands") or []
    ev = CHECKER.describe_evidence(_vcmds)
    ev_lv = CHECKER.evidence_strength(_vcmds)

    prompt = f"""请审计以下产物。产物是**待写入的候选内容**，现在还没有落进仓库。

【验收标准】
""" + "\n".join(f"- {a}" for a in (proposal.get("acceptance") or [])) + f"""

【产物】
""" + "\n\n".join(parts) + f"""

【目标文件性质】（重要）
""" + "\n".join(kind_lines) + f"""

【确定性检查结果】（由程序执行：语法/格式/二进制/路径合法性）
```
{det}
```

【验证命令与证据强度】（由程序判定，不是猜测）
```
{ev}
```

【实现者自己跑的自测输出】
```
{selftest}
```

【事实基线】（这是改动**之前**的系统快照，用于核对产物里对现有系统的描述是否准确）
```
{ground_truth()}
```

【说明】
你看到的是产物、目标文件性质、确定性检查、自测输出和事实基线，没有提案理由。

判断三件事：
1. 每一条验收标准是否真的满足（不要只看关键词在不在，要看意思对不对）
2. 产物里**对现有系统的陈述**是否与事实基线冲突
   （错误的命令、不存在的参数、张冠李戴的配置项）
3. 产物内容本身是否自相矛盾、是否有明显编造

**关键规则（上一版在这里判错了 19 轮）：**
- 事实基线是改动**之前**的快照。目标是**新建文件**时，基线里当然没有它，
  **这不构成缺陷**，不能因此判 reject。
- 判断"文件存在"这类验收标准时，看的是**产物内容是否会被写到那个路径**，
  不是"现在仓库里有没有"。
- 只有"产物声称现有系统具有某能力/某命令/某参数，而基线与代码证明没有"
  才算事实冲突。
- 确定性检查已经由程序做过（语法/格式/路径）；它通过的，不要再凭感觉质疑
  "可能跑不起来"。
- 没有自测输出**不等于**内容错误；只有内容本身有问题才 reject。
- **解释型内容必须逐字对照，不能只看关键词。**
  如果产物解释了某个配置项/机制的含义，就把基线里关于它的原文找出来，
  逐句比对。出现同一个词**不等于**解释正确。
  实测：一份文档把 `background_reserve` 说成"每个模型的后台并发槽位数"，
  而基线写的是"后台任务自动让出链头的模型数量"——完全不同的东西，
  审计却因为"出现了 background_reserve 这个词"给了 pass 0.97。
  这类错误必须判 reject：读文档的人会照着错误理解去改配置。
- 产物里出现的**具体标识符**（命令名、参数名、字段名、指标名、配置项）必须有出处：
  要么在事实基线里，要么在产物引用的源码片段里。查不到出处的，算编造，判 reject。
  实测教训：一份文档列了 `cpu_usage` 等指标，而脚本根本不输出这些字段，
  审计却给了 pass——因为没人核对标识符是否真实存在。

输出 JSON：
{{
  "verdict": "pass" | "reject",
  "confidence": 0.0-1.0,
  "criteria_check": [{{"criterion": "原文", "met": true|false, "why": "依据"}}],
  "fact_conflicts": ["与事实基线冲突的陈述，没有就空数组"],
  "defects": ["具体缺陷，没有就空数组"],
  "reasons": ["判断理由"]
}}"""
    # 只用**已经挑好的**裁判（跨家族、档位内），失败就在候补里换人——
    # 不走 `chat()` 的兜底：它换的是 code 链，很可能正好是同家族，
    # 而且换完不回报实际用了谁，`auditor_model` 就成了谎话。
    def _once(gate: str, exclude_extra: str, tag: str) -> tuple[dict, str, dict]:
        """跑一次盲审。返回 (裁决, 裁判名, pick)。

        `exclude_extra` 是**额外要排除的家族**（逗号分隔）：双重盲审时，
        第二个裁判既不能是实现者的家族，也不能是第一个裁判的家族。
        否则"双重盲审"就是同一双眼睛看两遍。

        **收工时一道盲审都不作结论。** 拦在选裁判之前，因为后面两件事都要花钱：
        会话被通路层拦下会退回 `LLM.complete_json`（最坏等满 `audit_timeout`），
        两次 infra 之后还会给候选记冷却。返回 `infra=True` + `stopped=True`
        而不是 `reject`——"没判出来"按驳回处理会让问题进 12 小时退避、
        长出一颗假教训种子（见下面 `judge_lost_input` 那段实测）。
        `pick` 返回空 dict：没选过人，就不能伪造一个家族名进审计轮次记录。
        """
        if SHUTDOWN.requested():
            return ({"verdict": "error", "infra": True, "stopped": True,
                     "reasons": [f"停止中：不作盲审（{SHUTDOWN.reason()}）"]},
                    "", {})
        _pick = CHECKER.choose_auditor(impl_model, gate=gate,
                                       exclude_family_extra=exclude_extra)
        _aud = _pick["model"] or c["auditor_model"]
        if _pick["degraded"]:
            print(f"            ! {tag}裁判降级：{_pick['why']}")
        print(f"            {tag}auditor={_aud}（家族={_pick['family'] or '?'} "
              f"rank={_pick['score']:.0f} 实现者={impl_model or '未知'}）")
        _why = ""
        for cand in (_pick["candidates"] or [{"model": _aud, "provider": ""}])[:2]:
            _m = str(cand.get("model") or _aud)
            # **裁判也能用工具**，但只读、且 `attempts/` 不挂进沙箱。
            #
            # 盲审要挡的是"看见提案者/实现者的推理过程"，不是"看见仓库"。
            # 反过来，能读文件它才能核对"这个函数到底存不存在"——
            # 实测 06:29 那次驳回理由是"事实基线中不存在的 scripts/arch-scan.py"，
            # 而那个文件就在仓库里；给它 `ls` 一下就不会判错。
            # 盲审会话同样不设秒表；`audit_timeout` 只用于下面无工具的
            # 单次 HTTP 兜底（那是单次请求，不是"多久算卡死"）。
            got = role_json("audit", prompt, model=_m) or {}
            if not got:
                got = LLM.complete_json(prompt, kind="review", agent="audit",
                                        model=_m,
                                        system=AUDIT_SYS, max_tokens=3000,
                                        timeout=c["audit_timeout"]) or {}
            if CHECKER.classify(got) != "infra":
                return (got,
                        str(got.get("auditor_model") or cand.get("model") or _aud),
                        _pick)
            _why = str((got.get("reasons") or [""])[0])
            # 按**真实 provider** 记冷却：`complete_json(model=...)` 钉死模型时用的
            # provider 是空串，冷却会写到 `(model,"gateway")`，而 available() 查的是
            # `(model,"ovh"/"custom"/…)`——两把钥匙不一样，写了也没人读，
            # 于是同一个死模型会被反复选中（实测 22:05 白等 180 秒）。
            try:
                LLM.report_failure(str(cand.get("model") or ""),
                                   str(cand.get("provider") or ""), _why)
            except Exception:  # noqa: BLE001  # noqa: swallow（记不上冷却不影响判定）
                pass
        return ({"verdict": "error", "infra": True,
                 "reasons": [_why or "审计模型没有返回可用结果"]}, _aud, _pick)

    v, auditor, pick = _once("life", "", "")

    # ── 关键改动：双重盲审 + 高 rank 终审 ──────────────────────
    #
    # 用户 2026-11-02：「允许他修改 life.py，但要跟 topic 的最终检查一样，
    # 双重盲审，最后用高 rank 模型审查」。
    #
    # 为什么要加：`scripts/life.py` 是这条链路的**审计器 + 落地器**。它改自己，
    # 等于"被审计者改审计标准"（I5 的洞）。原来靠冻结挡住，代价是它也修不了
    # 自己的主循环——而修主循环恰恰是它最该做的事。所以不拆闸，换重闸：
    #
    #   ① 第一盲审：跨家族（gate=life）
    #   ② 第二盲审：跨家族 + **不是第一个裁判的家族**（同一双眼睛看两遍不算两遍）
    #   ③ 终审：gate=final（高 rank 档），且排除前两位的家族
    #
    # 三道**全过**才 pass。任一道 reject 就 reject；任一道 infra 就 infra
    # ——"没判出来"不能当成"通过了"。
    _rounds: list[dict] = [{"tag": "第一盲审", "model": auditor,
                            "family": pick.get("family") or "",
                            "verdict": str(v.get("verdict") or "")}]
    if is_critical(proposal):
        print("            ! 改的是门控本体（scripts/life.py）→ 双盲 + 高 rank 终审")
        _fams = [str(pick.get("family") or "")]
        if v.get("verdict") == "pass":
            v2, aud2, pick2 = _once("life", ",".join(f for f in _fams if f), "第二裁判 ")
            _rounds.append({"tag": "第二盲审", "model": aud2,
                            "family": pick2.get("family") or "",
                            "verdict": str(v2.get("verdict") or "")})
            _fams.append(str(pick2.get("family") or ""))
            if v2.get("verdict") == "pass":
                v3, aud3, pick3 = _once("final", ",".join(f for f in _fams if f), "终审 ")
                _rounds.append({"tag": "高rank终审", "model": aud3,
                                "family": pick3.get("family") or "",
                                "verdict": str(v3.get("verdict") or "")})
                v = v3
            else:
                v = v2
        v = merge_audit_rounds(_rounds, v, auditor)
    v["audit_rounds"] = _rounds

    # **裁判说"我看不到产物" ≠ "产物不行"。**
    #
    # 实测 2026-11-02 05:34：产物 6398 字节就在 `artifact/test_daily_review.py`，
    # 而裁判（Qwen3.5-397B，账本里 27% 成功率）的驳回理由是
    # 「本次输入仅含 1、2，缺 3」——它没看到产物正文。
    #
    # 这不是对内容的判断，是**裁判没做出判断**。按 reject 处理会连锁三件事：
    # 这个问题进 2 小时退避、conductor 记一次失败、还长出一颗假教训种子
    # ——全都建立在一句幻觉上。
    #
    # 判定要**看证据，不能只看措辞**：`parts` 里有没有「（缺失）」是我们自己
    # 算得出来的事实。产物真的缺 → 裁判说得对，照 reject；产物在、裁判说不在
    # → 裁判没干活，归 infra，并给它记一次失败（下次换人）。
    #
    # 只认很窄的一种说法：「输入…缺/不全/仅含」。宽泛的"产物未提供…"不在此列
    # ——那多半是裁判对范围的理解错了，属于另一类问题，不该被这条吞掉。
    if judge_lost_input(v, parts):
        _rs = " ".join([str(x) for x in (v.get("reasons") or [])]
                       + [str(x) for x in (v.get("defects") or [])])
        print(f"            ! 裁判声称输入不完整，但产物 {len(parts)} 份都在——"
              f"判 infra，不算驳回")
        try:
            LLM.report_failure(auditor, "", "裁判声称输入不完整（产物其实在）")
        except Exception:  # noqa: BLE001  # noqa: swallow（记不上冷却不影响判定）
            pass
        v = {"verdict": "error", "infra": True,
             "reasons": [f"裁判没有看到产物正文（它自己说的）：{_rs[:120]}"],
             "auditor_model": auditor,
             "auditor_family": v.get("auditor_family") or ""}

    if not v:
        # `infra=True` 是给下游看的**类型标记**：这次不是"审查认为不行"，
        # 而是"审查根本没跑成"。两者混成一个 error，会造成三件连锁坏事：
        #   1. 这个问题被 recently_attempted 判 12h 冷却（一次上游抽风换 12 小时）
        #   2. _failure_seeds 从它长出一颗"审计未通过"的假教训种子
        #   3. conductor 把它记成一次失败，三次就把推进器停掉
        # 实测代价：归档 14 条 error 全部写成了"审计未通过"，三件事全中。
        # `_once()` 保证返回非空 dict，这里是兜底（万一将来有人改了它）。
        v = {"verdict": "error", "infra": True,
             "reasons": ["审计模型没有返回可用结果"]}

    v = CHECKER.normalize(v, producer_model=impl_model, auditor=auditor,
                          evidence=ev, evidence_level=ev_lv,
                          gate="life", now=now())
    # **失败也要落盘**：原来 error 分支直接 return，26 次尝试只有 15 份裁决
    # 留在磁盘上，剩下 11 次事后完全查不出原因。
    write_json(d / "verdict.json", v)
    return v


# ── 5. integrate ──────────────────────────────────────────────
# 落地前的两道**外部可验证信号**（不依赖模型判断）
#
# 参考了三条业界结论：
#   · MUSE（上海 AI Lab）：Reflect Agent 必须做"交付物验证"，成功才把过程
#     沉淀成记忆，失败就出诊断重新规划；
#   · RSI 综述：自进化的技术瓶颈不是"能否生成修改"，而是"能否可靠判断修改
#     是否真的改进"。业界最硬的一条机制是 **held-out gate**——候选变更只有在
#     独立的留出集上不退化才允许提交；
#   · Anthropic 长时任务 harness：把"通过标准"写成结构化、可执行的断言，
#     而不是散文。
#
# 本项目原来的闸门只有：静态产物检查（语法/路径）+ 模型盲审。
# 前者证明"文件是合法的"，后者证明"模型觉得对"，**都不能证明"系统行为没变坏"**。
# 这两道就是补这个洞。

CODE_PATHS = ("scripts/", "hooks/", "bin/", "systemd/", "config/sections/",
              "plugins/", "lib/", "tests/")

FROZEN = STACK / "config" / "frozen.json"


def _norm_rel(p: str) -> str:
    """仓库内相对路径归一。

    **只剥 `./` 前缀，不能写 `.lstrip("./")`**：lstrip 剥的是字符集合，
    会把开头的点一起吃掉，`./.git/hooks/pre-commit` → `git/hooks/pre-commit`，
    于是冻结区里的 `.git/hooks/**` 永远匹配不上。`flow/plan_check.norm_rel`
    是同一份逻辑（life 这里保留本地实现，避免模块级拉起 flow）。
    """
    s = str(p or "").strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/")


def frozen_hit(targets: list[dict]) -> list[str]:
    """提案的目标是否触碰冻结区。返回命中的条目（空 = 可以动）。

    冻结区是"系统自证与自保的支点"：冻结清单本身、动作白名单、
    独立恢复路径、不变量测试、回归基线本体、git 钩子。
    允许自主循环改这些，等于让被审计者修改审计标准——I5/I11/I13 会同时失效。

    匹配用 fnmatch，支持 `tests/invariants-*.py` 这种通配。
    """
    try:
        d = json.loads(FROZEN.read_text(encoding="utf-8"))
        pats = [str(x) for x in (d.get("frozen") or [])]
    except Exception:  # noqa: BLE001
        return []          # 没有清单就不拦（宁可放行也不误伤，回归门控仍在）
    if not pats:
        return []
    hits: list[str] = []
    for t in targets or []:
        dest = _norm_rel(t.get("dest") or "")
        if not dest:
            continue
        for pat in pats:
            if fnmatch.fnmatch(dest, pat) or dest == pat:
                hits.append(dest)
                break
    return hits


# 需要这些权限的问题，自主循环做不了——直接判 manual，不烧模型调用。
#
# 2026-11-01 改：原来是一张手写的 `MANUAL_NEEDS = {"sudo","docker-resize",
# "kernel","network"}`，注释写着"取值必须与 config/actions.json 对照"，
# 但**从来没有人真的对照过**。结果 `docker-resize` 被判 manual，
# 而 `config/actions.json`、`/etc/sudoers.d/*`、`/usr/local/bin/priv-exec`
# 三层里早就有对应的 `docker update --memory`（免密、有界 128MiB..2GiB）。
#
# 实测：`sudo -n /usr/local/bin/priv-exec docker-update-memory nosuchcontainer
# 134217728` → 拒绝（rc=3，通道通、只是拒绝非法参数）。
#
# 所以这里只留**真的没有能力**的类别；有能力的类别靠 `_NEED_ACTIONS`
# 去白名单里查，查到就放行进 propose → action-exec（白名单校验 + 检查点 +
# 验证 + 回滚）。判据唯一来源是 `config/actions.json`，不是这张手写集合。
MANUAL_NEEDS = {"kernel", "network"}

# needs 类别 → 白名单里能覆盖它的动作名。查不到就说明"这类能力还没登记"。
_NEED_ACTIONS = {
    "docker-resize": "docker-update-memory",
    "sudo": None,          # 太宽，不映射到具体动作；由白名单逐条判断
}

# 回归基线：上一次成功落地时 test-core 的通过数。低于它说明改坏了东西。
BASELINE_KEY = "test_baseline"


def _toothless(cmd: str) -> str:
    """这条验证命令能不能失败？不能就返回原因。

    判定口径只有一份（`flow/plan_check.toothless_verify`），直用源实现；
    经典 pipeline 删除前这里经它转发，转发层没了判定不变。
    """
    try:
        from agent_stack.flow import plan_check as PC
        return PC.toothless_verify(cmd)
    except Exception:  # noqa: BLE001  # noqa: swallow（判定不可用时不拦，回归门控仍在）
        return ""


def run_checks(cmds: list[str], timeout: int = 120) -> tuple[bool, list[str]]:
    """顺序跑一组命令，全 rc==0 才算过。返回 (ok, 每条的结果摘要)。"""
    details: list[str] = []
    if not cmds:
        return True, ["（没有声明验证命令）"]
    # **先剔掉恒真的验证命令。**
    #
    # 自主循环这条路上原来完全没有这道判定（`toothless_verify` 只接在
    # 经典任务线上），于是提案模型给自己的验收标准可以是一条永远通过的命令。
    # 实测 2026-11-02 04:45：
    #     python3 -c "import yaml; c=yaml.safe_load(open('config/sections/agent.yaml'));
    #                 print(c.get('implementation_timeout','NOT_SET'))"
    # 那个键就算根本没写进去，它也打印 NOT_SET 然后返回 0——"验证通过"。
    #
    # 剔掉之后如果一条都不剩，就判**不通过**，而不是"没有验证命令所以通过"。
    # `run_checks([])` 返回 True 是给"确实不需要验证"的场合留的口子，
    # 但"给了一堆却全是橡皮图章"不是那种场合。
    good, dropped = [], []
    for c in cmds:
        why = _toothless(c)
        (dropped if why else good).append((c, why) if why else c)
    if dropped:
        for c, why in dropped:
            details.append(f"✗ {c[:70]} → 恒真（{why}）")
    if not good:
        details.append("（没有一条能失败的验证命令：恒真的全部剔掉了）")
        return False, details
    for cmd in good[:6]:            # 最多 6 条，防跑飞
        # 命令是模型产出的（proposal.verify_commands），必须关进沙箱。
        # 这里工作目录给只读：验证只该检查产物，不该借机改仓库。
        why = SANDBOX.refuse_reason(cmd)
        if why:
            details.append(f"✗ {cmd[:70]} → {why}")
            return False, details
        argv, _note = SANDBOX.wrap(cmd, STACK, writable_wd=False)
        try:
            r = PEXEC.run(argv, capture_output=True, text=True,
                               timeout=timeout, cwd=str(STACK))
            ok = r.returncode == 0
            tail = ((r.stdout or "") + (r.stderr or "")).strip().replace("\n", " ")[:120]
            details.append(f"{'✓' if ok else '✗'} {cmd[:70]} → rc={r.returncode} {tail}")
            if not ok:
                return False, details
        except subprocess.TimeoutExpired:
            details.append(f"✗ {cmd[:70]} → 超时（{timeout}s）")
            return False, details
        except Exception as exc:  # noqa: BLE001
            details.append(f"✗ {cmd[:70]} → {type(exc).__name__}: {exc}")
            return False, details
    return True, details


PRE_CANARY = LIFE / "canary-pre.json"


def canary_snapshot(out: Path | None = None) -> dict:
    """跑一遍金丝雀，返回 {id: ok}。给回归门控当"改动前"的对照。

    为什么要快照而不是用存好的基线：门控要回答的是**这次改动有没有弄坏东西**，
    也就是"改动前后有没有差别"。拿三天前存的基线比，等于把期间任何一次
    抖动都算到这次改动头上——实测 2026-11-02 06:17：一次 `verdict=pass
    conf=0.95` 的改动被判「金丝雀退化：invariants（rc=1）」回滚，而同一个
    文件放回去跑 `canary check` 是 8/8 全过。`invariants` 本来就依赖运行时
    状态（调度器/总线/委派文件），并发时偶尔会抖。

    读结果走 `JsonState`（`life` 的 JSON 读写有硬上限，
    见 test-layering L2）。
    """
    tgt = out or PRE_CANARY
    try:
        PEXEC.run([sys.executable, str(STACK / "scripts" / "canary.py"),
                   "snapshot", "--out", str(tgt)],
                  capture_output=True, text=True, timeout=300, cwd=str(STACK))
        rows = PSTATE.JsonState(tgt.parent).read(tgt.name, [])
    except Exception:  # noqa: BLE001  # noqa: swallow（快照拿不到就走老路）
        return {}
    if not isinstance(rows, list):
        return {}
    return {str(r.get("id")): bool(r.get("ok")) for r in rows if isinstance(r, dict)}


def canary_regression(pre: dict, post: dict) -> list[str]:
    """改动前通过、改动后失败的项。**这才是"退化"的定义。**

    不是"改动后和存好的基线不一样"——后者会把期间任何一次抖动都算到
    这次改动头上。实测 2026-11-02 06:17：一次 `verdict=pass conf=0.95`
    的改动被一条本来就时好时坏的 `invariants` 挡住回滚，而同一个文件
    放回去跑 `canary check` 是 8/8 全过。

    抽成纯函数是为了能在测试里直接喂两套快照——真跑金丝雀要 11 秒，
    而且结果受运行时状态影响，测不出确定的东西。
    """
    return sorted(k for k, v in (post or {}).items()
                  if not v and (pre or {}).get(k) is True)


def regression_gate(applied: list[str], pre: dict | None = None) -> tuple[bool, str]:
    """held-out gate：核心测试必须 0 失败，且通过数不低于基线。

    为什么是 test-core 而不是随便跑点什么：它是**独立于被改代码**的确定性
    断言集（107 条），同一输入永远同一结果。这正是 RSI 综述说的"外部可验证
    信号"，比模型自评可靠一个量级。

    只对代码类改动生效——改文档跑测试没有意义，只会拖慢。
    """
    if not any(str(a).startswith(CODE_PATHS) for a in applied):
        return True, "只改文档/配置段，跳过回归"

    # 防递归：test-core 里有测 regression_gate 的用例，如果它真的去跑
    # test-core，就是无限自我调用（实测过一次：几十个 python 进程把负载顶到 2+）。
    # 用环境变量标出"我是被门控拉起的"，内层直接跳过。
    if os.environ.get("LIFE_IN_REGRESSION") == "1":
        return True, "嵌套调用，跳过（防递归）"

    t = STACK / "tests" / "test-core.py"
    if not t.exists():
        return True, "没有 test-core，跳过回归"
    try:
        r = PEXEC.run([sys.executable, str(t)], capture_output=True,
                           text=True, timeout=300, cwd=str(STACK),
                           env={**os.environ, "LIFE_IN_REGRESSION": "1"})
        out = (r.stdout or "") + (r.stderr or "")
    except Exception as exc:  # noqa: BLE001
        return False, f"回归测试跑不起来：{type(exc).__name__}"
    m = re.search(r"通过 (\d+) / 失败 (\d+)", out)
    if not m:
        return False, "回归测试输出无法解析（可能崩了）"
    passed, failed = int(m.group(1)), int(m.group(2))
    if failed:
        bad = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("✗")][:3]
        return False, f"回归失败 {failed} 项：{'; '.join(bad)}"

    # **特权不变量进合并前的门**，不能只在 functest 里事后跑。
    #
    # 这套系统会自己改自己：如果某轮把 priv-exec / 沙箱 / 白名单的**行为**改松了，
    # 而这条只在事后测试里才发现，那中间这些改动已经**自主合并**进主线了。
    # 冻结区（frozen.json）挡得住"直接改那几个文件"，挡不住"改了别的文件
    # 之后特权路径的行为变了"——只有行为断言挡得住。所以它和 test-core 同级。
    inv = STACK / "tests" / "invariants-privilege.py"
    if inv.exists():
        try:
            r2 = PEXEC.run([sys.executable, str(inv)], capture_output=True,
                           text=True, timeout=180, cwd=str(STACK),
                           env={**os.environ, "LIFE_IN_REGRESSION": "1"})
            out2 = (r2.stdout or "") + (r2.stderr or "")
            if r2.returncode != 0:
                bad = [ln.strip() for ln in out2.splitlines()
                       if ln.strip().startswith("✗")][:3]
                return False, (f"特权不变量失败：{'; '.join(bad) or out2[-200:]}")
        except Exception as exc:  # noqa: BLE001
            return False, f"特权不变量跑不起来：{type(exc).__name__}"

    base = int((load_state().get(BASELINE_KEY) or 0))
    ok, why = baseline_ok(passed, base)
    if not ok:
        return False, why

    # 金丝雀：test-core 只测纯逻辑，覆盖不到"命令还能不能跑"。
    #
    # **退化 = 改动前通过、改动后失败**，不是"改动后 vs 存好的基线"。
    # 前者是"这次改动弄坏了什么"，后者是"现在和三天前不一样"——后者会把
    # 期间任何一次抖动都记在这次改动头上，而这条链路本来就窄，被抖掉一次
    # 就等于一整轮白跑。
    post = canary_snapshot()
    if pre and post:
        bad = canary_regression(pre, post)
        if bad:
            return False, f"金丝雀退化（改动前通过、改动后失败）：{'、'.join(bad[:3])}"
        fixed = [k for k, v in pre.items() if not v and post.get(k) is True]
        tail = f"，另有 {len(fixed)} 条改动前就不稳、这次反而过了" if fixed else ""
        return True, (f"回归通过 {passed} 项（基线 {base or passed}）"
                      f"+ 金丝雀无退化（前后各 {len(post)} 条{tail}）")
    # 拿不到 pre（快照命令失败）：退回和存好的基线比，宁可严一点
    try:
        c = PEXEC.run([sys.executable, str(STACK / "scripts" / "canary.py"), "check"],
                           capture_output=True, text=True, timeout=300, cwd=str(STACK))
        cwhy = ((c.stdout or "") + (c.stderr or "")).strip().splitlines()
        ctail = cwhy[-1] if cwhy else "（无输出）"
        if c.returncode == 2:
            return False, f"金丝雀退化：{ctail[:160]}"
        if c.returncode != 0:
            # canary.py 的 check 只会返回 0 或 2；返回别的值是它自己崩了。
            # 崩了不等于通过——这条闸门守着"能不能改代码"，报"通过"就是假绿。
            return False, (f"金丝雀检查自身失败（rc={c.returncode}）："
                           f"{ctail[:160] or '（无输出）'}")
    except Exception as exc:  # noqa: BLE001
        print(f"! 金丝雀跑不起来：{type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return False, f"金丝雀跑不起来：{type(exc).__name__}: {exc}"
    return True, f"回归通过 {passed} 项（基线 {base or passed}）+ 金丝雀通过"


def baseline_ok(passed: int, base: int) -> tuple[bool, str]:
    """通过数是否可接受。抽成纯函数是为了能在 test-core 里测它——
    直接在 test-core 里调 regression_gate 会触发"测试跑测试"的递归。

    **为什么要容差**：test-core 的通过数不是常数。`test_diagnosis` 测的是
    `docs_mismatches()`，它会扫 `docs/*.md`，加/删文档会改变条目数。
    实测：加 4 篇文档后 147 → 149，连续三次稳定在 149，即漂移量 ≈ 2。
    没有容差的话，基线一旦更新到当前值，改一次文档就会造成假失败。

    容差只放宽"少了几条"，**不放宽"有失败"**——失败数由调用方硬性要求为 0。
    少 6 条以上仍然报错：那更可能是测试被删掉，而不是文档漂移。
    """
    TOLERANCE = 5
    if not base:
        return True, ""
    if passed < base - TOLERANCE:
        return False, (f"通过数从 {base} 降到 {passed}（少 {base - passed} 条，"
                       f"超过容差 {TOLERANCE}，疑似测试被删）")
    if passed < base:
        return True, f"通过数 {passed} 略低于基线 {base}（在容差 {TOLERANCE} 内，按文档漂移处理）"
    return True, ""


def record_baseline() -> None:
    """落地成功后更新回归基线。"""
    if os.environ.get("LIFE_IN_REGRESSION") == "1":
        return
    t = STACK / "tests" / "test-core.py"
    if not t.exists():
        return
    try:
        r = PEXEC.run([sys.executable, str(t)], capture_output=True,
                           text=True, timeout=300, cwd=str(STACK),
                           env={**os.environ, "LIFE_IN_REGRESSION": "1"})
        m = re.search(r"通过 (\d+) / 失败 (\d+)", (r.stdout or "") + (r.stderr or ""))
        if m and int(m.group(2)) == 0:
            st = load_state()
            st[BASELINE_KEY] = int(m.group(1))
            save_state(st)
    except Exception:  # noqa: BLE001  # noqa: swallow（基线数字抓不到就这一轮不更新，下一轮再写）
        pass


# ── 过程记忆（MUSE 的 Memorize 阶段）────────────────────────
# 为什么需要：自主循环原来"成功即结束"，除了 JSONL 归档什么都不留。
# 下一轮遇到类似问题时，propose 仍然从零设计——这就是它反复产出同类文档、
# 却积累不出能力的机制性原因。
#
# MUSE 的做法是每个子任务成功后把有效流程提炼成"过程记忆"，失败则出诊断；
# Voyager 用可执行代码做技能库。这里用最轻的形式：结构化 JSONL + 关键词检索。
def remember_success(prop: dict, applied: list[str], aid: str) -> None:
    try:
        MEMORY.mkdir(parents=True, exist_ok=True)
        rec = {
            "at": now(), "attempt": aid,
            "problem": (prop.get("problem") or "")[:200],
            "action": (prop.get("action") or "")[:600],
            "verify_commands": prop.get("verify_commands") or [],
            "files": applied,
        }
        f = MEMORY / "procedural.jsonl"
        with f.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        # 只留最近 200 条：记忆也要有界，否则检索会退化成噪声
        lines = f.read_text(encoding="utf-8").splitlines()[-200:]
        f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:  # noqa: BLE001  # noqa: swallow（经验记不上就少一条记忆，不影响本轮结论）
        pass


def _tokens_loose(text: str) -> set[str]:
    """宽分词：中文按 2 字切片，英文按单词。只给"检索过往经验"用。

    和 `_tokens` 分开是因为两者最优阈值不同：
      · `drifted()` 要**准**——误判"跑偏"会让模型白跑一轮；
      · `recall_similar()` 要**全**——漏掉有用经验要重新设计一遍，比多给一条
        无关建议贵得多。
    """
    t = str(text or "").lower()
    words = set(re.findall(r"[a-z][a-z0-9_-]{2,}", t))
    zh = re.sub(r"[^\u4e00-\u9fff]", "", t)
    grams = {zh[i:i + 2] for i in range(max(0, len(zh) - 1))}
    return words | grams


def recall_similar(problem: str, k: int = 3) -> str:
    """两路检索：成功过的方法（procedural）+ 历史会话原文（FTS5）。

    原来只有第一路，它只回答"以前怎么做的"；回答不了"上次怎么失败的、
    报了什么错、试过哪几条路"——而后者对写提案更有用。
    第二路直接走 Hermes 已建好的 `messages_fts` / `messages_fts_trigram`
    （跨所有 profile，因为任务线执行者跑在 worker 下），只读、失败即降级。
    """
    parts: list[str] = []
    try:
        parts.append(_recall_procedural(problem, k))
    except Exception:  # noqa: BLE001  # noqa: swallow（一路失败不影响另一路）
        pass
    try:
        import recall_fts
        parts.append(recall_fts.as_context(problem, k=k))
    except Exception:  # noqa: BLE001  # noqa: swallow（FTS 不可用就只用第一路）
        pass
    return "".join(p for p in parts if p)


def _recall_procedural(problem: str, k: int = 3) -> str:
    """检索过去做成的类似改动。没有就返回空串。

    用**更宽的分词**（2 字切片）而不是 `_tokens` 的 3 字切片。
    原因：3 字切片的严格度是为 `drifted()` 服务的——那里误判"跑偏"会让模型
    白跑一轮，代价高。而这里是**给建议**，多给一条无关经验的代价只是多几十个
    token，漏掉一条有用经验的代价是重新设计一遍。两个场景的最优阈值不同，
    所以分成两套，不要为了"统一"把召回率压死。
    """
    f = MEMORY / "procedural.jsonl"
    if not f.exists():
        return ""
    want = _tokens_loose(problem)
    if not want:
        return ""
    scored = []
    try:
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except Exception:  # noqa: BLE001  # noqa: swallow（经验库里的坏行跳过，其余照样参与打分）
                continue
            have = _tokens_loose((r.get("problem") or "") + " " + (r.get("action") or ""))
            overlap = len(want & have)
            if overlap >= 2:
                scored.append((overlap, r))
    except Exception:  # noqa: BLE001
        return ""
    if not scored:
        return ""
    scored.sort(key=lambda x: -x[0])
    out = ["## 过去做成的类似改动（照这个思路，不要重新设计）"]
    for _, r in scored[:k]:
        out.append(f"- 问题：{(r.get('problem') or '')[:90]}")
        out.append(f"  做法：{(r.get('action') or '')[:160]}")
        vc = r.get("verify_commands") or []
        if vc:
            out.append(f"  当时用它验证：{str(vc[0])[:100]}")
    return "\n".join(out) + "\n"


# 一个测试文件里至少要几条"能失败的断言"。3 条是实测出来的下限：
# 1 条断言等于只测了一个分支，2 条常常是同一件事写两遍。
MIN_ASSERTS = 3


def count_asserts(src: str) -> int:
    """数一个 Python 测试里有多少个"**能让它失败**"的构造。

    为什么需要：`python3 tests/x.py` 的退出码只反映"有没有抛异常"。一个
    只有 `print()` 的文件永远返回 0——它能通过任何"跑一下这个文件"的验证，
    却什么都没证明。实测 2026-11-02 06:47：落地了一个 `test-gen-hops_of.py`，
    内容是「调用一次、打印结果」，零断言，而验收命令正是 `python3 它`，
    于是 rc=0、"验证通过"。

    数的四类（仓库里实际用到的写法都在内）：
      · `assert x`                     —— 最直接
      · `raise ...`                    —— 显式失败
      · `sys.exit(n)` / `exit(n)`      —— 手写退出码（仓库惯例）
      · 调 `check(...)` / `expect(...)`——仓库测试的通用断言助手

    用 AST 数，不数文本：注释里写个 `assert` 不该算。
    """
    import ast as _ast
    try:
        tree = _ast.parse(src)
    except SyntaxError:
        return 0
    n = 0
    for node in _ast.walk(tree):
        if isinstance(node, (_ast.Assert, _ast.Raise)):
            n += 1
            continue
        if not isinstance(node, _ast.Call):
            continue
        f = node.func
        name = getattr(f, "attr", None) or getattr(f, "id", None) or ""
        if name in ("check", "expect", "require", "fail"):
            n += 1
        elif name in ("exit", "_exit"):
            n += 1
    return n


def verify_artifacts(proposal: dict, aid: str) -> tuple[bool, list[str]]:
    """确定性检查：语法/格式/类型。过不了就不许集成。

    为什么不能只靠模型审计：实测过一份"关键词齐全但内容全错"的产物拿到
    pass 1.0。模型审计适合判断"意思对不对"，不适合证明"能不能跑"。
    语法和格式这类事必须用编译器/解析器，不能用模型。
    """
    probs: list[str] = []
    art = ATTEMPTS / aid / "artifact"
    for t in proposal.get("targets") or []:
        name = t.get("artifact") or ""
        dest = t.get("dest") or ""
        src = art / name
        if not src.is_file():
            probs.append(f"{name}: 产物不存在")
            continue
        if src.is_symlink():
            probs.append(f"{name}: 产物是符号链接，拒绝")
            continue
        try:
            head = src.read_bytes()[:4096]
            if b"\x00" in head:
                probs.append(f"{name}: 疑似二进制文件，拒绝")
                continue
        except Exception:  # noqa: BLE001
            probs.append(f"{name}: 读不出来")
            continue

        ext = src.suffix.lower()
        try:
            if ext == ".py":
                r = PEXEC.run([sys.executable, "-m", "py_compile", str(src)],
                                   capture_output=True, text=True, timeout=30)
                if r.returncode != 0:
                    probs.append(f"{name}: Python 语法错误 → {(r.stderr or '')[:120]}")
                elif dest.replace("\\", "/").startswith("tests/") or "/tests/" in dest:
                    # **测试文件必须真能失败。**
                    # 语法过了不代表它是测试：只有 print 的文件永远返回 0，
                    # 能通过任何"跑一下这个文件"的验证，却什么都没证明。
                    # 实测 2026-11-02 06:47 落地过一份零断言的 test-gen-*.py。
                    _n = count_asserts(src.read_text(encoding="utf-8", errors="replace"))
                    if _n < MIN_ASSERTS:
                        probs.append(
                            f"{name}: 测试里只有 {_n} 处断言（至少要 {MIN_ASSERTS} 处）。"
                            f"`python3 它` 只反映有没有抛异常——只有 print 的文件永远返回 0，"
                            f"什么都没证明。用 assert / sys.exit(1) / check(...) 写真实断言。")
            elif ext == ".sh":
                r = PEXEC.run(["bash", "-n", str(src)],
                                   capture_output=True, text=True, timeout=30)
                if r.returncode != 0:
                    probs.append(f"{name}: Shell 语法错误 → {(r.stderr or '')[:120]}")
            elif ext == ".json":
                json.loads(src.read_text(encoding="utf-8"))
            elif ext in (".yaml", ".yml"):
                import yaml as _yaml
                _yaml.safe_load(src.read_text(encoding="utf-8"))
            elif ext in (".md", ".txt"):
                if src.stat().st_size == 0:
                    probs.append(f"{name}: 空文件")
            else:
                probs.append(f"{name}: 未预期的文件类型 {ext}，拒绝自动集成")
        except Exception as exc:  # noqa: BLE001
            probs.append(f"{name}: 解析失败 → {type(exc).__name__}: {str(exc)[:100]}")

        # 路径安全检查：解析后的真实路径必须在白名单里（防 ../ 穿越）
        try:
            target = resolve_dest(dest)
            if target is None:
                probs.append(f"{dest}: 目标路径不在允许范围（可能路径穿越或未授权）")
            elif dest.startswith("~/"):
                if not str(target.resolve()).startswith(str(HERMES.resolve())):
                    probs.append(f"{dest}: 绝对目标越界")
            else:
                base = target.resolve()
                if not any(str(base).startswith(str((STACK / p).resolve()))
                           for p in cfg()["allowed_paths"]):
                    probs.append(f"{dest}: 解析后路径不在白名单（可能路径穿越）")
        except Exception:  # noqa: BLE001
            probs.append(f"{dest}: 路径解析失败")

    return (not probs), probs


def resolve_dest(dest: str) -> Path | None:
    """把 target.dest 解析成真实路径。

    要容忍模型写路径的三种习惯（都实测出现过）：
      docs/X.md                       ← 正常
      agent-stack/docs/X.md           ← 多了仓库目录名
      ~/agent-stack/docs/X.md         ← 带了 home 和仓库名

    后两种如果不归一化，会被路径校验判成「越界」→ C 类拒绝，
    明明是一次合法的文档改动却落不了地。
    """
    d = (dest or "").strip()
    if not d:
        return None

    repo = "agent-stack"

    # 仓库内路径的各种写法 → 一律归成仓库相对
    for pre in (f"~/{repo}/", f"{HOME}/{repo}/", str(STACK) + "/", f"{repo}/"):
        if d.startswith(pre):
            d = d[len(pre):]
            break

    if d.startswith("~/"):
        allowed = cfg().get("allowed_absolute") or []
        if d not in allowed:
            return None
        return Path(str(d).replace("~", str(HOME), 1))

    if d.startswith("/"):
        return Path(d) if str(d).startswith(str(STACK) + "/") else None

    # 防 ../ 穿越：解析后必须仍在仓库内
    cand = (STACK / d).resolve()
    try:
        cand.relative_to(STACK.resolve())
    except ValueError:
        return None
    return STACK / d


def rel_dest(dest: str) -> str:
    """仓库相对路径字符串（供风险分级匹配前缀）。

    分级用的是 `docs/`、`scripts/` 这种前缀，而模型可能写成
    `agent-stack/docs/X.md`。不归一化的话，一次合法文档改动会被判成 C 类拒绝——
    实测发生过一次，产物合格却落不了地。
    """
    target = resolve_dest(dest)
    if target is None:
        return ""
    try:
        return target.resolve().relative_to(STACK.resolve()).as_posix()
    except ValueError:
        raw = str(dest).replace("\\", "/")
        return raw if raw.startswith("~/") else ""


def target_kinds(proposal: dict) -> list[str]:
    """每个目标是新建还是覆盖。

    审计必须知道这件事：事实基线是改动**前**的快照，新建文件当然不在里面。
    上一版没区分，导致审计把"基线里没有这个文件"当成缺陷，
    于是**任何新建文件的任务都被 reject**——19 轮集成率 0% 就是这个原因。
    """
    out = []
    for t in proposal.get("targets") or []:
        dest = str(t.get("dest") or "")
        target = resolve_dest(dest)
        exists = bool(target and target.exists())
        out.append(f"- {dest}：{'已存在（将被覆盖）' if exists else '**新建文件**'}")
    return out


_FILE_SUFFIXES = (".py", ".md", ".sh", ".json", ".yaml", ".yml", ".toml",
                  ".cfg", ".ini", ".txt", ".html", ".js", ".ts", ".css")


def looks_like_file(s: str) -> bool:
    """这个字符串像不像一个**文件**路径（而不是目录名 / 仓库名 / 空串）。"""
    t = str(s or "").strip().rstrip("/")
    if not t or t.endswith("/"):
        return False
    name = Path(t).name
    if name in ("", ".", "..") or name == STACK.name:
        return False
    return name.lower().endswith(_FILE_SUFFIXES) or "." in name


def normalize_targets(prop: dict) -> list[str]:
    """把 targets 的 `dest` 修成"仓库内相对文件路径"。返回改过的地方。

    为什么必须修：`classify_risk()` 只看 `dest`，而提案模型经常把两个字段
    弄反。实测 2026-11-02 05:02：
        dest="agent-stack"   artifact="tests/test-gen-kind_of.py"
    那一轮实现 rc=0、审计 pass conf=0.95、测试真的写出来了，
    最后死在「C 类：目标不在任何白名单」——因为 `agent-stack` 不在任何
    白名单前缀里。**一个字符串写错，6 分钟和 4 万 token 全白费。**

    两种实测出现过的错法：
      ① dest 是仓库目录名（或为空），完整路径在 artifact 里；
      ② dest 只有文件名，artifact 才是带目录的完整路径。
    """
    fixes: list[str] = []
    for t in prop.get("targets") or []:
        dest = str(t.get("dest") or "").strip()
        art = str(t.get("artifact") or "").strip()
        if not art:
            continue
        if not dest or dest.rstrip("/") == STACK.name or not looks_like_file(dest):
            # ① 只在 artifact 确实像文件路径时才顶替，否则别乱改
            if looks_like_file(art):
                t["dest"] = art
                fixes.append(f"dest={dest or '（空）'} → {art}")
                continue
        if "/" in art and "/" not in dest:
            # ② artifact 带目录而 dest 只有文件名：artifact 才是真路径
            t["dest"] = art
            fixes.append(f"dest={dest} → {art}（artifact 才是完整路径）")
    return fixes


def classify_risk(proposal: dict) -> str:
    """A=auto 直接落地 / B=guarded 先检查点再落地 / C=defer 拒绝。

    分级依据是"改坏了能不能自己恢复"，不是"要不要问人"。
    docs/skills 改错只是文字问题；scripts/hooks/systemd 改错会执行，
    所以要先有检查点，落地后跑确定性检查，失败自动回滚。
    """
    rp = cfg().get("risk_policy") or {}
    auto = rp.get("auto") or []
    guarded = rp.get("guarded") or []
    raw = [str(t.get("dest") or "") for t in (proposal.get("targets") or [])]
    if not raw:
        return "defer"
    worst = "auto"
    abs_allowed = cfg().get("allowed_absolute") or []
    for d0 in raw:
        # 绝对目标（~/.hermes/...）单独处理；仓库内的先归一成相对路径
        d = d0 if d0.startswith("~/") else rel_dest(d0)
        if not d:
            return "defer"
        if d.startswith("~/"):
            # 绝对目标一律按 guarded 处理：它不在 git 里，只能靠检查点恢复
            if d in abs_allowed:
                worst = "guarded"
                continue
            return "defer"
        if any(d.startswith(p) for p in guarded):
            worst = "guarded"
        elif any(d.startswith(p) for p in auto):
            continue
        else:
            return "defer"      # 不在任何白名单里 → 拒绝
    return worst


def make_checkpoint(label: str) -> str:
    """落地前建检查点。失败不影响落地（但会记录）。"""
    try:
        r = PEXEC.run([sys.executable, str(STACK / "scripts" / "checkpoint.py"),
                            "create", "--label", label],
                           capture_output=True, text=True, timeout=120)
        for line in (r.stdout or "").splitlines():
            if "检查点" in line and "✓" in line:
                parts = line.split("检查点")[1].strip().split("：")
                cid = parts[0].strip()
                # 顺手清旧的：每次 guarded 落地都建一个检查点，
                # 不清的话一个月就是几百个目录
                keep = int((cfg().get("risk_policy") or {}).get("checkpoint_keep", 20))
                PEXEC.run([sys.executable, str(STACK / "scripts" / "checkpoint.py"),
                                "prune", "--keep", str(keep)],
                               capture_output=True, timeout=60)
                return cid
    except Exception as exc:  # noqa: BLE001
        print(f"            ! 检查点失败：{exc}")
    return ""


def _drop_new_files(applied: list[str]) -> list[str]:
    """删掉这次落地**新建**的文件。

    为什么需要：检查点是「改动前的备份」（tar），它只能把**原有**文件恢复
    原样；这次新加的文件不在备份里，restore 之后它还留在工作区，
    `git checkout --` 也管不到未跟踪文件。

    实测（2026-10-31 01:56）：一次集成验证没过、检查点回滚"成功"，
    但 `scripts/distill_skill.py` 一直留在仓库里。后果不只是脏：
    下一次集成发现 `dst.exists() and 内容相同`，会判成"什么都没改"，
    于是这次尝试既不落地也不报错——**静默失败**。

    只删 applied 里列出的、且 git 里不存在的路径。已有文件绝不碰。
    """
    gone: list[str] = []
    for p in applied:
        if not p or p.startswith("~") or Path(p).is_absolute():
            continue                     # 仓库外的路径不在这里删
        f = STACK / p
        if not f.is_file():
            continue
        r = _gitrun(["ls-files", "--error-unmatch", p], cwd=STACK)
        if r.returncode == 0:
            continue                     # 本来就在 git 里 → 不是这次新建的
        try:
            f.unlink()
            gone.append(p)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（删不掉就留着，别炸）
            print(f"            ! 删除新建文件失败 {p}：{exc}")
    return gone


def rollback(cp_id: str, applied: list[str]) -> str:
    """落地失败时回滚。优先用检查点；没有检查点就用 git。"""
    if cp_id:
        try:
            r = PEXEC.run([sys.executable, str(STACK / "scripts" / "checkpoint.py"),
                                "restore", cp_id],
                               capture_output=True, text=True, timeout=180)
            if r.returncode == 0:
                gone = _drop_new_files(applied)
                return (f"已从检查点 {cp_id} 回滚"
                        + (f"，并删掉新建的 {', '.join(gone)}" if gone else ""))
        except Exception as exc:  # noqa: BLE001
            print(f"            ! 检查点回滚失败：{exc}")
    _gitrun(["checkout", "--", *applied], cwd=STACK)
    gone = _drop_new_files(applied)
    return ("已用 git checkout 回滚"
            + (f"，并删掉新建的 {', '.join(gone)}" if gone else ""))


def post_apply_check(applied: list[str]) -> tuple[bool, str]:
    """落地后的冒烟检查：改了什么就查什么。

    改到 ~/.hermes 下的配置必须跑一次真实 hermes —— YAML 能解析不代表
    Hermes 能用它启动。这一步会花一次模型调用，但改配置本来就该付这个代价。
    """
    if any(a.startswith("~/") for a in applied) and cfg().get("smoke_hermes", True):
        try:
            r = PEXEC.run([str(HOME / ".local" / "bin" / "hermes"), "-z", "只回复：ok"],
                               capture_output=True, text=True, timeout=180)
            if r.returncode != 0 or "ok" not in ((r.stdout or "") + (r.stderr or "")).lower():
                return False, f"hermes 冒烟失败 rc={r.returncode}：{((r.stderr or r.stdout or '')[:120])}"
        except Exception as exc:  # noqa: BLE001
            return False, f"hermes 冒烟异常：{type(exc).__name__}: {exc}"
    if any(a.startswith("systemd/") for a in applied):
        r = PEXEC.run(["systemctl", "--user", "daemon-reload"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            return False, f"systemd daemon-reload 失败：{(r.stderr or '')[:100]}"
    if any(a.endswith("bin/agent-stack") or a == "bin/agent-stack" for a in applied):
        r = PEXEC.run([str(STACK / "bin" / "agent-stack"), "--help"],
                           capture_output=True, text=True, timeout=30)
        if r.returncode not in (0, 1):
            return False, f"agent-stack --help 失败 rc={r.returncode}"
    return True, ""


ACTION_EXEC = STACK / "scripts" / "action-exec.py"


def execute_system(proposal: dict, aid: str) -> dict:
    """执行系统级动作：检查点 → 命令 → 验证 → 必要时回滚。

    和代码改动的区别：代码改动的"验证"是模型审计 + 语法检查；
    系统动作的验证是**命令本身的退出码**，比模型判断可靠得多。
    所以这里不需要审计，需要的是白名单 + 检查点 + 验证 + 回滚。
    """
    plan = {
        "commands": proposal.get("commands") or [],
        "verify_commands": proposal.get("verify_commands") or [],
        "rollback_commands": proposal.get("rollback_commands") or [],
        # 数值断言：`verify_commands` 只能看退出码，而 `docker inspect` 无论
        # 内存上限是多少都返回 0——"内存应等于 512MiB"这类验收项以前没法验。
        "asserts": proposal.get("asserts") or [],
    }
    d = ATTEMPTS / aid
    d.mkdir(parents=True, exist_ok=True)
    pf = d / "plan.json"
    write_json(pf, plan)

    # 先 dry-run 校验白名单，再动真的
    try:
        pre = PEXEC.run([sys.executable, str(ACTION_EXEC), str(pf), "--dry-run"],
                             capture_output=True, text=True, timeout=60)
        pre_d = json.loads(pre.stdout or "{}")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"白名单校验失败：{exc}"}
    if not pre_d.get("ok"):
        return {"ok": False, "reason": pre_d.get("reason") or "白名单拒绝",
                "rejected": pre_d.get("rejected")}

    cp_id = make_checkpoint(f"before system action {aid}")
    print(f"            checkpoint={cp_id or '无'}")

    try:
        r = PEXEC.run([sys.executable, str(ACTION_EXEC), str(pf)],
                           capture_output=True, text=True, timeout=900)
        res = json.loads(r.stdout or "{}")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"执行器异常：{exc}", "checkpoint": cp_id}

    (d / "action-result.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    res["checkpoint"] = cp_id
    return res


def target_modified(rel: str) -> bool:
    """这个仓库相对路径是否**被改过**（比内容，不比 mtime）。

    为什么不用 `git status --porcelain` 判整仓：那是把"仓库里任何一处未提交"
    当成"这次改动不安全"。实测代价很实在——并行会话留下 10 个未提交文件，
    自主循环就再也落不了地；更荒唐的是 `scripts/conductor.py` 的 blob 和索引
    完全一致（纯 stat 变化）也会让整仓判脏，`git status` 一直报 M。
    于是一个与本次改动无关的文件，能把整条落地路径无限期堵死。

    改成逐目标比内容：`git diff HEAD --quiet -- <path>` 内容相同返回 0，
    stat 变化不会误报；未跟踪的新文件也返回 0（新建是允许的）。
    只拒绝一种情况：**这次要写的文件本身有未提交改动**——那才会覆盖别人的工作。
    """
    try:
        r = _gitrun(["diff", "HEAD", "--quiet", "--", rel],
                    cwd=STACK, timeout=10)
        return r.returncode == 1      # 1 = 有差异；0 = 相同；其它 = 出错
    except Exception:  # noqa: BLE001  # 判不了就不拦（回归门控仍在）
        return False


def integrate(aid: str, verdict: dict, proposal: dict) -> dict:
    """按风险分级落地。A 直接落，B 先检查点再落、失败自动回滚，C 拒绝。

    分级的目的不是"多一道审批"，而是决定**验证强度和恢复方式**。
    """
    c = cfg()
    st = load_state()
    today = date.today().isoformat()

    cap = int(c["max_integrations_per_day"] or 0)
    used = sum(1 for x in st.get("integrated", []) if x.get("date") == today)
    # cap=0 是**不限量**。原来直接写 `used >= cap`，那么把上限调成 0（本意是"关掉"）
    # 会变成 `0 >= 0` 恒真——一条集成都落不了地，而且日志只说"达上限"，
    # 看起来像额度问题，实际是自己把自己锁死了。
    if cap and used >= cap:
        return {"applied": False, "why": f"今日已集成 {used} 次，达上限 {cap}"}

    if verdict.get("verdict") != "pass":
        # **把真实原因写出来，不要只写一个词。**
        # 实测 2026-11-02 02:54：日志是「[integrate] 未落地：审计未通过：error」，
        # 而真实原因是「实现者没有产出任何文件」——这是实现失败，不是审计驳回。
        # 两者处置完全不同：前者该换模型/换思路，后者该改产物。
        # 只写 verdict 的单词，等于让人去翻 verdict.json 才能知道发生了什么。
        _why = next((str(x) for x in (verdict.get("reasons") or []) if x), "")
        _tag = str(verdict.get("verdict") or "?")
        return {"applied": False,
                "why": f"未落地（{_tag}）：{_why}" if _why else f"未落地（{_tag}）"}
    conflicts = verdict.get("fact_conflicts") or []
    if conflicts:
        return {"applied": False, "why": f"存在事实冲突：{str(conflicts[0])[:80]}"}
    if proposal.get("kind") != "code":
        return {"applied": False, "why": "方案要求人工处理（kind=manual）"}

    fh = frozen_hit(proposal.get("targets") or [])
    if fh:
        return {"applied": False,
                "why": f"目标触碰冻结区：{', '.join(fh[:3])}（不自动落地）"}

    risk = classify_risk(proposal)
    if risk == "defer":
        return {"applied": False, "why": "C 类：目标不在任何白名单，拒绝自动落地"}

    # 确定性检查必须在动文件之前
    ok, probs = verify_artifacts(proposal, aid)
    if not ok:
        return {"applied": False, "why": f"确定性检查未通过：{probs[0][:80]}"}

    # 系统管理者：**落地前的全局影响审查**。
    # 审计判"产物对不对"，冻结区判"能不能自动改"，管理者判"放进整个系统
    # 会不会碰到别人的接口/topic/服务路径"——三个问题互不替代。
    # 只有结构触发才起会话（ops/manager.triggers）；调用异常一律 fail-closed。
    try:
        _mv = MGR_IO.review_proposal(aid, {**proposal, "risk": risk},
                                     verdict, log_fn=print)
    except Exception as exc:  # noqa: BLE001
        _mv = {"verdict": "block",
               "reasons": [f"管理者调用异常（fail-closed）："
                           f"{type(exc).__name__}: {exc}"]}
    if str(_mv.get("verdict") or "") != "approve":
        _rs = [str(x) for x in (_mv.get("reasons") or []) if x]
        _ch = [str(x) for x in (_mv.get("required_changes") or []) if x]
        return {"applied": False,
                "why": (f"管理者{_mv.get('verdict')}："
                        f"{(_rs or _ch or ['?'])[0]}"),
                "manager": _mv}

    # 只看**这次要写的文件**有没有未提交改动，不看整仓。
    # 整仓判脏会让任何无关文件（并行会话、遗留 stat 变化）把落地无限期堵死。
    dests = [d for d in (rel_dest(t.get("dest") or "")
                         for t in (proposal.get("targets") or [])) if d]
    dirty = [d for d in dests if target_modified(d)]
    if dirty:
        return {"applied": False,
                "why": f"目标文件有未提交改动，跳过：{', '.join(dirty[:3])}"}

    # B 类：先建检查点（独立于 life.py，坏了也能恢复）
    cp_id = ""
    if risk == "guarded":
        cp_id = make_checkpoint(f"before {aid}")
        if cp_id:
            print(f"            checkpoint={cp_id}")

    # **改动前先取一次金丝雀快照**，作为"这次改动有没有弄坏东西"的对照。
    #
    # 必须在这里（apply 之前），而不是拿三天前存的基线：门控要回答的是
    # "这次改动前后有没有差别"。拿旧基线比，等于把期间任何一次抖动都算到
    # 这次改动头上——实测 2026-11-02 06:17：一次 pass 0.95 的改动被一条本来
    # 就时好时坏的 `invariants` 挡住回滚，同一个文件放回去 8/8 全过。
    pre_canary: dict = {}
    if any(str(a).startswith(CODE_PATHS) for a in [t.get("dest") or ""
                                                   for t in proposal.get("targets") or []]):
        pre_canary = canary_snapshot()
        if pre_canary:
            _bad0 = [k for k, v in pre_canary.items() if not v]
            print(f"            pre-canary {len(pre_canary) - len(_bad0)}/{len(pre_canary)} 通过"
                  + (f"（改动前就不稳：{'、'.join(_bad0[:3])}）" if _bad0 else ""))

    src_dir = ATTEMPTS / aid / "artifact"
    applied: list[str] = []
    unchanged: list[str] = []
    for t in proposal.get("targets") or []:
        name, dest = t.get("artifact") or "", t.get("dest") or ""
        if not name or not dest:
            continue
        src = src_dir / name
        if not src.is_file():
            why = rollback(cp_id, applied) if applied else "未落地任何文件"
            return {"applied": False, "why": f"产物缺失：{name}（{why}）"}
        dst = resolve_dest(dest)
        if dst is None:
            why = rollback(cp_id, applied) if applied else "未落地任何文件"
            return {"applied": False, "why": f"目标路径非法：{dest}（{why}）"}
        # 内容完全相同就不算集成。否则「什么都没改」也会被记成一次成功，
        # 集成率会虚高，而且会往 git 里塞空提交。
        try:
            if dst.exists() and dst.read_bytes() == src.read_bytes():
                unchanged.append(dest)
                continue
        except Exception:  # noqa: BLE001  # noqa: swallow（比不出字节就不判"内容相同"，继续走集成——判错会漏掉一次真实集成）
            pass
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        # 记归一化后的仓库相对路径：原始 dest 可能是 agent-stack/docs/X.md，
        # 拿它去做 git checkout 回滚会失败（路径不存在）。
        applied.append(rel_dest(dest) or dest)

    if not applied:
        if unchanged:
            return {"applied": False,
                    "why": f"产物与现有文件完全相同，无需落地：{', '.join(unchanged)}"}
        return {"applied": False, "why": "没有可落地的产物"}

    # ── 外部可验证信号 1：提案自己声明的验证命令 ──────────────
    # 这是把"验收标准"从散文变成可执行断言的落点。原来 acceptance 只是一段
    # 文字，交给模型判断；现在要求提案给出能跑的命令，退出码 0 才算过。
    v_ok, v_details = run_checks(proposal.get("verify_commands") or [])
    if not v_ok:
        why = rollback(cp_id, applied)
        return {"applied": False, "why": f"验证命令未通过（{why}）",
                "checks": v_details}

    # ── 外部可验证信号 2：回归基线（held-out gate）────────────
    g_ok, g_why = regression_gate(applied, pre_canary)
    if not g_ok:
        why = rollback(cp_id, applied)
        return {"applied": False, "why": f"回归门控未通过：{g_why}（{why}）"}

    # 落地后冒烟检查；不过就回滚
    smoke_ok, smoke_why = post_apply_check(applied)
    if not smoke_ok:
        why = rollback(cp_id, applied)
        return {"applied": False, "why": f"冒烟检查失败：{smoke_why}（{why}）"}

    msg = (f"life: {proposal.get('problem', '')[:60]}\n\n"
           f"风险={risk} 审计={verdict.get('verdict')} (conf {verdict.get('confidence')})\n"
           f"检查点={cp_id or '无'}\n来源尝试={aid}")

    # ── 产物先落独立分支，审批全过再合并进主线 ─────────────────
    #
    # 为什么不直接 commit 到当前分支：自主线和用户任务线该守同一套规矩——
    # 改动在一个隔离分支上成型，确定性检查 / 验证命令 / 回归门控 / 冒烟 /
    # 跨家族盲审全部跑完，最后才 merge 回主线。直接 commit 意味着任何一次
    # 误判都当场污染主线，而回滚只能靠人肉 git reset，且事后看不出哪几行
    # 是自主改的。
    #
    # 一次尝试一个分支（life/<attempt>）：历史可追溯、可单独 revert。
    # merge 用 --no-ff 保留边界，自主改动在 git log 里永远是独立的一笔。
    base = _git_out(["rev-parse", "--abbrev-ref", "HEAD"]) or "main"
    branch = f"life/{aid}"

    r = _gitrun(["checkout", "-q", "-b", branch], cwd=STACK)
    if r.returncode != 0:
        why = rollback(cp_id, applied)
        return {"applied": False,
                "why": f"建分支失败：{(r.stderr or '')[:100]}（{why}）"}

    # **只暂存这一轮真正落地的文件，不要 `git add -A`。**
    #
    # 原来这里是 `add -A`：把整个工作区里所有未提交的改动（人正在改的、
    # 别的 agent 在飞的、调试用的临时文件）一起卷进 `life/<aid>` 分支并
    # merge 到主线。后果有两层：
    #   1. 自主提交里混进别人的工作，事后分不清哪几行是自主改的——
    #      而这段代码的注释恰恰声称"自主改动在 git log 里永远是独立的一笔"；
    #   2. 一旦后续检查失败走 rollback，`git checkout --` 会把这些卷进来的
    #      未提交改动**一起丢掉**。
    # `applied` 里可能混着 `~/...` 这种仓库外的绝对目标，git 会直接报错，
    # 所以先筛成仓库内相对路径；筛完为空（只改了仓库外文件）就用 --allow-empty
    # 留下一个诚实的空提交，而不是把别人的改动拉进来凑数。
    repo_paths = [str(a) for a in applied
                  if a and not str(a).startswith(("~", "/"))]
    _gitrun(["add", "-A", "--", *repo_paths], cwd=STACK)
    r = _gitrun(
        ["-c", "user.name=life", "-c", "user.email=life@local",
         "commit", "-q"] + (["--allow-empty"] if not repo_paths else []) +
        ["-m", msg], cwd=STACK)
    if r.returncode != 0:
        # 先回主线再回滚：rollback 用的是 `git checkout --`，它作用于**当前分支**。
        # 留在 life 分支上会把文件恢复成「刚提交的内容」，等于没回滚。
        _gitrun(["checkout", "-q", base], cwd=STACK)
        why = rollback(cp_id, applied)
        _gitrun(["branch", "-D", branch], cwd=STACK)
        return {"applied": False, "why": f"git commit 失败：{(r.stderr or '')[:100]}（{why}）"}

    # 回主线合并。冲突说明主线在审批期间被动过——宁可拒绝，不自动解冲突：
    # 自动解冲突等于让模型替人决定两份改动的语义，这一步不该自动化。
    _gitrun(["checkout", "-q", base], cwd=STACK)
    r = _gitrun(
        ["-c", "user.name=life", "-c", "user.email=life@local",
         "merge", "--no-ff", "-q", "-m", f"merge: 自主改动 {branch}", branch],
        cwd=STACK)
    if r.returncode != 0:
        _gitrun(["merge", "--abort"], cwd=STACK)
        why = rollback(cp_id, applied)
        return {"applied": False,
                "why": f"合并失败（主线在审批期间变动）：{(r.stderr or '')[:100]}（{why}）"}

    head = _git_out(["rev-parse", "--short", "HEAD"])
    st.setdefault("integrated", []).append({
        "date": today, "attempt": aid, "files": applied, "commit": head,
        "at": now(), "risk": risk, "checkpoint": cp_id,
        "problem": proposal.get("problem", "")[:100],
    })
    st["last_integrated_at"] = now()
    save_state(st)

    # MUSE 的 Memorize 阶段：成功一次就沉淀一条过程记忆，
    # 下一轮 propose 会检索它，避免从零重新设计同一个问题。
    remember_success(proposal, applied, aid)
    record_baseline()

    return {"applied": True, "files": applied, "commit": head,
            "risk": risk, "checkpoint": cp_id}


def archive(aid: str, proposal: dict, verdict: dict, integ: dict,
            finding_id: str = "", finding_title: str = "") -> None:
    rec = {
        "attempt": aid,
        "ts": now(),
        # finding id 必须记下来，否则 `finding_recently_tried()` 永远匹配不到，
        # 按 id 退避就是一整段死代码——实测（2026-10-31）这里一直是空的。
        "finding": finding_id or proposal.get("finding") or "",
        # **发现的原标题，必须单独记**。`problem` 是提案模型改写过的文本，
        # 而退避和静音都是拿"发现的标题"去比对档案——两边用词一旦不同就
        # 永远匹配不上。实测（2026-11-02）：「实现阶段反复失败（不是提议模型的
        # 问题）」被改写成了「实现阶段反复失败，超时 900s，缺少产物」，
        # 于是这条发现每 9 分钟被重试一次、每次都判 manual，一天烧掉几十轮。
        "finding_title": finding_title,
        "problem": proposal.get("problem"),
        "kind": proposal.get("kind"),
        "risk": proposal.get("risk"),
        "verdict": verdict.get("verdict"),
        "infra": bool(verdict.get("infra")),
        "confidence": verdict.get("confidence"),
        "defects": verdict.get("defects") or [],
        "integrated": bool(integ.get("applied")),
        # 「交给人」不是「失败」。三种结局必须能分开，否则下游会误读：
        #   integrated=true    → 落地了
        #   needs_human=true   → 这件事本来就该人来（权限 / 冻结区 / 需决策）
        #   其余 integrated=false → 试过了没通过，这才是真失败
        #
        # 混在一起的后果（实测 2026-11-01）：manual 被 curiosity 的
        # _failure_seeds() 当成「这次改动没通过」，于是长出一个新种子
        # （id 带 attempt 时间戳 → seen 查不到 → 排序值恒为 0 → 永远排第一），
        # 每轮都去反思一个「需要 docker 权限」的问题，而它无解。
        # 表现是每 5 分钟空转一次，日志写着「没有新的、值得动手的问题」。
        "needs_human": bool(
            verdict.get("verdict") == "manual" or proposal.get("kind") == "manual"
        ),
        "why_not": integ.get("why"),
        "commit": integ.get("commit"),
    }
    # 给这次尝试打分（0..1）。没有分数，档案就只是流水账——
    # 无法回答"同类问题上次是怎么解决的""这类事成功率多少"。
    # manual/infra/error 一律 0 且不进排名：它们不是"做得差"，是不该做/没跑成。
    rec["score"] = FITNESS.score_of(
        rec.get("verdict"), bool(rec.get("integrated")),
        rec.get("confidence"), rounds=int(rec.get("rounds") or 1),
        kind=rec.get("kind") or "")
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    with (ARCHIVE / f"{date.today().isoformat()}.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    FITNESS.record(aid, rec.get("problem") or "", rec.get("kind") or "",
                   rec["score"], verdict=rec.get("verdict") or "",
                   integrated=bool(rec.get("integrated")),
                   rounds=int(rec.get("rounds") or 1),
                   path=LIFE / "fitness.jsonl")


def record_needs_human(aid: str, proposal: dict, reason: str) -> None:
    """把「这件事得人来」写进待办清单。

    为什么单独立一份：manual 的语义是"系统判断这件事不该自己做"，这个判断
    本身是对的。但判断完就把信息丢进 archive 了——人得翻归档才知道有什么
    在等自己。实测 2026-11-01：`agent-stack status` 完全看不出有 7 件事
    卡在人这边，而系统每轮都在"没有新的、值得动手的问题"。

    去重按 problem：同一个问题只留最新一条（重复提没意义），
    但保留 first_seen，能看出它等了多久。
    """
    NEEDS_HUMAN.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "at": now(),
        "attempt": aid,
        "problem": str(proposal.get("problem") or "")[:200],
        "reason": reason[:300],
        "needs": proposal.get("needs") or "",
        "frozen_hit": proposal.get("frozen_hit") or [],
    }
    old: list[dict] = []
    if NEEDS_HUMAN.is_file():
        for line in NEEDS_HUMAN.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                old.append(json.loads(line))
            except Exception:  # noqa: BLE001  # noqa: swallow（坏行跳过，不影响其余待办）
                continue
    key = rec["problem"]
    prev = next((x for x in old if str(x.get("problem") or "") == key), None)
    rec["first_seen"] = (prev or {}).get("first_seen") or rec["at"]
    merged = [x for x in old if str(x.get("problem") or "") != key]
    merged.append(rec)
    NEEDS_HUMAN.write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in merged) + "\n",
        encoding="utf-8")
    # 推到手机。**按 problem 去重 24 小时**：同一件事反复提没有意义，
    # 而"需要人"最怕的就是"提了但没人看见"。
    try:
        import notify as NOTIFY
        NOTIFY.send(f"🙋 需要你决定\n{rec['problem']}\n原因：{reason[:200]}",
                    event="needs-human:" + key, dedupe_h=24)
    except Exception:  # noqa: BLE001  # noqa: swallow（没配平台就只是不推）
        pass


def seen_problems(limit: int = 40) -> list[str]:
    """档案里出现过的问题，避免反复提同一个。"""
    out = []
    if not ARCHIVE.is_dir():
        return out
    for f in sorted(ARCHIVE.glob("*.jsonl"))[-7:]:
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                out.append(json.loads(line).get("problem") or "")
            except Exception:  # noqa: BLE001  # noqa: swallow（档案坏行跳过，其余问题照样列出来）
                pass
    return [x for x in out if x][-limit:]


# ── 主流程 ────────────────────────────────────────────────────
USER_ACTIVITY = STACK / "scripts" / "user-activity.py"


APT_REQUEST = "apt-request.txt"
_PKG_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]{1,60}$")


def read_apt_request(attempt_dir: Path) -> list[str]:
    """读实现者留下的 `apt-request.txt`（一行一个包名，# 开头是注释）。

    为什么用文件而不是让它直接 apt：沙箱里 `sudo` 被 `no_new_privs` 挡住
    （实测 `sudo: The "no new privileges" flag is set`），它物理上装不了系统包。
    硬给它 root 等于把沙箱拆了——而沙箱是"改坏了能回滚"的前提。
    所以改成**它申请、外层代劳**：沙箱里写文件是允许的，装包在外面走
    priv-exec（唯一特权入口，带 denylist 和回滚记录）。
    """
    p = Path(attempt_dir) / APT_REQUEST
    try:
        raw = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out: list[str] = []
    for line in raw.splitlines():
        t = line.split("#", 1)[0].strip()
        if not t or t in out:
            continue
        if not _PKG_RE.match(t):
            print(f"            ! 忽略非法包名：{t[:40]}")
            continue
        out.append(t)
    return out[:12]          # 一次最多 12 个，防跑飞


def apt_install(pkgs: list[str]) -> list[str]:
    """走 priv-exec 装包，返回**装成功**的那些。

    判定"成功"用 `dpkg -s <pkg>` 而不是 apt 的退出码：apt 装一个已装的包也返回 0，
    用它判"这次真的装上了"会把重试白白触发一遍。
    """
    ok: list[str] = []
    for pkg in pkgs:
        r = PEXEC.run(["sudo", "-n", "/usr/local/bin/priv-exec", "apt-install", pkg],
                      capture_output=True, text=True, timeout=600)
        tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()
        if r.returncode != 0:
            print(f"            ! apt 装 {pkg} 失败：{(tail[-1] if tail else '')[:110]}")
            continue
        chk = PEXEC.run(["dpkg", "-s", pkg], capture_output=True, text=True, timeout=30)
        if chk.returncode == 0:
            print(f"            + apt 已装 {pkg}")
            ok.append(pkg)
    return ok


def sandboxed_cmd(profile: str, prompt: str, model: str, workdir: Path) -> list[str]:
    """把实现者关进文件系统沙箱。

    为什么必须做：原来只是"在 prompt 里要求不要改目录外文件"——那限制的是
    agent 应该怎么操作，不是它**能够**操作什么。它有 terminal 工具，
    技术上可以改 config.yaml、删 state、改 systemd 单元。

    方案：bubblewrap 默认拒绝最小可见 + overlay（`wrap_overlay_session`）。
      tmpfs 根 + 系统必需 + 工具链闭包
                               没点名的宿主路径不存在（~/.ssh、其它项目）
      --overlay-src X --tmp-overlay X
                               ~/.hermes 和仓库"看起来可写"，但写入进临时层，
                               进程退出即消失——真实文件一个字节都不会变；
                               树内密钥分区与其它 profile 被遮掉
      --bind <attempt> <attempt>  只有这次尝试的目录（与 profile 会话库、
                               pydeps）是真的可写

    没装 bwrap / 沙箱被关 / overlay 不受支持时明确降级（日志警告 +
    obslog 事件），绝不静默回退全盘只读。
    """
    hermes = str(HOME / ".local" / "bin" / "hermes")
    inner = [hermes, "--profile", profile]
    # 工具集只有一个来源（与 propose/audit/explore 相同）。`implement_toolsets`
    # 保留为**显式覆盖**：某些 auto:* 辅助模型窗口装不下全量提示时，运维可以
    # 临时收窄；不写就跟随注册表，不再默认把实现者锁在 3 个 toolset 上。
    ts = (cfg().get("implement_toolsets") or "").strip()
    if not ts:
        ts = CAP.role_toolsets("implement")
    if ts:
        inner += ["-t", ts]
    inner += ["-z", prompt]
    if model:
        inner += ["-m", model]

    # **pip 的可写点**与实现者会话共用 `_pydeps_env` 一份（用户
    # 2026-11-02 追问"为什么 pip 还没有权限"——原来这条路径另写一份
    # bwrap 参数、漏了 pydeps；现在两条路径同一包装，不再各写一份）。
    pydeps, sandbox_env = _pydeps_env()
    writable_paths = tuple(
        p for p in (_profile_dir(profile), workdir, pydeps)
        if p is not None)
    # **cwd 必须是 `artifact/`，不是 attempt 目录。**提示词里写的是
    # "当前工作目录：<attempt>/artifact"，而这里原来 `--chdir` 到
    # attempt 目录——实测 2026-11-02 05:51 实现者按提示词建了
    # `tests/test-gen-gc.py`，实际落到 `<attempt>/tests/`，收集产物
    # 只看 `<attempt>/artifact/`，于是"活干完了被判没产出"。
    # 说法和实际必须一致，否则模型再听话也没用。
    cmd, note = SANDBOX.wrap_overlay_session(
        inner, wd=workdir / "artifact",
        overlay_paths=(HERMES, STACK),
        writable_paths=writable_paths,
        hide_paths=_session_hide(profile),
        env={**sandbox_env, **_provider_env()},
        enabled=bool(cfg().get("sandbox", True)),
        label="life-implementer")
    if "降级" in note or "未隔离" in note:
        print(f"            ! 实现者沙箱{note}（安装 bubblewrap 可启用隔离）")
    return cmd


def user_busy() -> tuple[bool, str]:
    """人在用吗？用的话后台任务必须让路——用户的额度优先。

    让路窗口来自限额面板 `user_busy_grace_s`。原来 user-activity.py 里硬写
    600 秒、面板那个滑块不接任何东西——是假旋钮，不是可调参数。
    """
    try:
        grace = int(cfg().get("user_busy_grace_s") or 600)
        r = PEXEC.run([sys.executable, str(USER_ACTIVITY), "why"],
                           capture_output=True, text=True, timeout=10,
                           env={**os.environ, "USER_ACTIVE_TTL": str(grace)})
        return r.returncode == 0, (r.stdout or "").strip()
    except Exception:  # noqa: BLE001
        return False, ""


def attempts_today(st: dict) -> int:
    """今天用了几次。

    支持 `budget_reset_at`：修掉根因之后，之前的失败尝试不该继续占额度
    （实测 12 次里 8 次是同一个 bug 造成的），但从这里开始重新计数，
    历史记录仍然保留在 attempts 里可查。
    """
    today = date.today().isoformat()
    reset = str(cfg().get("budget_reset_at") or "")
    n = 0
    for x in (st.get("attempts") or []):
        if x.get("date") != today:
            continue
        if reset and str(x.get("at") or "") < reset:
            continue
        n += 1
    return n


def last_impl_error_signature() -> str:
    """最近一次实现失败的报错首行——诊断要基于真实报错，不是猜测。"""
    dirs = sorted((p for p in ATTEMPTS.iterdir() if p.is_dir()),
                  key=lambda p: p.name, reverse=True)
    for d in dirs[:6]:
        f = d / "impl_output.txt"
        if not f.exists():
            continue
        try:
            txt = f.read_text(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001  # noqa: swallow（impl_output.txt 读不到就跳过这次尝试记录）
            continue
        if "rc=0" in txt.splitlines()[0] if txt else False:
            continue
        for line in txt.splitlines():
            low = line.strip().lower()
            if not low or low.startswith("rc=") or low.startswith("model="):
                continue
            return line.strip()[:160]
    return ""


def finding_recently_tried(fid: str, hours: int) -> bool:
    """按 finding id 退避。

    标题会随数字和措辞变化（"失败率 43%" → "错误率 56%" → "80% 导致…"），
    靠文本匹配一定漏；id 是稳定的，用它才靠得住。
    实测：一天 12 次额度里 8 次浪费在同一条误诊上，就是因为标题变了匹配不上。
    """
    if not fid or hours <= 0:
        return False
    cutoff = time.time() - hours * 3600
    for f in sorted(ARCHIVE.glob("*.jsonl"))[-5:]:
        try:
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                rec = json.loads(line)
                if (rec.get("finding") or "") != fid:
                    continue
                try:
                    when = datetime.strptime(rec.get("ts") or "", "%Y-%m-%d %H:%M:%S").timestamp()
                except Exception:  # noqa: BLE001
                    when = 0
                if when >= cutoff:
                    return True
        except Exception:  # noqa: BLE001  # noqa: swallow（归档文件读不动就跳过它，只是少一个"近期已做过"的证据）
            continue
    # 状态里的 attempts 也记了 finding（archive 可能被轮转掉）
    try:
        for x in (load_state().get("attempts") or [])[-60:]:
            if (x.get("finding") or "") != fid:
                continue
            try:
                when = datetime.strptime(x.get("at") or "", "%Y-%m-%d %H:%M:%S").timestamp()
            except Exception:  # noqa: BLE001
                when = 0
            if when >= cutoff:
                return True
    except Exception:  # noqa: BLE001  # noqa: swallow（状态里的 attempts 读不出就按"没做过"处理，代价是最多重做一次）
        pass
    return False


def recently_attempted(title: str, hours: int) -> bool:
    """同一个问题刚试过就不要再试。

    档案里已经记了结论（多半是 reject），重复跑一遍只是再烧一次额度。
    """
    if hours <= 0:
        return False
    cutoff = time.time() - hours * 3600
    # 去掉数字再比对：标题里常带会变的量（"失败率 43%" → "56%"），
    # 直接比对前缀会让同一个问题每轮都被当成新问题重试一遍。
    key = re.sub(r"\d+(\.\d+)?", "#", (title or ""))[:24]
    if not key:
        return False
    for f in sorted(ARCHIVE.glob("*.jsonl"))[-5:]:
        try:
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                rec = json.loads(line)
                if rec.get("infra"):
                    # 上游故障**不算"试过了"**。否则一次 429 就让这个问题
                    # 冷却 12 小时——而它根本没被真正审查过。
                    continue
                # **先比发现的原标题，再退回提案改写后的 problem。**
                # 只比 problem 时，系统自检类发现永远匹配不上（提案会改写用词），
                # 于是它们每轮都被当成"新问题"重试一遍——实测那条
                # 「实现阶段反复失败」被重试了 9 次，每次都判 manual。
                _hay = (str(rec.get("finding_title") or "") + "\n"
                        + str(rec.get("problem") or ""))
                if key not in re.sub(r"\d+(\.\d+)?", "#", _hay):
                    continue
                try:
                    when = datetime.strptime(rec.get("ts") or "",
                                             "%Y-%m-%d %H:%M:%S").timestamp()
                except Exception:  # noqa: BLE001
                    when = 0
                if when >= cutoff:
                    return True
        except Exception:  # noqa: BLE001  # noqa: swallow（坏行/坏时间戳的记录跳过，其余照样判近期是否做过）
            continue
    return False


def attempt_age(title: str, fid: str = "") -> float | None:
    """距上次**真的试过**这个问题多少秒；没试过返回 None。

    `recently_attempted()` / `finding_recently_tried()` 只回答"在不在退避窗口内"，
    回答不了"还剩多久"。而 conductor 的睡眠时长完全由这个值决定——
    只给布尔值，调用方就只能退回"睡满整个窗口"（实测代价：一个 5.9 小时前
    试过的候选明明 6 分钟后可重试，系统却睡满 6 小时）。

    口径与那两个函数一致：
      · `infra` 记录**不算试过**（上游 429 不是审查结论）
      · 标题按"数字归一"后比对（"失败率 43%" 与 "56%" 是同一个问题）
      · 同时看 archive 与 state.attempts（archive 会被轮转掉）
    """
    key = re.sub(r"\d+(\.\d+)?", "#", (title or ""))[:24]

    def _same(rec: dict) -> bool:
        if fid and (rec.get("finding") or "") == fid:
            return True
        _hay = str(rec.get("finding_title") or "") + "\n" + str(rec.get("problem") or "")
        return bool(key) and key in re.sub(r"\d+(\.\d+)?", "#", _hay)

    latest = 0.0
    for f in sorted(ARCHIVE.glob("*.jsonl"))[-5:]:
        try:
            body = f.read_text(encoding="utf-8", errors="replace")
        except OSError:  # noqa: swallow（读不到就跳过这一份）
            continue
        for line in body.splitlines():
            try:
                rec = json.loads(line)
            except Exception:  # noqa: BLE001  noqa: swallow（归档里坏掉的那行不算历史尝试，最坏是同一个提案没被认出「已经试过」）
                continue
            if rec.get("infra") or not _same(rec):
                continue
            try:
                when = datetime.strptime(rec.get("ts") or "",
                                         "%Y-%m-%d %H:%M:%S").timestamp()
            except Exception:  # noqa: BLE001  # noqa: swallow（时间格式坏就当 0）
                when = 0
            latest = max(latest, when)
    try:
        for x in (load_state().get("attempts") or [])[-60:]:
            if not _same(x):
                continue
            try:
                when = datetime.strptime(x.get("at") or "",
                                         "%Y-%m-%d %H:%M:%S").timestamp()
            except Exception:  # noqa: BLE001  # noqa: swallow（同上）
                when = 0
            latest = max(latest, when)
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到 state 就只用 archive）
        pass
    return (time.time() - latest) if latest else None


def prune(keep_attempts: int = 30, keep_findings: int = 50) -> None:
    """控制工作目录的增长。

    长期运行时唯一会无限长的是这两个目录：每轮一个 findings JSON、
    每次尝试一个 attempt 目录（含产物）。一天 24 轮，一个月就是 700+ 个文件。
    """
    for base, keep, pattern in (
        (ATTEMPTS, keep_attempts, "*"),
        (FINDINGS, keep_findings, "*.json"),
    ):
        try:
            items = sorted(
                [p for p in base.glob(pattern) if p.is_dir() or p.is_file()],
                key=lambda p: p.stat().st_mtime, reverse=True,
            )
            for old in items[keep:]:
                if old.is_dir():
                    shutil.rmtree(old, ignore_errors=True)
                else:
                    old.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001  # noqa: swallow（某个旧条目删不掉就跳过它，下一轮再清；清理失败不挡主流程）
            continue


def actions_whitelist() -> dict:
    """`config/actions.json` 里的动作表。读不到就返回空。

    抽成函数是为了让 `defer_reason()` 和 propose 的提示词组装共用**一份**解析：
    两处各写一遍 `json.loads` 会让"能力边界"有两个可能漂移的副本，
    `tests/test-layering.py` 对直接 JSON 读写也有只降不升的上限。
    """
    try:
        d = json.loads((STACK / "config" / "actions.json")
                       .read_text(encoding="utf-8"))
        return d.get("actions") or {}
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到就当作没有能力）
        return {}


def defer_reason(finding: dict) -> str:
    """这个发现该不该直接交给人（不进入模型流程）。返回空串表示可以做。

    判据只有一处：`config/actions.json`。needs 能映射到白名单里的动作，
    就放行进 propose → action-exec（白名单校验 + 检查点 + 验证 + 失败回滚）；
    映射不到才判 manual。

    为什么不再用一张手写的 `MANUAL_NEEDS` 集合：那张集合和真实白名单
    **从来没有人对过账**。实测 `docker-resize` 被判 manual 两个月，
    而 sudoers / priv-exec / actions.json 三层里早就有 `docker update --memory`。
    手写的边界一定会和机器可读的边界漂移，所以只信后者。
    """
    need = str((finding or {}).get("needs") or "")
    if not need:
        return ""
    if need in MANUAL_NEEDS:
        return (f"需要 {need} 级权限——内核/网络层的改动不在任何白名单的覆盖范围内，"
                f"也不该由自主循环做（一次误操作整机失联，且没有可回滚的检查点）。"
                f"交给人。")
    acts = actions_whitelist()
    act = _NEED_ACTIONS.get(need)
    if act and act in acts:
        return ""                       # 白名单里有对应动作 → 走正常流程
    have = "、".join(sorted(acts)[:12]) or "（白名单读不到）"
    if act:
        return (f"需要 {need} 级权限，但 `{act}` 不在 `config/actions.json` 里"
                f"（现有动作：{have}）。把它登记进白名单后即可自主执行；"
                f"现在交给人，不烧一轮实现+审计。")
    return (f"需要 {need} 级权限，`config/actions.json` 里没有对应动作类别"
            f"（现有动作：{have}）。直接交给人，不烧一轮实现+审计。")


def run_curiosity(seed_id: str = "", dry_run: bool = False) -> dict:
    """跑一次好奇：1 次搜索（可选）+ 1 次模型调用。

    产出两份东西，都不改代码：
      ~/life/knowledge/<date>-<slug>.md   调研（带来源）
      ~/life/hypotheses.jsonl             一条可验证假设

    为什么不直接落地改动：好奇的命中率天然低于修 bug。强制"每次好奇都要
    有改动"，它就会为了交差而编造改动——那比不探索更糟。先记录认识，
    由后续 capability / meta 决定要不要真做。
    """
    import curiosity as CUR

    c = cfg()
    seed = None
    if seed_id:
        seed = next((s for s in CUR.seeds() if s["id"] == seed_id), None)
    print(f"[curiosity] 种子：{(seed or {}).get('id') or '（自动挑最久没碰的）'}")

    def _chat(prompt: str, timeout: int = 180, max_tokens: int = 1100) -> str:
        return chat(c["proposer_model"], prompt, timeout,
                    "只输出 JSON 对象，不要任何其他内容。", max_tokens=max_tokens)

    if dry_run:
        print("[curiosity] dry-run：不实际调用")
        return {"stage": "curiosity", "ok": True, "dry_run": True}

    r = CUR.explore(_chat, seed)
    if not r:
        # **这不是失败**。三种情况：没有种子、模型暂时不可用、最近 7 天
        # 已经查过同类（新颖性闸门）。把它当失败会让串行推进器误判成
        # "审查没过"从而停下来——实测（01:41）就这么误判过一次。
        #
        # 具体是哪一种由 curiosity 自己说清楚。合成一句"无种子 / 模型不可用 /
        # 最近查过同类"等于什么都没说，排查时只能猜。
        why = CUR.last_reason() or "未知"
        print(f"[curiosity] 本次没有产出：{why}")
        return {"stage": "idle", "reason": f"好奇没有产出（{why}）"}

    print(f"[curiosity] 联网={'是' if r['web'] else '否'}"
          + (f"｜来源 {len(r['sources'])} 条" if r["sources"] else ""))
    print(f"[curiosity] 新认识：{r['insight'][:150]}")
    print(f"[curiosity] 差在哪：{r['gap'][:120]}")
    print(f"[curiosity] 假设：{r['hypothesis'][:150]}")
    print(f"[curiosity] 怎么测：{r['test'][:120]}")
    print(f"[curiosity] 值得试={r['worth_trying']} → {r['knowledge']}")
    return {"stage": "curiosity", "ok": True, "web": r["web"],
            "insight": r["insight"], "hypothesis": r["hypothesis"],
            "worth_trying": r["worth_trying"], "knowledge": r["knowledge"]}


def run_hypothesis(hid: str = "", dry_run: bool = False) -> dict:
    """验一条好奇提出的假设：跑它的 test_cmd，记录 confirm/refute。

    为什么单列一步而不并进 curiosity：好奇是"想"，验证是"测"。
    混在一起的话，一次调用既要想又要跑命令，失败时分不清是模型不行
    还是命令不行；而且验证失败会把已经拿到的新认识一起丢掉。
    分开之后，"想清楚了但暂时测不了"也是有价值的产出。

    为什么 refute 不算失败：假设被推翻是**实验结果**，不是故障。
    把它当失败会让串行推进器三振停机——而推翻恰恰是最有信息量的结果。
    """
    import hypotheses as HYP

    h = None
    if hid:
        h = next((x for x in HYP.load() if x.get("id") == hid), None)
    else:
        cands = HYP.pending()
        h = cands[0] if cands else None
    if not h:
        print("[hypothesis] 没有待验证的假设")
        return {"stage": "idle", "reason": "没有待验证的假设"}

    print(f"[hypothesis] 验：{(h.get('hypothesis') or '')[:110]}")
    print(f"[hypothesis] 命令：{(h.get('test_cmd') or '（无）')[:110]}")
    if dry_run:
        print("[hypothesis] dry-run：不实际执行")
        return {"stage": "hypothesis", "ok": True, "dry_run": True}

    def _judge(prompt: str, timeout: int = 90, max_tokens: int = 300) -> str:
        return chat(cfg()["proposer_model"], prompt, timeout,
                    "只输出 JSON 对象，不要任何其他内容。", max_tokens=max_tokens)

    r = HYP.run_one(h, _judge)
    tag = r["verdict"]
    # `no-cmd` 是"没能验"，不是"验完了"。原来它落在 ok=True 里，
    # 于是推进器的「累计完成 N 件」会把它算成一件成果——实测 2026-10-31
    # 02:20-02:25 之间 done 从 14 涨到 16，两件全是 no-cmd，一条假设都没测。
    # 这和 10-30 修的「空回复被当成成功」是同一个模式，换了个地方复发。
    #
    # 单独给一个 stage：既不算完成（不涨 done），也不算失败（不计三振），
    # 只是换下一件。理由见 conductor 里 `untested` 分支的注释。
    if tag == "no-cmd":
        print(f"[hypothesis] 结果：{tag}（没有可跑的命令，什么都没验证）")
        if r.get("why"):
            print(f"[hypothesis] 说明：{r['why']}")
        return {"stage": "untested", "ok": False, "verdict": tag,
                "hypothesis": h.get("hypothesis") or "",
                "reason": f"没验成（no-cmd）：{r.get('why') or '模型没压出命令'}"}
    # inconclusive 仍算完成：命令真跑了，只是输出与假设无关。
    # 那是一次**有结果**的验证（结果就是"这条假设目前判不了"），
    # 和"根本没跑"必须区分开。
    ok = tag not in ("failed", "timeout", "refused")
    print(f"[hypothesis] 结果：{tag}"
          + (f"（rc={r.get('rc')}，{r.get('secs')}s）" if r.get("rc") is not None else ""))
    if r.get("out"):
        print(f"[hypothesis] 输出：{str(r['out'])[:160].replace(chr(10), ' / ')}")
    if r.get("why"):
        print(f"[hypothesis] 说明：{r['why']}")
    out = {"stage": "hypothesis", "ok": ok, "verdict": tag,
           "hypothesis": h.get("hypothesis") or ""}
    if not ok:
        # 失败原因必须跟着返回。推进器只打印 error/note/reason，
        # 都不给的话日志里就只剩「未通过」两个字——实测 02:18 就是这样，
        # 还得回头翻 hypothesis-results.jsonl 才知道是 rc=127 命令不存在。
        out["reason"] = f"验证没跑成（{tag}）：{r.get('why') or r.get('out') or '无输出'}"
    return out


def _quad_rc(topic) -> int:
    """Quad topic 状态 → 旧 pipeline rc 语义（life 推进器的既有契约）。

      0  closed 且完整交付（terminal_outcome 非 partial）
      2  部分交付 / 仍在推进未收口 / 预算·让位·人工暂停——不计失败、
         不涨 done（指标不虚高），下一轮复盘同目标幂等续提继续推进
      4  上游/后端不可用（paused_by=flow:upstream / flow:infra）——
         不是失败，一次 502 不该记进三振
      1  failed / quarantined（非 partial）/ cancelled——真失败

    `topic` 可为 Topic 对象或 dict（账本形状），只读 phase /
    terminal_outcome / paused_by 三格。
    """
    def _g(key: str) -> str:
        v = topic.get(key) if isinstance(topic, dict) else getattr(topic, key, "")
        return str(v or "")
    phase, outcome, paused_by = _g("phase"), _g("terminal_outcome"), _g("paused_by")
    if outcome == "partial":
        return 2
    if phase == "closed" or outcome == "succeeded":
        return 0
    if phase == "paused" and paused_by in ("flow:upstream", "flow:infra"):
        return 4
    if phase in ("failed", "quarantined") or outcome in ("failed", "cancelled"):
        return 1
    return 2


def _quad_topic_name(topic: str, goal: str, store) -> str:
    """自治落地的 Quad topic 名：优先复用项目名，撞账则派生稳定名。

    项目 topic 本身多半是旧账（无 unit_id）或目标与本次改进不同——
    `intake.submit(name=topic)` 会 fail-closed 拒绝撞名/旧账。派生名带
    goal 短哈希：同一改进重提落同一 topic（幂等续跑），不同改进各开
    一条，不覆盖项目账本。
    """
    from agent_stack.store.topic import goal_key
    if not store.exists(topic):
        return topic
    cur = store.load(topic)
    if str(cur.unit_id or "").strip() and goal_key(cur.goal) == goal_key(goal):
        return topic
    digest = hashlib.sha256(str(goal or "").strip().encode("utf-8")).hexdigest()
    return f"{topic}-auto-{digest[:8]}"


def _drive_quad(name: str, store) -> None:
    """同步推进一轮 Quad（run_once），不与常驻推进器双驱动。

    引擎租约被别的进程持有（flow daemon 在开车）→ 只提交不推进，
    daemon 的 tick 会接手；租约在本进程手里（conductor/life 是司机）
    或无人持有 → 自己推进。无人持有时先认领、推完释放，免得推进中途
    daemon 上位踩同一 topic。
    """
    from agent_stack.flow import quad_runner
    from agent_stack.ops import engine as EN
    from agent_stack.ops import loopd as LOOPD
    lease = LOOPD.acquire("life-project", log=print)
    if lease is None:
        holder = EN.holder()
        if int(holder.get("pid") or 0) != os.getpid():
            print(f"[project] 推进器租约在 pid={holder.get('pid')} 手里，"
                  f"{name} 已提交，交常驻推进器")
            return
        quad_runner.run_once(name, topics=store)
        return
    try:
        quad_runner.run_once(name, topics=store)
    finally:
        lease.close()


def run_project(topic: str, dry_run: bool = False) -> dict:
    """复盘一个项目，并把最有价值的一条改进交给 Quad 落地。

    两步分开是刻意的：
      1. 复盘（一次轻量模型调用）→ 产出 review-*.md + ideas.jsonl
      2. 落地（走 Quad intake）→ origin=autonomous 立项 + run_once 推进；
         经典 pipeline 已删除，Quad 是唯一交付引擎

    如果复盘认为"已经做到位"，就**不动手**——不为了消耗预算而制造工作。
    """
    import idle as IDLE

    c = cfg()
    # **topic 被暂停/删掉了，就别再复盘它。**
    # 实测 2026-11-02 02:17：把 4 个验证用 topic 标成 paused 之后，conductor
    # 仍然锁着 `real` 每 60 秒复盘一次，而 project_review 对不在活跃列表的
    # topic 返回 None，于是日志写"复盘未产出（模型不可用或无结果）"——
    # **真实原因是"这个 topic 已暂停"，不是模型挂了**。
    # 日志说谎比不写更糟：它会让人去查上游，而问题在本地一行配置。
    if topic not in {p["topic"] for p in IDLE.active_projects(limit=50)}:
        print(f"[project] {topic} 已暂停或不在活跃列表，跳过（不调模型）")
        return {"stage": "idle", "topic": topic,
                "reason": f"{topic} 已暂停/不在活跃列表"}
    print(f"[project] 复盘 {topic} …")

    # 复盘的模型预算同样来自面板。原来这里和 idle.project_review 各写一个 180，
    # 于是 `timeout_budget.explore_note_s` 改了没有任何地方读它。
    _nt = int(c.get("explore_note_timeout") or 900)

    def _chat(prompt: str, timeout: int = 0, max_tokens: int = 2400) -> str:
        return chat(c["proposer_model"], prompt, timeout or _nt,
                    "只输出 JSON 对象，不要任何其他内容。", max_tokens=max_tokens)

    r = IDLE.project_review(topic, _chat)
    if not r:
        # 这是「模型没给出可用结果」，不是「项目没问题」。归 infra：
        # conductor 对 infra 不计失败、退避后重试。原来返回 stage=project +
        # ok=False，会被计进三振——实测 2026-11-01 17:34 上游抖动时连撞两次，
        # 推进器差点进 30 分钟长冷却，而这期间它一件错事都没做。
        print("[project] 复盘未产出（模型不可用或无结果）")
        return {"stage": "infra", "topic": topic, "ok": False,
                "reason": "复盘未产出：模型不可用或无结果"}

    print(f"[project] 现状：{str(r.get('summary'))[:140]}")
    ideas = r.get("ideas") or []
    print(f"[project] 候选改进 {len(ideas)} 条 → {r.get('review')}")
    for i, idea in enumerate(ideas[:3], 1):
        print(f"          {i}. [{idea.get('value')}] {str(idea.get('title'))[:58]}")
    if not ideas:
        print("[project] 模型判断已做到位，本轮不动手（不为了花预算而造工作）")
        return {"stage": "project", "topic": topic, "ok": True, "acted": False}

    # **刚失败过的目标不要再跑一遍。**
    # 实测 2026-11-02 00:20：一个"写 .git/hooks/pre-commit"的任务连撞三轮
    # stalled（worktree 里 .git 是文件不是目录，建不出来），下一轮复盘又提出
    # 同一个目标——因为复盘只看现有产物，不看刚失败过什么。于是它在一件
    # 做不到的事情上无限循环，每圈 20 分钟。
    # 复盘阶段已经把"试过没成的"写进提示词了；这里是第二道闸：万一模型
    # 还是提了同一个，也不许再开一轮。
    _failed = {IDLE.goal_key(g) for g in (r.get("failed") or [])}
    if _failed:
        _fresh = [i for i in ideas
                  if IDLE.goal_key(i.get("goal") or i.get("title") or "") not in _failed]
        if len(_fresh) != len(ideas):
            print(f"[project] 滤掉 {len(ideas) - len(_fresh)} 条「刚失败过」的候选")
        if not _fresh:
            print("[project] 候选全是刚失败过的目标，本轮不动手（换角度前先别重复烧）")
            return {"stage": "idle", "topic": topic,
                    "reason": "复盘提出的改进都是最近失败过的目标"}
        ideas = _fresh

    top = ideas[0]
    goal = str(top.get("goal") or top.get("title") or "")
    print(f"[project] 交给 Quad：{goal[:100]}")
    if dry_run:
        print("[project] dry-run：不实际落地")
        return {"stage": "project", "topic": topic, "ok": True,
                "acted": False, "would_run": goal}
    # **tier 不该由这里硬编码。**
    #
    # 原来写死 "T1"：于是带「重构」「多个文件」的目标也按 T1 跑。
    # 优先用 topic meta 里显式登记的 tier（人可以指定），没有就用
    # `flow/tier.decide_tier` 的同一套规则判（原 pipeline 判据，已迁移）。
    # tier 记进 intake note 供回溯；Quad 的拆分深度由分解闸按目标本身
    # 决定，不消费这个调度标签。
    from agent_stack.flow.tier import decide_tier
    _tier = ""
    try:
        _meta = PSTATE.JsonState(HOME / "topics").read(f"{topic}/meta.json", {}) or {}
        _tier = str(_meta.get("tier") or "").strip()
    except Exception:  # noqa: BLE001  # noqa: swallow（没有 meta/tier 就走规则判定）
        _tier = ""
    _tier, _tier_why = decide_tier(goal, _tier)
    print(f"[project] 分级 {_tier}（{_tier_why}）")

    # **必须兜住**：落地路径任何异常都不该让整个生命循环退出。
    # 实测（2026-10-31 00:38）：经典 pipeline 抛 TypeError，life 进程
    # 直接 exit 1，systemd 把服务标成 failed，之后 39 分钟什么都没干。
    # 一个任务失败是**数据**，不是服务故障。Quad 路径同理兜住。
    quad_name = ""
    acted = False
    try:
        from agent_stack.flow import intake
        from agent_stack.store.topic import TopicStore
        store = TopicStore()
        quad_name = _quad_topic_name(topic, goal, store)
        ir = intake.submit(
            goal, origin="autonomous", submitted_by="life-project-review",
            channel="life", note=f"project:{topic} tier:{_tier}",
            name=quad_name, store=store, skip_complexity_gate=True,
            log=print)
        quad_name = ir.topic.name
        acted = True
        _drive_quad(quad_name, store)
        after = store.load(quad_name)
        rc = _quad_rc(after)
        print(f"[project] Quad {quad_name} phase={after.phase} "
              f"outcome={after.terminal_outcome or '-'} "
              f"paused_by={after.paused_by or '-'} → rc={rc}")
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        print(f"[project] Quad 落地抛异常：{type(exc).__name__}: {exc}")
        return {"stage": "project", "topic": topic, "ok": False,
                "acted": acted, "quad_topic": quad_name,
                "error": f"{type(exc).__name__}: {exc}"}
    if rc == 0:
        return {"stage": "project", "topic": topic, "ok": True, "acted": True,
                "quad_topic": quad_name}
    if rc == 4:
        # 上游/后端不可用（Quad 因 flow:upstream / flow:infra 暂停）。
        # **不是失败**：一次 502 不该记进三振，更不该把推进器停 30 分钟。
        return {"stage": "infra", "topic": topic, "ok": False, "acted": False,
                "quad_topic": quad_name,
                "reason": f"Quad 推进上游/后端不可用（paused_by={after.paused_by}）"}
    if rc == 2:
        # 部分交付或仍在推进未收口（terminal_outcome=partial、预算/让位
        # 暂停、run_once 步数用尽还没关单）。
        #
        # 原来 `ok = rc == 0` 把"实际落地了一部分"判成失败，于是落地了
        # 的轮次也计进三振。单列 partial：不计失败，也不涨 done
        # （指标不虚高）。下一轮复盘提出同一目标时会幂等续提同一
        # Quad topic 继续推进，不重复立项。
        return {"stage": "partial", "topic": topic, "ok": False, "acted": True,
                "quad_topic": quad_name}
    return {"stage": "project", "topic": topic, "ok": False, "acted": True,
            "quad_topic": quad_name}


def run(dry_run: bool = False, seed: str = "", if_idle: bool = True,
        topic: str = "") -> dict:
    """公开入口。**唯一契约收口点**。

    内部实现 `_run` 里有二十多处手写的 `return {"stage": ...}`，其中成功路径
    从来不写 `ok`——conductor 按 `r.get("ok")` 判，于是"合并成功"被记成失败。
    与其逐处改（改漏一处就复发），不如在这里统一补齐：`ok` 由 stage 推导，
    非法 stage 归为 error。conductor 只认 `outcome.is_success()`。
    """
    return OUT.normalize(_run(dry_run=dry_run, seed=seed,
                              if_idle=if_idle, topic=topic))


def _run(dry_run: bool = False, seed: str = "", if_idle: bool = True,
         topic: str = "") -> dict:
    prune()
    st = load_state()
    # 首次运行播种回归基线。否则 regression_gate 只要求"0 失败"，
    # 没有下限——测试被删掉一半也照样通过。
    if not st.get(BASELINE_KEY) and not dry_run:
        record_baseline()
        st = load_state()
    st["cycles"] = st.get("cycles", 0) + 1
    st["last_run"] = now()
    save_state(st)

    c0 = cfg()

    # ① 用户在忙 → 整轮让路。用户的额度永远优先于后台探索。
    if if_idle and c0.get("defer_when_user_busy", True) and not seed:
        busy, why = user_busy()
        if busy:
            print(f"[skip] 用户在用（{why}），本轮让路")
            return {"stage": "deferred", "reason": why}

    # ② 当日预算：后台探索再有意思，也不能无限烧额度。
    #
    # 必须按小时摊开。实测：12 次额度在 09:05 就烧光了，之后 10:05~14:05
    # 连续 5 个小时全在 [skip] 空转——既没产出，也没省下额度（只是把
    # 全天的量堆在早上）。现在允许量随小时增长，保证全天都有机会。
    cap = int(c0.get("max_attempts_per_day", 6))
    used = attempts_today(st)
    allowed = cap
    if cap > 0 and c0.get("budget_pacing", True) and not seed:
        now_dt = datetime.now()
        hours = now_dt.hour + now_dt.minute / 60
        burst = int(c0.get("budget_min_burst", 3))
        paced = max(burst, int(cap * hours / 24))
        allowed = min(cap, paced)
    if cap > 0 and used >= allowed and not seed:
        print(f"[skip] 今日已尝试 {used}/{allowed} 次（全天上限 {cap}，按小时摊开），稍后再试")
        return {"stage": "budget", "used": used, "cap": cap, "allowed_now": allowed}

    # ③ 锁定 topic 模式：跳过候选挑选，直接做这个项目。
    #
    # 为什么需要：原来每轮都重算一遍候选，于是"做哪个项目"每 5 分钟变一次
    # ——上一轮刚复盘完 A，下一轮可能跑去 B，A 做到一半就搁着了。
    # 项目制应该是「锁一个做到结束，再换下一个」。
    # 预算和用户忙碌两道闸门在上面已经过完了，这里不再重复判。
    if topic:
        print(f"[project] 锁定 topic：{topic}（做完再换下一个）")
        r = run_project(topic, dry_run)
        r.setdefault("topic", topic)
        return r

    if seed:
        # 人工指定问题：跳过观察，直接进流程。
        # 格式：标题|证据|验收标准
        parts = [p.strip() for p in seed.split("|")]
        while len(parts) < 3:
            parts.append("")
        findings = [{"id": "seeded", "severity": "medium",
                     "title": parts[0], "evidence": parts[1], "measurable": parts[2]}]
        print(f"[seed] {parts[0]}")
    else:
        facts = observe()
        write_json(FINDINGS / f"{date.today().isoformat()}-{int(time.time())}.json", facts)
        system_findings = [f for f in derive_findings(facts, persist=True)
                           if f.get("actionable", True)]
        # 探索性任务**排在系统自检前面**。
        #
        # 实测教训（2026-10-30）：backlog 5 条全部是代码规则命中的系统问题
        # （untested 3 / swallowed 1 / duplicate 1），topic 字段全是 none。
        # 也就是说闲置时间 100% 花在"自己体检自己"上，用户交的项目再烂
        # 也没有人去看一眼——而原来这里还有一句 `if not findings: return idle`，
        # 连"没有系统问题"时都直接空转。
        #
        # 自检的边际收益递减最快（查过的再查一遍几乎总是同样结论），
        # 项目改进与能力扩展的收益是开放的。所以顺序反过来。
        try:
            import idle as IDLE
            report = IDLE.explore_report()
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] 探索性任务生成失败：{type(exc).__name__}: {exc}")
            report = {"candidates": [], "blocked": {}, "streak": 0,
                      "fingerprint": "", "next_eligible": None}
        explore_findings = report.get("candidates") or []
        # 日志口径改了：不再打印「N 条候选」——那会暗示有一堆活在排队，而这套系统
        # 是"做完一个再想下一个"（conductor 的 STEP_PAUSE=10s）。只打印"下一个"。
        #
        # 更重要的是候选为空时：原来无论什么原因都只说一句「没有新的、值得动手的问题」，
        # 那句话同时盖住了 ①「查过了，真没有」和 ②「根本没在查（结构性枯竭）」。
        # 实测 2026-11-01：24h 里 169/189 轮打的是这句话，而真实原因是 curiosity
        # 6 颗种子被永久闸门挡住、capability 是常量兜底——日志一个字都没提。
        #
        # **「下一个」不在这里打印**（2026-11-02 改）。原来这里打的是
        # `explore_findings[0]`，而退避过滤在 40 行之后才发生——于是日志长这样：
        #     [explore] 下一个：agent-bridge.py::hops_of 没有测试覆盖
        #     [skip] 3 个问题在 2h 内已试过，跳过
        #     没有新的、值得动手的问题。
        # 三句话互相矛盾，读日志的人（和 dashboard）以为它要做那件事，
        # 实际上什么都不会做。候选为空时的"枯竭自证"留在原地，因为那时
        # 本来就没有"下一个"可言。
        if not explore_findings:
            print(f"[explore] 候选池见底（连续 {report.get('streak', 0)} 轮，"
                  f"指纹 {report.get('fingerprint') or '?'}）：")
            for _k, _v in (report.get("blocked") or {}).items():
                print(f"          · {_k}={_v.get('state')}：{str(_v.get('why'))[:120]}")
            _ne = report.get("next_eligible")
            if _ne is not None:
                print(f"          最近一个冷却到期：{_ne / 60:.0f} 分钟后")
        findings = explore_findings + system_findings
        if not findings:
            print("没有任何可行动的问题（探索候选与系统自检都为空）。")
            # 把「下一次状态转移还要多久」交给 conductor：它据此决定睡多久，
            # 而不是固定睡 EMPTY_WAIT。没有已知转移点时是 None，conductor 走原逻辑。
            return {"stage": "idle", "reason": "候选池见底，系统自检也无发现",
                    "next_eligible": report.get("next_eligible")}
        # 刚试过的问题直接跳过（不是排后面）——重复跑只是再烧一次额度
        backoff = int(c0.get("retry_after_hours", 12))
        fresh = [f for f in findings
                 if not recently_attempted(f["title"], backoff)
                 and not finding_recently_tried(f.get("id") or "", backoff)]
        skipped = len(findings) - len(fresh)
        if skipped:
            print(f"[skip] {skipped} 个问题在 {backoff}h 内已试过，跳过")
        if not fresh:
            print("没有新的、值得动手的问题。")
            # 候选都在 retry_after_hours 退避里。退避到期是一个可算的转移点：
            # 睡到那一刻，而不是固定 1800s 后再来问一遍同样的答案。
            #
            # **要算"还剩多久"，不是"退避窗口有多长"**。
            # 原来无条件返回 float(backoff)*3600：一个 5.9 小时前试过的候选
            # 明明 6 分钟后就能重试，系统却睡满 6 小时。候选池小的时候，
            # 这一句就是"一整天只醒一次"的来源——看起来像枯竭，其实是睡过头。
            lefts = []
            for _f in findings:
                _age = attempt_age(_f.get("title") or "", _f.get("id") or "")
                if _age is not None:
                    lefts.append(max(0.0, float(backoff) * 3600 - _age))
            ne = min(lefts) if lefts else float(backoff) * 3600
            # 空转的时候别干睡：让探索者带工具看一圈、写份报告。
            # 有 `explore_note_hours` 兜着，不会每个空转轮次都写。
            try:
                _rep = explore_report()
            except Exception as exc:  # noqa: BLE001  # noqa: swallow（写不出来不影响睡）
                _rep = ""
                print(f"            ! 探索报告异常：{type(exc).__name__}")
            return {"stage": "idle",
                    "reason": (f"{skipped} 个候选都在 {backoff}h 退避内"
                               f"（最早 {ne / 60:.0f} 分钟后解封）"
                               + (f"，已写探索报告 {_rep}" if _rep else "")),
                    "next_eligible": ne}
        findings = fresh
        done = seen_problems()
        # 系统自检的发现也吃**同一份**历史教训：同一个运维问题反复试不通，
        # 不该每次都排在最前。实测 archive 里「swap 已用 869MB」、
        # 「omniroute 占用过多内存」这类被反复提过多次。
        #
        # 降权量封顶 0.5，而 high 的基数是 10——所以"服务挂了"永远压得住降权，
        # 只有同一严重度内部的排序会被历史影响。
        try:
            _recs = IDLE._archive_recent()
            for _f in system_findings:
                _pen, _why = IDLE._history_penalty(_f, _recs)
                _f["penalty"] = _pen
                _f["priority"] = round(float(_f.get("priority") or 0) - _pen, 4)
                if _pen:
                    _f["penalty_reason"] = _why
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] 系统发现的历史降权失败：{type(exc).__name__}")
        # 排序口径：严重度给基数，配额缺口做加成。
        #
        # 原来只按 severity 排，`explore()` 里按 `_deficit`（配额缺口）算出的顺序
        # 被整段压掉——config 里的 6/4/3/1/1 只在同类严重度平局时才起作用，
        # 而 capability/meta 永远是 low，project 非 idle_opt 也是 low，
        # 所以"平局"几乎总是成立，权重实际上只影响同 kind 内的偶然顺序。
        # 现在把缺口折进排序键：high=10 / medium=5 / low=0 做基数，缺口做加成。
        # 「服务挂了」仍然压过一切，而同一严重度内，长期没轮到的类别真的会被优先。
        SEV = {"high": 10.0, "medium": 5.0, "low": 0.0}
        # **单一 kind 垄断候选链 = 系统性重复劳动。**
        # 实测 2026-11-02：最近 77 次尝试全是「`X::Y` 没有测试覆盖」这一类——
        # untested 一条规则就能产 115 个候选，而排序只看严重度，同类基数相同，
        # 于是它永远霸榜前几。curiosity / capability / hypothesis 不是被禁用，
        # 是**被淹没**：一轮只动一件，它们永远排不到。
        # 这里按「最近 40 次尝试里该 kind 的占比」降权：占比越高降得越多。
        #
        # 这不是又一个额度上限：不剔除任何候选，只是让"做哪一类"由历史分布决定。
        # 高危项基数是 10，3 倍的降权压不动它——服务挂了仍然排第一。
        try:
            _recent = [str(a.get("kind") or "") for a in
                       (load_state().get("attempts") or [])[-40:] if a.get("kind")]
            if _recent:
                from collections import Counter as _C
                _cnt, _tot = _C(_recent), float(len(_recent))
                for _f in findings:
                    _share = _cnt.get(str(_f.get("kind") or ""), 0.0) / _tot
                    if _share >= 0.35:
                        _f["priority"] = round(float(_f.get("priority") or 0)
                                               - 3.0 * _share, 4)
                        _f["diversity"] = f"{_f.get('kind')} 占最近 {_share:.0%}"
                        print(f"[observe] 多样性降权：{_f['title'][:40]} → {_f['diversity']}")
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] 候选多样性降权失败：{type(exc).__name__}")
        findings.sort(key=lambda f: (1 if any(f["title"][:20] in d for d in done) else 0,
                                     -(SEV.get(f["severity"], 0.0)
                                       + float(f.get("priority") or 0))))
    # ── 逐条试：一件做不了就换下一件 ──
    #
    # 为什么不是只取 findings[0]：实测（2026-10-31 01:42）好奇因为模型暂时
    # 不可用返回了 idle，而它占着第一顺位，于是每轮都重试它、
    # capability 永远轮不到——**活锁**。一件做不了就顺延到下一件，
    # 这样"暂时做不了"不会堵住整条链路。
    f0 = findings[0]
    for _cand in findings:
        kind = _cand.get("kind")
        print(f"[observe] 试：{_cand['title'][:70]}")
        # 降权原因就印在"要试的这条"旁边。原来它在候选选择阶段打，
        # 而那时还没做退避过滤——打出来的"下一个"可能下一秒就被 [skip] 掉。
        if _cand.get("penalty_reason"):
            print(f"          （降权 {_cand.get('penalty')}：{_cand['penalty_reason']}）")
        print(f"          证据：{str(_cand.get('evidence') or '')[:150]}")

        # ── 项目复盘：走 Quad intake，**不走 life 的自改路径** ──
        # 自改路径改的是 agent-stack 仓库本身（检查点→执行→验证→回滚）；
        # 项目改进改的是 topics/<t>/workspace，必须经过 Quad 的隔离工作区 /
        # 验证 / 盲审 / 合并，否则等于绕开整套验收。
        if kind == "project" and _cand.get("topic"):
            r = run_project(_cand["topic"], dry_run)
        elif kind == "curiosity":
            r = run_curiosity(_cand.get("seed") or "", dry_run)
        elif kind == "hypothesis":
            r = run_hypothesis(_cand.get("hypo") or "", dry_run)
        else:
            r = None

        if r is not None and r.get("stage") != "idle":
            # 记账：这一轮真的动了这一类。
            #
            # `record()` 原来全仓只有 `idle.project_review()` 一处调用，
            # capability/curiosity/meta 的冷却键从来不存在，`_age()` 于是返回
            # `time.time()-0` ≈ 57 年——冷却形同虚设，capability 在 24h 的
            # 189 轮里 189 次都出现。这里补上走专用 runner 的三类；
            # capability/meta 走下面的自改路径，由 `idle._evidence_age()` 用产物
            # mtime 兜底，不依赖"有人记得记账"。
            try:
                IDLE.record(kind)
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] 冷却记账失败：{type(exc).__name__}")

        if r is None:
            # 不是 project / curiosity —— 落到下面的自改路径，用这一条
            f0 = _cand
            break
        if r.get("stage") != "idle":
            return r                     # 真的做了一件（成功或失败都算）
        print(f"          ↷ 这件暂时做不了（{r.get('reason') or '无产出'}），换下一件")

    else:
        # 所有候选都做不了
        return {"stage": "idle", "reason": "本轮所有候选都暂时做不了"}

    aid = datetime.now().strftime("%Y%m%d-%H%M%S")

    # 需要特权的问题直接判 manual，**不进入 propose/implement/audit**。
    #
    # 为什么要在调模型之前拦：实测一轮"swap 已用 869MB"的提案，
    # 模型老老实实写了个 clear_swap.sh，实现 rc=0，审计给出 3 条缺陷
    # （没有 sudo、&& 短路、不满足数值验收）后 reject——整整 4 万 token
    # 换回一个"这个问题本来就做不了"的结论。
    # 白名单里根本没有 swapoff/swapon，也没有 docker 资源参数，
    # 所以这类问题的正确答案是"交给人"，而不是"再试一次更聪明的脚本"。
    need = f0.get("needs") or ""
    reason = defer_reason(f0)
    if reason:
        prop = {"kind": "manual", "problem": f0.get("title") or "", "reason": reason}
        write_json(PROPOSALS / f"{aid}.json", prop)
        archive(aid, prop, {"verdict": "manual"}, {"applied": False, "why": reason},
                f0.get("id") or "", f0.get("title") or "")
        record_needs_human(aid, prop, reason)
        print(f"[manual ] {reason}")
        # 归档后 recently_attempted() 会在 retry_after_hours 内跳过它，
        # 不会每小时重复打印同一条
        return {"stage": "manual", "proposal": prop, "needs": need}

    prop = propose(f0)
    if prop.get("kind") in ("error", None):
        print(f"[propose] 失败：{prop.get('reason')}")
        return {"stage": "propose", "error": prop.get("reason")}

    # **目标路径必须是一个文件路径。** 提案模型经常把 `dest` 写成仓库目录名
    # 或者干脆只写文件名，把完整路径塞进 `artifact`。实测 2026-11-02 05:02：
    #     dest="agent-stack"   artifact="tests/test-gen-kind_of.py"
    # 于是 `classify_risk()` 认不出这是 `tests/` 下的文件 → 判 C 类拒绝落地。
    # 那一轮实现 rc=0、审计 pass 0.95、测试真写出来了，最后死在一个字符串上。
    fixes = normalize_targets(prop)
    if fixes:
        print(f"[propose] 修正目标路径：{fixes[0]}")
    bad = [str(t.get("dest") or "") for t in (prop.get("targets") or [])
           if not looks_like_file(str(t.get("dest") or ""))]
    if bad and prop.get("kind") in ("code", "system"):
        # 修不好就带着错误重提一次。**不要**带着错路径往下走——那会烧掉
        # 实现 + 审计两轮模型调用（实测 6 分钟、约 4 万 token），
        # 然后死在落地那一步的路径判断上。
        print(f"[propose] 目标不是文件路径：{bad[:3]}，带意见重提一次")
        f0 = {**f0, "evidence": (str(f0.get("evidence") or "")
                                + f"\n\n（上一版 targets 的 dest 不是文件路径：{bad[:3]}。"
                                  f"dest 必须是仓库内相对文件路径，例如 tests/x.py）")}
        prop = propose(f0)
        if prop.get("kind") in ("error", None):
            print(f"[propose] 重提失败：{prop.get('reason')}")
            return {"stage": "propose", "error": prop.get("reason")}
        normalize_targets(prop)
        bad2 = [str(t.get("dest") or "") for t in (prop.get("targets") or [])
                if not looks_like_file(str(t.get("dest") or ""))]
        if bad2:
            print(f"[manual ] 两次都给不出文件路径：{bad2[:3]}，交给人")
            return {"stage": "manual", "proposal": prop}

    write_json(PROPOSALS / f"{aid}.json", prop)
    print(f"[propose] kind={prop.get('kind')} risk={prop.get('risk')}：{prop.get('problem')}")

    # 冻结区拦截：在 implement/audit **之前**判 manual。
    # 放在这里而不是 integrate，是因为那时已经烧掉实现+审计两轮模型调用，
    # 而结论必然是"不许动"——白花 3-4 万 token。
    fh = frozen_hit(prop.get("targets") or [])
    if fh:
        reason = (f"目标触碰冻结区：{', '.join(fh[:3])}。"
                  f"这些文件是系统自证与自保的支点（冻结清单/动作白名单/恢复路径/"
                  f"不变量测试/回归基线/git 钩子），自主循环不许改，交给人。")
        prop = {"kind": "manual", "problem": prop.get("problem") or "",
                "reason": reason, "frozen_hit": fh}
        write_json(PROPOSALS / f"{aid}.json", prop)
        archive(aid, prop, {"verdict": "manual"}, {"applied": False, "why": reason},
                f0.get("id") or "", f0.get("title") or "")
        record_needs_human(aid, prop, reason)
        print(f"[manual ] {reason}")
        return {"stage": "manual", "proposal": prop, "frozen": fh}

    if prop.get("kind") == "manual":
        # **先问一句：这个 manual 是真的吗？**
        #
        # 提案模型有两条偷懒路径：拿"我没法执行命令"当理由、或者编一个不存在的
        # skill 说"已经覆盖了"。这两种都不该出现在**人的**待办清单里——
        # 用户每看到一次就得判断一次，而它其实只是没干活。
        # 带着纠正重提一次；还不行就按一次失败处理（不进待办、不计"需要人"）。
        _cat, _why = manual_verdict(prop, skills_inventory())
        if _cat != "ok":
            print(f"[propose] 判 manual 但理由是「{_cat}」：{_why[:70]}")
            print(f"           → 带着纠正重提一次（不进人的待办）")
            prop = propose(f0, note=(
                f"\n\n**上一版被判 manual 的理由不合格**：{_why[:120]}\n"
                f"这一类不是「需要人」，是「没干活」——**2026-11-02 起提案会话"
                f"已经有 terminal/file 工具**，读仓库/跑只读命令完全可以自己做。"
                f"证据里的行号/出现次数是机器核过的，直接据此写方案。"
                f"如果确实有 skill 覆盖，请**原样照抄清单里的名字**。"))
            _cat2, _why2 = manual_verdict(prop, skills_inventory())
            if _cat2 != "ok":
                print(f"[error] 两次都把活推给人（{_cat2}）→ 按一次失败处理，不进待办")
                archive(aid, prop, {"verdict": "error", "infra": False},
                        {"applied": False, "why": f"提案两次都推给人：{_cat2}"},
                        f0.get("id") or "", f0.get("title") or "")
                return {"stage": "error", "reason": f"提案两次都推给人：{_cat2}",
                        "proposal": prop}
        archive(aid, prop, {"verdict": "manual"}, {"applied": False, "why": "需要人工"},
                f0.get("id") or "", f0.get("title") or "")
        record_needs_human(aid, prop, str(prop.get("reason") or "需要人工"))
        print(f"[manual ] 交给人：{prop.get('reason')}")
        return {"stage": "manual", "proposal": prop}

    # 系统级动作：白名单 → 检查点 → 执行 → 验证 → 失败回滚
    # 这条路不需要模型审计——验证命令的退出码比模型判断可靠
    if prop.get("kind") == "system":
        print(f"[system ] 白名单校验 → 检查点 → 执行 → 验证…")
        res = execute_system(prop, aid)
        ok = bool(res.get("ok"))
        # **白名单拒绝 ≠ 失败。**
        #
        # 它的意思是"这件事系统没有权限做"，和 manual 完全同义：判断是对的，
        # 只是不该由它动手。原来一律按 ok=False 返回 done，于是连续三次
        # "想调容器内存上限"就把推进器打进 30 分钟长冷却——而系统一次错都没犯。
        # 实测 2026-11-01 23:41 恢复后的第一轮就是这种：
        #   ✗ done 未通过（连续 1/3）：未通过   ← 实际是 "不在白名单：docker update"
        if not ok and res.get("rejected"):
            reason = str(res.get("reason") or "白名单拒绝")
            prop2 = {"kind": "manual", "problem": prop.get("problem") or "",
                     "reason": reason, "rejected": res.get("rejected")}
            write_json(PROPOSALS / f"{aid}.json", prop2)
            archive(aid, prop2, {"verdict": "manual"},
                    {"applied": False, "why": reason}, f0.get("id") or "")
            record_needs_human(aid, prop2, reason)
            print(f"[manual ] {reason}（不在白名单 → 交给人，不计失败）")
            return {"stage": "manual", "attempt": aid, "proposal": prop2,
                    "rejected": res.get("rejected")}
        verdict = {
            "verdict": "pass" if ok else "reject",
            "reasons": [res.get("reason") or "验证命令全部通过"],
            "executor": "action-exec",
            "checkpoint": res.get("checkpoint"),
            "audited_at": now(),
        }
        write_json(ATTEMPTS / aid / "verdict.json", verdict)
        print(f"        {'✓ 已执行并通过验证' if ok else '✗ ' + str(res.get('reason'))[:120]}")
        integ = {"applied": ok, "why": res.get("reason"),
                 "checkpoint": res.get("checkpoint")}
        archive(aid, prop, verdict, integ, f0.get("id") or "", f0.get("title") or "")
        st = load_state()
        st.setdefault("attempts", []).append({
            "date": date.today().isoformat(), "at": now(), "attempt": aid,
            "problem": (prop.get("problem") or "")[:80],
            "verdict": verdict["verdict"], "integrated": ok,
            # 这里原来硬写 "kind": "system"。真实候选的 kind 是 untested /
            # docs-drift / failure 这一类，写死成 system 会让多样性统计数到
            # 一个根本不存在的类别——最占名额的那一类反而永远不被降权。
            "kind": (f0.get("kind") or "system"),
        })
        st["attempts"] = st["attempts"][-200:]
        if ok:
            st.setdefault("integrated", []).append({
                "date": date.today().isoformat(), "attempt": aid,
                "files": [], "commit": "", "at": now(), "risk": "system",
                "checkpoint": res.get("checkpoint"),
                "problem": (prop.get("problem") or "")[:100],
            })
            st["last_integrated_at"] = now()
        save_state(st)
        return OUT.make("done", ok=ok, attempt=aid, verdict=verdict["verdict"],
                        integrated=ok, kind="system", proposal=prop)

    print(f"[implement] 起独立会话（profile={cfg()['implementer_profile']}）…")
    impl = implement(prop, aid)
    print(f"            rc={impl['rc']} 产物={impl['files']} 自测={'有' if impl['has_selftest'] else '无'}")

    if not impl["files"]:
        # 没有产物就不用审了——审一份空气只会浪费一次模型调用，
        # 还会把"实现失败"误记成"审计驳回"，掩盖真正的原因。
        #
        # 理由里必须带上**抢救次数**：「一次会话没写东西」和「缩题重跑两次
        # 还是没写出来」是两件不同的事。前者值得再试，后者说明这道题本身
        # 需要拆开——失败种子（curiosity._failure_seeds）读的就是这句话，
        # 它决定下一轮问的是"怎么重试"还是"这个方向是不是错了"。
        _sv = int(impl.get("salvage") or 0)
        verdict = {"verdict": "error", "stage": "implement",
                   "reasons": ["实现者没有产出任何文件"
                               + (f"（已缩题重跑 {_sv} 次仍零产物：这道题要拆开，"
                                  f"不是再试一次）" if _sv else "（单次会话零产物）")],
                   "impl_rc": impl.get("rc"),
                   "impl_sig": (impl.get("output") or "").strip().splitlines()[:1],
                   "auditor_model": "skipped", "audited_at": now()}
        print("[audit] 跳过：没有产物可审")
    else:
        print(f"[audit] 盲审（model={cfg()['auditor_model']}）…")
        verdict = audit(aid)
        print(f"        verdict={verdict.get('verdict')} conf={verdict.get('confidence')}")
        for d in (verdict.get("defects") or [])[:3]:
            print(f"        - 缺陷：{d}")
        if verdict.get("infra"):
            # 审计没跑成 → **不进 integrate**，也不写 last-failure。
            # 归档保留（排查要用），但带 infra 标记，下游不会把它当"试过了"。
            why = "审计模型两次都没返回可解析 JSON（上游/解析问题，不是驳回）"
            print(f"[infra ] {why}")
            archive(aid, prop, verdict, {"applied": False, "why": why},
                    f0.get("id") or "")
            return {"stage": "infra", "attempt": aid, "reason": why}

    integ = {"applied": False, "why": "dry-run"}
    if not dry_run:
        integ = integrate(aid, verdict, prop)
        print(f"[integrate] {'已落地 ' + str(integ.get('files')) if integ['applied'] else '未落地：' + str(integ.get('why'))}")
        # 失败原因必须打全。只写「验证命令未通过」等于让人去猜是哪一条、
        # 报了什么错——实测（2026-10-31 01:56）第一轮就卡在这里，
        # 日志里只有结论没有证据，只能翻提案文件倒推。
        if not integ["applied"]:
            _write_last_failure(integ)      # 证据留给下一次提案
            for _c in (integ.get("checks") or []):
                print(f"            {_c}")
    else:
        print("[integrate] dry-run，跳过落地")

    archive(aid, prop, verdict, integ, f0.get("id") or "", f0.get("title") or "")

    # 记一次尝试：每日预算靠这个数
    st = load_state()
    st.setdefault("attempts", []).append({
        "date": date.today().isoformat(), "at": now(), "attempt": aid,
        # kind 进账：候选多样性降权读的就是这个字段。没有它，那段降权代码
        # 永远数到 0 个 kind——一个看着在动、实际什么都不做的机制，比没有更糟。
        "kind": (f0.get("kind") or ""),
        "finding": f0.get("id") or "",
        "stage": verdict.get("stage") or "audit",
        "problem": (prop.get("problem") or "")[:80],
        "verdict": verdict.get("verdict"), "integrated": bool(integ.get("applied")),
    })
    st["attempts"] = st["attempts"][-200:]
    save_state(st)

    # 落地失败（验证没过 / 被回滚）**不是成功**。
    # 原来无论 applied 与否都返回 stage=done，conductor 一律 done+1——
    # 于是"跑了但没落地"的轮次也会让指标上涨，和"三振"完全脱节。
    return OUT.make("done", ok=bool(integ.get("applied")) or dry_run,
                    attempt=aid, verdict=verdict.get("verdict"),
                    integrated=integ.get("applied"), proposal=prop)


def revert(attempt_id: str) -> int:
    """回滚某次自动落地。落错东西的时候要能一条命令退回去。"""
    st = load_state()
    rec = next((x for x in (st.get("integrated") or []) if x.get("attempt") == attempt_id), None)
    if not rec:
        print(f"没有 attempt {attempt_id} 的落地记录")
        return 1
    # revert 要落新提交：身份显式给（硬化关全局配置，不靠用户 gitconfig）
    r = _gitrun(
        ["-c", "user.name=life", "-c", "user.email=life@local",
         "revert", "--no-edit", rec["commit"]], cwd=STACK)
    if r.returncode != 0:
        print(f"回滚失败：{(r.stderr or r.stdout)[:200]}")
        return 1
    st["integrated"].remove(rec)
    st["last_integrated_at"] = st["integrated"][-1]["at"] if st["integrated"] else None
    save_state(st)
    print(f"已回滚 {rec['commit']}（{', '.join(rec.get('files') or [])}）")
    return 0


def cmd_status() -> None:
    st = load_state()
    print(f"循环轮次   {st.get('cycles', 0)}")
    print(f"上次运行   {st.get('last_run') or '从未'}")
    print(f"上次落地   {st.get('last_integrated_at') or '从未'}")
    integ = st.get("integrated") or []
    print(f"累计落地   {len(integ)} 次")
    for x in integ[-3:]:
        print(f"  · {x.get('at')}  {x.get('commit')}  {x.get('problem')}")
    arch = sorted(ARCHIVE.glob("*.jsonl")) if ARCHIVE.is_dir() else []
    n = sum(1 for f in arch for _ in f.read_text(encoding="utf-8", errors="replace").splitlines())
    print(f"档案记录   {n} 条（{len(arch)} 天）")
    if arch:
        last = arch[-1].read_text(encoding="utf-8", errors="replace").strip().splitlines()
        if last:
            try:
                r = json.loads(last[-1])
                print(f"最近一次   {r.get('verdict')} / 落地={r.get('integrated')} / {r.get('problem')}")
            except Exception:  # noqa: BLE001  # noqa: swallow（最后一行解析不了就不打印"最近一次"这一格，不编内容）
                pass


def acquire_lock():
    """单实例锁。

    systemd 单元里已经有 flock，但**手动跑 life.py 会绕过它**——实测中
    手动一轮和服务一轮同时开跑，写进同一个 attempt 目录，互相踩。
    锁放在脚本里，两条路径才都管得住。
    """
    try:
        LIFE.mkdir(parents=True, exist_ok=True)
        fh = (LIFE / ".lock").open("a+")
    except Exception:  # noqa: BLE001
        return "degraded"
    try:
        FILELOCK.lock(fh, exclusive=True, blocking=False)
        return fh
    except OSError:
        fh.close()
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description="自主循环：观察→提议→实现→盲审→集成")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("status")
    sub.add_parser("observe")
    r = sub.add_parser("run")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--seed", default="", help="人工指定问题：标题|证据|验收标准")
    r.add_argument("--force", action="store_true",
                   help="无视用户活跃与预算，强制跑一轮（排障用）")
    a = sub.add_parser("audit")
    a.add_argument("attempt")
    i = sub.add_parser("integrate")
    i.add_argument("attempt")
    rv = sub.add_parser("revert", help="回滚某次自动落地")
    rv.add_argument("attempt")

    args = ap.parse_args()

    for d in (FINDINGS, PROPOSALS, ATTEMPTS, ARCHIVE, MEMORY):
        d.mkdir(parents=True, exist_ok=True)

    if args.cmd == "status":
        cmd_status()
        return 0
    if args.cmd == "observe":
        facts = observe()
        for f in derive_findings(facts):
            print(f"[{f['severity']}] {f['title']}")
            print(f"   证据：{f['evidence'][:200]}")
            print(f"   验收：{f['measurable']}")
        return 0
    if args.cmd == "revert":
        return revert(args.attempt)
    if args.cmd == "audit":
        v = audit(args.attempt)
        print(json.dumps(v, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "integrate":
        d = ATTEMPTS / args.attempt
        prop = json.loads((d / "proposal.json").read_text(encoding="utf-8"))
        v = json.loads((d / "verdict.json").read_text(encoding="utf-8"))
        print(json.dumps(integrate(args.attempt, v, prop), ensure_ascii=False, indent=2))
        return 0

    lock = acquire_lock()
    if lock is None:
        print("另一个 life 循环正在跑，本轮跳过（它会跑完）")
        return 0
    try:
        res = run(dry_run=getattr(args, "dry_run", False),
                  seed=getattr(args, "seed", ""),
                  if_idle=not getattr(args, "force", False))
        print(json.dumps({k: v for k, v in res.items() if k != "proposal"},
                         ensure_ascii=False, indent=2))
    finally:
        if lock != "degraded":
            try:
                lock.close()
            except Exception:  # noqa: BLE001  # noqa: swallow（锁关不掉留给进程退出收尸，不影响已经跑完的这一轮）
                pass
    return 0

if __name__ == "__main__":
    # 顶层兜底：把 traceback 完整打进 journal，再返回非 0。
    # 为什么不是"吞掉返回 0"：真 bug 必须看得见（systemd 会标 failed，
    # doctor/巡检能发现）。但任务级失败已经在 run_project 里兜住了，
    # 走到这里的一定是代码问题，应该红。
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001
        import traceback
        print("!! 生命循环异常退出（这是代码问题，不是任务失败）：",
              file=sys.stderr)
        traceback.print_exc()
        sys.exit(1)
