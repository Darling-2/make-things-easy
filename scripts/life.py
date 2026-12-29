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
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack import llm as LLM  # 模型中间件（唯一模型入口）
from agent_stack import config as STACKCONF  # noqa: E402  密钥/敏感分区唯一入口
from agent_stack.core import capabilities as CAP  # noqa: E402  角色能力唯一来源
from agent_stack.core.jsonx import extract_json  # 纯 JSON 解析，住 core 层
from agent_stack.ops import life_regression as LIFEREG  # noqa: E402
from agent_stack.ops.life_regression import canary_regression  # noqa: E402,F401
from agent_stack.ops.verdicts import (  # noqa: E402  裁决纯函数，住 ops 层
    _EXCUSE_RE, _INPUT_MISSING_RE, _REAL_HUMAN_RE, _SKILL_PUNT_RE,
    judge_lost_input, manual_verdict, merge_audit_rounds)
from agent_stack.core import token_budget as _TB  # noqa: E402  预算单一事实源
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

from agent_stack.runtime.paths import home as _paths_home

HOME = _paths_home()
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
         max_tokens: int = _TB.TEXT_TOKENS, agent: str = "") -> str:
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
    who = agent or f"life:{model}"
    out = LLM.chat_as(model, prompt, timeout, system, max_tokens,
                      agent=who)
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
                       agent=who)
    if not alt.startswith(LLM.ERR) and alt.strip():
        return alt
    # 两条路都没给出内容：返回 ERR 而不是空串，让调用方看见真实原因。
    if out.startswith(LLM.ERR):
        return out
    return f"{LLM.ERR} 上游返回空内容（{model}；推理模型可能把 token 花在思考上）"


# ── 1. observe ────────────────────────────────────────────────






# ── 1b. derive_findings 的规则分块（每块只回答一个问题，主函数只做编排） ──

#: 结构性必然失败、与 agent 系统无关的单元：headless 机器没有 D-Bus 会话总线，
#: 每次开机都会失败。一份永远为红的报告等于没有报告，所以这里显式忽略。
_IGNORE_UNITS = {
    "xdg-desktop-portal.service",
    "xdg-desktop-portal-gtk.service",
}




























def _maybe_self_review(out: list[dict]) -> bool:
    """架构自审：每 N 轮一次；**没有别的可做时也做一次**。

    空转是纯浪费，自审至少能读自己的代码和指标找改进点。
    返回 True 表示已插入自审发现、调用方应直接返回。
    """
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
            return True
    except Exception:  # noqa: BLE001  # noqa: swallow（文档核对那条 finding 拿不到就少它一条，后面的常规提案照走）
        pass
    return False





# ── 2. propose ────────────────────────────────────────────────
PROPOSE_SYS = (
    "你是一个严谨的系统工程师。你只输出 JSON，不输出任何解释性文字。"
    "你的方案必须小、可验证、可回滚。宁可少改，不要大改。"
)


MISSION = STACK / "config" / "mission.md"


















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














EXPLORE_NOTES = LIFE / "notes"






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
        f"**但你可以装 Python 包**：`pip install <包名>` 会落到本任务专属的"
        f"隔离 pydeps 目录（PIP_TARGET 已配好），装完直接 import 就能用，"
        f"不污染系统 python，也看不到其它任务装的包。不要加 --user，"
        f"也不要 sudo。\n"
        f"需要**系统级**的包（apt）时，沙箱里 sudo 必然失败（no_new_privs）："
        f"不要硬试，把包名一行一个写进 `{ATTEMPTS / aid}/apt-request.txt`，"
        f"外层会走 priv-exec 装好后**再给你一次机会**（同一次尝试，接着做）。\n"
        f"  边界：内核 / glibc / init / sudo / ssh / docker 这一类会被直接拒"
        f"（装了这台机器可能起不来），其余都行。\n"
        f"不要改系统配置、不要重启服务。"
    )












#: 模型侧失败（限速 / 上游全挂）的文本标记：命中后换一个模型重试一次。
_IMPL_MODEL_FAIL_MARKS = ("every provider", "rate limit", "429", "No reply",
                          "temporarily unavailable", "overloaded")

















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






# `judge_lost_input` / `manual_verdict` / `merge_audit_rounds`（含四个
# 判定正则）已迁到 `agent_stack.ops.verdicts`（顶部 import 进来）。
# 纯函数只依赖 re，没有理由待在巨石里；`life.<名字>` 仍是同一对象，
# 老调用点不用改。`is_critical` 依赖 rel_dest，随路径簇下次一起搬。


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




# （manual_verdict / merge_audit_rounds 见上方 ops.verdicts 转发说明。）






def _audit_prompt(proposal: dict, parts: list[str], kind_lines: list[str], det: str,
                  ev: str, selftest: str) -> str:
    return f"""请审计以下产物。产物是**待写入的候选内容**，现在还没有落进仓库。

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










# ── 过程记忆（MUSE 的 Memorize 阶段）────────────────────────
# 为什么需要：自主循环原来"成功即结束"，除了 JSONL 归档什么都不留。
# 下一轮遇到类似问题时，propose 仍然从零设计——这就是它反复产出同类文档、
# 却积累不出能力的机制性原因。
#
# MUSE 的做法是每个子任务成功后把有效流程提炼成"过程记忆"，失败则出诊断；
# Voyager 用可执行代码做技能库。这里用最轻的形式：结构化 JSONL + 关键词检索。








# 一个测试文件里至少要几条"能失败的断言"。3 条是实测出来的下限：
# 1 条断言等于只测了一个分支，2 条常常是同一件事写两遍。
MIN_ASSERTS = 3


















_FILE_SUFFIXES = (".py", ".md", ".sh", ".json", ".yaml", ".yml", ".toml",
                  ".cfg", ".ini", ".txt", ".html", ".js", ".ts", ".css")
















ACTION_EXEC = STACK / "scripts" / "action-exec.py"






def _integrate_cap(st: dict, today: str, c: dict):
    cap = int(c["max_integrations_per_day"] or 0)
    used = sum(1 for x in st.get("integrated", []) if x.get("date") == today)
    # cap=0 是**不限量**。原来直接写 `used >= cap`，那么把上限调成 0（本意是"关掉"）
    # 会变成 `0 >= 0` 恒真——一条集成都落不了地，而且日志只说"达上限"，
    # 看起来像额度问题，实际是自己把自己锁死了。
    if cap and used >= cap:
        return {"applied": False, "why": f"今日已集成 {used} 次，达上限 {cap}"}
    return None


















def integrate(aid: str, verdict: dict, proposal: dict) -> dict:
    """按风险分级落地。A 直接落，B 先检查点再落、失败自动回滚，C 拒绝。

    分级的目的不是"多一道审批"，而是决定**验证强度和恢复方式**。
    """
    c = cfg()
    st = load_state()
    today = date.today().isoformat()
    early = _integrate_cap(st, today, c)
    if early is not None:
        return early
    early = _integrate_precheck(aid, verdict, proposal)
    if early is not None:
        return early
    risk = classify_risk(proposal)
    early = _integrate_manager_review(aid, proposal, verdict, risk)
    if early is not None:
        return early

    # 只看**这次要写的文件**有没有未提交改动，不看整仓。
    # 整仓判脏会让任何无关文件（并行会话、遗留 stat 变化）把落地无限期堵死。
    dirty = _integrate_dirty_targets(proposal)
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
    # 必须在这里（apply 之前），而不是拿三天前存的基线。
    pre_canary = _integrate_pre_canary(proposal)

    applied, _unchanged, early = _integrate_apply_targets(aid, proposal, cp_id)
    if early is not None:
        return early

    early = _integrate_verify(applied, proposal, pre_canary, cp_id)
    if early is not None:
        return early

    msg = (f"life: {proposal.get('problem', '')[:60]}\n\n"
           f"风险={risk} 审计={verdict.get('verdict')} (conf {verdict.get('confidence')})\n"
           f"检查点={cp_id or '无'}\n来源尝试={aid}")

    # ── 产物先落独立分支，审批全过再合并进主线 ─────────────────
    base, branch, early = _integrate_git_commit(
        aid, proposal, risk, cp_id, applied, msg)
    if early is not None:
        return early
    head, early = _integrate_git_merge(aid, applied, cp_id, base, branch)
    if early is not None:
        return early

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








# ── 主流程 ────────────────────────────────────────────────────
USER_ACTIVITY = STACK / "scripts" / "user-activity.py"


APT_REQUEST = "apt-request.txt"
_PKG_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]{1,60}$")


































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






def _project_tier(topic: str, goal: str) -> tuple[str, str]:
    from agent_stack.flow.tier import decide_tier
    _tier = ""
    try:
        _meta = PSTATE.JsonState(HOME / "topics").read(f"{topic}/meta.json", {}) or {}
        _tier = str(_meta.get("tier") or "").strip()
    except Exception:  # noqa: BLE001  # noqa: swallow（没有 meta/tier 就走规则判定）
        _tier = ""
    return decide_tier(goal, _tier)


def _project_submit(topic: str, goal: str, tier: str):
    quad_name = ""
    acted = False
    try:
        from agent_stack.flow import intake
        from agent_stack.store.topic import TopicStore
        store = TopicStore()
        quad_name = _quad_topic_name(topic, goal, store)
        ir = intake.submit(
            goal, origin="autonomous", submitted_by="life-project-review",
            channel="life", note=f"project:{topic} tier:{tier}",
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
        return quad_name, after, rc
    except Exception as exc:  # noqa: BLE001
        import traceback; traceback.print_exc()
        print(f"[project] Quad 落地抛异常：{type(exc).__name__}: {exc}")
        return {"stage": "project", "topic": topic, "ok": False,
                "acted": acted, "quad_topic": quad_name,
                "error": f"{type(exc).__name__}: {exc}"}


def _project_result(topic: str, quad_name: str, rc: int, after) -> dict:
    if rc == 0:
        return {"stage": "project", "topic": topic, "ok": True, "acted": True,
                "quad_topic": quad_name}
    if rc == 4:
        return {"stage": "infra", "topic": topic, "ok": False, "acted": False,
                "quad_topic": quad_name,
                "reason": f"Quad 推进上游/后端不可用（paused_by={after.paused_by}）"}
    if rc == 2:
        return {"stage": "partial", "topic": topic, "ok": False, "acted": True,
                "quad_topic": quad_name}
    return {"stage": "project", "topic": topic, "ok": False, "acted": True,
            "quad_topic": quad_name}






def _life_setup(dry_run: bool, seed: str, if_idle: bool):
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
            return c0, {"stage": "deferred", "reason": why}
    # ② 当日预算：后台探索再有意思，也不能无限烧额度。必须按小时摊开。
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
        return c0, {"stage": "budget", "used": used, "cap": cap, "allowed_now": allowed}
    return c0, None




















def _defer_manual(f0: dict, aid: str):
    need = f0.get("needs") or ""
    reason = defer_reason(f0)
    if not reason:
        return None
    prop = {"kind": "manual", "problem": f0.get("title") or "", "reason": reason}
    write_json(PROPOSALS / f"{aid}.json", prop)
    archive(aid, prop, {"verdict": "manual"}, {"applied": False, "why": reason},
            f0.get("id") or "", f0.get("title") or "")
    record_needs_human(aid, prop, reason)
    print(f"[manual ] {reason}")
    return {"stage": "manual", "proposal": prop, "needs": need}



















# ── 拆分模块：绑定宿主代理 + 显式兼容 re-export ──────────────
from agent_stack.apps import life_runtime as _life_runtime
_life_runtime.bind(_life_runtime.GlobalsProxy(globals()))

from agent_stack.apps.life_observe import (  # noqa: F401
    _docker_stats, _upstream_usage, observe, _finding_mem_waste,
    _finding_failed_units, _finding_services_down, _finding_swap_pressure, _finding_task_failures,
    _metrics_module, _finding_dead_skills, _finding_unreliable_impl, _manual_title_counts,
    _evidence_hash, _is_still_muted, _mark_muted, _apply_mute_filter,
    _finding_loop_stalled, derive_findings,
)
from agent_stack.apps.life_propose import (  # noqa: F401
    docs_mismatches, mission, repo_inventory, skills_inventory,
    _tokens, drifted, _write_last_failure, last_failure_note,
    alloc_model, release_model, review_model,
)
from agent_stack.apps.life_session import (  # noqa: F401
    _profile_dir, _session_hide, _provider_env, _session_profile,
    _session_read_only, agent_session, explore_report, role_json,
    _salvage_cap, _run_impl_session, _note_impl_artifacts, _run_impl_annotated,
    _impl_retry_after_apt, _impl_retry_on_model_fail, _impl_retry_context_fallback, _impl_salvage_prompt,
    _impl_retry_salvage, _relocate_impl_targets, _is_scratch_artifact, _collect_impl_artifacts,
    implement, sandboxed_cmd,
)
from agent_stack.apps.life_audit import (  # noqa: F401
    ground_truth, review_text, is_critical, _audit_parts,
    _audit_lost_input, _audit_fam_exclude, _audit_critical_rounds, audit,
)
from agent_stack.apps.life_verify import (  # noqa: F401
    _norm_rel, frozen_hit, canary_snapshot, regression_gate,
    baseline_ok, record_baseline, remember_success, _tokens_loose,
    recall_similar, _recall_procedural, count_asserts, _check_python_artifact,
    _verify_artifact_ext, _verify_dest_safety, verify_artifacts,
)
from agent_stack.apps.life_apply import (  # noqa: F401
    resolve_dest, rel_dest, target_kinds, looks_like_file,
    normalize_targets, classify_risk, make_checkpoint, _drop_new_files,
    rollback, post_apply_check, execute_system, target_modified,
)
from agent_stack.apps.life_integrate import (  # noqa: F401
    _integrate_precheck, _integrate_manager_review, _integrate_apply_targets, _integrate_git_commit,
    _integrate_git_merge, _integrate_dirty_targets, _integrate_pre_canary, _integrate_verify,
)
from agent_stack.apps.life_archive import (  # noqa: F401
    archive, record_needs_human, seen_problems, read_apt_request,
    apt_install, user_busy, attempts_today, last_impl_error_signature,
    finding_recently_tried, recently_attempted, attempt_age, prune,
    actions_whitelist, defer_reason,
)
from agent_stack.apps.life_stages import (  # noqa: F401
    run_curiosity, run_hypothesis, _quad_rc, _quad_topic_name,
    _project_is_active, _project_filter_failed, run_project,
)
from agent_stack.apps.life_run import (  # noqa: F401
    run, _seed_findings, _observe_system_findings, _explore_findings,
    _filter_backoff, _apply_system_history, _apply_diversity_penalty, _sort_findings,
    _collect_findings, _dispatch_candidate, _propose_checked, _gate_manual_proposal,
    _run_system_attempt, _run_code_attempt, _run,
)
from agent_stack.apps.life_cli import (  # noqa: F401
    revert, cmd_status, acquire_lock, main,
)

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
