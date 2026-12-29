"""quad_runner 与阶段辅助模块之间的运行时绑定桥。

阶段辅助模块（quad_step_flow / quad_children_flow / quad_aggregation_flow /
quad_delegation_flow）只依赖本桥，不在模块层反向导入 quad_runner，
避免拆分后形成静态导入环。quad_runner 在自身定义完成后绑定模块对象。
"""
from __future__ import annotations

_runner = None


def bind(runner) -> None:
    global _runner
    _runner = runner


class _RunnerProxy:
    def __getattr__(self, name: str):
        if _runner is None:
            raise RuntimeError("quad_flow_bridge 尚未绑定 quad_runner")
        return getattr(_runner, name)


QR = _RunnerProxy()
