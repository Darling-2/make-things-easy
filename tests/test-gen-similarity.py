import sys
from pathlib import Path

# 仓库根：正常情况是本文件的上一级；在实现沙箱里跑自测时上一级不是仓库，
# 回退到真实仓库（沙箱里仓库只读挂载，能读能导入）。
ROOT = Path(__file__).resolve().parent.parent
if not (ROOT / "scripts").is_dir():
    ROOT = Path.home() / "agent-stack"
sys.path.insert(0, str(ROOT / "src"))
from agent_stack.flow.quad_delegation import _similarity as similarity  # noqa: E402


def test_similarity_basic():
    # 完全相同 -> 1.0
    assert similarity("hello world", "hello world") == 1.0
    # 完全不同 -> 0.0
    assert similarity("hello world", "goodbye mars") == 0.0
    # 部分重叠 -> 0 < sim < 1
    sim = similarity("fitness score", "fitness level")
    assert 0.0 < sim < 1.0


if __name__ == "__main__":
    test_similarity_basic()
    print("test-gen-similarity.py passed")
