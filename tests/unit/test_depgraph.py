#!/usr/bin/env python3
"""depgraph.py 单元测试：覆盖三种形状——空依赖、多级依赖链、未知引用。"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

# 导入 depgraph 模块
SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import depgraph


def _write_workstreams(tmpdir: Path, workstreams: list[dict]) -> Path:
    """在临时目录写入 workstreams.json，返回 topic 目录路径。"""
    topic_dir = tmpdir / "topic"
    topic_dir.mkdir(parents=True, exist_ok=True)
    (topic_dir / "workstreams.json").write_text(
        json.dumps({"workstreams": workstreams}, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )
    return topic_dir


def _run_depgraph(topic_dir: Path) -> str:
    """调用 depgraph 主逻辑并返回 mermaid 输出。"""
    workstreams = depgraph.parse_workstreams(topic_dir)
    edges, _ = depgraph.build_graph(workstreams)
    cycles = depgraph.detect_cycles(edges)
    return depgraph.generate_mermaid(workstreams, edges, cycles)


def test_empty_dependencies() -> None:
    """空依赖：无 depends_on 字段，只有节点无边。"""
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        workstreams = [
            {"id": "p1", "part": "任务 A"},
            {"id": "p2", "part": "任务 B"},
        ]
        topic_dir = _write_workstreams(tmpdir, workstreams)
        mermaid = _run_depgraph(topic_dir)

        # 断言：包含两个节点
        assert 'p1["任务 A"]' in mermaid, f"缺少节点 p1: {mermaid}"
        assert 'p2["任务 B"]' in mermaid, f"缺少节点 p2: {mermaid}"
        # 断言：无边
        assert "-->" not in mermaid, f"不应有边: {mermaid}"
        # 断言：无环标注
        assert "Cycle detection" not in mermaid, f"不应有环标注: {mermaid}"
        print("  ✓ test_empty_dependencies")


def test_multi_level_chain() -> None:
    """多级依赖链：p1 -> p2 -> p3。"""
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        workstreams = [
            {"id": "p1", "part": "第一步"},
            {"id": "p2", "part": "第二步", "depends_on": ["p1"]},
            {"id": "p3", "part": "第三步", "depends_on": ["p2"]},
        ]
        topic_dir = _write_workstreams(tmpdir, workstreams)
        mermaid = _run_depgraph(topic_dir)

        # 断言：包含三个节点
        assert 'p1["第一步"]' in mermaid
        assert 'p2["第二步"]' in mermaid
        assert 'p3["第三步"]' in mermaid
        # 断言：包含两条边 p2->p1, p3->p2（depends_on 指向被依赖者，边从依赖方指向被依赖方）
        assert "p2 --> p1" in mermaid, f"缺少边 p2->p1: {mermaid}"
        assert "p3 --> p2" in mermaid, f"缺少边 p3->p2: {mermaid}"
        # 断言：无环标注
        assert "Cycle detection" not in mermaid, f"不应有环标注: {mermaid}"
        print("  ✓ test_multi_level_chain")


def test_unknown_reference() -> None:
    """未知引用：depends_on 指向不存在的 id（p1 依赖 nope）。"""
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        workstreams = [
            {"id": "p1", "part": "有依赖的任务", "depends_on": ["nope"]},
            {"id": "p2", "part": "独立任务"},
        ]
        topic_dir = _write_workstreams(tmpdir, workstreams)
        mermaid = _run_depgraph(topic_dir)

        # 断言：包含两个节点
        assert 'p1["有依赖的任务"]' in mermaid
        assert 'p2["独立任务"]' in mermaid
        # 断言：无边（未知依赖被忽略）
        assert "-->" not in mermaid, f"未知依赖不应产生边: {mermaid}"
        # 断言：无环标注
        assert "Cycle detection" not in mermaid, f"不应有环标注: {mermaid}"
        print("  ✓ test_unknown_reference")


def test_cycle_detection() -> None:
    """额外：环检测（p1->p2->p1）。"""
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        workstreams = [
            {"id": "p1", "part": "任务 1", "depends_on": ["p2"]},
            {"id": "p2", "part": "任务 2", "depends_on": ["p1"]},
        ]
        topic_dir = _write_workstreams(tmpdir, workstreams)
        mermaid = _run_depgraph(topic_dir)

        # 断言：包含两个节点
        assert 'p1["任务 1"]' in mermaid
        assert 'p2["任务 2"]' in mermaid
        # 断言：包含两条边
        assert "p2 --> p1" in mermaid
        assert "p1 --> p2" in mermaid
        # 断言：有环标注
        assert "Cycle detection" in mermaid, f"应有环标注: {mermaid}"
        assert "classDef cycle1" in mermaid
        assert "class p1 cycle1" in mermaid
        assert "class p2 cycle1" in mermaid
        print("  ✓ test_cycle_detection")


def main() -> int:
    print("=" * 60)
    print("depgraph.py 单元测试")
    print("=" * 60)

    try:
        test_empty_dependencies()
        test_multi_level_chain()
        test_unknown_reference()
        test_cycle_detection()
    except AssertionError as e:
        print(f"\n✗ 断言失败: {e}")
        return 1
    except Exception as e:
        print(f"\n✗ 意外错误: {e}")
        import traceback
        traceback.print_exc()
        return 1

    print("\n" + "=" * 60)
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())