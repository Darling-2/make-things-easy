#!/usr/bin/env python3
"""每家上游限速计划的查看与检查（rateplan 状态台）。

计划本体在 config/rateplan.json——每家规则手工维护（带来源 URL 与检索
日期），learn 不覆盖它。本文件只是 CLI 外壳，实现在
`agent_stack.gateways.model.rateplan`。

用法
----
    model-rateplan.py                     # status：每家计划 vs 实际用量
    model-rateplan.py check --model X --provider nvidia
                                          # 查一个组合现在违反哪些限额
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.gateways.model import rateplan  # noqa: E402

if __name__ == "__main__":
    rc = rateplan.main(sys.argv[1:])
    sys.exit(rc)
