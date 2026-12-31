"""项目级验证技能工件（小 CLI + Feature Map）的脚手架与结构校验。

工件目录 `<workspace>/.agent-stack/verify/<name>/` 随项目保留，供任意 agent 复用。
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

ROOT_DIR = ".agent-stack/verify"
SKILL_FILE = "SKILL.md"
CONTROL = "control"
FEATURES_DIR = "features"
SKILL_SECTIONS = ("Launch", "Doctor", "Drive", "Evidence", "Cleanup", "Helpers")
FEATURE_SECTIONS = ("是什么", "怎么走到", "怎么驱动", "坑")
PLACEHOLDERS = ("待填写", "TODO", "TBD")
PROOF_FILE = "proof.json"
PROOF_RESULT = "proof-result.json"

__all__ = [
    "ROOT_DIR", "SKILL_FILE", "CONTROL", "FEATURES_DIR",
    "SKILL_SECTIONS", "FEATURE_SECTIONS", "PLACEHOLDERS",
    "skill_dir", "scaffold", "validate_skill", "validate_workspace",
    "feature_template", "skill_template", "PROOF_FILE", "PROOF_RESULT",
    "prove_skill", "coverage_count", "write_proof_receipt", "proof_counts",
]

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*$")
_CLOSING_HASHES_RE = re.compile(r"[ \t]+#+[ \t]*$")
_FENCE_RE = re.compile(r"^(`{3,}|~{3,})")

_FEATURES_README = """# Feature Map

本目录每份 `*.md`（除本 README）描述一项用户可见功能，结构固定：

- 一个一级标题：功能名
- 四个二级标题：`是什么`、`怎么走到`、`怎么驱动`、`坑`
- 前三节正文必须非空，全文不得残留占位标记

新增功能时复制 `example.md` 为 `<功能slug>.md`，逐节替换为真实内容。
驱动命令统一走 `../control`，证据位置写在 `../SKILL.md` 的 Evidence 一节。
"""

_CONTROL_TEMPLATE = """#!/usr/bin/env bash
# __NAME__ 验证控制入口（脚手架生成）。各分支尚未实现，请按项目替换为真实命令。
set -u

usage() {
  cat <<'USAGE'
用法: ./control <command> [args...]
  --help              显示本帮助
  doctor              检查环境、依赖与端口是否就绪
  drive <feature>     驱动一条用户路径（参数透传给项目命令）
  evidence [args...]  采集或列出证据（cleanup 后仍需保留）
  cleanup             清理进程与临时文件（不删除证据）
USAGE
}

not_implemented() {
  printf '%s\\n' "未实现：请按项目替换" >&2
  if [ "$#" -gt 0 ]; then
    printf '已收到参数（实现后请透传给项目命令）: %s\\n' "$*" >&2
  fi
  exit 2
}

if [ "$#" -eq 0 ]; then
  usage >&2
  exit 2
fi

cmd="$1"
shift

case "$cmd" in
  -h|--help|help)
    usage
    exit 0
    ;;
  doctor)
    not_implemented "$@"
    ;;
  drive)
    not_implemented "$@"
    ;;
  evidence)
    not_implemented "$@"
    ;;
  cleanup)
    not_implemented "$@"
    ;;
  *)
    printf '未知命令: %s\\n' "$cmd" >&2
    usage >&2
    exit 2
    ;;
esac
"""


def skill_dir(workspace, name) -> Path:
    """返回 `.agent-stack/verify/<name>/`；名称不合规则抛 ValueError。"""
    name = str(name)
    if not _NAME_RE.match(name):
        raise ValueError(f"验证技能名不合法：{name!r}（需匹配 {_NAME_RE.pattern}）")
    return Path(workspace) / ROOT_DIR / name


def feature_template(name) -> str:
    """生成单个功能地图模板；各节保留占位标记，校验时应报未填。"""
    slug = str(name)
    return f"""# {slug}

## 是什么

待填写：这项功能对用户意味着什么，完成后用户能看到或做到什么。

## 怎么走到

待填写：从程序入口到这项功能的具体操作路径（前置条件、命令或菜单、预期界面）。

## 怎么驱动

待填写：可执行的驱动命令与可判定的断言（例如 `./control drive {slug}`），失败时的退出码。

## 坑

待填写：已知限制、环境依赖、容易误判成失败或通过的场景。
"""


def skill_template(name, title: str = "", surface: str = "cli") -> str:
    """生成 SKILL.md 模板：六节齐全，每节一行提示与占位命令。"""
    name = str(name)
    heading = str(title).strip() or name
    surface = str(surface).strip() or "cli"
    return f"""# {heading}

- 技能名：`{name}`
- surface：`{surface}`
- 工件目录：`.agent-stack/verify/{name}/`

本文件面向任何切换后的 agent：说明如何启动、自检、驱动、留证与清理，细节按项目替换。

## Launch

说明如何准备并启动被测项目（构建、起服务、装依赖、生成种子数据）。
占位命令：`./control doctor`

## Doctor

说明环境、依赖、端口如何自检，以及缺失时如何判定 inconclusive。
占位命令：`./control doctor`

## Drive

说明如何从用户视角驱动一个功能，参数、退出码与 `features/` 的对应关系。
占位命令：`./control drive --feature example`

## Evidence

说明证据落在哪、包含什么（截图、录屏、命令输出、退出码、指标），cleanup 后仍须保留。
占位命令：`./control evidence --list`

## Cleanup

说明如何回收进程、端口与临时文件，且不删除证据目录。
占位命令：`./control cleanup`

## Helpers

列出可复用的辅助脚本、环境变量与约定，供 drive/evidence 调用。
占位命令：`./control --help`
"""


def scaffold(workspace, name, *, title: str = "", surface: str = "cli",
             overwrite: bool = False) -> dict:
    """在工件目录生成可运行但未填内容的草稿技能；已存在默认拒绝覆盖。"""
    path = skill_dir(workspace, name)
    if path.exists() and not overwrite:
        raise FileExistsError(
            f"验证技能已存在：{path}（需覆盖请显式传 overwrite=True）")
    path.mkdir(parents=True, exist_ok=True)
    files = (
        (path / SKILL_FILE, skill_template(name, title=title, surface=surface)),
        (path / CONTROL, _CONTROL_TEMPLATE.replace("__NAME__", str(name))),
        (path / FEATURES_DIR / "README.md", _FEATURES_README),
        (path / FEATURES_DIR / "example.md", feature_template("example")),
    )
    for target, content in files:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))
    if os.name != "nt":
        os.chmod(path / CONTROL, 0o755)
    return {"dir": str(path), "files": [str(p) for p, _ in files], "status": "draft"}


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff")
    except OSError:  # noqa: swallow（读不到内容由调用方记 issue，不中断其余校验）
        return None


def _parse_headings(text: str) -> list[tuple[int, str, int]]:
    """返回 (级别, 标题, 行号) 列表；围栏代码块内的 `#` 行不算标题。"""
    out: list[tuple[int, str, int]] = []
    fence_char, fence_len = "", 0
    for idx, raw in enumerate(text.splitlines()):
        stripped = raw.lstrip()
        if fence_char:
            tail = stripped.rstrip()
            if tail and len(tail) >= fence_len and set(tail) == {fence_char}:
                fence_char, fence_len = "", 0
            continue
        m = _FENCE_RE.match(stripped)
        if m:
            fence_char, fence_len = m.group(1)[0], len(m.group(1))
            continue
        h = _HEADING_RE.match(raw)
        if h:
            title = _CLOSING_HASHES_RE.sub("", h.group(2)).strip()
            if title:
                out.append((len(h.group(1)), title, idx))
    return out


def _split_sections(text: str, level: int) -> list[tuple[str, str]]:
    lines = text.splitlines()
    heads = _parse_headings(text)
    out: list[tuple[str, str]] = []
    for pos, (lvl, title, line_no) in enumerate(heads):
        if lvl != level:
            continue
        end = len(lines)
        for lvl2, _title2, line2 in heads[pos + 1:]:
            if lvl2 <= level:
                end = line2
                break
        out.append((title, "\n".join(lines[line_no + 1:end]).strip()))
    return out


def _placeholder_issues(rel: str, text: str) -> list[str]:
    out: list[str] = []
    for token in PLACEHOLDERS:
        count = text.count(token)
        if count:
            out.append(f"占位未填：{rel} 残留「{token}」{count} 处")
    return out


def _check_feature(rel: str, text: str, issues: list[str]) -> None:
    issues.extend(_placeholder_issues(rel, text))
    heads = _parse_headings(text)
    h1s = [title for lvl, title, _ in heads if lvl == 1]
    if not h1s:
        issues.append(f"{rel} 缺少 H1 标题（功能名）")
    elif len(h1s) > 1:
        issues.append(f"{rel} 只应有 1 个 H1 标题，实际 {len(h1s)} 个：{'、'.join(h1s)}")
    sections = _split_sections(text, 2)
    bodies: dict[str, str] = {}
    for title, body in sections:
        bodies.setdefault(title, body)
    for section in FEATURE_SECTIONS:
        if section not in bodies:
            issues.append(f"{rel} 缺少二级章节：## {section}")
    for section in FEATURE_SECTIONS[:3]:
        if section in bodies and not bodies[section]:
            issues.append(f"{rel} 的「{section}」正文为空")


def validate_skill(skill_dir) -> dict:
    """校验单个验证技能目录，返回 ok / issues / features，尽量一次报全。"""
    path = Path(skill_dir)
    if not path.exists():
        return {"ok": False, "issues": [f"验证技能目录不存在：{path}"], "features": []}
    if not path.is_dir():
        return {"ok": False, "issues": [f"验证技能路径不是目录：{path}"], "features": []}

    issues: list[str] = []
    if not _NAME_RE.match(path.name):
        issues.append(
            f"目录名不符合命名规则（{_NAME_RE.pattern}）：{path.name}")

    skill_file = path / SKILL_FILE
    if not skill_file.is_file():
        issues.append(f"缺少 {SKILL_FILE}")
    else:
        text = _read_text(skill_file)
        if text is None:
            issues.append(f"{SKILL_FILE} 无法读取")
        else:
            issues.extend(_placeholder_issues(SKILL_FILE, text))
            titles = {title for _lvl, title, _ in _parse_headings(text)}
            missing = [s for s in SKILL_SECTIONS if s not in titles]
            if missing:
                issues.append(f"{SKILL_FILE} 缺少章节标题：{'、'.join(missing)}")

    control = path / CONTROL
    if not control.is_file():
        issues.append(f"缺少 {CONTROL}（可执行 bash 控制脚本）")
    elif os.name != "nt" and not os.access(control, os.X_OK):
        issues.append(f"{CONTROL} 不可执行（请 chmod +x {CONTROL}）")

    features_dir = path / FEATURES_DIR
    features: list[str] = []
    if not features_dir.is_dir():
        issues.append(
            f"缺少 {FEATURES_DIR}/ 目录（至少需要一个功能地图 *.md）")
    else:
        files = sorted(
            (f for f in features_dir.glob("*.md")
             if f.is_file() and f.name.lower() != "readme.md"),
            key=lambda f: f.name,
        )
        features = [f.stem for f in files]
        if not files:
            issues.append(
                f"{FEATURES_DIR}/ 下没有功能地图（至少一个 *.md，README.md 不算）")
        for feature in files:
            rel = f"{FEATURES_DIR}/{feature.name}"
            text = _read_text(feature)
            if text is None:
                issues.append(f"{rel} 无法读取")
                continue
            _check_feature(rel, text, issues)

    return {"ok": not issues, "issues": issues, "features": features}


def validate_workspace(workspace) -> dict:
    """校验工作区下全部验证技能；尚未建立任何技能不算失败。"""
    root = Path(workspace) / ROOT_DIR
    if not root.exists():
        return {"ok": True, "skills": [], "issues": []}
    if not root.is_dir():
        return {"ok": False, "skills": [], "issues": [f"验证技能根路径不是目录：{root}"]}
    try:
        subdirs = sorted(
            (d for d in root.iterdir() if d.is_dir()), key=lambda d: d.name)
    except OSError as exc:
        return {"ok": False, "skills": [], "issues": [f"无法列出 {root}：{exc}"]}

    skills: list[dict] = []
    issues: list[str] = []
    for sub in subdirs:
        res = validate_skill(sub)
        skills.append({"name": sub.name, "ok": res["ok"], "issues": res["issues"]})
        for issue in res["issues"]:
            issues.append(f"[{sub.name}] {issue}")
    return {"ok": all(item["ok"] for item in skills), "skills": skills, "issues": issues}


def _proof_cfg(skill_dir: Path) -> dict:
    """读取 proof.json（可选）；坏文件返回空配置并由调用方报 issue。"""
    path = skill_dir / PROOF_FILE
    if not path.is_file():
        return {}
    try:
        import json
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # noqa: swallow（坏 proof.json 由 prove_skill 报 issue，不抛栈）
        return {"_bad": True}
    return obj if isinstance(obj, dict) else {"_bad": True}


def _evidence_snapshot(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not root.is_dir():
        return out
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        try:
            h = hashlib.sha256(p.read_bytes()).hexdigest()
        except OSError:  # noqa: swallow（证据文件读不到按缺失处理，快照比较会暴露差异）
            continue
        out[p.relative_to(root).as_posix()] = h
    return out


def _run_cmd(argv, cwd: Path, timeout: int, runner=None) -> tuple[int, str]:
    """执行一条证明命令；runner 可注入，返回 (rc, 诊断文本)。不抛异常。"""
    if not argv or not isinstance(argv, (list, tuple)):
        return 127, "命令为空"
    argv = [str(x) for x in argv]
    try:
        if runner is not None:
            proc = runner(argv, cwd, timeout)
        else:
            proc = subprocess.run(argv, cwd=str(cwd), capture_output=True,
                                  text=True, timeout=timeout)
        rc = int(getattr(proc, "returncode", getattr(proc, "rc", 1)))
        err = (getattr(proc, "stderr", "") or
               getattr(proc, "stdout", "") or "").strip()
        return rc, err[:240]
    except subprocess.TimeoutExpired:
        return 124, f"超时（>{timeout}s）"
    except OSError as exc:
        return 127, f"{type(exc).__name__}: {exc}"


def _proof_fail(issues: list, feat: str, steps: list,
                evidence: dict | None = None) -> dict:
    """prove 失败返回形状（保证字段齐全、mutation=not_run）。"""
    return {"ok": False, "issues": issues, "feature": feat, "steps": steps,
            "evidence": evidence or {"before": 0, "after": 0},
            "mutation": "not_run"}


def _proof_env(path: Path, cfg: dict) -> tuple[Path, list]:
    """解析证据目录并做越界校验；返回 (ev_dir, issues 增量)。"""
    issues: list[str] = []
    if cfg.get("_bad"):
        issues.append(f"{PROOF_FILE} 不是合法 JSON 对象")
    ev_rel = str(cfg.get("evidence_dir") or "evidence").strip()
    ev_dir = (path / ev_rel).resolve()
    try:
        ev_dir.relative_to(path.resolve())
    except ValueError:
        issues.append(f"proof.json evidence_dir 越出技能目录：{ev_rel}")
        ev_dir = path / "evidence"
    return ev_dir, issues


def _proof_feature(res: dict, feature: str) -> str:
    """自证目标 feature：显式指定优先，否则取技能第一个 feature。"""
    features = res.get("features") or []
    return str(feature or "").strip() or (features[0] if features else "")


def _proof_setup(path: Path) -> tuple[dict, Path, list]:
    """读 proof.json（坏则清空）并解析证据目录；返回 (cfg, ev_dir, issues)。"""
    raw = _proof_cfg(path)
    ev_dir, issues = _proof_env(path, raw)
    return ({} if raw.get("_bad") else raw), ev_dir, issues


def _proof_timeout(cfg: dict, timeout: int) -> int:
    """单条证明命令超时：proof.json 配置优先，其次调用参数与默认 120s。"""
    return int(cfg.get("timeout_s") or timeout or 120)


def _proof_after_drive(ev_dir: Path, ev_rel: str, issues: list) -> dict:
    """drive 后证据快照；空则记 issue（结论不能算通过）。"""
    before = _evidence_snapshot(ev_dir)
    if not before:
        issues.append(f"drive 后证据目录为空或不存在：{ev_rel}")
    return before


def _proof_after_cleanup(before: dict, ev_dir: Path, issues: list) -> dict:
    """cleanup 后证据快照；与 before 不一致则记 issue（证据必须保留）。"""
    after = _evidence_snapshot(ev_dir)
    if before and after != before:
        issues.append("cleanup 后证据丢失或发生变化（证据必须在 cleanup 后仍保留）")
    return after


def _mutation_breakable(mut) -> bool:
    """mutation 是否配置了非空 break 命令列表。"""
    return (isinstance(mut, dict) and isinstance(mut.get("break"), list)
            and bool(mut["break"]))


def _proof_mutation_phase(cfg: dict, step, control: Path, feat: str,
                          strict: bool, issues: list) -> str:
    """变异负向证明：break→drive 必红→restore；返回 mutation 状态。"""
    mut = cfg.get("mutation")
    if not _mutation_breakable(mut):
        if strict:
            issues.append("strict：proof.json 未配置可执行 mutation（无法证明检查能失败）")
        return "not_configured"
    if step("mutation.break", [str(x) for x in mut["break"]]) != 0:
        issues.append("mutation.break 命令失败，无法进行负向证明")
        return "failed"
    mutation = "passed"
    if step("mutation.drive", [str(control), "drive", feat]) == 0:
        issues.append("变异后 control drive 仍通过：检查不能变红，证明无效")
        mutation = "failed"
    restore = mut.get("restore")
    if isinstance(restore, list) and restore:
        if step("mutation.restore", [str(x) for x in restore]) != 0:
            issues.append("mutation.restore 失败：被破坏状态未恢复")
    return mutation


def prove_skill(skill_dir, *, feature: str = "", timeout: int = 120,
                runner=None, strict: bool = False) -> dict:
    """按 launch→doctor→drive→证据→cleanup→证据仍在→mutation 自证验证技能。

    `strict=True` 要求 proof.json 配置可执行 mutation（否则不算证明）。
    runner(argv, cwd, timeout) 可注入（测试用）；默认走 subprocess。
    返回 {"ok", "issues", "feature", "steps", "evidence", "mutation"}。
    """
    path = Path(skill_dir)
    res = validate_skill(path)
    if not res.get("ok"):
        return _proof_fail(list(res.get("issues") or []), feature, [])
    feat = _proof_feature(res, feature)
    steps: list[dict] = []
    control = path / CONTROL
    cfg, ev_dir, issues = _proof_setup(path)
    ev_rel = str(cfg.get("evidence_dir") or "evidence").strip()
    tmo = _proof_timeout(cfg, timeout)

    def step(name: str, argv: list[str]) -> int:
        rc, err = _run_cmd(argv, path, tmo, runner=runner)
        steps.append({"name": name, "rc": rc, "detail": err})
        return rc

    if step("doctor", [str(control), "doctor"]) != 0:
        issues.append("control doctor 失败（环境未就绪，结论应为 inconclusive 而非通过）")
        return _proof_fail(issues, feat, steps)
    if step("drive", [str(control), "drive", feat]) != 0:
        issues.append(f"control drive {feat} 失败（真实用户路径未通过）")
        return _proof_fail(issues, feat, steps)
    before = _proof_after_drive(ev_dir, ev_rel, issues)
    if step("cleanup", [str(control), "cleanup"]) != 0:
        issues.append("control cleanup 失败")
    after = _proof_after_cleanup(before, ev_dir, issues)
    mutation = _proof_mutation_phase(cfg, step, control, feat, strict, issues)
    return {"ok": not issues, "issues": issues, "feature": feat,
            "steps": steps, "evidence": {"before": len(before), "after": len(after)},
            "mutation": mutation}


def coverage_count(workspace) -> int:
    """已建立且结构合法的验证技能所覆盖的 Feature Map 条目数（RSI 验证覆盖棘轮口径）。"""
    root = Path(workspace) / ROOT_DIR
    if not root.is_dir():
        return 0
    total = 0
    try:
        subs = sorted(d for d in root.iterdir() if d.is_dir())
    except OSError:  # noqa: swallow（目录读不到按 0 覆盖，不阻断调度）
        return 0
    for sub in subs:
        res = validate_skill(sub)
        if not res.get("ok"):
            continue
        total += len(res.get("features") or [])
    return total


def write_proof_receipt(skill_dir, result: dict) -> Path:
    """把 prove_skill 结果落成技能目录内的 proof-result.json（供 RSI 记录/审计）。"""
    import json
    path = Path(skill_dir) / PROOF_RESULT
    small = {"schema": "verify_proof_result_v1",
             "ok": bool((result or {}).get("ok")),
             "feature": str((result or {}).get("feature") or ""),
             "mutation": str((result or {}).get("mutation") or ""),
             "evidence": (result or {}).get("evidence") or {},
             "issues": list((result or {}).get("issues") or [])[:8]}
    path.write_text(json.dumps(small, ensure_ascii=False, indent=1) + "\n",
                    encoding="utf-8")
    return path


def proof_counts(workspace) -> dict:
    """统计工作区里已自证通过的技能数与通过 mutation 的数量（读 proof-result.json）。"""
    import json
    root = Path(workspace) / ROOT_DIR
    out = {"proof_ok": 0, "mutation_pass": 0}
    if not root.is_dir():
        return out
    try:
        subs = sorted(d for d in root.iterdir() if d.is_dir())
    except OSError:  # noqa: swallow（目录读不到按 0 计数，不阻断 RSI）
        return out
    for sub in subs:
        if not validate_skill(sub).get("ok"):
            continue
        rp = sub / PROOF_RESULT
        if not rp.is_file():
            continue
        try:
            obj = json.loads(rp.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # noqa: swallow（坏回执按未自证处理，不阻塞其余）
            continue
        if not isinstance(obj, dict) or not obj.get("ok"):
            continue
        out["proof_ok"] += 1
        if str(obj.get("mutation") or "") == "passed":
            out["mutation_pass"] += 1
    return out
