#!/usr/bin/env python3
"""swarm 复用第二批：Session 四方法协议 + A2A agent card 投影。

钉住的语义（每条对应一种"看起来没事"的失效）：
  * 历史被顺手改写后静默喂给模型 → 要求逐条 sha256 校验、整批拒绝。
  * pop 成为销毁坏证据的后门 → 校验失败不删除坏行。
  * 多 session 共用一个 db 时串话/误清 → 要求按 session_id 隔离。
  * 历史无限膨胀 → 要求 max_items 裁剪只留最近 N。
  * card 编造 description/url 或泄漏本机 command 路径 →
    要求读不到就省略、路径只记布尔事实、可整段剥扩展。
全程临时目录 + 真 sqlite/真文件 IO，不起服务、不连网。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.agents import registry as REG              # noqa: E402
from agent_stack.gateways.external import agent_card as AC  # noqa: E402
from agent_stack.store.session_items import (               # noqa: E402
    SessionIntegrityError, SessionItems)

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


tmp = tempfile.mkdtemp(prefix="swarm-session-card-")
db = Path(tmp) / "sessions.db"

print("\n[A] session_items: 四方法往返与隔离")
s1 = SessionItems("unit-1", db)
check("空 session get 返回 []、pop 返回 None",
      s1.get_items() == [] and s1.pop_item() is None and s1.count() == 0)
n = s1.add_items([{"role": "user", "content": "做 A"},
                  {"role": "assistant", "content": "好，${HOME} 不展开"},
                  {"type": "tool_call", "name": "verify", "args": {"x": 1}}])
check("add 返回追加条数", n == 3 and s1.count() == 3)
items = s1.get_items()
check("get 原样往返（含嵌套与字符串内括号）",
      items[0]["content"] == "做 A"
      and items[1]["content"] == "好，${HOME} 不展开"
      and items[2]["args"] == {"x": 1})
check("get(limit) 只返回最近 N 条且保序",
      [i.get("role") or i.get("type") for i in s1.get_items(limit=2)]
      == ["assistant", "tool_call"])
check("get(limit=0) 返回 []", s1.get_items(limit=0) == [])
popped = s1.pop_item()
check("pop 返回最近一条并删除",
      popped["type"] == "tool_call" and s1.count() == 2)
s2 = SessionItems("unit-2", db)
s2.add_items([{"role": "user", "content": "另一条线"}])
check("同 db 不同 session 隔离",
      s2.count() == 1 and s1.count() == 2
      and s2.get_items()[0]["content"] == "另一条线")
check("clear 只清本 session 并返回条数",
      s1.clear_session() == 2 and s1.count() == 0 and s2.count() == 1)
s1.close(); s2.close()

print("\n[B] session_items: 裁剪与形状校验")
s3 = SessionItems("capped", db, max_items=3)
s3.add_items([{"i": i} for i in range(5)])
check("超上限裁掉最旧、只留最近 N",
      [i["i"] for i in s3.get_items()] == [2, 3, 4])
s3.add_items([{"i": 5}])
check("继续追加继续裁剪", [i["i"] for i in s3.get_items()] == [3, 4, 5])
for bad_items, why in [([{"ok": 1}, "不是 dict"], "非 dict 条目"),
                       ([{"bad": object()}], "不可序列化条目")]:
    try:
        s3.add_items(bad_items)
        check(f"{why} 当场报错", False, "未抛错")
    except ValueError:
        check(f"{why} 当场报错且整批不落盘", s3.count() == 3)
try:
    SessionItems("", db)
    check("空 session_id 报错", False, "未抛错")
except ValueError:
    check("空 session_id 报错", True)
try:
    SessionItems("x", db, max_items=0)
    check("max_items<=0 报错", False, "未抛错")
except ValueError:
    check("max_items<=0 报错", True)
s3.close()

print("\n[C] session_items: 篡改检测（负向）")
s4 = SessionItems("victim", db)
s4.add_items([{"role": "user", "content": "原始指令"},
              {"role": "assistant", "content": "原始回复"}])
s4.close()
raw = sqlite3.connect(str(db))
raw.execute("UPDATE session_items SET payload=? WHERE session_id='victim'"
            " AND seq=1",
            (json.dumps({"role": "user", "content": "被改写的指令"}),))
raw.commit(); raw.close()
s4 = SessionItems("victim", db)
try:
    s4.get_items()
    check("篡改后 get 整批拒绝", False, "未抛错")
except SessionIntegrityError:
    check("篡改后 get 整批拒绝（一条不返回）", True)
popped = s4.pop_item()
check("未篡改的尾条 pop 正常", popped["content"] == "原始回复")
try:
    s4.pop_item()
    check("篡改条 pop 拒绝", False, "未抛错")
except SessionIntegrityError:
    check("篡改条 pop 拒绝且坏行不被删除（留现场）", s4.count() == 1)
s4.close()
# 换 session_id 读同一批行也校验不过（哈希绑 session_id）
raw = sqlite3.connect(str(db))
raw.execute("UPDATE session_items SET session_id='forged'"
            " WHERE session_id='victim'")
raw.commit(); raw.close()
s5 = SessionItems("forged", db)
try:
    s5.get_items()
    check("改 session_id 归属同样被检出", False, "未抛错")
except SessionIntegrityError:
    check("改 session_id 归属同样被检出", True)
s5.close()

print("\n[D] agent_card: 字段映射与省略")
desc = REG.descriptor("codex", command="/usr/local/bin/codex",
                      available=True,
                      capabilities=["code", "write", "tools"],
                      protocols=["cli"])
card = AC.descriptor_to_card(desc)
check("name 映射", card["name"] == "codex")
check("capabilities 映射为 skills",
      [s["id"] for s in card["skills"]] == ["code", "write", "tools"]
      and card["skills"][0]["tags"] == ["code"])
check("读不到的 description/url/version 省略不编造",
      "description" not in card and "url" not in card
      and "version" not in card)
check("未显式声明时 v1.0.1 capabilities 为空对象且不宣称协议能力",
      card.get("capabilities") == {}
      and not any(card["capabilities"].values())
      and card.get("protocolVersion") == "1.0.1")
check("本机 command 路径不进 card，只记布尔事实",
      "/usr/local/bin/codex" not in json.dumps(card)
      and card["x-agent-stack"]["local_command"] is True)
check("扩展字段保留 schema/kind/available/protocols",
      card["x-agent-stack"]["schema"] == REG.DESCRIPTOR_SCHEMA
      and card["x-agent-stack"]["available"] is True
      and card["x-agent-stack"]["protocols"] == ["cli"])
full = AC.descriptor_to_card(
    {**desc, "description": "编码 agent", "endpoint": "http://127.0.0.1:9300",
     "version": "1.2", "streaming": True, "input_modes": ["text/plain"],
     "output_modes": ["text/plain", "application/json"]},
    provider={"organization": "make-things-easy", "url": "https://example.invalid"})
check("显式字段全映射（description/url/version/provider/modes）",
      full["description"] == "编码 agent"
      and full["url"] == "http://127.0.0.1:9300"
      and full["version"] == "1.2"
      and full["provider"]["organization"] == "make-things-easy"
      and full["defaultInputModes"] == ["text/plain"]
      and full["defaultOutputModes"][1] == "application/json")
check("显式 streaming 映射到 A2A capabilities",
      full["capabilities"] == {"streaming": True})
stripped = AC.descriptor_to_card(desc, strip_extensions=True)
check("strip_extensions 剥掉整个扩展字段",
      "x-agent-stack" not in stripped and stripped["name"] == "codex")
try:
    AC.descriptor_to_card({"kind": "cli"})
    check("缺 name 当场报错", False, "未抛错")
except ValueError:
    check("缺 name 当场报错（无名卡不生成）", True)
cards = AC.cards_for_registry(
    [desc, REG.descriptor("ghost", available=False)],
    only_available=True)
check("cards_for_registry only_available 跳过不可用者",
      [c["name"] for c in cards] == ["codex"])
check("well-known 路径常量", AC.WELL_KNOWN_PATH == "/.well-known/agent-card.json")
out = AC.write_card(card, Path(tmp) / "agent-card.json")
check("write_card 原子落盘且可读回",
      json.loads(out.read_text(encoding="utf-8"))["name"] == "codex")

print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
