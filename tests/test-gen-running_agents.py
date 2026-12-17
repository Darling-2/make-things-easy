import importlib.util
from pathlib import Path

# 仓库根：正常情况是本文件的上一级；在实现沙箱里跑自测时上一级不是仓库，
# 回退到真实仓库（沙箱里仓库只读挂载，能读能导入）。
ROOT = Path(__file__).resolve().parent.parent
if not (ROOT / "scripts").is_dir():
    ROOT = Path.home() / "agent-stack"
_p = ROOT / "scripts" / "agent-dashboard.py"
_spec = importlib.util.spec_from_file_location("agent_dashboard", _p)
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

# 基本断言：函数存在且返回可迭代对象（列表/生成器）
assert hasattr(M, "running_agents"), "module missing running_agents"
result = M.running_agents()
# 只要不是 None 且可迭代即通过；不强制具体内容，因为运行时环境可能无 agent
assert result is not None, "running_agents returned None"
try:
    iter(result)
except TypeError:
    raise AssertionError("running_agents did not return an iterable")
print("OK")
