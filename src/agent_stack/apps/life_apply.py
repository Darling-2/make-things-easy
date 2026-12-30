"""目标路径解析/归一化、风险分类、检查点回滚与系统动作执行（自 scripts/life.py 拆出）。"""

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
    for pre in (f"~/{repo}/", f"{_H().HOME}/{repo}/", str(_H().STACK) + "/", f"{repo}/"):
        if d.startswith(pre):
            d = d[len(pre):]
            break

    if d.startswith("~/"):
        allowed = _H().cfg().get("allowed_absolute") or []
        if d not in allowed:
            return None
        return Path(str(d).replace("~", str(_H().HOME), 1))

    if d.startswith("/"):
        return Path(d) if str(d).startswith(str(_H().STACK) + "/") else None

    # 防 ../ 穿越：解析后必须仍在仓库内
    cand = (_H().STACK / d).resolve()
    try:
        cand.relative_to(_H().STACK.resolve())
    except ValueError:
        return None
    return _H().STACK / d


def rel_dest(dest: str) -> str:
    """仓库相对路径字符串（供风险分级匹配前缀）。

    分级用的是 `docs/`、`scripts/` 这种前缀，而模型可能写成
    `agent-stack/docs/X.md`。不归一化的话，一次合法文档改动会被判成 C 类拒绝——
    实测发生过一次，产物合格却落不了地。
    """
    target = _H().resolve_dest(dest)
    if target is None:
        return ""
    try:
        return target.resolve().relative_to(_H().STACK.resolve()).as_posix()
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
        target = _H().resolve_dest(dest)
        exists = bool(target and target.exists())
        out.append(f"- {dest}：{'已存在（将被覆盖）' if exists else '**新建文件**'}")
    return out


def looks_like_file(s: str) -> bool:
    """这个字符串像不像一个**文件**路径（而不是目录名 / 仓库名 / 空串）。"""
    t = str(s or "").strip().rstrip("/")
    if not t or t.endswith("/"):
        return False
    name = Path(t).name
    if name in ("", ".", "..") or name == _H().STACK.name:
        return False
    return name.lower().endswith(_H()._FILE_SUFFIXES) or "." in name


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
        if not dest or dest.rstrip("/") == _H().STACK.name or not _H().looks_like_file(dest):
            # ① 只在 artifact 确实像文件路径时才顶替，否则别乱改
            if _H().looks_like_file(art):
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
    rp = _H().cfg().get("risk_policy") or {}
    auto = rp.get("auto") or []
    guarded = rp.get("guarded") or []
    raw = [str(t.get("dest") or "") for t in (proposal.get("targets") or [])]
    if not raw:
        return "defer"
    worst = "auto"
    abs_allowed = _H().cfg().get("allowed_absolute") or []
    for d0 in raw:
        # 绝对目标（~/.hermes/...）单独处理；仓库内的先归一成相对路径
        d = d0 if d0.startswith("~/") else _H().rel_dest(d0)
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
        r = _H().PEXEC.run([sys.executable, str(_H().STACK / "scripts" / "checkpoint.py"),
                            "create", "--label", label],
                           capture_output=True, text=True, timeout=120)
        for line in (r.stdout or "").splitlines():
            if "检查点" in line and "✓" in line:
                parts = line.split("检查点")[1].strip().split("：")
                cid = parts[0].strip()
                # 顺手清旧的：每次 guarded 落地都建一个检查点，
                # 不清的话一个月就是几百个目录
                keep = int((_H().cfg().get("risk_policy") or {}).get("checkpoint_keep", 20))
                _H().PEXEC.run([sys.executable, str(_H().STACK / "scripts" / "checkpoint.py"),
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
        f = _H().STACK / p
        if not f.is_file():
            continue
        r = _H()._gitrun(["ls-files", "--error-unmatch", p], cwd=_H().STACK)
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
            r = _H().PEXEC.run([sys.executable, str(_H().STACK / "scripts" / "checkpoint.py"),
                                "restore", cp_id],
                               capture_output=True, text=True, timeout=180)
            if r.returncode == 0:
                gone = _H()._drop_new_files(applied)
                return (f"已从检查点 {cp_id} 回滚"
                        + (f"，并删掉新建的 {', '.join(gone)}" if gone else ""))
        except Exception as exc:  # noqa: BLE001
            print(f"            ! 检查点回滚失败：{exc}")
    _H()._gitrun(["checkout", "--", *applied], cwd=_H().STACK)
    gone = _H()._drop_new_files(applied)
    return ("已用 git checkout 回滚"
            + (f"，并删掉新建的 {', '.join(gone)}" if gone else ""))


def _daemon_reload() -> tuple[bool, str]:
    """重载服务定义（走统一服务层）。

    systemd 调 ``systemctl --user daemon-reload``；launchd/Task Scheduler
    没有全局 daemon-reload，``services.reload()`` 按各自真实语义返回
    documented no-op，不再直接调用 Linux 命令或伪造失败。
    """
    try:
        from agent_stack.ops import services
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（服务层导入失败时返回 False+原因，调用方提示服务层不可用而不是崩溃）
        return False, f"服务层不可用：{type(exc).__name__}: {exc}"
    try:
        return services.reload()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（reload 抛错时把异常类型与消息回传调用方，按重载失败处理而不是崩溃）
        return False, f"服务 reload 异常：{type(exc).__name__}: {exc}"


def post_apply_check(applied: list[str]) -> tuple[bool, str]:
    """落地后的冒烟检查：改了什么就查什么。

    改到 ~/.hermes 下的配置必须跑一次真实 hermes —— YAML 能解析不代表
    Hermes 能用它启动。这一步会花一次模型调用，但改配置本来就该付这个代价。
    """
    if any(a.startswith("~/") for a in applied) and _H().cfg().get("smoke_hermes", True):
        try:
            r = _H().PEXEC.run([str(_H().HOME / ".local" / "bin" / "hermes"), "-z", "只回复：ok"],
                               capture_output=True, text=True, timeout=180)
            if r.returncode != 0 or "ok" not in ((r.stdout or "") + (r.stderr or "")).lower():
                return False, f"hermes 冒烟失败 rc={r.returncode}：{((r.stderr or r.stdout or '')[:120])}"
        except Exception as exc:  # noqa: BLE001
            return False, f"hermes 冒烟异常：{type(exc).__name__}: {exc}"
    if any(a.startswith("systemd/") for a in applied):
        ok, msg = _daemon_reload()
        if not ok:
            return False, msg
    if any(a.endswith("bin/agent-stack") or a == "bin/agent-stack" for a in applied):
        r = _H().PEXEC.run([str(_H().STACK / "bin" / "agent-stack"), "--help"],
                           capture_output=True, text=True, timeout=30)
        if r.returncode not in (0, 1):
            return False, f"agent-stack --help 失败 rc={r.returncode}"
    return True, ""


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
    d = _H().ATTEMPTS / aid
    d.mkdir(parents=True, exist_ok=True)
    pf = d / "plan.json"
    _H().write_json(pf, plan)

    # 先 dry-run 校验白名单，再动真的
    try:
        pre = _H().PEXEC.run([sys.executable, str(_H().ACTION_EXEC), str(pf), "--dry-run"],
                             capture_output=True, text=True, timeout=60)
        pre_d = json.loads(pre.stdout or "{}")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"白名单校验失败：{exc}"}
    if not pre_d.get("ok"):
        return {"ok": False, "reason": pre_d.get("reason") or "白名单拒绝",
                "rejected": pre_d.get("rejected")}

    cp_id = _H().make_checkpoint(f"before system action {aid}")
    print(f"            checkpoint={cp_id or '无'}")

    try:
        r = _H().PEXEC.run([sys.executable, str(_H().ACTION_EXEC), str(pf)],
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
        r = _H()._gitrun(["diff", "HEAD", "--quiet", "--", rel],
                    cwd=_H().STACK, timeout=10)
        return r.returncode == 1      # 1 = 有差异；0 = 相同；其它 = 出错
    except Exception:  # noqa: BLE001  # 判不了就不拦（回归门控仍在）  # noqa: swallow（目标文件脏净判不了时不拦写入，回归门控仍兜底）
        return False
