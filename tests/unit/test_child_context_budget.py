#!/usr/bin/env python3
"""子交付上下文预算：有界摘要、工件引用保留、空输入安全。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import context_budget as CB  # noqa: E402


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{name} {detail}".strip() or name)


def main() -> int:
    try:
        check("空输入返回空", CB.bounded_child_results([]) == [])

        rows = [{
            "unit_id": f"u{i}",
            "goal": f"子目标{i}：" + "很长的目标描述" * 20,
            "summary": "结论" * 800,
            "artifacts": [{"uri": f"topic-artifact:u{i}/report.md",
                           "sha256": "a" * 64, "kind": "report"}],
            "producer_models": ["model-a"],
            "deliverable_files": [{"path": "a.py", "sha256": "b" * 64}],
        } for i in range(12)]

        out = CB.bounded_child_results(rows, max_chars=2400, per_child_max=500)
        check("子节点一个不少", len(out) == len(rows))
        check("身份保留", [x["unit_id"] for x in out] == [x["unit_id"] for x in rows])
        check("工件引用保留",
              out[0]["artifacts"][0]["uri"] == "topic-artifact:u0/report.md")
        check("生产者模型保留", out[0]["producer_models"] == ["model-a"])
        check("目标被截断", len(out[0]["goal"]) <= CB.GOAL_MAX + 1,
              str(len(out[0]["goal"])))
        total = len(json.dumps(out, ensure_ascii=False, sort_keys=True))
        check("总预算生效", total <= 2400 + 400, f"chars={total}")
        check("摘要被截断", all(len(x["summary"]) <= 500 for x in out))
        check("至少保留部分摘要", any(x["summary"] for x in out))

        small = CB.bounded_child_results(
            [{"unit_id": "u1", "goal": "小目标", "summary": "完整结论"}],
            max_chars=2400)
        check("小结果不被截断", small[0]["summary"] == "完整结论")

        zero = CB.bounded_child_results(rows, max_chars=0)
        check("零预算不丢节点", len(zero) == len(rows))
        check("零预算摘要为空", all(x["summary"] == "" for x in zero))
    except AssertionError as exc:
        print(f"\n✗ 断言失败: {exc}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
