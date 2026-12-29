#!/usr/bin/env python3
"""控制台外部回执箱只读视图：统计归并、过滤、容错、HTTP 路由与前端接线。

口径：
- pending=queued+sending，sent=delivered+acked，failed=任务 outcome=failed，
  dead=state=dead；failed 与 dead 允许重叠（重试耗尽的失败行）。
- 目录不存在是真零（root_exists=False）；stats/list 抛错时计数为 None，
  绝不写成 0 冒充“没有死信”。
- 只走 store 的只读 API；HTTP 仅注册 GET 路由，不暴露任何写动作。
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.store import delivery_outbox as O  # noqa: E402
from agent_stack.apps.console_outbox import delivery_outbox_view as V  # noqa: E402


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{name} {detail}".strip() or name)


def _claim_token(row: dict) -> str:
    return str(row["delivery_lease"]["token"])


def _seed_mixed() -> dict:
    """造三行：已确认成功 / 失败转死信 / 部分成功仍在排队。"""
    ok = O.enqueue("topic-ok", outcome="succeeded", request_id="req-ok",
                   reply_to="hermes://a", summary="交付完成")
    fail = O.enqueue("topic-fail", outcome="failed", request_id="req-fail",
                     reply_to="hermes://b", summary="boom", max_attempts=1)
    partial = O.enqueue("topic-partial", outcome="partial",
                        request_id="req-partial", reply_to="hermes://c",
                        summary="部分产物缺失")
    c = O.claim(ok["id"], owner="test", force=True)
    O.try_mark_delivered(ok["id"], evidence="200",
                         lease_token=_claim_token(c))
    O.ack(ok["id"], by="hermes")
    c2 = O.claim(fail["id"], owner="test", force=True)
    O.mark_dead(fail["id"], "4xx rejected", lease_token=_claim_token(c2))
    return {"ok": ok, "fail": fail, "partial": partial}


def test_empty_and_missing_root() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["AGENT_STACK_DELIVERY_OUTBOX"] = str(Path(tmp) / "box")
        d = V()
        check("目录不存在=真零且 root_exists=False",
              d["ok"] is True and d["root_exists"] is False
              and d["counts"]["total"] == 0 and d["recent"] == [],
              json.dumps(d, ensure_ascii=False))
        check("空目录统计键齐全且为整数零",
              all(d["counts"][k] == 0 for k in
                  ("pending", "sent", "failed", "dead", "queued", "sending",
                   "delivered", "acked", "partial")),
              str(d["counts"]))


def test_counts_buckets_and_outcomes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["AGENT_STACK_DELIVERY_OUTBOX"] = str(Path(tmp) / "box")
        _seed_mixed()
        d = V(limit=50)
        c = d["counts"]
        check("总数 3", c["total"] == 3, str(c))
        check("pending=queued+sending=1", c["pending"] == 1
              and c["queued"] == 1 and c["sending"] == 0, str(c))
        check("sent=delivered+acked=1", c["sent"] == 1
              and c["delivered"] == 0 and c["acked"] == 1, str(c))
        check("failed 按 outcome 计=1，partial=1",
              c["failed"] == 1 and c["partial"] == 1
              and c["outcomes"]["failed"] == 1
              and c["outcomes"]["partial"] == 1
              and c["outcomes"]["succeeded"] == 1, str(c))
        check("dead=1 且带错误分类",
              c["dead"] == 1 and c["dead_by_category"].get("non_retryable") == 1,
              str(c))
        check("最近记录 3 条且字段裁剪",
              len(d["recent"]) == 3
              and all(set(r) >= {"id", "topic", "outcome", "state",
                                 "attempts", "reply_to", "created_at",
                                 "last_error", "summary"} for r in d["recent"]),
              str(d["recent"]))


def test_filters_topic_limit() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["AGENT_STACK_DELIVERY_OUTBOX"] = str(Path(tmp) / "box")
        _seed_mixed()
        # 桶过滤
        dead = V(bucket="dead")
        check("dead 桶只回死信",
              [r["topic"] for r in dead["recent"]] == ["topic-fail"]
              and dead["recent_total"] == 1, str(dead["recent"]))
        pending = V(bucket="pending")
        check("pending 桶只回排队/发送中",
              {r["state"] for r in pending["recent"]} <= {"queued", "sending"}
              and pending["recent_total"] == 1, str(pending["recent"]))
        sent = V(bucket="sent")
        check("sent 桶只回已投递/已确认",
              {r["state"] for r in sent["recent"]} <= {"delivered", "acked"}
              and sent["recent_total"] == 1, str(sent["recent"]))
        # topic 精确过滤
        only = V(topic="topic-ok")
        check("topic 过滤", [r["topic"] for r in only["recent"]] == ["topic-ok"])
        # limit 截断与 recent_total
        for i in range(12):
            O.enqueue(f"bulk-{i}", outcome="succeeded")
        page = V(limit=5)
        check("limit 截断且 total 为过滤前总数",
              len(page["recent"]) == 5 and page["recent_total"] == 15
              and page["recent_truncated"] is True,
              f"{len(page['recent'])}/{page['recent_total']}")
        # 非法参数回落/钳制
        check("非法 bucket 回落 all", V(bucket="nope")["bucket"] == "all")
        check("非法 limit 回落默认", V(limit="abc")["limit"] == 50)
        check("limit 上限钳制 200", V(limit=99999)["limit"] == 200)
        check("limit 下限钳制 1", V(limit=-3)["limit"] == 1)


def test_long_text_clipped() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["AGENT_STACK_DELIVERY_OUTBOX"] = str(Path(tmp) / "box")
        O.enqueue("topic-long", outcome="failed",
                  summary="x" * 500, reply_to="y" * 300)
        r = V()["recent"][0]
        check("summary/reply_to 截断",
              len(r["summary"]) <= 240 and len(r["reply_to"]) <= 160,
              f"{len(r['summary'])}/{len(r['reply_to'])}")


def test_read_failure_null_not_zero() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["AGENT_STACK_DELIVERY_OUTBOX"] = str(Path(tmp) / "box")
        _seed_mixed()
        # stats 与 list 同时失败：ok=False、计数 None、recent 空、错误串带两类。
        with patch.object(O, "stats", side_effect=RuntimeError("boom-stats")), \
                patch.object(O, "list", side_effect=RuntimeError("boom-list")):
            d = V()
        check("双读失败 ok=False 且计数全 None",
              d["ok"] is False and d["counts"] is None and d["recent"] == []
              and "boom-stats" in d["unreadable"]
              and "boom-list" in d["unreadable"],
              str(d))
        # 仅 stats 失败、list 成功：状态计数 None，但 outcome 仍可从行算出。
        with patch.object(O, "stats", side_effect=RuntimeError("boom-stats")):
            d2 = V()
        check("部分失败：状态 None、outcome 仍统计",
              d2["ok"] is False
              and d2["counts"]["queued"] is None
              and d2["counts"]["dead"] is None
              and d2["counts"]["failed"] == 1
              and len(d2["recent"]) == 3
              and "boom-stats" in d2["unreadable"],
              str(d2["counts"]))


def test_http_route_registered_and_readonly() -> None:
    script = ROOT / "scripts" / "agent-dashboard.py"
    spec = importlib.util.spec_from_file_location(
        "agent_dashboard_outbox_test", script)
    assert spec is not None and spec.loader is not None
    DASH = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(DASH)

    route = "/api/console/delivery_outbox"
    check("GET 路由已注册",
          route in DASH._GET_API_ROUTES
          and DASH._GET_API_ROUTES[route]
          is DASH.Handler._route_delivery_outbox)
    # 只读保证：数据层对 store 模块只访问 root/stats/list/corrupt_rows，
    # 不出现 enqueue/claim/ack/mark_dead/redrive 等变更入口（AST 检查，
    # 不被注释里的说明文字误导）。
    import ast
    import inspect
    src = inspect.getsource(V)
    tree = ast.parse(src)
    accessed = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                and node.value.id == "OUT":
            accessed.add(node.attr)
    check("数据层仅调用只读 store API",
          accessed <= {"root", "stats", "list", "corrupt_rows"},
          str(sorted(accessed)))
    check("HTTP 处理函数调用只读视图",
          "delivery_outbox_view" in inspect.getsource(
              DASH.Handler._route_delivery_outbox))

    with tempfile.TemporaryDirectory() as tmp:
        os.environ["AGENT_STACK_DELIVERY_OUTBOX"] = str(Path(tmp) / "box")
        O.enqueue("http-topic", outcome="succeeded", reply_to="hermes://x")

        h = object.__new__(DASH.Handler)
        h.path = route + "?limit=2&bucket=all"
        captured: dict = {}

        def fake_send_json(page, fn, cache=0.0):
            captured["page"] = page
            captured["body"] = fn()

        h._send_json = fake_send_json
        DASH.Handler._route_delivery_outbox(h, route, {})
        body = captured["body"]
        check("路由返回可 JSON 序列化的视图",
              captured["page"] == route and body["ok"] is True
              and body["counts"]["total"] == 1
              and body["limit"] == 2,
              json.dumps(body, ensure_ascii=False)[:400])

        # 非法 limit 不抛 500，回落默认。
        h.path = route + "?limit=notanint"
        captured.clear()
        DASH.Handler._route_delivery_outbox(h, route, {})
        check("非法 limit 回落 50", captured["body"]["limit"] == 50)


def test_frontend_wiring() -> None:
    html = (ROOT / "dashboard" / "console.html").read_text(encoding="utf-8")
    js = (ROOT / "dashboard" / "console.js").read_text(encoding="utf-8")
    css = (ROOT / "dashboard" / "console.css").read_text(encoding="utf-8")

    check("HTML 导航与页面",
          'data-tab="outbox"' in html and 'id="p-outbox"' in html
          and 'id="ob-rows"' in html and 'id="ob-filter"' in html)
    check("HTML 四个统计卡",
          all(x in html for x in
              ('id="ob-pending"', 'id="ob-sent"', 'id="ob-failed"',
               'id="ob-dead"')))
    check("JS tab 映射/命令面板/请求/渲染/轮询/筛选",
          'outbox: "回执"' in js
          and "/api/console/delivery_outbox" in js
          and "function renderOutbox" in js
          and "function loadOutbox" in js
          and 'if (tab === "outbox") loadOutbox(true)' in js
          and 'state.tab === "outbox"' in js
          and 'data-bucket' in html
          and "state.outboxBucket" in js)
    check("CSS 状态色与四列布局",
          ".ob-kpis" in css and ".ob-st.dead" in css
          and ".ob-oc.failed" in css)
    # 编号顺延：新页是 04，其后主题页为 05。
    check("导航编号顺延",
          'data-tab="outbox"><span class="idx">04</span>' in html
          and 'data-tab="topics"><span class="idx">05</span>' in html)

    node = shutil.which("node")
    if node:
        r = subprocess.run([node, "--check", str(ROOT / "dashboard" / "console.js")],
                          capture_output=True, text=True)
        check("console.js 通过 node --check", r.returncode == 0, r.stderr)
    else:
        print("(跳过 node --check：本机无 node)")


def main() -> int:
    try:
        test_empty_and_missing_root()
        test_counts_buckets_and_outcomes()
        test_filters_topic_limit()
        test_long_text_clipped()
        test_read_failure_null_not_zero()
        test_http_route_registered_and_readonly()
        test_frontend_wiring()
    except AssertionError as exc:
        print(f"\n✗ 断言失败: {exc}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
