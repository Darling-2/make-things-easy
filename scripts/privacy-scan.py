#!/usr/bin/env python3
"""privacy-scan.py — 发布前密钥/个人信息扫描（GitHub 版本干净的可重复闸门）。

为什么存在
----------
`docs/SECURITY_AND_GITHUB_ZH.md` 的「上传前检查」原来只靠人眼 grep：
漏没漏全看当时记性，换个人或换轮会话就重来一遍。本脚本把那份清单变成
确定性检查——扫被 Git 跟踪的文件（= GitHub 上真正会被人看到的那份），
命中就退出 1，CI 与本地都能跑。

扫描规则住在 `src/agent_stack/ops/privacy.py`（唯一出处），这里只是薄壳。

用法
----
    python3 scripts/privacy-scan.py            # 扫 git 跟踪的文件（推荐）
    python3 scripts/privacy-scan.py --staged   # 只扫暂存区（pre-commit）
    python3 scripts/privacy-scan.py --all      # 扫工作目录全部文件（含未跟踪）
    python3 scripts/privacy-scan.py --json     # 机器可读
    python3 scripts/privacy-scan.py --stack DIR
退出码：0 干净；1 有命中；2 用法错误
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

STACK = Path(__file__).resolve().parents[1]
_SRC = STACK / "src"
# 与 lint.py 同一套置顶口径：先移除再置顶，避免 site-packages 的 .pth
# 或 editable 安装把别的 worktree 排到前面。
if str(_SRC) in sys.path:
    sys.path.remove(str(_SRC))
sys.path.insert(0, str(_SRC))
from agent_stack.ops import privacy as PRIV  # noqa: E402


def _usage() -> str:
    return ("用法: privacy-scan.py [--staged | --all] [--json] [--stack DIR]\n"
            "扫描被 Git 跟踪的文件（默认）或工作目录全部文件，命中密钥/个人信息"
            "即退出 1。\n"
            "  --staged  只扫暂存区（pre-commit 用）\n"
            "  --all     扫工作目录全部文件（含未跟踪、已忽略）\n"
            "  --json    输出 JSON\n"
            "  --stack   指定仓库根（默认本仓库）")


def _parse_args(argv: list[str]) -> tuple[dict | None, int | None]:
    """解析命令行参数。

    返回 ``(opts, rc)``：rc 非 None 时调用方应直接以该退出码结束（用法/错误
    文案已在本函数打印）；正常情况 rc 为 None，opts 含 as_json/staged/
    everything/stack。
    """
    args = list(sys.argv[1:] if argv is None else argv)
    opts = {"as_json": False, "staged": False, "everything": False,
            "stack": STACK}
    while args:
        a = args.pop(0)
        if a == "--json":
            opts["as_json"] = True
        elif a == "--staged":
            opts["staged"] = True
        elif a == "--all":
            opts["everything"] = True
        elif a == "--stack":
            if not args:
                print("privacy-scan: --stack 需要一个目录参数", file=sys.stderr)
                return None, 2
            opts["stack"] = Path(args.pop(0))
        elif a in ("--help", "-h"):
            print(_usage())
            return None, 0
        else:
            print(f"privacy-scan: 未知参数 {a}\n{_usage()}", file=sys.stderr)
            return None, 2
    return opts, None


def _select_files(stack: Path, staged: bool, everything: bool):
    """按扫描模式确定待扫文件清单与范围文案。

    返回 ``(rels, scope, error)``；error 非 None 时表示该模式无法取文件，
    调用方打印后以退出码 2 结束。
    """
    if everything:
        return PRIV.worktree_files(stack), "工作目录全部文件", None
    if staged:
        rels = PRIV.staged_files(stack)
        if rels is None:
            return None, "暂存区", (
                f"privacy-scan: {stack} 不是 Git 仓库，无法读暂存区")
        return rels, "暂存区", None
    rels = PRIV.tracked_files(stack)
    if rels is None:
        return PRIV.worktree_files(stack), "工作目录（未检测到 Git，退回全目录）", None
    return rels, "Git 跟踪的文件", None


def _render_findings(findings: list[dict], scope: str, scanned: int,
                     as_json: bool) -> int:
    """按 JSON 或人类可读格式输出扫描结果，返回进程退出码。"""
    if as_json:
        print(json.dumps({"scope": scope, "scanned": scanned,
                          "findings": findings}, ensure_ascii=False, indent=2))
        return 1 if findings else 0
    if not findings:
        print(f"✓ 发布卫生检查通过（{scope}，{scanned} 个文件："
              f"无密钥/个人信息命中）")
        return 0
    for f in findings:
        loc = f"{f['file']}:{f['line']}" if f["line"] else f["file"]
        print(f"  ✗ [{f['kind']}] {loc}  {f['evidence']}")
    print(f"\n共 {len(findings)} 处命中（{scope}，{scanned} 个文件）——"
          "发布前必须清理或改为占位符")
    return 1


def main(argv: list[str] | None = None) -> int:
    opts, rc = _parse_args(argv)
    if rc is not None:
        return rc
    assert opts is not None
    if opts["staged"] and opts["everything"]:
        print("privacy-scan: --staged 与 --all 不能同时给", file=sys.stderr)
        return 2

    rels, scope, error = _select_files(
        opts["stack"], opts["staged"], opts["everything"])
    if error is not None:
        print(error, file=sys.stderr)
        return 2

    findings = PRIV.scan(opts["stack"], rels)
    return _render_findings(findings, scope, len(rels), opts["as_json"])


if __name__ == "__main__":
    sys.exit(main())