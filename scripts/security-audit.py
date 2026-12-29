#!/usr/bin/env python3
"""供应链扫描（due.py `security_audit` 任务的执行体）。

为什么要有这个壳
----------------
`hermes` 用退出码表达"发现了漏洞"。实测 2026-11-06：扫描本身 2 秒跑完、
吐出合法 JSON（109 个组件 / 127 条发现 / 其中 7 条 CRITICAL），退出码 1。
而 due.py 对 rc 的读法是"这个任务有没有跑成"，于是 `~/life/due.json` 里
挂着 `last_rc: 1`，`agent-stack doctor` 把它汇报成
「最近一次维护失败：security_audit(rc=1)」。

两个后果：
  · 红的位置不对。要人处理的是那 7 条 CRITICAL（pillow 12.3.0 的堆溢出与
    Ghostscript 参数注入、PyJWT 2.13.0 的算法混淆绕过、certifi 打包了
    私钥已泄露的中间 CA），但它们只在 journal 里，被"维护失败"盖住；
  · 一个"看着永远修不好"的红会训练人去忽略红——和 `sessions_optimize`
    当年恒红同一种病，只是病因不是前提写错，是两套 rc 语义没对齐。

这里把语义拆开：**rc 只说扫描器的事**（跑通 = 0，跑不通 = 非 0）；
**有 CRITICAL 就走 needs-human**。那是这套系统已有的"该你来"出口，而
升 pillow 12 → 13 这种大版本本来就该人点头，不该由维护任务自动做。

去重按 CRITICAL 命中的 (包, 版本) 集合签名：同一个洞每周重扫不该每周
多一行待办；升级之后签名变了，自然成为新的一条。

**只加行、不重写整张清单**：`flow._escalate_failed` 对同一个文件做读改写，
这里要是也用 `write_lines`，两边交错就会把对方的待办整批抹掉。
"""
from __future__ import annotations

import os
import sys
from collections import Counter
from datetime import datetime
from hashlib import sha1
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "src"))
sys.path.insert(0, str(_ROOT / "scripts"))

from agent_stack.core.jsonx import extract_json  # noqa: E402
from agent_stack.ports import exec as PEXEC      # noqa: E402
from agent_stack.ports import state as PSTATE    # noqa: E402

HOME = Path(os.environ.get("AGENT_STACK_HOME") or Path.home())
HERMES = os.environ.get("HERMES_BIN", str(HOME / ".local" / "bin" / "hermes"))
LIFE = HOME / "life"
NEEDS_HUMAN = LIFE / "needs-human.jsonl"

ORDER = ("CRITICAL", "HIGH", "MODERATE", "LOW", "UNKNOWN")


def _sev_counts(findings: list[dict]) -> Counter:
    return Counter(str(x.get("severity") or "UNKNOWN").upper() for x in findings)


def _critical_targets(findings: list[dict]) -> list[dict]:
    """按 (包, 版本) 归并 CRITICAL，附上"升到哪"。

    一个包常挂多条公告（pillow 一家 5 条 CRITICAL），待办里按公告列会把
    "要动几个包"数成"要动几条"——要点头的是包，不是公告号。
    """
    out: dict[str, dict] = {}
    for x in findings:
        if str(x.get("severity") or "").upper() != "CRITICAL":
            continue
        key = f"{x.get('package')}=={x.get('version')}"
        rec = out.setdefault(key, {"pkg": key, "vulns": [], "fixed": []})
        rec["vulns"].append(str(x.get("vuln_id") or ""))
        for v in x.get("fixed_versions") or []:
            if v not in rec["fixed"]:
                rec["fixed"].append(v)
    return sorted(out.values(), key=lambda r: r["pkg"])


def _scanner_available() -> bool:
    import shutil
    return Path(HERMES).is_file() or bool(shutil.which(HERMES))


def _parse_audit_result(r):
    """解析 hermes 输出；解析失败时打印错误并返回 None。"""
    doc = extract_json(r.out)
    if not isinstance(doc, dict) or "findings" not in doc:
        # 扫描器没跑成：没有可解析的结果就是没有结果，和退出码无关。
        # rc=0 但吐不出 JSON 也要报红——那比 rc=1 更像坏了。
        print(f"供应链扫描没跑成（hermes rc={r.rc}）：\n"
              f"{(r.err or r.out or '（无输出）')[:400]}")
        return None
    return doc


def _print_scan_summary(doc: dict, findings: list[dict], sev: Counter) -> None:
    print(f"供应链扫描：{doc.get('total_components_scanned', '?')} 个组件 · "
          f"{len(findings)} 条发现 · "
          + "  ".join(f"{s}={sev[s]}" for s in ORDER if sev[s]))


def _drop_watched(targets: list[dict]):
    """剔除已在上游盯梢台账里的包。

    返回 (targets, exhausted)：台账读不到时按未盯梢处理（exhausted=False），
    宁可多记一条待人工。
    """
    try:
        _watched = {str(x.get("pkg") or "").lower()
                    for x in PSTATE.JsonState(LIFE).read_lines("upstream-watch.jsonl")
                    if isinstance(x, dict)}
        _skipped = [t for t in targets
                    if str(t.get("pkg") or "").lower() in _watched]
        if _skipped:
            print("  已在上游盯梢（watch），不重复记待人工："
                  + ", ".join(t["pkg"] for t in _skipped))
        targets = [t for t in targets
                   if str(t.get("pkg") or "").lower() not in _watched]
        return targets, not targets
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（盯梢台账读不到按未盯梢处理：宁可多记一条待人工）
        print(f"  （盯梢台账读不到：{type(exc).__name__}）")
        return targets, False


def _print_critical(targets: list[dict]) -> None:
    print("  CRITICAL 命中：" + ", ".join(
        f"{t['pkg']}（{len(t['vulns'])} 条公告，升到 "
        f"{'/'.join(t['fixed']) or '?'}）" for t in targets))


def _signature_seen(state, sig: str) -> bool:
    seen = {str(x.get("sig") or "") for x in state.read_lines(NEEDS_HUMAN.name)}
    return sig in seen


def _build_record(targets: list[dict], sig: str, at: str) -> dict:
    from agent_stack.flow.human_decision import build_decision
    pkgs = "、".join(t["pkg"] for t in targets)
    return {
        "at": at, "first_seen": at, "sig": sig,
        "problem": f"供应链扫描：{len(targets)} 个包有 CRITICAL 漏洞",
        "reason": "升级要动的是这套系统正在用的运行时（pillow 12→13 是大版本，"
                  "PyJWT 关系到网关鉴权），维护任务不该自己点头。"
                  "逐包：agent-stack doctor 之外看 `python3 scripts/security-audit.py`",
        "needs": "人的决定：逐个升 / 认了这个风险再挂起 / 换掉依赖",
        "kind": "supply-chain",
        "decision": build_decision(
            question=f"{len(targets)} 个包有 CRITICAL 漏洞（{pkgs}），"
                     "怎么处置？",
            options=[
                {"id": "upgrade", "label": "逐个升级",
                 "effect": "记录升级决定；升级由维护流程/人执行，"
                           "本条提醒关闭后扫描仍会复核"},
                {"id": "accept_risk", "label": "认了这个风险",
                 "effect": "记录认风险决定并关闭提醒；漏洞仍在，"
                           "下轮扫描同 sig 不再重复报"},
                {"id": "replace", "label": "换掉依赖",
                 "effect": "记录换依赖决定；替换工作另行立项，"
                           "本条提醒关闭"},
            ],
            default_if_no_decision="不升级、不换依赖，漏洞保持现状，"
                                   "提醒一直挂着"),
        "packages": [t["pkg"] for t in targets],
        "upgrade_to": {t["pkg"]: t["fixed"] for t in targets},
    }


def _append_needs_human(state, rec: dict) -> bool:
    """写入待人工清单；盘满/权限等失败时打印并返回 False。"""
    if not state.append(NEEDS_HUMAN.name, rec):
        print("  ! 待人工清单写不进去（盘满/权限？）——上面那行是这次唯一的记录")
        return False
    return True


def _notify_critical(targets: list[dict]) -> None:
    try:
        import notify as NOTIFY
        NOTIFY.send(f"🔴 供应链：{len(targets)} 个包有 CRITICAL 漏洞\n"
                    + "、".join(t["pkg"] for t in targets),
                    event="needs-human:supply-chain", dedupe_h=168)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（没配推送平台就只是不推，清单已经落了）
        print(f"  （推送没发出去：{type(exc).__name__}）")


def main() -> int:
    if not _scanner_available():
        # 扫描器未安装 ≠ 扫描失败：别把"没配 hermes"写成 due 的维护红，
        # 那会训练人忽略真正的 CRITICAL 告警。
        print(f"供应链扫描器不可用（{HERMES}），本轮跳过（非维护失败）。")
        return 0
    r = PEXEC.run([HERMES, "security", "audit", "--json"], timeout=600)
    doc = _parse_audit_result(r)
    if doc is None:
        return 1

    findings = doc.get("findings") or []
    sev = _sev_counts(findings)
    _print_scan_summary(doc, findings, sev)
    targets = _critical_targets(findings)
    if not targets:
        return 0
    # v6.5.2：已被自愈盯梢的包不再写待人工——它们在 upstream-watch.jsonl
    # 里自动盯上游、解锁即自愈，人的注意力卡不放这类事。
    targets, exhausted = _drop_watched(targets)
    if exhausted:
        return 0

    _print_critical(targets)

    sig = sha1("|".join(t["pkg"] for t in targets).encode()).hexdigest()[:12]
    state = PSTATE.JsonState(LIFE)
    if _signature_seen(state, sig):
        print(f"  已进过待人工清单（签名 {sig}），不重复记")
        return 0

    at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rec = _build_record(targets, sig, at)
    if not _append_needs_human(state, rec):
        return 0
    print(f"  ↑ 已进待人工清单（agent-stack needs-human，签名 {sig}）")
    _notify_critical(targets)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
