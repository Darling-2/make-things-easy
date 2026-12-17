#!/usr/bin/env python3
"""B2/R2-B turnaround 单测 —— D7 链上下文 + 探索预检/检查 + 角色切换 + 补充配额。

钉住的行为（b2-taskbook-r2 R2-B 签名逐字 / 设计附录 D7 / 修订版 5.3）：
  [A] build_chain_context：链序正确（根→父）/显式链两种形状/缺文件跳过留痕
      不抛/头部主目标原文/chain=None 字典序降级（排除本单元自身，登记偏离）/
      路径注入 ValueError
  [B] explorer_precheck：五类违规逐条（缺文件/缺三节各情况/引用条目缺失/
      sha 不符/超 token）+ 引用形状坏 + manifest 对账 + 合法通过 + 顺序确定性
  [C] explorer_check：预检拦截（不过预检 checker_llm 零调用——计数替身）/
      好输出 pass（恰一次、kind=review、材料含 digest 与引用）/LLM fail 带
      理由/坏输出稳定码（非 JSON、verdict 词表外、fail 无理由、调用异常）
  [D] switch_role：CAS 链（explorer_check→running）/rev 递增/事件留痕
      （execute.routed）/digest_ref 落 workstream 行/expected 不符 →
      StoreConflictError（状态与 digest_ref 都不动、无事件）/不存在 KeyError/
      空 digest_ref ValueError
  [E] supplement_allowed：0/1/2 边界（cap=limits unit.max_supplement=2，
      B0b 落位）
  [P] 纯函数性：不 import 容器编排/控制台模块

零真模型调用（FakeLLM 计数替身）、fresh tempfile、真黑板真 store，
全部断言可离线复现。
"""
from __future__ import annotations

import dataclasses
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
os.environ["AGENT_STACK_HOME"] = tempfile.mkdtemp(prefix="ta-home-")

from agent_stack import limits  # noqa: E402
from agent_stack.contracts import Workstream  # noqa: E402
from agent_stack.flow.blackboard import Blackboard, sha256_hex  # noqa: E402
from agent_stack.flow.turnaround import (  # noqa: E402
    build_chain_context, explorer_check, explorer_precheck,
    supplement_allowed, switch_role,
)
from agent_stack.store.topic import (  # noqa: E402
    StoreConflictError, TopicStore, tag_for,
)

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")


def expect_raises(exc, fn, name: str) -> None:
    try:
        fn()
    except exc as e:
        check(name, True)
        return
    except Exception as e:  # noqa: BLE001
        check(name, False, f"抛了 {type(e).__name__}: {e}")
        return
    check(name, False, "没有抛异常")


def fresh(prefix: str = "ta-") -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


class FakeLLM:
    """checker_llm 注入替身：调用计数 + 剧本 + 可注入异常。零真模型调用。"""

    def __init__(self, script=(), exc=None):
        self.script = list(script)
        self.exc = exc
        self.calls: list[dict] = []

    def complete_json(self, prompt, *, kind="chat", **kw):
        self.calls.append({"prompt": prompt, "kind": kind, "kw": kw})
        if self.exc is not None:
            raise self.exc
        if self.script:
            return self.script.pop(0)
        return {}


def new_bb(prefix: str = "ta-"):
    """一份新黑板：controller 句柄 + u1 单元句柄 + 所在目录。"""
    d = fresh(prefix)
    td = d / "container"
    return Blackboard(td, unit_id="controller"), Blackboard(td, unit_id="u1"), d


def digest_text(refs=(), sections=("结论", "备选", "被否方案", "现成方案"), body="判定正文"):
    """拼一份 digest markdown；refs=None 表示连引用节都不带。"""
    parts = [f"## {s}\n{body}" for s in sections]
    if refs is not None:
        lines = [f"- {p} sha256:{s}" for p, s in refs]
        parts.append("## 引用\n" + "\n".join(lines))
    return "\n\n".join(parts)


# ── [A] build_chain_context ──────────────────────────────────
print("\n[A] build_chain_context：链序/缺文件跳过/头部主目标/降级链")
bbc, bbu, _ = new_bb("ta-a-")
bbc.write_digest("a", "A 的探索结论")
bbc.write_digest("b", "B 的探索结论")
bbc.write_digest("u1", "u1 自己的 digest（不是祖先）")

out = build_chain_context(bbc, "u1", "把递归三角跑通", chain=["a", "b"])
check("头部=主目标原文", out.startswith("# 主目标\n把递归三角跑通\n"),
      out[:40])
check("链序正确 a 在 b 前",
      out.index("A 的探索结论") < out.index("B 的探索结论"), out)
check("祖先以引用块标题呈现",
      "## digest/a.md" in out and "## digest/b.md" in out, out)
check("本单元自身 digest 不入链", "u1 自己的 digest" not in out, out)

out2 = build_chain_context(bbc, "u1", "目标", chain=["digest/a.md", "b"])
check("显式链接受 digest/ 引用与裸单元名两种形状",
      out2.index("A 的探索结论") < out2.index("B 的探索结论"), out2)

out3 = build_chain_context(bbc, "u1", "目标", chain=["a", "ghost", "b"])
check("缺文件跳过留痕不抛",
      "## digest/ghost.md（缺失，跳过）" in out3, out3)
check("缺文件不影响其余链序",
      out3.index("A 的探索结论") < out3.index("B 的探索结论"), out3)

long_goal = "多行主目标\n第二行逐字"
check("主目标逐字（含换行）",
      build_chain_context(bbc, "u1", long_goal).startswith(
          f"# 主目标\n{long_goal}\n"))

out4 = build_chain_context(bbc, "u1", "目标")   # chain=None：字典序降级
check("缺省链=字典序全读（a→b）",
      out4.index("A 的探索结论") < out4.index("B 的探索结论"), out4)
check("缺省链排除本单元自身",
      "## digest/u1.md" not in out4 and "u1 自己的 digest" not in out4, out4)

bbc2, _, _ = new_bb("ta-a2-")
check("空 digest 目录 → 空链留痕不抛",
      build_chain_context(bbc2, "root", "目标").endswith(
          "（空——根单元无祖先 digest，D7）"),
      build_chain_context(bbc2, "root", "目标"))

expect_raises(ValueError,
              lambda: build_chain_context(bbc, "u1", "目标",
                                          chain=["../etc/passwd"]),
              "链条目路径注入 → ValueError")
expect_raises(ValueError,
              lambda: build_chain_context(bbc, "u1", "目标", chain=["/abs"]),
              "链条目绝对路径 → ValueError")
expect_raises(ValueError,
              lambda: build_chain_context(bbc, "u1", 123),
              "root_goal 非 str → ValueError")
expect_raises(ValueError,
              lambda: build_chain_context(bbc, "../u", "目标"),
              "unit_id 路径注入 → ValueError")

# ── [B] explorer_precheck ────────────────────────────────────
print("\n[B] explorer_precheck：五类违规逐条 + 合法通过")
bbc, bbu, _ = new_bb("ta-b-")
bbu.write_research("notes.md", "研究材料正文")
GOOD_SHA = sha256_hex("研究材料正文")

bbu.write_digest("u1", digest_text(refs=[("research/u1/notes.md", GOOD_SHA)]))
check("合法 digest 通过", explorer_precheck(bbc, "u1") == [],
      str(explorer_precheck(bbc, "u1")))

check("缺文件 → digest.missing",
      explorer_precheck(bbc, "ghost") == ["digest.missing"])

bbu.write_digest("u1", digest_text(sections=("结论",), refs=None))
check("缺备选+被否方案+现成方案（三条、固定词序）",
      explorer_precheck(bbc, "u1") == ["digest.missing_section.备选",
                                       "digest.missing_section.被否方案",
                                       "digest.missing_section.现成方案"],
      str(explorer_precheck(bbc, "u1")))

bbu.write_digest("u1", digest_text(sections=("备选", "被否方案"), refs=None))
check("缺结论+现成方案",
      explorer_precheck(bbc, "u1") == ["digest.missing_section.结论",
                                       "digest.missing_section.现成方案"],
      str(explorer_precheck(bbc, "u1")))

bbu.write_digest("u1", digest_text(refs=[("research/u1/absent.md", GOOD_SHA)]))
check("引用条目在 research/ 缺失",
      explorer_precheck(bbc, "u1") == ["ref.missing.research/u1/absent.md"],
      str(explorer_precheck(bbc, "u1")))

bbu.write_digest("u1", digest_text(refs=[("research/u1/notes.md", "0" * 64)]))
check("sha 不符",
      explorer_precheck(bbc, "u1") == ["ref.sha_mismatch.research/u1/notes.md"],
      str(explorer_precheck(bbc, "u1")))

big = digest_text(body="字" * 1300, refs=None)
bbu.write_digest("u1", big)
check("超 token（len/3 估算 > 1200）",
      explorer_precheck(bbc, "u1") == ["digest.token_overrun"],
      str(explorer_precheck(bbc, "u1")))
bbu.write_digest("u1", digest_text(refs=None))
check("max_tokens 参数收紧生效",
      explorer_precheck(bbc, "u1", max_tokens=10) == ["digest.token_overrun"],
      str(explorer_precheck(bbc, "u1", max_tokens=10)))

print("\n[B2] 引用形状与 manifest 对账")
bbu.write_digest("u1", digest_text(sections=("结论", "备选", "被否方案"),
                                   refs=None) + "\n\n## 引用\n这行不是引用格式\n")
check("引用条目形状坏（缺现成方案节在先 + 带节内序号）",
      explorer_precheck(bbc, "u1") == ["digest.missing_section.现成方案",
                                       "ref.bad_shape.1"],
      str(explorer_precheck(bbc, "u1")))

bbu.write_digest("u1", digest_text(
    refs=[("research/u1/notes.md", GOOD_SHA), ("../outside", GOOD_SHA)]))
check("引用路径注入记形状违规",
      explorer_precheck(bbc, "u1") == ["ref.bad_shape.2"],
      str(explorer_precheck(bbc, "u1")))

bbc.manifest_record({"path": "artifacts/plan.json",
                     "sha256": sha256_hex("合并登记件"), "source": "merge"})
bbu.write_digest("u1", digest_text(
    refs=[("artifacts/plan.json", sha256_hex("合并登记件"))]))
check("manifest 登记路径按登记 sha 对账通过",
      explorer_precheck(bbc, "u1") == [], str(explorer_precheck(bbc, "u1")))

bbu.write_digest("u1", digest_text(refs=[("artifacts/plan.json", "1" * 64)]))
check("manifest 对账 sha 不符",
      explorer_precheck(bbc, "u1") == ["ref.sha_mismatch.artifacts/plan.json"],
      str(explorer_precheck(bbc, "u1")))

bbu.write_digest("u1", digest_text(refs=[("elsewhere/x.bin", "2" * 64)]))
check("非 research/ 且未登记 → ref.missing",
      explorer_precheck(bbc, "u1") == ["ref.missing.elsewhere/x.bin"],
      str(explorer_precheck(bbc, "u1")))

(bbc.root / "notes2.txt").write_text("hello", encoding="utf-8")
bbc.manifest_record({"path": "notes2.txt",
                     "sha256": sha256_hex("hello"), "source": "merge"})
bbu.write_digest("u1", digest_text(refs=[("notes2.txt", sha256_hex("hello"))]))
check("manifest 路径真实存在且内容一致 → 过",
      explorer_precheck(bbc, "u1") == [], str(explorer_precheck(bbc, "u1")))
(bbc.root / "notes2.txt").write_text("tampered", encoding="utf-8")
check("登记件被篡改（内容与登记 sha 不符）→ sha_mismatch",
      explorer_precheck(bbc, "u1") == ["ref.sha_mismatch.notes2.txt"],
      str(explorer_precheck(bbc, "u1")))

print("\n[B3] 顺序确定性与合法变体")
bbu.write_digest("u1", "## 结论\nx\n## 引用\n- research/u1/ghost.md sha256:"
                 + GOOD_SHA + "\n")
got = explorer_precheck(bbc, "u1", max_tokens=10)
check("违规码顺序确定（缺节→引用→超限）",
      got == ["digest.missing_section.备选", "digest.missing_section.被否方案",
              "digest.missing_section.现成方案",
              "ref.missing.research/u1/ghost.md", "digest.token_overrun"],
      str(got))

bbu.write_digest("u1", digest_text(refs=None))
check("无引用节合法通过", explorer_precheck(bbc, "u1") == [],
      str(explorer_precheck(bbc, "u1")))

bbu.write_digest("u1", "### 结论\n一级也认\n#### 备选\ny\n## 被否方案\nz\n## 现成方案\nw")
check("1-6 级标题包含节词即认", explorer_precheck(bbc, "u1") == [],
      str(explorer_precheck(bbc, "u1")))

expect_raises(ValueError, lambda: explorer_precheck(bbc, "../u"),
              "unit_id 注入 → ValueError")
expect_raises(ValueError, lambda: explorer_precheck(bbc, "u1", max_tokens=0),
              "max_tokens<=0 → ValueError")

# ── [C] explorer_check ───────────────────────────────────────
print("\n[C] explorer_check：预检拦截/好输出/坏输出稳定码")
bbc, bbu, _ = new_bb("ta-c-")
fake = FakeLLM()
got = explorer_check(bbc, "u1", fake)
check("缺 digest → fail+稳定码",
      got == {"verdict": "fail", "reasons": ["digest.missing"]}, str(got))
check("预检不过 checker_llm 零调用", len(fake.calls) == 0,
      str(len(fake.calls)))

bbu.write_research("notes.md", "研究材料正文")
bbu.write_digest("u1", digest_text(refs=[("research/u1/notes.md", "0" * 64)]))
fake = FakeLLM()
got = explorer_check(bbc, "u1", fake)
check("sha 违规也在预检拦下（零调用）",
      got["verdict"] == "fail"
      and got["reasons"] == ["ref.sha_mismatch.research/u1/notes.md"]
      and len(fake.calls) == 0,
      f"{got} calls={len(fake.calls)}")
bbu.write_digest("u1", digest_text(
    refs=[("research/u1/notes.md", sha256_hex("研究材料正文"))]))

good_llm = FakeLLM(script=[{"verdict": "pass", "reasons": ["材料齐备"]}])
got = explorer_check(bbc, "u1", good_llm)
check("好输出 → pass（reasons 置空）",
      got == {"verdict": "pass", "reasons": []}, str(got))
check("checker_llm 恰调用一次且 kind=review",
      len(good_llm.calls) == 1 and good_llm.calls[0]["kind"] == "review",
      str(good_llm.calls))
check("审查材料=digest+引用清单（digest 全文与引用条目都在）",
      "判定正文" in good_llm.calls[0]["prompt"]
      and "research/u1/notes.md" in good_llm.calls[0]["prompt"]
      and sha256_hex("研究材料正文") in good_llm.calls[0]["prompt"]
      and "## 结论" in good_llm.calls[0]["prompt"],
      good_llm.calls[0]["prompt"][:200])

check("LLM fail 带理由原样透传",
      explorer_check(bbc, "u1", FakeLLM(script=[
          {"verdict": "fail", "reasons": ["备选不构成取舍"]}]
      )) == {"verdict": "fail", "reasons": ["备选不构成取舍"]})
check("verdict 大写归一为 pass",
      explorer_check(bbc, "u1", FakeLLM(script=[
          {"verdict": "PASS", "reasons": []}]))
      == {"verdict": "pass", "reasons": []})
check("非 dict 输出 → llm.non_json",
      explorer_check(bbc, "u1", FakeLLM(script=["只是一段话"]))
      == {"verdict": "fail", "reasons": ["llm.non_json"]})
check("空 dict（verdict 缺失）→ llm.bad_verdict",
      explorer_check(bbc, "u1", FakeLLM(script=[{}]))
      == {"verdict": "fail", "reasons": ["llm.bad_verdict"]})
check("verdict=error（网关故障形状）→ llm.bad_verdict",
      explorer_check(bbc, "u1", FakeLLM(script=[
          {"verdict": "error", "reasons": ["所有候选冷却"]}]))
      == {"verdict": "fail", "reasons": ["llm.bad_verdict"]})
check("fail 无理由 → llm.fail_without_reasons",
      explorer_check(bbc, "u1", FakeLLM(script=[
          {"verdict": "fail", "reasons": []}]))
      == {"verdict": "fail", "reasons": ["llm.fail_without_reasons"]})
check("LLM 抛异常 → llm.call_failed（不外抛、不算过）",
      explorer_check(bbc, "u1", FakeLLM(exc=RuntimeError("上游断")))
      == {"verdict": "fail", "reasons": ["llm.call_failed:RuntimeError"]})

# ── [D] switch_role ──────────────────────────────────────────
print("\n[D] switch_role：CAS 链/rev 递增/事件留痕/digest_ref 落行")
tmp = fresh("ta-d-")
st = TopicStore(tmp / "topics")
st.create("t1", "递归三角容器", tag_for("human"))
st.save_workstreams("t1", [Workstream(id="w1", topic="t1", part="p1"),
                           Workstream(id="w2", topic="t1", part="p2")])
st.transition_workstream("t1", "w1", expected_state="pending",
                         to_state="exploring")
st.transition_workstream("t1", "w1", expected_state="exploring",
                         to_state="explorer_check")

r = switch_role(st, "t1", "w1", "digest/u1.md")
check("返回形状逐字（rev 三次 CAS 后=3）",
      r == {"from_state": "explorer_check", "to_state": "running",
            "agent": "executor", "rev": 3}, str(r))
rows = {w.id: w for w in st.load_workstreams("t1")}
w1 = rows["w1"]
check("state=running", w1.state == "running", w1.state)
check("agent=executor", w1.agent == "executor", w1.agent)
check("role_phase=executor", w1.role_phase == "executor", w1.role_phase)
check("digest_ref 落 workstream 行",
      w1.digest_ref == "digest/u1.md", w1.digest_ref)
check("账本 rev 递增一致", w1.rev == 3, str(w1.rev))

evs = [json.loads(x) for x in
       (st.dir("t1") / "events.jsonl").read_text(encoding="utf-8").splitlines()
       if x.strip()]
mine = [e for e in evs if e.get("event") == "execute.routed"]
check("execute.routed 事件恰一条", len(mine) == 1, str(len(mine)))
e = mine[0]
check("事件载荷（id/from/to/状态对/digest_ref/ts）",
      e.get("id") == "w1" and e.get("from") == "explorer"
      and e.get("to") == "executor"
      and e.get("from_state") == "explorer_check"
      and e.get("to_state") == "running"
      and e.get("digest_ref") == "digest/u1.md" and bool(e.get("ts")),
      str(e))

expect_raises(StoreConflictError,
              lambda: switch_role(st, "t1", "w2", "digest/u2.md"),
              "expected 不符 → StoreConflictError")
rows = {w.id: w for w in st.load_workstreams("t1")}
check("冲突后 w2 状态/角色/digest_ref 全部未动",
      rows["w2"].state == "pending" and rows["w2"].role_phase == "explorer"
      and rows["w2"].digest_ref == "",
      f"{rows['w2'].state}/{rows['w2'].role_phase}/{rows['w2'].digest_ref}")
evs2 = [json.loads(x) for x in
        (st.dir("t1") / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if x.strip()]
check("冲突不产事件",
      len([x for x in evs2 if x.get("event") == "execute.routed"]) == 1)
expect_raises(KeyError,
              lambda: switch_role(st, "t1", "ghost", "digest/g.md"),
              "ws 不存在 → KeyError")
expect_raises(ValueError,
              lambda: switch_role(st, "t1", "w2", "   "),
              "空 digest_ref → ValueError")

# ── [E] supplement_allowed ───────────────────────────────────
print("\n[E] supplement_allowed：0/1/2 边界（cap=2，B0b 落位）")
check("前置：fresh HOME 下 unit.max_supplement==2",
      int(limits.get("unit.max_supplement", 2)) == 2,
      str(limits.get("unit.max_supplement", 2)))
check("0 轮 → True", supplement_allowed(Workstream(id="x")) is True)
check("1 轮 → True",
      supplement_allowed(dataclasses.replace(
          Workstream(id="x"), supplement_rounds=1)) is True)
check("2 轮 → False（配额用尽）",
      supplement_allowed(dataclasses.replace(
          Workstream(id="x"), supplement_rounds=2)) is False)
check("dict 形状 1 → True", supplement_allowed({"supplement_rounds": 1}))
check("dict 形状 2 → False", not supplement_allowed({"supplement_rounds": 2}))
check("dict 缺键按 0 → True", supplement_allowed({}) is True)

# ── [P] 纯函数性 ─────────────────────────────────────────────
print("\n[P] 纯函数性（不依赖容器编排/控制台）")
src = (ROOT / "src" / "agent_stack" / "flow" / "turnaround.py").read_text(
    encoding="utf-8")
check("不 import flow.runner / flow.workstream",
      "flow.runner" not in src and "flow.workstream" not in src)
check("不 import 控制台（apps）", "apps" not in src)

# ── 汇总 ─────────────────────────────────────────────────────
print("=" * 50)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + ", ".join(_bad))
    sys.exit(1)
print("全部通过")
