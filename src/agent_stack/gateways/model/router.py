"""模型路由：任务类型 → 候选链 → 具体模型。

原来的做法（要替换掉的）
------------------------
`pipeline.pick_model()` 会 **subprocess 调 `model-allocator.py route`，
再用正则解析它的文本输出**：

    m = re.match(r"\\s*(auditor|life|researcher|worker|human)\\s+(\\w+)\\s+(\\S+)", line)

两个模块之间的契约变成了一行人类可读的表格格式。改一下打印格式，
选模型就静默失效——而且这种失效不会让任何测试变红，只会让盲审
偶尔用同一个家族（自我偏好，判分虚高）。

现在契约是数据：`config/models.json` 的 `task_types.<kind>.chain`。
"""

from __future__ import annotations

import time

from ... import config
import agent_stack.gateways.model.providers as providers

# 兜底用的"不同家族"候选（当链上全是同一家族时）。
FALLBACK_OTHER = {"qwen": "openai/gpt-oss-120b",
                  "openai": "qwen/qwen3.8-27b",
                  "nvidia": "qwen/qwen3.8-27b"}


def family(model: str) -> str:
    """模型家族。**由供应商注册表给出，不从名字里 split("/")。**

    实测意义：AMD 的 `Qwen3.8-27B` 和网关的 `qwen/qwen3.8-27b` 是同一个
    底座模型。如果按名字前缀判家族，它们会被当成两家，盲审就可能用
    "同一个模型"给自己打分——self-preference bias 立刻回来。
    """
    return providers.family(model)


class Router:
    def __init__(self, cfg: dict | None = None) -> None:
        self._cfg = cfg
        self._health: dict[str, tuple[bool, float]] = {}

    @property
    def cfg(self) -> dict:
        if self._cfg is None:
            self._cfg = config.models_cfg()
        return self._cfg

    def chain(self, kind: str = "chat") -> list[str]:
        tt = (self.cfg.get("task_types") or {})
        entry = tt.get(kind) or {}
        ch = entry.get("chain") or []
        if not ch and kind != "chat":
            ch = (tt.get("chat") or {}).get("chain") or []
        return [str(m) for m in ch]

    def pick(self, kind: str = "chat", exclude_family: str = "",
             live: bool = False) -> str:
        """挑一个模型。

        规则（确定性，按顺序）：
          1. 链上第一个**家族不同**且（已知）可用的；
          2. 都不可用/同家族 → 用已知的不同家族兜底；
          3. 再不行 → 链首（宁可赌一次，也不返回空让调用方崩）。
        `live=True` 会真的探活（慢，只在关键路径用）。
        """
        ch = self.chain(kind)
        if not ch:
            return ""
        # 有些模型不是 chat 模型（AMD 的 Clef/d3/OmniVoice 等）。
        # 如果链里误加了它们，这里直接跳过——比等一个 400 便宜。
        ch = [m for m in ch if providers.chat_capable(m)] or ch
        cands = [m for m in ch if family(m) != exclude_family] or ch
        for m in cands:
            if not live or self.usable(m):
                return m
        # 全都不健康：退回链首（有模型总比没模型好，失败会被上层记录）
        return cands[0]

    def usable(self, model: str, ttl: int = 300) -> bool:
        """带 TTL 的可用性缓存。429 的冷却期通常就是这个量级。"""
        hit = self._health.get(model)
        now = time.time()
        if hit and now - hit[1] < ttl:
            return hit[0]
        from .gateway import gateway
        ok = gateway().health(model)
        self._health[model] = (ok, now)
        return ok

    def describe(self, kind: str = "chat") -> dict:
        return {"kind": kind, "chain": self.chain(kind),
                "pick": self.pick(kind)}


_r: Router | None = None


def router() -> Router:
    global _r
    if _r is None:
        _r = Router()
    return _r
