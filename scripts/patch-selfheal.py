#!/usr/bin/env python3
"""patch-selfheal —— 供应链自愈执行器（v6.5.2，用户口径 2026-11-13：全自愈）。

为什么存在
----------
供应链扫描（security-audit.py）此前把 CRITICAL 直接写进待人工清单——那是在
"升级执行器+验证闸+代际回滚"还没有的时期的保守默认。这三样现在都齐了
（hermes pm 的 generations 换代/回滚 + doctor/服务健康/复扫验证链），于是
按章程"能证明不变差就自己做"，把这类事从"等人"降级为"自愈+汇报"：

  扫描 CRITICAL → 定向升 pin → pm lock/install → 验证链
    → 全过：落收据（selfheal.jsonl），收掉对应待人工行
    → 验证不过：自动回滚 pin+lock+install（回到旧代），记失败；
      同一包连续 3 次失败才升级到 needs-human（带失败证据）
  依赖解析不可解（上游 pin 阻塞）→ 转 upstream-watch.jsonl 盯梢台账，
      不占人的注意力卡；watch 模式定期查解锁，解锁即自动走全流程

needs-human 从此只收"自愈试过且失败"的案例——人的注意力留给真正
只有人能做的事。

模式
    （无参）scan+heal：跑 hermes security audit → 逐 CRITICAL 自愈
    watch        上游盯梢：查 upstream-watch.jsonl 里被阻塞的包是否解锁
    --dry-run    只打印计划，不动任何东西

退出码：0=跑通（有无自愈都算通），1=执行器自身故障。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "src"))
sys.path.insert(0, str(_ROOT / "scripts"))

from agent_stack.core.jsonx import extract_json  # noqa: E402
from agent_stack.ports import exec as PEXEC  # noqa: E402
from agent_stack.ports import state as PSTATE  # noqa: E402

def _selfheal_decision(question: str, options: list[dict]) -> dict:
    """自愈升级行的结构化决策（形状单一事实源 flow.human_decision）。"""
    from agent_stack.flow.human_decision import build_decision
    return build_decision(
        question=question, options=options,
        default_if_no_decision="不人工介入，包保持现状，"
                               "提醒一直挂着，自愈不再自动重试该包")


HOME = Path(os.environ.get("AGENT_STACK_HOME") or Path.home())
LIFE = HOME / "life"
NEEDS_HUMAN = "needs-human.jsonl"
SELFHEAL_LEDGER = "selfheal.jsonl"
WATCH_LEDGER = "upstream-watch.jsonl"
FAIL_LIMIT = 3

CFG_PATH = (Path(os.environ.get("AGENT_STACK_ROOT") or _ROOT).expanduser()
            / "config" / "selfheal.json")
DEFAULT_CFG = {
    "hermes": {
        "pyproject": "~/.hermes/hermes-agent/pyproject.toml",
        "bin": "~/.hermes/hermes-agent/.hermes/bin/hermes",
        "restart_units": ["hermes-gateway", "hermes-dashboard"],
        "dashboard_url": "http://127.0.0.1:9119",
    }
}


def _cfg() -> dict:
    try:
        d = json.loads(CFG_PATH.read_text(encoding="utf-8"))
        if isinstance(d, dict) and d:
            return d
    except Exception:  # noqa: swallow（配置缺/坏=用出厂映射：自愈是增强，不因配置炸掉）
        pass
    return DEFAULT_CFG


_SA = None


def _sa():
    """装载扫描器模块（文件名带连字符，import 语句导不进来——用 spec）。"""
    global _SA
    if _SA is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "security_audit",
            Path(__file__).resolve().parents[1] / "scripts" / "security-audit.py")
        _SA = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_SA)
    return _SA


def _scan_targets() -> tuple[list[dict], str, int]:
    """跑 hermes security audit，按 (包,版本) 归并 CRITICAL。复用扫描器的归并逻辑。"""
    cfg = _cfg().get("hermes") or {}
    hermes = os.path.expanduser(os.environ.get("HERMES_BIN")
                                or str(cfg.get("bin") or ""))
    r = PEXEC.run([hermes, "security", "audit", "--json"], timeout=600)
    doc = extract_json(r.out)
    if not isinstance(doc, dict) or "findings" not in doc:
        raise RuntimeError(f"扫描器没跑成（rc={r.rc}）：{(r.err or r.out or '')[:200]}")
    targets = _sa()._critical_targets(doc.get("findings") or [])
    sig = __import__("hashlib").sha1(
        "|".join(t["pkg"] for t in targets).encode()).hexdigest()[:12] if targets else ""
    return targets, sig, int(doc.get("total_components_scanned") or 0)


def _pin_line(pyproject: Path, pkg: str) -> tuple[int, str, str] | None:
    """在 pyproject 里找该包的精确 pin 行。返回 (行号1基, 行原文, pin 现版本)。"""
    want = pkg.lower()
    for i, ln in enumerate(pyproject.read_text(encoding="utf-8").splitlines(), 1):
        import re
        m = re.match(r'\s*"([A-Za-z0-9_.\-]+)(\[[^\]]*\])?==([^;,"]+)', ln)
        if not m:
            continue
        if m.group(1).lower() != want:
            continue
        return i, ln, m.group(3).strip()
    return None


def _bump_pin(pyproject: Path, pkg: str, new_version: str) -> str:
    """把该包的 pin 版本改成 new_version，保留行内 marker/注释。返回旧版本。"""
    found = _pin_line(pyproject, pkg)
    if not found:
        raise RuntimeError(f"{pkg} 在 {pyproject} 里没有精确 pin 行")
    _i, old_line, old_ver = found
    new_line = old_line.replace(f"=={old_ver}", f"=={new_version}", 1)
    if new_line == old_line:
        raise RuntimeError(f"{pkg} pin 替换失败（{old_ver} → {new_version}）")
    lines = pyproject.read_text(encoding="utf-8").splitlines()
    lines[found[0] - 1] = new_line
    with pyproject.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    return old_ver


def _revert_pin(pyproject: Path, pkg: str, old_version: str) -> None:
    _bump_pin(pyproject, pkg, old_version)


def _pick_target_version(fixed: list[str], old: str) -> str | None:
    """从扫描器给的修复版本里挑"比当前新"的最大版本。解析不了就取最大串。"""
    def key(v: str):
        parts = []
        for p in v.split("."):
            head = ""
            for c in p:
                if c.isdigit():
                    head += c
                else:
                    break
            parts.append(int(head) if head else 0)
        return tuple(parts)

    def ok(v: str):
        try:
            return key(v) > key(old)
        except Exception:  # noqa: swallow（版本串怪异就只按字符串比较兜底）
            return v > old

    cands = [v for v in fixed if ok(v)]
    if not cands:
        return None
    return sorted(cands, key=key)[-1]


def _pm(bin_path: str, args: list[str], timeout: int = 900) -> tuple[int, str]:
    r = PEXEC.run([bin_path, "pm", *args], timeout=timeout)
    return r.rc, (r.out or "") + (r.err or "")


def _restart_and_health(cfg: dict) -> tuple[bool, str]:
    """重启 hermes 侧单元并做健康检查（服务层 active + 看板 HTTP）。

    S3b：重启/判活走统一服务层（Linux systemd / macOS launchd /
    Windows Task Scheduler），不再直调 systemctl。
    """
    import urllib.request
    try:
        from agent_stack.ops import services
        from agent_stack.ops.loopd import service_state_text
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（服务层导入失败时返回 False+原因，重启自愈按失败上报而不是崩溃）
        return False, f"服务层不可用：{type(exc).__name__}: {exc}"
    units = cfg.get("restart_units") or []
    for u in units:
        ok, msg = services.restart(u)
        if not ok:
            return False, f"restart {u} 失败：{msg}"
    time.sleep(6)
    for u in units:
        st = services.status(u)
        if st.active is not True:
            return False, (f"{u} 重启后未确认 active"
                           f"（{service_state_text(st)}：{st.detail or ''}）")
    url = str(cfg.get("dashboard_url") or "")
    if url:
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:
                if resp.status not in (200, 301, 302):
                    return False, f"dashboard HTTP {resp.status}"
        except Exception as exc:  # noqa: swallow（看板探活失败要记录，但交给上层判定）
            return False, f"dashboard 探活失败: {type(exc).__name__}"
    return True, ""


def _rescan_cleared(bin_path: str, pkg: str, old_version: str) -> tuple[bool, str]:
    """复扫：原 (pkg==old) 不再出现在 CRITICAL 里才算清。"""
    try:
        targets, _sig, _n = _scan_targets()
    except Exception as exc:  # noqa: swallow（复扫失败按未清处理：宁保守回滚，不放行未知状态）
        return False, f"复扫失败: {type(exc).__name__}"
    hit = f"{pkg}=={old_version}".lower()
    for t in targets:
        if str(t.get("pkg") or "").lower() == hit:
            return False, f"复扫仍报 {hit}"
    return True, ""


def heal_target(t: dict, *, dry: bool = False) -> dict:
    """对一个 CRITICAL 目标走完整自愈流程。返回结果字典（含 outcome）。"""
    pkg_key = str(t.get("pkg") or "")          # "Pillow==12.3.0"
    pkg_name = pkg_key.split("==")[0].strip()
    fixed = [str(x) for x in (t.get("fixed") or [])]
    cfg = (_cfg().get("hermes") or {})
    if not cfg:
        return {"pkg": pkg_key, "outcome": "escalate",
                "why": "config/selfheal.json 没有可用的清单映射"}
    pyproject = Path(os.path.expanduser(str(cfg.get("pyproject") or "")))
    bin_path = os.path.expanduser(str(cfg.get("bin") or ""))
    if not pyproject.exists():
        return {"pkg": pkg_key, "outcome": "escalate",
                "why": f"清单不存在：{pyproject}"}
    found = _pin_line(pyproject, pkg_name)
    if not found:
        return {"pkg": pkg_key, "outcome": "escalate",
                "why": f"{pkg_name} 不在受管清单里（无精确 pin）"}
    old_ver = found[2]
    new_ver = _pick_target_version(fixed, old_ver)
    if not new_ver:
        return {"pkg": pkg_key, "outcome": "escalate",
                "why": f"扫描器没给出比 {old_ver} 新的修复版本"}
    if dry:
        return {"pkg": pkg_key, "outcome": "planned",
                "from": old_ver, "to": new_ver}

    # ── 升 pin → lock ───────────────────────────────────────
    _bump_pin(pyproject, pkg_name, new_ver)
    rc, out = _pm(bin_path, ["lock"])
    if rc != 0:
        _revert_pin(pyproject, pkg_name, old_ver)
        _pm(bin_path, ["lock"])
        return {"pkg": pkg_key, "outcome": "blocked",
                "from": old_ver, "to": new_ver,
                "blocker": (out or "")[-300:]}

    # ── install ─────────────────────────────────────────────
    rc, out = _pm(bin_path, ["install"], timeout=1800)
    if rc != 0:
        _revert_pin(pyproject, pkg_name, old_ver)
        _pm(bin_path, ["lock"])
        _pm(bin_path, ["install"], timeout=1800)
        return {"pkg": pkg_key, "outcome": "failed", "stage": "install",
                "why": (out or "")[-300:]}

    # ── 验证链：重启健康 → 复扫清零 ─────────────────────────
    ok, why = _restart_and_health(cfg)
    if not ok:
        return _rollback_and_report(pyproject, pkg_name, old_ver, bin_path,
                                    cfg, f"验证失败:{why}")
    ok, why = _rescan_cleared(bin_path, pkg_name, old_ver)
    if not ok:
        return _rollback_and_report(pyproject, pkg_name, old_ver, bin_path,
                                    cfg, f"验证失败:{why}")
    return {"pkg": pkg_key, "outcome": "healed",
            "from": old_ver, "to": new_ver,
            "verify": ["restart+health", "rescan-cleared"]}


def _rollback_and_report(pyproject: Path, pkg_name: str, old_ver: str,
                         bin_path: str, cfg: dict, why: str) -> dict:
    _revert_pin(pyproject, pkg_name, old_ver)
    _pm(bin_path, ["lock"])
    _pm(bin_path, ["install"], timeout=1800)
    _restart_and_health(cfg)
    return {"pkg": f"{pkg_name}=={old_ver}", "outcome": "failed",
            "stage": why[:160]}


# ── 台账操作 ────────────────────────────────────────────────

def _state() -> "PSTATE.JsonState":
    return PSTATE.JsonState(LIFE)


def _watch_rows() -> list[dict]:
    try:
        return [r for r in _state().read_lines(WATCH_LEDGER) if isinstance(r, dict)]
    except Exception:  # noqa: swallow（台账缺=还没有盯梢对象）
        return []


def _watched_pkgs() -> set[str]:
    return {str(r.get("pkg") or "").lower() for r in _watch_rows()}


def _append_ledger(name: str, row: dict) -> None:
    _state().append(name, row)


def _resolve_needs_human_for(sig: str, note: str, by: str) -> int:
    n = 0

    def mut(rows: list[dict]) -> list[dict]:
        nonlocal n
        for r in rows:
            if str(r.get("sig") or "") == sig and not r.get("resolved"):
                r["resolved"] = {"at": time.strftime("%Y-%m-%d %H:%M:%S"),
                                 "by": by, "note": note[:800]}
                n += 1
        return rows

    _state().update_lines(NEEDS_HUMAN, mut)
    return n


def _remove_needs_human_row(sig: str, move_to: dict | None) -> dict | None:
    """把整行从 needs-human 移除（转盯梢台账时用），返回被移除的行。"""
    taken: list[dict] = []

    def mut(rows: list[dict]) -> list[dict]:
        for r in rows:
            if str(r.get("sig") or "") == sig:
                taken.append(r)
        return [r for r in rows if str(r.get("sig") or "") != sig]

    _state().update_lines(NEEDS_HUMAN, mut)
    return taken[0] if taken else None


def _consecutive_failures(pkg: str) -> int:
    n = 0
    try:
        for r in reversed(_state().read_lines(SELFHEAL_LEDGER)):
            if not isinstance(r, dict):
                continue
            if str(r.get("pkg") or "").split("==")[0].lower() == pkg.lower():
                if r.get("outcome") == "failed":
                    n += 1
                else:
                    break
    except Exception:  # noqa: swallow（账本读不到按 0 次：宁少escalate不误报）
        return 0
    return n


def _notify(msg: str, event: str, dedupe_h: int = 24) -> None:
    try:
        import notify as NOTIFY
        NOTIFY.send(msg, event=event, dedupe_h=dedupe_h)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（没配推送就只是不推）
        print(f"  （推送没发出去：{type(exc).__name__}）")


# ── 主流程 ──────────────────────────────────────────────────

def _record_heal_outcome(r: dict, sig: str, at: str, pkg_l: str) -> None:
    """dry-run 之后按 outcome 落台账/通知/待人工；顺序与原内联分支一致。"""
    oc = r.get("outcome")
    if oc == "healed":
        receipt = {"at": at, "pkg": r["pkg"], "outcome": "healed",
                   "from": r["from"], "to": r["to"],
                   "verify": r.get("verify") or []}
        _append_ledger(SELFHEAL_LEDGER, receipt)
        note = ("供应链自愈：{pkg} 已升级 {f}→{t}，验证链全过"
                "（重启健康+复扫清零）".format(pkg=r["pkg"], f=r["from"], t=r["to"]))
        _resolve_needs_human_for(sig, note, "autonomous-selfheal")
        _notify(f"🟢 供应链自愈：{r['pkg']} {r['from']}→{r['to']}（验证链全过）",
                event="selfheal:ok", dedupe_h=1)
    elif oc == "blocked":
        moved = _remove_needs_human_row(sig, None)
        entry = {"at": at, "pkg": r["pkg"], "want": r.get("to") or "",
                 "blocker": (r.get("blocker") or "")[-300:],
                 "since": at, "attempts": 0,
                 "moved_from_needs_human": moved or {},
                 "why": "依赖解析不可解（上游 pin 阻塞）——自动盯梢，解锁即自愈"}
        _append_ledger(WATCH_LEDGER, entry)
        print(f"    ↳ 转 {WATCH_LEDGER} 盯梢（不再占待人工卡）")
        _notify(f"⏳ 供应链：{r['pkg']} 升级被上游阻塞，转自动盯梢\n"
                f"阻塞：{(r.get('blocker') or '')[-160:]}",
                event="selfheal:watch", dedupe_h=168)
    elif oc == "failed":
        _append_ledger(SELFHEAL_LEDGER, {"at": at, "pkg": r["pkg"],
                                         "outcome": "failed",
                                         "stage": r.get("stage") or "",
                                         "why": (r.get("why") or "")[:300]})
        fails = _consecutive_failures(pkg_l.split("==")[0])
        if fails >= FAIL_LIMIT:
            rec = {"at": at, "sig": "selfheal-fail-" + pkg_l.split("==")[0].lower(),
                   "problem": f"供应链自愈连续 {fails} 次失败：{r['pkg']}",
                   "reason": "自动升级+回滚已按预案执行，仍不能收敛——"
                             "按全自愈口径，此时才轮到人",
                   "needs": "看 ~/life/selfheal.jsonl 最近失败原因，决定人工介入方式",
                   "kind": "selfheal-failed",
                   "decision": _selfheal_decision(
                       f"自愈连续失败的 {r['pkg']} 怎么处置？",
                       [{"id": "manual_fix", "label": "人工介入修复",
                         "effect": "记录决定并关闭提醒；修复由人执行，"
                                   "失败证据在 ~/life/selfheal.jsonl"},
                        {"id": "accept_risk", "label": "认了这个风险",
                         "effect": "记录认风险决定并关闭提醒；"
                                   "漏洞保持现状"},
                        {"id": "watch", "label": "转盯梢等上游",
                         "effect": "记录转盯梢决定并关闭提醒；"
                                   "上游解锁后自愈再试"}]),
                   "evidence": [f"stage={r.get('stage')}", (r.get("why") or "")[-160:]]}
            _append_ledger(NEEDS_HUMAN, rec)
            _notify(f"🔴 供应链自愈失败×{fails}：{r['pkg']}\n"
                    f"{(r.get('why') or '')[-160:]}",
                    event="selfheal:fail", dedupe_h=72)
    elif oc == "escalate":
        rec = {"at": at, "sig": "selfheal-esc-" + pkg_l.split("==")[0].lower(),
               "problem": f"供应链 CRITICAL 无法自愈：{r['pkg']}",
               "reason": str(r.get("why") or "")[:300],
               "needs": "按 why 里的缺口决定：补清单映射 / 人工升级 / 认风险",
               "kind": "selfheal-escalate",
               "decision": _selfheal_decision(
                   f"无法自愈的 {r['pkg']} 怎么处置？",
                   [{"id": "fix_mapping", "label": "补清单映射",
                     "effect": "记录决定并关闭提醒；补齐映射后"
                               "自愈可再跑"},
                    {"id": "manual_upgrade", "label": "人工升级",
                     "effect": "记录决定并关闭提醒；升级由人执行"},
                    {"id": "accept_risk", "label": "认了这个风险",
                     "effect": "记录认风险决定并关闭提醒；"
                               "漏洞保持现状"}])}
        _append_ledger(NEEDS_HUMAN, rec)


def cmd_heal(dry: bool = False) -> int:
    try:
        targets, sig, ncomp = _scan_targets()
    except Exception as exc:  # noqa: swallow（扫描没跑成=本轮没有可自愈输入，不算执行器故障）
        print(f"供应链扫描没跑成：{type(exc).__name__}: {exc}")
        return 1
    if not targets:
        print(f"供应链扫描：{ncomp} 个组件，无 CRITICAL——无可自愈项")
        return 0
    watched = _watched_pkgs()
    print(f"供应链扫描：{ncomp} 个组件 · CRITICAL 目标 "
          f"{len(targets)} 个" + ("（--dry-run）" if dry else ""))
    for t in targets:
        pkg_l = str(t.get("pkg") or "").lower()
        if pkg_l in watched:
            print(f"  · {t['pkg']}：已在上游盯梢台账（watch 模式处理），跳过")
            continue
        r = heal_target(t, dry=dry)
        oc = r.get("outcome")
        print(f"  · {t['pkg']}: {oc}"
              + (f" {r.get('from')}→{r.get('to')}" if r.get("to") else "")
              + (f" — {str(r.get('why') or r.get('blocker') or '')[:120]}"
                 if r.get("why") or r.get("blocker") else ""))
        if dry:
            continue
        at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _record_heal_outcome(r, sig, at, pkg_l)
    return 0


def _record_watch_outcome(r: dict, entry: dict, pkg_key: str,
                          pkg_name: str, at: str) -> None:
    """盯梢条目自愈后的台账/通知分支；顺序与原 cmd_watch 内联逻辑一致。"""
    oc = r.get("outcome")
    if oc == "healed":
        _append_ledger(SELFHEAL_LEDGER, {"at": at, "pkg": r["pkg"],
                                         "outcome": "healed",
                                         "from": r["from"], "to": r["to"],
                                         "verify": r.get("verify") or [],
                                         "via": "upstream-unlock"})
        _state().update_lines(WATCH_LEDGER,
                              lambda rr: [x for x in rr
                                          if str(x.get("pkg") or "") != pkg_key])
        _notify(f"🟢 上游解锁，供应链自愈完成：{r['pkg']} "
                f"{r['from']}→{r['to']}",
                event="selfheal:unlock", dedupe_h=1)
    elif oc == "blocked":
        def mut(rr: list[dict]) -> list[dict]:
            for x in rr:
                if str(x.get("pkg") or "") == pkg_key:
                    x["attempts"] = int(x.get("attempts") or 0) + 1
                    x["last_checked"] = at
                    x["blocker"] = (r.get("blocker") or "")[-300:]
            return rr

        _state().update_lines(WATCH_LEDGER, mut)
        print(f"    ↳ 仍被阻塞（第 {entry.get('attempts', 0) + 1} 次盯梢）")
    elif oc == "failed":
        _append_ledger(SELFHEAL_LEDGER, {"at": at, "pkg": r["pkg"],
                                         "outcome": "failed",
                                         "stage": r.get("stage") or "",
                                         "why": (r.get("why") or "")[:300],
                                         "via": "upstream-unlock"})
        print("    ↳ 解锁后自愈失败，已记台账（下次盯梢重试）")
    elif oc == "escalate":
        rec = {"at": at, "sig": "selfheal-esc-" + pkg_name.lower(),
               "problem": f"上游解锁后的自愈无法执行：{pkg_key}",
               "reason": str(r.get("why") or "")[:300],
               "needs": "按 why 决定人工介入方式",
               "kind": "selfheal-escalate",
               "decision": _selfheal_decision(
                   f"上游解锁后仍无法自愈的 {pkg_key} 怎么处置？",
                   [{"id": "manual_fix", "label": "人工介入修复",
                     "effect": "记录决定并关闭提醒；修复由人执行"},
                    {"id": "accept_risk", "label": "认了这个风险",
                     "effect": "记录认风险决定并关闭提醒；"
                               "漏洞保持现状"},
                    {"id": "keep_watching", "label": "继续盯梢",
                     "effect": "记录决定并关闭提醒；盯梢台账保留，"
                               "下次解锁再试"}])}
        _append_ledger(NEEDS_HUMAN, rec)


def _process_watch_entry(entry: dict, dry: bool) -> None:
    """处理单个盯梢包：取最新 want 版本跑自愈，并按 outcome 落账。"""
    pkg_key = str(entry.get("pkg") or "")
    pkg_name = pkg_key.split("==")[0].strip()
    want = str(entry.get("want") or "")
    if not pkg_name or not want:
        return
    r = heal_target({"pkg": pkg_key, "fixed": [want]}, dry=dry)
    oc = r.get("outcome")
    print(f"  · {pkg_key}: {oc}"
          + (f" {r.get('from')}→{r.get('to')}" if r.get("to") else ""))
    if dry:
        return
    at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _record_watch_outcome(r, entry, pkg_key, pkg_name, at)


def cmd_watch(dry: bool = False) -> int:
    rows = _watch_rows()
    if not rows:
        print("上游盯梢台账为空")
        return 0
    print(f"上游盯梢：{len(rows)} 个被阻塞包")
    for entry in rows:
        _process_watch_entry(entry, dry)
    return 0


def main() -> int:
    argv = [a for a in sys.argv[1:]]
    dry = "--dry-run" in argv
    mode = "watch" if "watch" in argv else "heal"
    if dry:
        print("（--dry-run：只打印计划）")
    return cmd_watch(dry=dry) if mode == "watch" else cmd_heal(dry=dry)


if __name__ == "__main__":
    raise SystemExit(main())
