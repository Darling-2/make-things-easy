"""角色级模型分档：`roles.<role>.model` 显式覆盖模型策略。

让强模型只做判断/验证/规划，便宜模型做生成：在 `config/agents.json` 的
`roles` 里按角色写 `model` 即可（例如 executor 用便宜档、checker/F1 用强档）；
不写则保持原模型策略。纯函数，不读写状态、不发起调用。
"""
from __future__ import annotations


def role_model(role: str, cfg: dict | None = None) -> str:
    """返回角色显式配置的模型名；未配置/配置非法返回空串。"""
    if cfg is None:
        try:
            from agent_stack.agents.drivers import config as _config
            cfg = _config()
        except Exception:  # noqa: BLE001  # noqa: swallow（配置读不到=未配置角色模型，走原策略）
            return ""
    if not isinstance(cfg, dict):
        return ""
    roles = cfg.get("roles")
    if not isinstance(roles, dict):
        return ""
    opts = roles.get(str(role or "").strip())
    if not isinstance(opts, dict):
        return ""
    return str(opts.get("model") or "").strip()
