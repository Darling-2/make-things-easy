#!/usr/bin/env python3
"""TopicTag 回执字段：序列化往返 + 旧账缺字段兼容。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.contracts import TopicTag  # noqa: E402
from agent_stack.store.topic import tag_for  # noqa: E402


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{name} {detail}".strip() or name)


def main() -> int:
    try:
        tag = tag_for("external", submitted_by="hermes", note="n",
                      request_id="req-1", reply_to="telegram:42")
        d = tag.to_dict()
        check("request_id 落盘", d["request_id"] == "req-1", str(d))
        check("reply_to 落盘", d["reply_to"] == "telegram:42", str(d))
        back = TopicTag.from_dict(d)
        check("往返一致", back == tag, str(back))

        old = TopicTag.from_dict({"origin": "human", "submitted_by": "me"})
        check("旧账缺字段有默认", old.request_id == "" and old.reply_to == "")
        check("旧账 origin 保留", old.origin == "human")

        long = tag_for("external", request_id="r" * 500, reply_to="t" * 900)
        check("request_id 有上限", len(long.request_id) == 200,
              str(len(long.request_id)))
        check("reply_to 有上限", len(long.reply_to) == 400,
              str(len(long.reply_to)))
    except AssertionError as exc:
        print(f"\n✗ 断言失败: {exc}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
