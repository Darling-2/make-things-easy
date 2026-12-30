"""提议前置资料：文档漂移、仓库/技能清单、历史失败上下文与模型名额分配（自 scripts/life.py 拆出）。"""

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

from agent_stack.apps.life_runtime import host as _H


def docs_mismatches(limit: int = 6) -> list[dict]:
    """文档里写的、实际不成立的命令/参数。实现在 `scripts/docscheck.py`。

    为什么抽出去：`explorer.py` 的 docs-drift 规则也要用它，而 explorer 一旦
    `import life`，`life → idle → explorer → life` 就成了导入环
    （`tests/test-architecture.py` 的「导入图无环」会红）。
    docscheck 是叶子模块（只依赖标准库 + ports），两边都能安全依赖。
    """
    import docscheck
    return docscheck.docs_mismatches(limit, stack=_H().STACK)


def mission() -> str:
    """常驻使命。每一轮都注入，让它围绕长期目标而不是随机发现做决策。"""
    try:
        t = _H().MISSION.read_text(encoding="utf-8").strip()
        return t[:3500]
    except Exception:  # noqa: BLE001  # noqa: swallow（常驻使命文件读不到返回空串，本轮提案少一份使命注入）
        return ""


def repo_inventory(limit: int = 90) -> str:
    """真实存在的文件清单。

    没有这个，提议模型会编出不存在的路径（实测：它发明了
    `config/sections/omniroute.yaml` 和一个 `worker_threads` 参数，
    结果实现者在文件系统里找不到东西，白跑四分钟）。
    把事实摆在它面前，比事后审计驳回便宜得多。
    """
    out = _H()._git_out(["ls-files"], timeout=10)
    files = [f for f in out.splitlines()
             if any(f.startswith(p) for p in _H().cfg()["allowed_paths"])]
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
    base = _H().HOME / ".hermes" / "skills"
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
    a = _H()._tokens(proposal.get("problem") or "")
    b = _H()._tokens(finding.get("title") or "") | _H()._tokens(finding.get("evidence") or "")
    if not a or not b:
        return False          # 判不了就不拦
    return not (a & b)


def _write_last_failure(integ: dict) -> None:
    """把这次落地失败的可执行证据存下来，给下一次提案看。"""
    try:
        _H().LIFE.mkdir(parents=True, exist_ok=True)
        (_H().LIFE / "last-failure.json").write_text(json.dumps({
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
    p = _H().LIFE / "last-failure.json"
    if not p.exists():
        return ""
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        at = datetime.fromisoformat(str(d.get("at") or ""))
        if (datetime.now() - at).total_seconds() > max_age_h * 3600:
            return ""
    except Exception:  # noqa: BLE001  # noqa: swallow（校验缓存读坏或过期都返回空串，提案不引用旧校验结果）
        return ""
    checks = "\n".join(f"  {c}" for c in (d.get("checks") or [])) or "  （无）"
    return (
        "## 上一轮落地失败的证据（可能是同类工作，也可能无关）\n"
        "上一轮有改动**没通过验证、已回滚**。如果这次要做的是同一类事，"
        "**必须避免同样的错**；如果无关，忽略这段。\n"
        f"- 原因：{d.get('why') or '（无）'}\n"
        f"- 各条验证命令的真实结果：\n{checks}\n"
    )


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
        e = _H().LLM.acquire(agent=agent, hermes_only=True,
                        max_p95_ms=int(budget_s * 1000) if budget_s else 0)
        return str((e or {}).get("model") or "")
    except Exception as exc:  # noqa: BLE001
        # 退回旧分配器：policy 读不到排序表时，至少还有一条能用的链。
        print(f"[warn] policy 选型失败（{type(exc).__name__}），退回 model-allocator")
    try:
        r = _H().PEXEC.run(
            [sys.executable, str(_H().ALLOCATOR), "alloc", task_type,
             "--agent", agent, "--priority", priority],
            capture_output=True, text=True, timeout=15,
        )
        out = (r.stdout or "").strip()
        return out.splitlines()[-1].strip() if out else ""
    except Exception:  # noqa: BLE001  # noqa: swallow（模型分配器调用失败返回空串，提案走默认模型选择）
        return ""


def release_model(agent: str) -> None:
    try:
        _H().LLM.release(agent)
        return
    except Exception:  # noqa: BLE001  # noqa: swallow（policy 不可用时退回旧租约）
        pass
    try:
        _H().PEXEC.run([sys.executable, str(_H().ALLOCATOR), "release", agent],
                       capture_output=True, timeout=10)
    except Exception:  # noqa: BLE001  # noqa: swallow（退回旧租约脚本 release；再失败也放行——租约本来就会到期回收）
        pass


def review_model(exclude: str = "") -> str:
    """审计用的模型：从 review 链里挑，且必须和实现者不同。

    同一个模型给自己写的东西打分系统性偏高（self-preference bias），
    所以"不同"不是偏好，是有效性前提。
    """
    try:
        c = json.loads(_H().MODELS_CFG.read_text(encoding="utf-8"))
        chain = ((c.get("task_types") or {}).get("review") or {}).get("chain") or []
    except Exception:  # noqa: BLE001  # noqa: swallow（review链配置读不到按空链处理，不拿同模型给自己打分）
        chain = []
    for m in chain:
        if m and m != exclude:
            return m
    return _H().cfg().get("auditor_model", "")
