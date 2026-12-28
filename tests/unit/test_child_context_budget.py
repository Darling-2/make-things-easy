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

        # 动态预算：按模型窗口比例 min(window*0.15, soft_cap)，不再固定 2400。
        budget = CB.dynamic_max_chars(soft_cap=12000)
        check("动态预算在软上限内", 256 <= budget <= 12000, str(budget))
        import tempfile
        with tempfile.TemporaryDirectory(prefix="ctx-vis-") as tmp:
            topic = Path(tmp)
            for uid, zone, name, body in (
                    ("root", "forward_out", "summary.md", "根正向摘要"),
                    ("parent", "forward_out", "summary.md", "父正向摘要"),
                    ("child", "forward_out", "summary.md", "子正向摘要"),
                    ("child", "reverse_out", "manifest.md", "子反向清单"),
                    ("parent", "forward_out/details", "research.md", "父深层调研"),
                    ("child", "reverse_out/artifacts", "src.py", "print('x')")):
                path = topic / "nodes" / uid / zone / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body, encoding="utf-8")
            fwd = CB.assemble_visibility(topic, unit_id="leaf",
                                         ancestors=["parent", "root"],
                                         parent_id="parent", phase="forward",
                                         max_chars=4000)
            fwd_text = CB.render_visibility(fwd)
            check("正向可见含祖先摘要", "父正向摘要" in fwd_text and "根正向摘要" in fwd_text)
            check("正向不可见子节点", "子正向摘要" not in fwd_text)
            check("Tier 2 推荐清单含祖先 details",
                  "node:parent/forward_out/details/research.md" in fwd["recommended_files"])
            check("Tier 3 提示含 search_archive/inspect_artifact",
                  "search_archive" in fwd_text and "inspect_artifact" in fwd_text)
            check("Tier 3 提示如实说明 strict 沙箱挂载边界",
                  "strict" in fwd_text and "不要反复重试" in fwd_text)
            check("Tier 1 核心摘要预算 ≤ 2KB",
                  fwd["tier1_budget_chars"] <= CB.TIER1_MAX_CHARS
                  and fwd["tier1_chars"] <= CB.TIER1_MAX_CHARS,
                  str(fwd.get("tier1_chars")))
            check("build_tiered_context 语义别名可用",
                  CB.build_tiered_context(topic, unit_id="leaf",
                                          ancestors=["parent"],
                                          phase="forward")["phase"] == "forward")
            rev = CB.assemble_visibility(topic, unit_id="parent",
                                         ancestors=["root"], children=["child"],
                                         parent_id="root", phase="reverse",
                                         max_chars=4000)
            rev_text = CB.render_visibility(rev)
            check("反向可见含自身与直接子摘要",
                  "父正向摘要" in rev_text and "子正向摘要" in rev_text
                  and "子反向清单" in rev_text)
            check("Tier 2 推荐清单含子节点 artifacts",
                  "node:child/reverse_out/artifacts/src.py" in rev["recommended_files"])
            zones = CB.ensure_unit_zones(topic, "leaf")
            check("三分区目录齐全",
                  all((zones[z]).is_dir() for z in ("private", "forward_out",
                                                    "reverse_out", "contracts")))
    except AssertionError as exc:
        print(f"\n✗ 断言失败: {exc}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
