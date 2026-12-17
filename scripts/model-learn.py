#!/usr/bin/env python3
"""从调用经验学模型供给规则（due.py `supply_learn` 任务的执行体）。

读 calls.jsonl（最近 72h），学三件事写进 config/model-supply.json：
  · per-model 限速节奏 spacing_s（429 前的间隔分位 × 1.15）；
  · per-(kind, model) 近 24h 成功率（policy 对本 kind 低质量压位）；
  · per-provider 60s 突发峰值（同一家上游别短时间连打的软约束）。
实现都在 `agent_stack.gateways.model.supply`；本文件只是 CLI 外壳。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.gateways.model import supply  # noqa: E402

if __name__ == "__main__":
    import json
    r = supply.learn()
    print(json.dumps(r, ensure_ascii=False))
    sys.exit(0 if r.get("ok") else 1)
