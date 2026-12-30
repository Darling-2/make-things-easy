#!/usr/bin/env python3
"""version_drift 单元测试：版本单一事实源（pyproject / __init__ / CHANGELOG）。

正向：三处同值 → 空列表；真实仓库本身也必须过（正控）。
负向：任一处漂移、任一处缺失 → 必须报。不会红的闸门等于没有闸门。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.ops import docscheck as DC  # noqa: E402


def _stack(tmp: Path, pyproject: str = "6.24.0", init: str = "6.24.0",
           changelog: str = "6.24.0") -> Path:
    (tmp / "src" / "agent_stack").mkdir(parents=True, exist_ok=True)
    (tmp / "pyproject.toml").write_text(
        f'[project]\nversion = "{pyproject}"\n', encoding="utf-8")
    (tmp / "src" / "agent_stack" / "__init__.py").write_text(
        f'__version__ = "{init}"\n', encoding="utf-8")
    (tmp / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## [{changelog}] — 2026-11-16\n", encoding="utf-8")
    return tmp


def _extras(tmp: Path, version: str = "6.24.0") -> Path:
    """补对外可见版本声明：README 中英 / AGENTS / desktop 包与说明。"""
    (tmp / "README.md").write_text(
        f"![Version](https://img.shields.io/badge/version-{version}-"
        f"informational)\n\n- Version **{version}**; stdlib-only.\n",
        encoding="utf-8")
    (tmp / "README.zh-CN.md").write_text(
        f"![Version](https://img.shields.io/badge/version-{version}-"
        f"informational)\n\n- 版本 **{version}**；零依赖。\n",
        encoding="utf-8")
    (tmp / "AGENTS.md").write_text(
        f"面向三平台的交付系统（agent-stack v{version}）。\n",
        encoding="utf-8")
    (tmp / "desktop").mkdir(parents=True, exist_ok=True)
    (tmp / "desktop" / "README.md").write_text(
        f"面向 agent-stack v{version} 的桌面端。\n", encoding="utf-8")
    (tmp / "desktop" / "package.json").write_text(
        f'{{"name": "mte-desktop", "version": "{version}"}}\n',
        encoding="utf-8")
    (tmp / "desktop" / "package-lock.json").write_text(
        f'{{"name": "mte-desktop", "version": "{version}",'
        f'"packages": {{"": {{"version": "{version}"}}}}}}\n',
        encoding="utf-8")
    return tmp


def test_consistent() -> None:
    with tempfile.TemporaryDirectory() as t:
        assert DC.version_drift(_stack(Path(t))) == []


def test_optional_consistent() -> None:
    with tempfile.TemporaryDirectory() as t:
        tree = _extras(_stack(Path(t)))
        assert DC.version_drift(tree) == []


def test_readme_zh_drift() -> None:
    with tempfile.TemporaryDirectory() as t:
        tree = _extras(_stack(Path(t)))
        (tree / "README.zh-CN.md").write_text(
            "- 版本 **6.23.0**；零依赖。\n", encoding="utf-8")
        out = DC.version_drift(tree)
        assert any(d["where"] == "README.zh-CN.md" for d in out), out


def test_desktop_package_drift() -> None:
    with tempfile.TemporaryDirectory() as t:
        tree = _extras(_stack(Path(t)))
        (tree / "desktop" / "package.json").write_text(
            '{"name": "mte-desktop", "version": "6.23.0"}\n',
            encoding="utf-8")
        out = DC.version_drift(tree)
        assert any(d["where"] == "desktop/package.json" for d in out), out


def test_optional_missing_declaration() -> None:
    with tempfile.TemporaryDirectory() as t:
        tree = _extras(_stack(Path(t)))
        (tree / "README.md").write_text("# no version here\n",
                                        encoding="utf-8")
        out = DC.version_drift(tree)
        assert any(d["where"] == "README.md"
                   and "找不到版本声明" in d["evidence"] for d in out), out


def test_real_repo_consistent() -> None:
    drift = DC.version_drift()
    assert drift == [], f"真实仓库版本漂移: {drift}"


def test_init_drift() -> None:
    with tempfile.TemporaryDirectory() as t:
        out = DC.version_drift(_stack(Path(t), init="0.2.0"))
        assert out, "__init__ 漂移未被报出"
        assert any("__init__" in d["where"] for d in out)


def test_changelog_drift() -> None:
    with tempfile.TemporaryDirectory() as t:
        out = DC.version_drift(_stack(Path(t), changelog="6.23.0"))
        assert out, "CHANGELOG 漂移未被报出"


def test_missing_file() -> None:
    with tempfile.TemporaryDirectory() as t:
        s = _stack(Path(t))
        (s / "CHANGELOG.md").unlink()
        out = DC.version_drift(s)
        assert out, "缺文件未被报出"
        assert any("不存在" in d["evidence"] for d in out)


def test_missing_declaration() -> None:
    with tempfile.TemporaryDirectory() as t:
        s = _stack(Path(t))
        (s / "pyproject.toml").write_text("[project]\nname = 'x'\n",
                                         encoding="utf-8")
        out = DC.version_drift(s)
        assert out, "找不到版本声明未被报出"


def main() -> int:
    try:
        test_consistent()
        test_optional_consistent()
        test_readme_zh_drift()
        test_desktop_package_drift()
        test_optional_missing_declaration()
        test_real_repo_consistent()
        test_init_drift()
        test_changelog_drift()
        test_missing_file()
        test_missing_declaration()
    except AssertionError as e:
        print(f"\n✗ 断言失败: {e}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())