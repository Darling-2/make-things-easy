#!/usr/bin/env python3
"""打包资产清单一致性 + console 入口自检（本地确定性，不构建/不联网）。

真实 ``python -m build`` + 干净 venv 安装 + ``agent-stack-bootstrap`` 自检
在 ``.github/workflows/ci.yml`` 的 ``packaging-smoke`` job 里跑；本文件把
"三处清单（discovery.REQUIRED_RESOURCES / pyproject data-files /
MANIFEST.in）与磁盘真实资产一致、本机运行态文件不进 sdist、入口可导入"
钉死，使清单漂移在秒级单测里就红，而不是等 CI 构建。

设计口径：
- ``config/`` 下的出厂模板/默认 JSON 与 ``stack.env.example`` 必须三处齐全；
- ``roles/``、``dashboard/`` 的运行资产逐个对得上（``*.md`` 文档除外）；
- 本机运行态/密钥文件（agents/hermes-profiles/life/capabilities.json、
  stack.env、config/private）不进 wheel data-files，且 MANIFEST.in 显式
  exclude，避免被 ``config/*.json`` 通配带进 sdist；
- ``god-file-exemptions.json`` 只被未入包的 ``scripts/hygiene.py`` 读取，
  属 CI 策略文件：随 MANIFEST 源快照，但不进 wheel data-files/
  REQUIRED_RESOURCES（见 discovery 注释）。
"""
from __future__ import annotations

import fnmatch
import os
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

#: 本机生成/含密钥引用的运行态文件（.gitignore 已忽略其中大部分）。
#: capabilities.json 按文档由用户从 .example 复制，同样不应作为出厂默认打包。
LOCAL_RUNTIME_FILES = (
    "config/agents.json",
    "config/hermes-profiles.json",
    "config/life.json",
    "config/capabilities.json",
    "config/stack.env",
)

#: 目录级本机数据/密钥，MANIFEST prune。
LOCAL_RUNTIME_DIRS = ("config/private",)

#: 纯文档（不被运行时读取），不要求进 data-files/REQUIRED。
DOC_FILES = {
    "config/README.md",
    "dashboard/README.md",
    "dashboard/vendor/light-ui/README.md",
}

#: 仅 CI/开发脚本消费的策略文件：MANIFEST 通配会带进 sdist 源快照，
#: 但 scripts/ 不入 wheel，故不进 data-files/REQUIRED_RESOURCES。
SDIST_ONLY_FILES = {
    "config/god-file-exemptions.json",
}

_ASSET_PREFIXES = ("config/", "roles/", "dashboard/")
_QUOTED_RE = re.compile(r'"([^"]+)"')


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{name} {detail}".strip() or name)


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _fnmatch_any(rel: str, patterns) -> bool:
    return any(fnmatch.fnmatchcase(rel, p) for p in patterns)


def _parse_data_files(pyproject_text: str) -> list[str]:
    """提取 [tool.setuptools.data-files] 段内的源路径模式（去掉 share/ 目标键）。"""
    start = pyproject_text.find("[tool.setuptools.data-files]")
    check("pyproject 有 data-files 段", start != -1)
    rest = pyproject_text[start + len("[tool.setuptools.data-files]"):]
    nxt = rest.find("\n[")
    section = rest[:nxt] if nxt != -1 else rest
    sources = []
    for token in _QUOTED_RE.findall(section):
        if token.startswith(_ASSET_PREFIXES):
            sources.append(token)
    return sources


def _parse_manifest(manifest_text: str):
    includes, excludes, prunes = [], [], []
    for raw in manifest_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        directive = parts[0]
        tokens = [t for t in parts[1:] if not t.startswith("#")]
        if directive in ("include", "recursive-include", "global-include"):
            # recursive-include 首 token 是目录；对文件匹配无影响（目录不会
            # 等于具体文件路径），直接收全部模式即可。
            includes.extend(tokens)
        elif directive in ("exclude", "global-exclude"):
            excludes.extend(tokens)
        elif directive == "prune":
            prunes.extend(tokens)
    return includes, excludes, prunes


def _is_local_runtime(rel: str) -> bool:
    if rel.startswith("config/private/"):
        return True
    if rel in LOCAL_RUNTIME_FILES:
        return True
    # .gitignore 的 config/*.local.* / config/*-local.* 形态。
    base = Path(rel).name
    return (".local." in base or base.endswith("-local.json"))


def test_required_resources_on_disk_and_listed() -> None:
    from agent_stack.apps import discovery as DISC

    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    manifest = (ROOT / "MANIFEST.in").read_text(encoding="utf-8")
    data_patterns = _parse_data_files(pyproject)
    inc_patterns, exc_patterns, prune_dirs = _parse_manifest(manifest)

    check("data-files 解析非空", len(data_patterns) >= 20,
          f"仅解析到 {len(data_patterns)} 条")

    for rel in DISC.REQUIRED_RESOURCES:
        check(f"必需资源真实存在 {rel}", (ROOT / rel).is_file())
        check(f"pyproject data-files 覆盖 {rel}",
              _fnmatch_any(rel, data_patterns), str(data_patterns))
        check(f"MANIFEST.in 覆盖 {rel}",
              _fnmatch_any(rel, inc_patterns), str(inc_patterns))

    # 本机运行态文件不得进 wheel data-files；MANIFEST 必须显式排除。
    for rel in LOCAL_RUNTIME_FILES:
        check(f"本机文件不进 data-files {rel}",
              not _fnmatch_any(rel, data_patterns))
        check(f"MANIFEST 显式 exclude {rel}",
              _fnmatch_any(rel, exc_patterns), str(exc_patterns))
    for d in LOCAL_RUNTIME_DIRS:
        check(f"MANIFEST prune {d}", d in prune_dirs, str(prune_dirs))


def test_disk_assets_are_exhaustively_packaged() -> None:
    """磁盘上的运行资产（除文档/本机数据/CI 策略）必须在三处清单内。

    反向枚举防止"新增一个 dashboard/config 资产但忘了 data-files"。
    """
    from agent_stack.apps import discovery as DISC

    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    manifest = (ROOT / "MANIFEST.in").read_text(encoding="utf-8")
    data_patterns = _parse_data_files(pyproject)
    inc_patterns, _, _ = _parse_manifest(manifest)

    scanned = 0
    for base_dir in ("config", "roles", "dashboard"):
        for path in (ROOT / base_dir).rglob("*"):
            if not path.is_file():
                continue
            rel = _rel(path)
            if rel in DOC_FILES or rel in SDIST_ONLY_FILES:
                continue
            if _is_local_runtime(rel):
                # 本机数据只要求被排除（上一个用例已断言），不要求打包。
                continue
            scanned += 1
            check(f"磁盘资产在 REQUIRED 清单 {rel}",
                  rel in DISC.REQUIRED_RESOURCES,
                  "新增出厂资产需加入 discovery.REQUIRED_RESOURCES")
            check(f"磁盘资产在 data-files {rel}",
                  _fnmatch_any(rel, data_patterns),
                  "新增出厂资产需加入 pyproject data-files")
            check(f"磁盘资产在 MANIFEST {rel}",
                  _fnmatch_any(rel, inc_patterns),
                  "新增出厂资产需加入 MANIFEST.in")

    check("反向枚举覆盖了足够多资产", scanned >= 35, f"仅 {scanned} 个")


def test_entry_point_importable_and_help_exits_zero() -> None:
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    check(
        "console entry 声明",
        'agent-stack-bootstrap = "agent_stack.apps.bootstrap:main"'
        in pyproject,
    )
    from agent_stack.apps import bootstrap as BS

    check("bootstrap.main 可调用", callable(getattr(BS, "main", None)))
    try:
        BS.main(["--help"])
    except SystemExit as exc:
        check("--help 退出码 0", exc.code == 0, f"code={exc.code}")


def test_optional_built_wheel_contents() -> None:
    """若本地已构建 wheel（dist/*.whl 或 AGENT_STACK_WHEEL），逐文件校验。

    CI 的 packaging-smoke job 会真实 build + 干净 venv 安装并跑此断言；
    未构建时这里安静跳过（退出 0），不把"没跑构建"伪装成失败。
    """
    wheel_env = os.environ.get("AGENT_STACK_WHEEL", "").strip()
    wheel = Path(wheel_env) if wheel_env else None
    if wheel is None:
        candidates = sorted((ROOT / "dist").glob("*.whl"))
        wheel = candidates[0] if candidates else None
    if wheel is None or not wheel.is_file():
        print("  · 未发现已构建 wheel（dist/*.whl），跳过实包内容校验；"
              "CI packaging-smoke 会构建并安装")
        return

    from agent_stack.apps import discovery as DISC

    with zipfile.ZipFile(wheel) as zf:
        names = zf.namelist()
    for rel in DISC.REQUIRED_RESOURCES:
        check(f"wheel 内含 share/agent-stack/{rel}",
              any(n.endswith(f"share/agent-stack/{rel}") for n in names),
              str(wheel.name))
    for rel in LOCAL_RUNTIME_FILES:
        check(f"wheel 不含本机文件 {rel}",
              not any(n.endswith(f"share/agent-stack/{rel}") for n in names))
    print(f"  ✓ wheel 实包校验通过：{wheel.name} "
          f"（{len(DISC.REQUIRED_RESOURCES)} 项资源）")


def main() -> int:
    test_required_resources_on_disk_and_listed()
    print("  ✓ 三处清单一致 + 本机运行态排除")
    test_disk_assets_are_exhaustively_packaged()
    print("  ✓ 磁盘 config/roles/dashboard 资产反向枚举齐全")
    test_entry_point_importable_and_help_exits_zero()
    print("  ✓ console 入口可导入且 --help 退出 0")
    test_optional_built_wheel_contents()
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
