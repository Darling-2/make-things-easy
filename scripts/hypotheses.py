"""hypotheses.py — 把好奇提出的假设真的跑一遍。

为什么必须有这个文件
--------------------
之前 `curiosity.py` 只写不验：`~/life/hypotheses.jsonl` 里躺了 5 条假设，
`stats()['tested']` 恒为 0。**假设不验证就只是散文**——它比不探索更糟，
因为它让人以为"已经想过了"，实际什么都没确认。

分工：
    curiosity.py   提假设（带一条可执行命令 test_cmd）
    hypotheses.py  跑那条命令，把结果写进 hypothesis-results.jsonl，
                   再让模型对照 expected 判 confirm / refute / inconclusive

安全
----
`test_cmd` 是**模型写的字符串**，绝不能 shell=True 直接跑。两道闸：
  1. `sandbox.refuse_reason()` —— 词表拦截特权/越界动作（sudo、systemctl…）；
  2. `sandbox.wrap()` —— 进 bwrap，仓库只读，写操作落到临时 overlay。
跑不动就记 failed，**不重试**：重试一条本来就错的命令只是再烧一次时间。

为什么 test_cmd 可能为空
------------------------
模型经常给不出可执行命令，只给一段"先实现 A 再实现 B"的计划。
这种情况记 `no-cmd` 而不是判失败——**它是信息**：说明这条假设目前
不可测，`stats()['untestable']` 会把它算进去，方便日后回头看是
假设提得太虚，还是缺一个测量工具。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.ports import exec as PEXEC  # 唯一执行实现
from agent_stack.runtime.paths import home as _paths_home, life_dir

from agent_stack.core.jsonx import extract_json  # core 层纯函数，不回指 life
from agent_stack.core import token_budget as _TB

HOME = _paths_home()
# 仓库根：优先 env，否则按本文件定位（写死 ~/agent-stack 会在仓库不在
# 默认位置时把验证命令的 cwd 指到不存在的目录，命令全部 rc=126）。
STACK = Path(os.environ.get("AGENT_STACK_ROOT")
             or Path(__file__).resolve().parents[1])
LIFE = life_dir()
HYPOTHESES = LIFE / "hypotheses.jsonl"
RESULTS = LIFE / "hypothesis-results.jsonl"

# 一条验证命令最多跑多久。好奇的假设都要求 ≤60 秒，这里留一点余量；
# 再长就不是"验证"而是"实验"，不该在闲时跑。
TIMEOUT = 90

VERDICTS = ("confirm", "refute", "inconclusive", "failed", "timeout",
            "refused", "no-cmd")


# ── 读 ────────────────────────────────────────────────────────
#
# 所有读取都接受一个可选的 hyp_path。为什么：测试会把
# `curiosity.HYPOTHESES` 指到临时目录，如果这里硬编码生产路径，
# `curiosity.stats()` 转发过来就会读到真实文件——测试于是"通过"了，
# 但测的是生产数据。实测踩过一次同类坑（test-providers 把冷却写进
# 生产状态，导致真系统用不了最好的模型）。
def _results_path(hyp_path: Path | None = None) -> Path:
    """结果文件和假设文件放同一个目录，这样指哪读哪，不用改两处。"""
    if hyp_path is None:
        return RESULTS
    return Path(hyp_path).parent / "hypothesis-results.jsonl"


def load(hyp_path: Path | None = None) -> list[dict]:
    """所有提过的假设（按提出顺序）。坏行跳过，不因一行坏了全盘读不出。"""
    path = Path(hyp_path) if hyp_path is not None else HYPOTHESES
    out: list[dict] = []
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except Exception:  # noqa: BLE001  # noqa: swallow（台账坏行跳过：那条假设这轮不出现在候选里，文件修好后它还在）
            continue
        if isinstance(d, dict) and d.get("id"):
            out.append(d)
    return out


def results(hyp_path: Path | None = None) -> dict[str, dict]:
    """id → 最近一次验证结果。同一 id 多次验证时后写的覆盖先写的。"""
    path = _results_path(hyp_path)
    out: dict[str, dict] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            d = json.loads(line)
        except Exception:  # noqa: BLE001  # noqa: swallow（验证结果坏行跳过：对应假设会被当作「没验证过」而重测一次）
            continue
        if isinstance(d, dict) and d.get("id"):
            out[d["id"]] = d
    return out


def pending(limit: int = 3, hyp_path: Path | None = None) -> list[dict]:
    """还没验过、且**本来就说值得试**的假设，最早提的优先。

    只挑 worth_trying 的：模型自己都判"不值得试"的假设，跑它只是
    消耗电量来证明一句它已经说过的话。
    """
    done = results(hyp_path)
    out = [h for h in load(hyp_path)
           if h.get("id") not in done
           and h.get("worth_trying")
           and h.get("local_feasible", True)]
    return out[:limit]


# ── 写 ────────────────────────────────────────────────────────
def _record(rec: dict, hyp_path: Path | None = None) -> None:
    try:
        path = _results_path(hyp_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001  # noqa: swallow（写不下不影响返回值）
        pass


# ── 判读 ──────────────────────────────────────────────────────
CMD_SCHEMA = """只输出 JSON：{"cmd":"一条 bash 命令；实在写不出就空字符串",
"why":"一句话说明它测什么、怎么判真假"}"""

# 模型有时会给**占位符**而不是命令：`...`、`…`、`<command>`、`TODO`。
# 实测（2026-10-31 02:18）一条 `...` 被当成真命令执行，rc=127
# "not found"，结果被记成 failed——看起来像"命令跑挂了"，实际是模型
# 根本没写命令。这种噪声会污染失败率，也会让下一次提案看到假证据。
JUNK_CMD = re.compile(r"^\s*(?:\.{2,}|…+|todo|tbd|n/?a|<[^>]*>|\{[^}]*\})\s*$",
                      re.IGNORECASE)


def _usable(cmd: str) -> bool:
    return bool(cmd) and not JUNK_CMD.match(cmd)


def propose_cmd(chat, h: dict) -> tuple[str, str]:
    """把"步骤描述"压成一条能跑的命令。

    为什么需要这一步：实测（2026-10-31 02:10）好奇连续给出有价值的假设，
    但 `test_cmd` 全是空字符串——模型更愿意写"1. 统计… 2. 补标签… 3. 比较…"
    这种步骤，而不是一条命令。结果 9 条假设里 5 条直接判 `no-cmd`，
    验证率永远是 0，等于没验。

    给一次机会把步骤压成命令，成本一次调用，换的是"假设可测"。
    """
    prompt = (
        "## 任务\n"
        "有人提了一条假设，但只给了**步骤描述**，没有给出可执行命令。\n"
        "请把它压成**一条**能在这台机器上直接跑完的 bash 命令。\n\n"
        f"## 假设\n{h.get('hypothesis') or '（无）'}\n\n"
        f"## 预期看到什么\n{h.get('expected') or '（无）'}\n\n"
        f"## 原来的步骤描述\n{h.get('test') or '（无）'}\n\n"
        "## 硬约束\n"
        "- 只读：不改文件、不装包、不联网、不用 sudo、不碰 systemd/docker；\n"
        "- ≤60 秒跑完；cwd 是仓库根（用相对路径）；\n"
        "- 输出要能判断真假：一个数字，或者 PASS/FAIL；\n"
        "- **不要写 `echo PASS` 这类永远为真的命令**——那不是验证，是自欺，"
        "会被判 inconclusive 并浪费一次机会；\n"
        "- 如果这条假设在本机根本测不了（需要跑两套系统、需要外部流量、"
        "需要人肉标注），cmd 留空字符串，并在 why 里说清楚缺什么。\n\n"
        + CMD_SCHEMA
    )
    raw = chat(prompt, 90, _TB.JSON_TOKENS)
    if not raw or str(raw).startswith("__ERROR__"):
        return "", "压缩命令失败：上游没给结果"
    d = extract_json(raw)
    if not d:
        return "", "压缩命令失败：模型返回的不是 JSON"
    cmd = str(d.get("cmd") or "").strip()
    if cmd and not _usable(cmd):
        return "", f"模型给的是占位符而不是命令（{cmd[:20]}）"
    return cmd, str(d.get("why") or "")


JUDGE_SCHEMA = """只输出 JSON：{"verdict":"confirm|refute|inconclusive",
"why":"一句话，说明命令输出怎么支持这个判断"}"""


def judge_verdict(chat, h: dict, output: str) -> str:
    """拿命令的真实输出，对照 expected 判一次。

    为什么不让调用方猜：rc==0 只证明"命令跑通了"，不证明"假设成立"。
    这两件事混为一谈，就是又一次"看起来验过了"。
    """
    prompt = (
        "## 任务\n"
        "有人提了一条假设，并给了一条命令来验证它。命令已经跑完，"
        "下面给出真实输出。请判断：**这条输出支持假设成立吗？**\n\n"
        f"## 假设\n{h.get('hypothesis') or '（无）'}\n\n"
        f"## 预期\n{h.get('expected') or '（无）'}\n\n"
        f"## 命令\n`{h.get('test_cmd') or ''}`\n\n"
        f"## 真实输出（已截断）\n```\n{output or '（空）'}\n```\n\n"
        "## 判定规则\n"
        "- confirm：输出**确实**符合预期，假设被支持；\n"
        "- refute：输出明确不符合预期，假设被推翻；\n"
        "- inconclusive：输出和假设**没关系**（比如命令只是打印了文件内容、"
        "跑了个无关的测试、或者输出为空）。**这种情况最常见，也最该诚实**——"
        "不要因为\"命令成功退出\"就判 confirm。\n"
        "- **`echo PASS` / `echo 成立` 这类永远为真的命令，一律判 inconclusive**。"
        "输出的字面内容和假设是否成立无关；只看它说了什么，就等于让验证"
        "自己给自己发合格证。\n\n"
        + JUDGE_SCHEMA
    )
    raw = chat(prompt, 90, _TB.JSON_TOKENS)
    if not raw or str(raw).startswith("__ERROR__"):
        return "inconclusive"
    d = extract_json(raw)
    v = str((d or {}).get("verdict") or "").strip().lower()
    return v if v in ("confirm", "refute", "inconclusive") else "inconclusive"


# ── 跑一条 ────────────────────────────────────────────────────
def _early_result(rec: dict, verdict: str, why: str,
                  hyp_path: Path | None) -> dict:
    """命令不可执行/被拒等早退分支统一落账并返回。"""
    rec.update(verdict=verdict, rc=None, out="", secs=0.0, why=why)
    _record(rec, hyp_path)
    return rec


def _execute_test_cmd(cmd: str, timeout: int, t0: float
                      ) -> tuple[int | None, str, str, str, float]:
    """沙箱执行验证命令，返回 (rc, 截断输出, 初始 verdict, 沙箱说明, 耗时)。

    超时不靠异常判断：ExecPort 契约是永不抛异常、用 rc=124/timed_out 表达。
    """
    import sandbox as SB

    argv, note = SB.wrap(cmd, STACK, writable_wd=False)
    rc: int | None = None
    out = ""
    verdict = "failed"
    try:
        p = PEXEC.run(argv, cwd=str(STACK), timeout=timeout)
        rc = p.rc
        out = ((p.out or "") + (p.err or "")).strip()
        if p.timed_out or rc == 124:
            rc, out, verdict = None, f"超时 {timeout}s 未结束", "timeout"
        else:
            verdict = "failed" if rc != 0 else "ran"
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（假设验证进程起不来记failed并保留异常文本，结果不算通过）
        rc, out, verdict = None, f"{type(exc).__name__}: {exc}", "failed"
    secs = round(time.time() - t0, 1)
    return rc, out[-1200:], verdict, note, secs


def run_one(h: dict, chat=None, timeout: int = TIMEOUT,
            hyp_path: Path | None = None) -> dict:
    """跑一条假设的验证命令，记录结果，返回结果字典。"""
    hid = str(h.get("id") or "")
    cmd = str(h.get("test_cmd") or "").strip()
    rec: dict = {"id": hid, "at": datetime.now().isoformat(timespec="seconds"),
                 "hypothesis": (h.get("hypothesis") or "")[:300],
                 "test_cmd": cmd}

    # 没给命令但有模型可用 → 请它把步骤压成一条命令（一次机会）。
    if not cmd and chat is not None:
        got, note = propose_cmd(chat, h)
        if got:
            cmd = got
            rec["test_cmd"] = cmd
            rec["cmd_from"] = "propose_cmd"
        else:
            rec["cmd_why"] = note

    if not cmd:
        return _early_result(
            rec, "no-cmd",
            rec.get("cmd_why") or "模型没给出可执行命令，只有步骤描述",
            hyp_path)

    if not _usable(cmd):
        return _early_result(
            rec, "no-cmd", f"命令是占位符，不能执行（{cmd[:20]}）", hyp_path)

    import sandbox as SB

    why = SB.refuse_reason(cmd)
    if why:
        return _early_result(rec, "refused", why, hyp_path)

    t0 = time.time()
    rc, out, verdict, note, secs = _execute_test_cmd(cmd, timeout, t0)

    # 跑通了才有资格谈"假设成立与否"。跑挂了就记 failed，不判读——
    # 让模型对着一段报错去猜结论，只会得到一段编出来的因果。
    if verdict == "ran" and chat is not None:
        verdict = judge_verdict(chat, h, out)

    rec.update(verdict=verdict, rc=rc, out=out, secs=secs, sandbox=note)
    _record(rec, hyp_path)
    return rec


# ── 统计 ──────────────────────────────────────────────────────
def stats(hyp_path: Path | None = None) -> dict:
    """转化率：提了多少、验了多少、其中多少被支持。

    这是"好奇到底有没有用"的唯一硬指标。长期 tested=0 说明好奇在
    产出噪音，该降权而不是加大力度。
    """
    hs = load(hyp_path)
    res = results(hyp_path)
    total = len(hs)
    tested = sum(1 for v in res.values()
                 if v.get("verdict") in ("confirm", "refute", "ran"))
    confirmed = sum(1 for v in res.values() if v.get("verdict") == "confirm")
    untestable = sum(1 for v in res.values() if v.get("verdict") == "no-cmd")
    # 命令跑了但判不出真假（比如 `ls | grep -q` 这种恒真的命令）。
    # 必须单列：它既不是"验过了"也不是"测不了"，混进任何一边都会让
    # 转化率说谎——实测 02:11 两条都判了 inconclusive，如果只统计
    # tested/untestable，这两条会凭空消失。
    inconclusive = sum(1 for v in res.values() if v.get("verdict") == "inconclusive")
    return {"hypotheses": total, "tested": tested, "confirmed": confirmed,
            "untestable": untestable, "inconclusive": inconclusive,
            "rate": round(tested / total, 2) if total else 0.0}
