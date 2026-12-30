"""归档、待人工清单、apt 请求、预算/退避/清理与动作白名单（自 scripts/life.py 拆出）。"""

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


def archive(aid: str, proposal: dict, verdict: dict, integ: dict,
            finding_id: str = "", finding_title: str = "") -> None:
    rec = {
        "attempt": aid,
        "ts": _H().now(),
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
    rec["score"] = _H().FITNESS.score_of(
        rec.get("verdict"), bool(rec.get("integrated")),
        rec.get("confidence"), rounds=int(rec.get("rounds") or 1),
        kind=rec.get("kind") or "")
    _H().ARCHIVE.mkdir(parents=True, exist_ok=True)
    with (_H().ARCHIVE / f"{date.today().isoformat()}.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    _H().FITNESS.record(aid, rec.get("problem") or "", rec.get("kind") or "",
                   rec["score"], verdict=rec.get("verdict") or "",
                   integrated=bool(rec.get("integrated")),
                   rounds=int(rec.get("rounds") or 1),
                   path=_H().LIFE / "fitness.jsonl")


def record_needs_human(aid: str, proposal: dict, reason: str) -> None:
    """把「这件事得人来」写进待办清单。

    为什么单独立一份：manual 的语义是"系统判断这件事不该自己做"，这个判断
    本身是对的。但判断完就把信息丢进 archive 了——人得翻归档才知道有什么
    在等自己。实测 2026-11-01：`agent-stack status` 完全看不出有 7 件事
    卡在人这边，而系统每轮都在"没有新的、值得动手的问题"。

    去重按 problem：同一个问题只留最新一条（重复提没意义），
    但保留 first_seen，能看出它等了多久。
    """
    _H().NEEDS_HUMAN.parent.mkdir(parents=True, exist_ok=True)
    from agent_stack.flow.human_decision import build_decision
    problem = str(proposal.get("problem") or "")[:200]
    needs = str(proposal.get("needs") or "")
    rec = {
        "at": _H().now(),
        "attempt": aid,
        "kind": "life-manual",
        "problem": problem,
        "reason": reason[:300],
        "needs": needs,
        "frozen_hit": proposal.get("frozen_hit") or [],
        # 结构化决策：系统判断不该自己做，请人拍板做/不做；
        # needs 原文作问题（为空退回 problem），不编造细节。
        "decision": build_decision(
            question=(needs or problem or "这件事需要你决定")[:200],
            options=[
                {"id": "do_it", "label": "我来处理",
                 "effect": "记录决定并关闭提醒；事情由你处理，"
                           "系统不自动执行"},
                {"id": "decline", "label": "不做",
                 "effect": "记录不做决定并关闭提醒；"
                           "系统不再就此事自动推进"},
            ],
            default_if_no_decision="事情一直挂着等你拍板，"
                                   "系统不自动执行"),
    }
    old: list[dict] = []
    if _H().NEEDS_HUMAN.is_file():
        for line in _H().NEEDS_HUMAN.read_text(encoding="utf-8", errors="replace").splitlines():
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
    _H().NEEDS_HUMAN.write_text(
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
    if not _H().ARCHIVE.is_dir():
        return out
    for f in sorted(_H().ARCHIVE.glob("*.jsonl"))[-7:]:
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                out.append(json.loads(line).get("problem") or "")
            except Exception:  # noqa: BLE001  # noqa: swallow（档案坏行跳过，其余问题照样列出来）
                pass
    return [x for x in out if x][-limit:]


def read_apt_request(attempt_dir: Path) -> list[str]:
    """读实现者留下的 `apt-request.txt`（一行一个包名，# 开头是注释）。

    为什么用文件而不是让它直接 apt：沙箱里 `sudo` 被 `no_new_privs` 挡住
    （实测 `sudo: The "no new privileges" flag is set`），它物理上装不了系统包。
    硬给它 root 等于把沙箱拆了——而沙箱是"改坏了能回滚"的前提。
    所以改成**它申请、外层代劳**：沙箱里写文件是允许的，装包在外面走
    priv-exec（唯一特权入口，带 denylist 和回滚记录）。
    """
    p = Path(attempt_dir) / _H().APT_REQUEST
    try:
        raw = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out: list[str] = []
    for line in raw.splitlines():
        t = line.split("#", 1)[0].strip()
        if not t or t in out:
            continue
        if not _H()._PKG_RE.match(t):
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
        r = _H().PEXEC.run(["sudo", "-n", "/usr/local/bin/priv-exec", "apt-install", pkg],
                      capture_output=True, text=True, timeout=600)
        tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()
        if r.returncode != 0:
            print(f"            ! apt 装 {pkg} 失败：{(tail[-1] if tail else '')[:110]}")
            continue
        chk = _H().PEXEC.run(["dpkg", "-s", pkg], capture_output=True, text=True, timeout=30)
        if chk.returncode == 0:
            print(f"            + apt 已装 {pkg}")
            ok.append(pkg)
    return ok


def user_busy() -> tuple[bool, str]:
    """人在用吗？用的话后台任务必须让路——用户的额度优先。

    让路窗口来自限额面板 `user_busy_grace_s`。原来 user-activity.py 里硬写
    600 秒、面板那个滑块不接任何东西——是假旋钮，不是可调参数。
    """
    try:
        grace = int(_H().cfg().get("user_busy_grace_s") or 600)
        r = _H().PEXEC.run([sys.executable, str(_H().USER_ACTIVITY), "why"],
                           capture_output=True, text=True, timeout=10,
                           env={**os.environ, "USER_ACTIVE_TTL": str(grace)})
        return r.returncode == 0, (r.stdout or "").strip()
    except Exception:  # noqa: BLE001  # noqa: swallow（用户活跃探针跑不起来按不忙处理，自主轮次照常推进）
        return False, ""


def attempts_today(st: dict) -> int:
    """今天用了几次。

    支持 `budget_reset_at`：修掉根因之后，之前的失败尝试不该继续占额度
    （实测 12 次里 8 次是同一个 bug 造成的），但从这里开始重新计数，
    历史记录仍然保留在 attempts 里可查。
    """
    today = date.today().isoformat()
    reset = str(_H().cfg().get("budget_reset_at") or "")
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
    dirs = sorted((p for p in _H().ATTEMPTS.iterdir() if p.is_dir()),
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
    for f in sorted(_H().ARCHIVE.glob("*.jsonl"))[-5:]:
        try:
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                rec = json.loads(line)
                if (rec.get("finding") or "") != fid:
                    continue
                try:
                    when = datetime.strptime(rec.get("ts") or "", "%Y-%m-%d %H:%M:%S").timestamp()
                except Exception:  # noqa: BLE001  # noqa: swallow（archive里坏时间戳记0不算近期命中，其余行继续扫）
                    when = 0
                if when >= cutoff:
                    return True
        except Exception:  # noqa: BLE001  # noqa: swallow（归档文件读不动就跳过它，只是少一个"近期已做过"的证据）
            continue
    # 状态里的 attempts 也记了 finding（archive 可能被轮转掉）
    try:
        for x in (_H().load_state().get("attempts") or [])[-60:]:
            if (x.get("finding") or "") != fid:
                continue
            try:
                when = datetime.strptime(x.get("at") or "", "%Y-%m-%d %H:%M:%S").timestamp()
            except Exception:  # noqa: BLE001  # noqa: swallow（state里坏时间戳记0不算近期尝试，其余记录继续比对）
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
    for f in sorted(_H().ARCHIVE.glob("*.jsonl"))[-5:]:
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
                except Exception:  # noqa: BLE001  # noqa: swallow（归档记录坏时间戳记0，冷却判定只认能解析的时间）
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
    for f in sorted(_H().ARCHIVE.glob("*.jsonl"))[-5:]:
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
        for x in (_H().load_state().get("attempts") or [])[-60:]:
            if not _same(x):
                continue
            try:
                when = datetime.strptime(x.get("at") or "",
                                         "%Y-%m-%d %H:%M:%S").timestamp()
            except Exception:  # noqa: BLE001  # noqa: swallow（attempts里坏时间戳记0，latest只取能解析的记录）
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
        (_H().ATTEMPTS, keep_attempts, "*"),
        (_H().FINDINGS, keep_findings, "*.json"),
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
        d = json.loads((_H().STACK / "config" / "actions.json")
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
    if need in _H().MANUAL_NEEDS:
        return (f"需要 {need} 级权限——内核/网络层的改动不在任何白名单的覆盖范围内，"
                f"也不该由自主循环做（一次误操作整机失联，且没有可回滚的检查点）。"
                f"交给人。")
    acts = _H().actions_whitelist()
    act = _H()._NEED_ACTIONS.get(need)
    if act and act in acts:
        return ""                       # 白名单里有对应动作 → 走正常流程
    have = "、".join(sorted(acts)[:12]) or "（白名单读不到）"
    if act:
        return (f"需要 {need} 级权限，但 `{act}` 不在 `config/actions.json` 里"
                f"（现有动作：{have}）。把它登记进白名单后即可自主执行；"
                f"现在交给人，不烧一轮实现+审计。")
    return (f"需要 {need} 级权限，`config/actions.json` 里没有对应动作类别"
            f"（现有动作：{have}）。直接交给人，不烧一轮实现+审计。")
