import importlib.util
from pathlib import Path

# 仓库根：正常情况是本文件的上一级；在实现沙箱里跑自测时上一级不是仓库，
# 回退到真实仓库（沙箱里仓库只读挂载，能读能导入）。
ROOT = Path(__file__).resolve().parent.parent
if not (ROOT / "scripts").is_dir():
    ROOT = Path.home() / "agent-stack"
_p = ROOT / "scripts" / "build-model-catalog.py"
_spec = importlib.util.spec_from_file_location("build_model_catalog", _p)
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

def _run_tests():
    # 基本类型检查：返回值应为 str
    result = M.kind_of("gpt-4")
    assert isinstance(result, str), "kind_of should return str"

    # 根据实际实现，kind_of 返回模型类别：embedding/parse/guard/vision/chat
    # gpt-4 不是 embedding/parse/guard/vision，所以应该返回 "chat"
    assert M.kind_of("gpt-4") == "chat", "expected chat for gpt-4"
    assert M.kind_of("gpt-3.5-turbo") == "chat", "expected chat for gpt models"
    assert M.kind_of("claude-2") == "chat", "expected chat for claude models"

    # embedding 类模型
    assert M.kind_of("text-embedding-3-small") == "embedding", "expected embedding for embedding models"
    assert M.kind_of("nomic-embed-text") == "embedding", "expected embedding for nomic embed"

    # parse 类模型
    assert M.kind_of("nemotron-parse") == "parse", "expected parse for nemotron-parse"

    # guard 类模型
    assert M.kind_of("shieldgemma-2b") == "guard", "expected guard for shieldgemma"

    # vision 类模型
    assert M.kind_of("llama-3.2-11b-vision") == "vision", "expected vision for llama vision"

    # 未知模型默认返回 "chat"（不是 None）
    assert M.kind_of("unknown-model-xyz") == "chat", "unknown models should default to chat"

if __name__ == "__main__":
    _run_tests()
    print("All kind_of tests passed")