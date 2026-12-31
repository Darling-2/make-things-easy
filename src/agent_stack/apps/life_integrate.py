"""集成流程的限额/预检/管理者审查/落地提交/合并/验证辅助（自 scripts/life.py 拆出）。"""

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


def _integrate_precheck(aid: str, verdict: dict, proposal: dict):
    if verdict.get("verdict") != "pass":
        _why = next((str(x) for x in (verdict.get("reasons") or []) if x), "")
        _tag = str(verdict.get("verdict") or "?")
        return {"applied": False,
                "why": f"未落地（{_tag}）：{_why}" if _why else f"未落地（{_tag}）"}
    conflicts = verdict.get("fact_conflicts") or []
    if conflicts:
        return {"applied": False, "why": f"存在事实冲突：{str(conflicts[0])[:80]}"}
    if proposal.get("kind") != "code":
        return {"applied": False, "why": "方案要求人工处理（kind=manual）"}

    fh = _H().frozen_hit(proposal.get("targets") or [])
    if fh:
        return {"applied": False,
                "why": f"目标触碰冻结区：{', '.join(fh[:3])}（不自动落地）"}

    risk = _H().classify_risk(proposal)
    if risk == "defer":
        return {"applied": False, "why": "C 类：目标不在任何白名单，拒绝自动落地"}

    ok, probs = _H().verify_artifacts(proposal, aid)
    if not ok:
        return {"applied": False, "why": f"确定性检查未通过：{probs[0][:80]}"}
    return None


def _integrate_manager_review(aid: str, proposal: dict, verdict: dict,
                              risk: str):
    try:
        _mv = _H().MGR_IO.review_proposal(aid, {**proposal, "risk": risk},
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
    return None


def _integrate_apply_targets(aid: str, proposal: dict, cp_id: str):
    src_dir = _H().ATTEMPTS / aid / "artifact"
    applied: list[str] = []
    unchanged: list[str] = []
    for t in proposal.get("targets") or []:
        name, dest = t.get("artifact") or "", t.get("dest") or ""
        if not name or not dest:
            continue
        src = src_dir / name
        if not src.is_file():
            why = _H().rollback(cp_id, applied) if applied else "未落地任何文件"
            return [], [], {"applied": False,
                            "why": f"产物缺失：{name}（{why}）"}
        dst = _H().resolve_dest(dest)
        if dst is None:
            why = _H().rollback(cp_id, applied) if applied else "未落地任何文件"
            return [], [], {"applied": False,
                            "why": f"目标路径非法：{dest}（{why}）"}
        try:
            if dst.exists() and dst.read_bytes() == src.read_bytes():
                unchanged.append(dest)
                continue
        except Exception:  # noqa: BLE001  # noqa: swallow（比不出字节就不判"内容相同"，继续走集成——判错会漏掉一次真实集成）
            pass
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        applied.append(_H().rel_dest(dest) or dest)
    if not applied:
        if unchanged:
            return [], unchanged, {
                "applied": False,
                "why": f"产物与现有文件完全相同，无需落地：{', '.join(unchanged)}"}
        return [], unchanged, {"applied": False, "why": "没有可落地的产物"}
    return applied, unchanged, None


def _integrate_git_commit(aid: str, proposal: dict, risk: str,
                          cp_id: str, applied: list[str], msg: str):
    base = _H()._git_out(["rev-parse", "--abbrev-ref", "HEAD"]) or "main"
    branch = f"life/{aid}"
    r = _H()._gitrun(["checkout", "-q", "-b", branch], cwd=_H().STACK)
    if r.returncode != 0:
        why = _H().rollback(cp_id, applied)
        return base, branch, {"applied": False,
                              "why": f"建分支失败：{(r.stderr or '')[:100]}（{why}）"}
    repo_paths = [str(a) for a in applied
                  if a and not str(a).startswith(("~", "/"))]
    _H()._gitrun(["add", "-A", "--", *repo_paths], cwd=_H().STACK)
    r = _H()._gitrun(
        ["-c", "user.name=life", "-c", "user.email=life@local",
         "commit", "-q"] + (["--allow-empty"] if not repo_paths else []) +
        ["-m", msg], cwd=_H().STACK)
    if r.returncode != 0:
        _H()._gitrun(["checkout", "-q", base], cwd=_H().STACK)
        why = _H().rollback(cp_id, applied)
        _H()._gitrun(["branch", "-D", branch], cwd=_H().STACK)
        return base, branch, {
            "applied": False,
            "why": f"git commit 失败：{(r.stderr or '')[:100]}（{why}）"}
    return base, branch, None


def _integrate_git_merge(aid: str, applied: list[str], cp_id: str,
                         base: str, branch: str):
    _H()._gitrun(["checkout", "-q", base], cwd=_H().STACK)
    r = _H()._gitrun(
        ["-c", "user.name=life", "-c", "user.email=life@local",
         "merge", "--no-ff", "-q", "-m", f"merge: 自主改动 {branch}", branch],
        cwd=_H().STACK)
    if r.returncode != 0:
        _H()._gitrun(["merge", "--abort"], cwd=_H().STACK)
        why = _H().rollback(cp_id, applied)
        return None, {"applied": False,
                      "why": f"合并失败（主线在审批期间变动）：{(r.stderr or '')[:100]}（{why}）"}
    return _H()._git_out(["rev-parse", "--short", "HEAD"]), None


def _integrate_dirty_targets(proposal: dict) -> list[str]:
    dests = [d for d in (_H().rel_dest(t.get("dest") or "")
                         for t in (proposal.get("targets") or [])) if d]
    return [d for d in dests if _H().target_modified(d)]


def _integrate_pre_canary(proposal: dict) -> dict:
    pre_canary: dict = {}
    if any(str(a).startswith(_H().CODE_PATHS) for a in [t.get("dest") or ""
                                                   for t in proposal.get("targets") or []]):
        pre_canary = _H().canary_snapshot()
        if pre_canary:
            _bad0 = [k for k, v in pre_canary.items() if not v]
            print(f"            pre-canary {len(pre_canary) - len(_bad0)}/{len(pre_canary)} 通过"
                  + (f"（改动前就不稳：{'、'.join(_bad0[:3])}）" if _bad0 else ""))
    return pre_canary


def _integrate_verify(applied: list[str], proposal: dict, pre_canary: dict,
                      cp_id: str):
    v_ok, v_details = _H().run_checks(proposal.get("verify_commands") or [])
    if not v_ok:
        why = _H().rollback(cp_id, applied)
        return {"applied": False, "why": f"验证命令未通过（{why}）",
                "checks": v_details}
    g_ok, g_why = _H().regression_gate(applied, pre_canary)
    if not g_ok:
        why = _H().rollback(cp_id, applied)
        return {"applied": False, "why": f"回归门控未通过：{g_why}（{why}）"}
    smoke_ok, smoke_why = _H().post_apply_check(applied)
    if not smoke_ok:
        why = _H().rollback(cp_id, applied)
        return {"applied": False, "why": f"冒烟检查失败：{smoke_why}（{why}）"}
    return None
