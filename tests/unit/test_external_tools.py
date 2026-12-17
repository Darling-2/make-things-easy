#!/usr/bin/env python3
"""外部 Hermes 看得见的工具组（`plugins/agent_stack` 的 stack_*）。

为什么要单独钉这一层
-------------------
`gateways/external/api.py` 测得再细，外部会话用的也不是它，而是插件注册出来的
**工具**：模型看得见的是工具名、描述和返回值字符串。中间断一次，就会出现
"网关有这道闸，但外部那条路上没人执行"——正是这套系统反复出现的缺口形状。

这个文件钉三件事：

  1. 工具组都注册了、都有 schema、描述不是空的（描述就是外部会话的说明书）。
  2. 每个工具在临时 HOME + 临时 topic 根下**真的可调用**，读工具返回结构化 JSON。
  3. 提交闸门在**插件这条路**上同样生效：面板关掉 → `stack_submit` 返回
     `ok:false` 并说清是哪一行关的；配额压到 1 → 第二条新建被拒。

不启动 hermes、不连网关：直接 import 插件模块，用一个假 ctx 收注册表。
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack import limits as LIM                           # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


TMP = Path(tempfile.mkdtemp(prefix="stack-ext-tools-"))
TOPICS = TMP / "topics"
TOPICS.mkdir(parents=True, exist_ok=True)

# 工具的读写口全部指走：`stack_submit` 会真的建 topic，落进 ~/topics 就是
# 在生产的账本上留了一条测试痕迹。
_real = {a: getattr(LIM, a) for a in ("LIMITS_FILE", "AUDIT_LOG", "LIFE_CFG",
                                      "HERMES_CFG", "HERMES_LIFE", "HERMES_WORKER",
                                      "HERMES_MANAGER")}
LIM.LIMITS_FILE = TMP / "limits.json"
LIM.AUDIT_LOG = TMP / "limits-audit.jsonl"
for _a in list(_real)[2:]:
    setattr(LIM, _a, TMP / f"{_a}.absent")
_real_topics = os.environ.get("AGENT_STACK_TOPICS")
_real_home = os.environ.get("AGENT_STACK_HOME")
os.environ["AGENT_STACK_TOPICS"] = str(TOPICS)
os.environ["AGENT_STACK_HOME"] = str(TMP / "home")
os.environ.pop("AGENT_STACK_EXTERNAL_SUBMIT", None)


class Ctx:
    """假注册上下文：只收 register_tool 的参数。签名与插件的调用方式对齐。"""

    def __init__(self) -> None:
        self.tools: dict[str, dict] = {}

    def register_tool(self, **kw) -> None:
        self.tools[kw["name"]] = kw


def load_plugin():
    spec = importlib.util.spec_from_file_location(
        "agent_stack_plugin",
        Path(ROOT) / "plugins" / "agent_stack" / "__init__.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def call(ctx, tool, **kw) -> str:
    """按工具名调用。参数名故意不叫 `name`——`stack_workstreams` 自己就有一个
    叫 `name` 的参数，撞上了会变成 "got multiple values for argument"。"""
    return ctx.tools[tool]["handler"](**kw)


try:
    P = load_plugin()      # 它会把 ~/agent-stack/scripts 插进 sys.path，
                           # 所以下面凡是用到工具名的变量都不叫 P/t/T
    ctx = Ctx()
    P.register(ctx)

    # ── [A] 注册表 ────────────────────────────────────────────────
    print("\n[A] 外部工具组都注册了，且带着能读的说明书")
    STACK_TOOLS = ("stack_status", "stack_topics", "stack_workstreams",
                   "stack_handoff", "stack_tree", "stack_deliveries",
                   "stack_delivery_ack", "stack_submit", "stack_guide")
    for t in STACK_TOOLS:
        e = ctx.tools.get(t)
        check(f"{t} 已注册", e is not None, str(sorted(ctx.tools)))
        if not e:
            continue
        check(f"{t} 有 handler 且可调用", callable(e["handler"]), "")
        check(f"{t} 的描述非空（外部会话就靠这句话决定要不要调）",
              len(str(e["description"] or "")) > 12, str(e["description"])[:60])
        sch = e["schema"]
        check(f"{t} 的 schema 与注册项一致",
              sch["name"] == t and sch["description"] == e["description"], "")
        check(f"{t} 的参数表是 object",
              sch["parameters"]["type"] == "object"
              and isinstance(sch["parameters"]["properties"], dict),
              str(sch["parameters"])[:80])
    check("stack_guide 返回指南全文（文档即工具返回，不是第二份抄写）",
          "外部 Hermes 接入指南" in call(ctx, "stack_guide")
          and "stack_submit" in call(ctx, "stack_guide"),
          call(ctx, "stack_guide")[:120])
    check("写入口声明了必填参数，读工具没有",
          ctx.tools["stack_submit"]["schema"]["parameters"]["required"] == ["goal"]
          and ctx.tools["stack_delivery_ack"]["schema"]["parameters"]["required"] == ["item"]
          and not ctx.tools["stack_status"]["schema"]["parameters"].get("required"),
          str(ctx.tools["stack_submit"]["schema"]["parameters"]))
    check("工具分组恰好是这组，没有多出来的写入口",
          sorted(k for k in ctx.tools if k.startswith("stack_")) == sorted(STACK_TOOLS),
          str(sorted(k for k in ctx.tools if k.startswith("stack_"))))

    # ── [B] 读工具真的可调用，返回的是结构化 JSON ──────────────────
    print("\n[B] 读工具：外部会话拿到的是能断言的 JSON，不是散文")
    # 先种三个 topic：不然"按阶段过滤""限量"这两条断言会在空列表上**恒真**，
    # 测出来的是空气。origin 用 human，免得干扰后面 [C] 的外部配额。
    from agent_stack.contracts import TopicPhase                    # noqa: E402
    from agent_stack.store.topic import TopicStore, tag_for         # noqa: E402
    seed = TopicStore()                       # 走 AGENT_STACK_TOPICS
    for i, ph in enumerate((TopicPhase.CLOSED.value, TopicPhase.CLOSED.value,
                            TopicPhase.RECEIVED.value)):
        seed.create(f"seed-topic-{i}", "预置的种子 topic", tag_for("human"))
        seed.set_phase(f"seed-topic-{i}", ph)

    s = json.loads(call(ctx, "stack_status"))
    check("stack_status 返回 ok + 五个块",
          s["ok"] and {"topics", "inflight", "health", "queues", "external"} <= set(s),
          str(sorted(s)))
    check("status 自带使用说明（外部不必猜怎么用它）",
          isinstance(s.get("how_to"), dict) and len(s["how_to"]) >= 5, str(s.get("how_to")))
    check("status 里的 external 就是提交额度那一套口径",
          set(s["external"]) == {"can_submit", "closed_by", "per_day",
                                 "used_today", "left"}, str(s.get("external")))
    check("status 数出来的是账本上的 topic 数",
          s["topics"]["total"] == 3, str(s["topics"]))
    check("健康块报的是 failed_units（不是恒为 null 的 services_down）",
          "failed_units" in s["health"] and "services_down" not in s["health"],
          str(sorted(s["health"])))

    rows = json.loads(call(ctx, "stack_topics"))
    check("stack_topics 返回结构化列表",
          rows["ok"] and isinstance(rows["topics"], list)
          and rows["count"] == len(rows["topics"]), str(rows)[:120])
    check("每一行都带外部会用到的字段（名字/阶段/来源/优先级/工作流数）",
          all({"name", "phase", "origin", "priority", "workstreams"} <= set(x)
              for x in rows["topics"]), str(rows["topics"][:1]))
    t2 = json.loads(call(ctx, "stack_topics", phase="closed"))
    check("phase 参数真的过滤（3 个里挑出那 2 个 closed）",
          t2["count"] == 2 and all(x["phase"] == "closed" for x in t2["topics"]),
          str(t2)[:140])
    t3 = json.loads(call(ctx, "stack_topics", limit=1))
    check("limit 参数真的限量", t3["count"] == 1, str(t3)[:120])

    w = json.loads(call(ctx, "stack_workstreams", name="根本不存在的topic"))
    check("读不存在的 topic 时是 ok:false + 中文理由，而不是抛异常",
          w["ok"] is False and "没有" in w["error"], str(w))

    h = call(ctx, "stack_handoff", task_id="没有这个任务", seq=7)
    check("stack_handoff 失败时回一句可读的错（不是 JSON 空壳）",
          isinstance(h, str) and "没有" in h and "第 7 号" in h, repr(h))

    tr = json.loads(call(ctx, "stack_tree", name="根本不存在的topic"))
    check("stack_tree 不存在时 ok:false + 中文理由",
          tr["ok"] is False and "没有" in tr["error"], str(tr))
    dl = json.loads(call(ctx, "stack_deliveries"))
    check("stack_deliveries 返回回执列表与统计",
          dl["ok"] is True and "deliveries" in dl and "stats" in dl,
          str(dl)[:120])
    ack = json.loads(call(ctx, "stack_delivery_ack", item="bad"))
    check("stack_delivery_ack 非法 id 被拒（不写坏账）",
          ack["ok"] is False and "无效" in ack["error"], str(ack))

    # ── [C] 写工具：闸门在插件这条路上同样执行 ─────────────────────
    print("\n[C] stack_submit：面板与配额在插件路径上一样管用")
    LIM.LIMITS_FILE.write_text(json.dumps(
        {"external": {"submit_enabled": True, "submit_per_day": 1},
         "unit": {"intake_cutover": True}}), encoding="utf-8")

    r = json.loads(call(ctx, "stack_submit", goal="给外部工具测试建一个目标"))
    check("额度内提交成功并带回 topic 名", r["ok"] and r["topic"], str(r))
    check("成功结果里看得见 created 与用量（外部知道自己是新建还是重提）",
          r["created"] is True and r["quota"]["used_today"] == 1, str(r))
    listed = json.loads(call(ctx, "stack_topics"))
    check("提交之后 stack_topics 立刻能看见它",
          any(x["name"] == r["topic"] and x["origin"] == "external"
              for x in listed["topics"]), str(listed)[:160])

    again = json.loads(call(ctx, "stack_submit", goal="给外部工具测试建一个目标"))
    check("同一目标重提落回同一个 topic（幂等，不占额）",
          again["ok"] and again["created"] is False
          and again["topic"] == r["topic"], str(again))

    blocked = json.loads(call(ctx, "stack_submit", goal="外部工具测试的第二条目标"))
    check("配额用满后第二条新建被拒", blocked["ok"] is False, str(blocked))
    check("被拒时把用量与出口都写进返回值（外部自己能决定下一步）",
          "1/1" in blocked["error"] and blocked["quota"]["left"] == 0,
          str(blocked))

    LIM.LIMITS_FILE.write_text(json.dumps(
        {"external": {"submit_enabled": False}}), encoding="utf-8")
    shut = json.loads(call(ctx, "stack_submit", goal="外部工具测试的第三条目标"))
    check("面板关掉之后走插件的提交也一律被拒", shut["ok"] is False, str(shut))
    check("拒绝理由点名是面板那一行", "限额面板" in shut["error"], shut["error"])
    check("关掉写入口时读工具照常返回数据（不是整个网关下线）",
          json.loads(call(ctx, "stack_topics"))["ok"] is True, "")

    os.environ["AGENT_STACK_EXTERNAL_SUBMIT"] = "0"
    LIM.LIMITS_FILE.write_text(json.dumps(
        {"external": {"submit_enabled": True, "submit_per_day": 0},
         "unit": {"intake_cutover": True}}), encoding="utf-8")
    kill = json.loads(call(ctx, "stack_submit", goal="外部工具测试的第四条目标"))
    check("紧急拉闸在插件路径上也生效",
          kill["ok"] is False and "AGENT_STACK_EXTERNAL_SUBMIT" in kill["error"],
          str(kill))
    os.environ.pop("AGENT_STACK_EXTERNAL_SUBMIT", None)

finally:
    for _a, v in _real.items():
        setattr(LIM, _a, v)
    if _real_topics is None:
        os.environ.pop("AGENT_STACK_TOPICS", None)
    else:
        os.environ["AGENT_STACK_TOPICS"] = _real_topics
    if _real_home is None:
        os.environ.pop("AGENT_STACK_HOME", None)
    else:
        os.environ["AGENT_STACK_HOME"] = _real_home
    shutil.rmtree(TMP, ignore_errors=True)

print(f"\n合计 {_ok} 条通过，{len(_bad)} 条失败"
      + ("　" + "; ".join(_bad) if _bad else ""))
sys.exit(1 if _bad else 0)
