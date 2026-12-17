#!/usr/bin/env python3
"""B3-B 微修闸单测 —— D5 分类闸 + 落账 + 配额 + 打回状态机，零模型调用。

钉住的行为（任务书 b3 §3 B3-B 签名 / 设计附录 D5 判据表 / 用户指令 D5）：
  [A] classify 违规码逐条：over_lines（4 行 diff 拒 / 3 行过）/
      forbidden_path（contract/ 前缀、verify_commands 前缀、.git 含于路径）/
      new_file（old 为空）/ not_text（\\x00 二进制）/
      semantic_change（code 改非注释行必拒：标识符改名、字符串字面量改值、
      AST-only 缩进变化、py 解析失败；只改注释行/空白过）；
      doc 行内文本变更过；违规码逐条收集。
  [B] 合法 micro → apply_microfix 落账：before/after sha/lines/round/by=
      controller + microfix.applied 事件；apply 不写工作区（钉死）。
  [C] 配额：第 6 处拒（over_quota）；违规 apply 不烧配额；
      幂等重放不烧配额且同 key 二次 no-op 返回原记录。
  [D] bounce 状态机：CAS（succeeded→revising，rev+1）/ rework_round+1 /
      派工信封重写 exec-rework-<n>（role=executor，缺陷包进 materials）/
      rework.bounced 事件；二次打回 round=2；ws id 兜底归属；
      无行/空写集拒打回。
  [E] microfixed_files：账本文件清单去重排序。
  [F] 挂点工作区写入（临时目录 fixture）：write_fixes 落盘 + 路径逃逸拒 +
      env_recheck 按交付包 sha 复核；handle_failures 分流（env 缺陷 micro
      还原 / substantive 打回 / MV 命令失败打回 / 跨子树 unresolved）。

fresh tempfile + 显式 store root；全程零真模型调用（UnitContext.llm=None）。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
_HOME = tempfile.mkdtemp(prefix="mf-home-")
os.environ["AGENT_STACK_HOME"] = _HOME
os.environ["AGENT_STACK_TOPICS"] = str(Path(_HOME) / "topics")

from agent_stack.contracts import Workstream, WorkstreamState  # noqa: E402
from agent_stack.flow import microfix as MF  # noqa: E402
from agent_stack.flow.blackboard import Blackboard  # noqa: E402
from agent_stack.flow.unit_runner import UnitContext  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def summary() -> int:
    print("\n" + "=" * 50)
    print(f"通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项：" + ", ".join(_bad))
        sys.exit(1)
    print("全部通过")
    return 0


# ── fixtures ────────────────────────────────────────────────
def mk_ctx(name: str):
    """fresh topic + controller 黑板 + UnitContext（llm=None，零模型调用）。"""
    store = TopicStore()
    store.create(name, "B3-B 微修闸测试目标", tag_for("human",
                                                     submitted_by="b3b-test"))
    ctx = UnitContext(store=store, bb=Blackboard(store.dir(name)),
                      root=name, unit=name, depth=0, llm=None, clock=None)
    return store, ctx


def add_ws(store, unit: str, **kw) -> None:
    base = dict(id="", part="", unit_id="", state="succeeded",
                write_set=[], worktree="", rework_round=0)
    base.update(kw)
    rows = store.load_workstreams(unit)
    rows.append(Workstream(**base))
    store.save_workstreams(unit, rows)


def ev_names(store, unit: str) -> list[str]:
    p = store.dir(unit) / "events.jsonl"
    if not p.is_file():
        return []
    return [str(json.loads(ln).get("event") or "")
            for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]


def ledger_rows(bb) -> list[dict]:
    p = bb.root / "microfixes.jsonl"
    if not p.is_file():
        return []
    out = []
    for ln in p.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            out.append(json.loads(ln))
    return out


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def summary_md(files: list[str]) -> str:
    return ("## 结论\n测试交付。\n\n## 变更\n"
            + "\n".join(f"- {f}" for f in files)
            + "\n\n## 验证\n- 无验收命令\n\n## 限制\n- 无\n")


# ── [A] classify ────────────────────────────────────────────
def sect_a() -> None:
    print("\n[A] classify 违规码逐条")
    # over_lines：4 行 diff（删 4 行）拒；恰 3 行过
    old6 = "l1\nl2\nl3\nl4\nl5\nl6\n"
    v, code = MF.classify("docs/a.md", old6, "l1\nl2\n")
    check("删 4 行 → over_lines", v == "substantive" and "over_lines" in code,
          f"{v} {code}")
    v, code = MF.classify("docs/a.md", "l1\n", "l1\nx\ny\nz\n")
    check("纯增 3 行 → micro", v == "micro" and code == [], f"{v} {code}")
    v, code = MF.classify("docs/a.md", "l1\n", "l1\nx\ny\nz\nw\n")
    check("纯增 4 行 → over_lines", "over_lines" in code, f"{v} {code}")

    # forbidden_path：前缀与 .git 含于路径
    for p in ("contract/pin.json", "verify_commands", ".git/config",
              "src/.gitignore"):
        v, code = MF.classify(p, "a\n", "b\n")
        check(f"forbidden_path：{p}", v == "substantive"
              and "forbidden_path" in code, f"{v} {code}")

    # new_file：old 为空；not_text：\x00
    v, code = MF.classify("docs/new.md", "", "hello\n")
    check("old 为空 → new_file", "new_file" in code, f"{v} {code}")
    v, code = MF.classify("docs/a.md", "ab\x00c", "abd")
    check("old 含 \\x00 → not_text", "not_text" in code, f"{v} {code}")
    v, code = MF.classify("docs/a.md", "abc", "ab\x00d")
    check("new 含 \\x00 → not_text", "not_text" in code, f"{v} {code}")

    # semantic_change（code 钉死口径）：改非注释行必拒
    v, code = MF.classify("src/a.py", "def fn():\n    return 1\n",
                          "def gn():\n    return 1\n")
    check("py 标识符改名 → semantic_change", "semantic_change" in code,
          f"{v} {code}")
    v, code = MF.classify("src/a.py", 'M = "abc"\n', 'M = "abd"\n')
    check("py 字符串字面量改值 → semantic_change", "semantic_change" in code,
          f"{v} {code}")
    v, code = MF.classify("src/a.py", "if x:\n    y = 1\nz = 2\n",
                          "if x:\n    y = 1\n    z = 2\n")
    check("py 仅缩进变化但 AST 变 → semantic_change", "semantic_change" in code,
          f"{v} {code}")
    v, code = MF.classify("src/a.py", "if x:\n    y = 1\n", "if x:\ny = 1\n")
    check("py 解析失败 → semantic_change", "semantic_change" in code,
          f"{v} {code}")
    v, code = MF.classify("src/a.js", "return 1;\n", "return 2;\n")
    check("非 py code 改显著行 → semantic_change", "semantic_change" in code,
          f"{v} {code}")

    # code 合法 micro：只改注释行 / 纯空白 / 行尾
    v, code = MF.classify("src/a.py", "# fixme typo\nx = 1\n",
                          "# fixme: typo\nx = 1\n")
    check("py 只改注释行 → micro", v == "micro" and code == [], f"{v} {code}")
    v, code = MF.classify("src/a.py", "x = 1   \n", "x = 1\n")
    check("py 纯行尾空白 → micro", v == "micro" and code == [], f"{v} {code}")
    v, code = MF.classify("src/a.sh", "# shell comment\n", "\n")
    check("sh 删注释行 → micro", v == "micro" and code == [], f"{v} {code}")

    # doc/data/config：行内文本变更允许
    v, code = MF.classify("docs/a.md", "line one\n", "line won\n")
    check("doc 行内变更 → micro", v == "micro" and code == [], f"{v} {code}")
    cfg_old = "{" + '"k": 1}' + "\n"
    cfg_new = "{" + '"k": 2}' + "\n"
    v, code = MF.classify("config/app.json", cfg_old, cfg_new)
    check("config 行内变更 → micro", v == "micro" and code == [], f"{v} {code}")

    # 违规码逐条收集
    v, code = MF.classify("contract/x.md", "", "a\nb\nc\nd\n")
    check("违规码逐条收集（forbidden+new_file+over_lines）",
          v == "substantive" and {"forbidden_path", "new_file", "over_lines"}
          <= set(code), f"{v} {code}")
    v, code = MF.classify("src/a.py", "x = 1\n", "x = 2\n")
    check("over_quota 不在 classify", "over_quota" not in code, f"{v} {code}")


# ── [B] apply 落账 ──────────────────────────────────────────
def sect_b() -> None:
    print("\n[B] 合法 micro → apply_microfix 落账（不写工作区）")
    store, ctx = mk_ctx("mf-b")
    ws_root = Path(tempfile.mkdtemp(prefix="mf-b-ws-"))
    (ws_root / "docs").mkdir(parents=True)
    (ws_root / "docs" / "a.md").write_bytes("line one\n".encode("utf-8"))
    r = MF.apply_microfix(ctx, "merge-1", "u1", "docs/a.md",
                          "line one\n", "line won\n", reason="typo")
    check("applied True", r.get("applied") is True, str(r))
    check("after_sha=sha256(new)", r.get("after_sha") == sha("line won\n"),
          str(r.get("after_sha")))
    check("round=1", r.get("round") == 1, str(r.get("round")))
    check("lines=2（改一行=-1/+1）", r.get("lines") == 2, str(r.get("lines")))
    rows = ledger_rows(ctx.bb)
    check("账一行", len(rows) == 1, str(len(rows)))
    row = rows[0] if rows else {}
    check("账字段齐（merge_id/unit_id/file/sha 对/lines/reason/round/by）",
          row.get("merge_id") == "merge-1" and row.get("unit_id") == "u1"
          and row.get("file") == "docs/a.md"
          and row.get("before_sha") == sha("line one\n")
          and row.get("after_sha") == sha("line won\n")
          and row.get("lines") == 2 and row.get("reason") == "typo"
          and row.get("round") == 1 and row.get("by") == "controller",
          json.dumps(row, ensure_ascii=False)[:200])
    check("microfix.applied 事件", "microfix.applied" in ev_names(store, "mf-b"),
          str(ev_names(store, "mf-b")))
    check("apply 不写工作区（钉死）",
          (ws_root / "docs" / "a.md").read_text(encoding="utf-8") == "line one\n",
          (ws_root / "docs" / "a.md").read_text(encoding="utf-8"))

    # 违规 apply：拒绝不写账、不烧配额
    r2 = MF.apply_microfix(ctx, "merge-1", "u1", ".git/config", "a\n", "b\n")
    check("禁触区拒", r2.get("applied") is False
          and "forbidden_path" in r2.get("violations", []), str(r2))
    r3 = MF.apply_microfix(ctx, "merge-1", "u1", "docs/new.md", "", "x\n")
    check("new_file 拒", "new_file" in r3.get("violations", []), str(r3))
    check("违规不写账", len(ledger_rows(ctx.bb)) == 1, str(len(ledger_rows(ctx.bb))))
    check("违规不烧配额",
          int(store.load("mf-b").rounds.get("micro_fix", 0)) == 1,
          str(store.load("mf-b").rounds))


# ── [C] 配额 + 幂等 ─────────────────────────────────────────
def sect_c() -> None:
    print("\n[C] 配额（第 6 处拒）+ 幂等（同 key 二次 no-op）")
    store, ctx = mk_ctx("mf-c")
    for i in range(1, 6):
        r = MF.apply_microfix(ctx, "merge-q", "u1", f"docs/f{i}.md",
                              f"旧{i}\n", f"新{i}\n")
        check(f"第 {i} 处 applied", r.get("applied") is True, str(r))
    check("rounds.micro_fix=5",
          int(store.load("mf-c").rounds.get("micro_fix", 0)) == 5,
          str(store.load("mf-c").rounds))
    r6 = MF.apply_microfix(ctx, "merge-q", "u1", "docs/f6.md", "a\n", "b\n")
    check("第 6 处 → over_quota 拒", r6.get("applied") is False
          and r6.get("violations") == ["over_quota"], str(r6))
    check("配额不烧",
          int(store.load("mf-c").rounds.get("micro_fix", 0)) == 5,
          str(store.load("mf-c").rounds))

    # 幂等：同 (merge_id, file) 二次 apply → no-op 返回原记录（配额耗尽也放行）
    r_dup = MF.apply_microfix(ctx, "merge-q", "u1", "docs/f1.md",
                              "旧1\n", "新1\n")
    check("同 key 二次 → applied True + idempotent",
          r_dup.get("applied") is True and r_dup.get("idempotent") is True,
          str(r_dup))
    check("幂等返回原 round=1", r_dup.get("round") == 1, str(r_dup.get("round")))
    check("幂等不烧配额",
          int(store.load("mf-c").rounds.get("micro_fix", 0)) == 5,
          str(store.load("mf-c").rounds))
    check("账仍 5 行", len(ledger_rows(ctx.bb)) == 5, str(len(ledger_rows(ctx.bb))))
    r_alt = MF.apply_microfix(ctx, "merge-q", "u1", "docs/f1.md",
                              "旧1\n", "改写1\n")
    check("同 key 不同文本仍 no-op 返原记录",
          r_alt.get("applied") is True
          and r_alt.get("after_sha") == sha("新1\n"), str(r_alt))


# ── [D] bounce 状态机 ───────────────────────────────────────
def sect_d() -> None:
    print("\n[D] bounce：CAS/rework_round+1/信封重写/事件")
    store, ctx = mk_ctx("mf-d")
    add_ws(store, "mf-d", id="ws1", part="报告", unit_id="u1",
           state=WorkstreamState.SUCCEEDED.value,
           write_set=["src/a.py"], worktree="/tmp/nowhere", rework_round=0)
    d = {"where": "src/a.py", "category": "envelope_sha_mismatch",
         "issue": "sha256 与交付包不符"}
    r = MF.bounce(ctx, "u1", d)
    check("bounced True round=1", r.get("bounced") is True
          and r.get("round") == 1, str(r))
    rows = {str(w.id): w for w in store.load_workstreams("mf-d")}
    w1 = rows.get("ws1")
    check("CAS → revising", bool(w1)
          and w1.state == WorkstreamState.REVISING.value,
          str(getattr(w1, "state", None)))
    check("CAS rev+1", bool(w1) and int(w1.rev or 0) == 1,
          str(getattr(w1, "rev", None)))
    check("rework_round+1", bool(w1) and int(w1.rework_round or 0) == 1,
          str(getattr(w1, "rework_round", None)))
    dp = ctx.bb.root / "dispatches" / "u1-exec-rework-1.json"
    check("派工信封落盘", dp.is_file(), str(dp))
    rec = json.loads(dp.read_text(encoding="utf-8")) if dp.is_file() else {}
    check("信封 role=executor + write_set 继承",
          rec.get("role") == "executor"
          and rec.get("permissions") == "executor"
          and rec.get("write_set") == ["src/a.py"]
          and rec.get("dispatch_id") == "exec-rework-1"
          and rec.get("unit_id") == "u1", json.dumps(rec, ensure_ascii=False)[:200])
    mats = (rec.get("materials") or [{}])[0]
    check("缺陷包进 materials",
          mats.get("kind") == "rework_defect"
          and mats.get("where") == "src/a.py"
          and mats.get("category") == "envelope_sha_mismatch"
          and mats.get("issue") == "sha256 与交付包不符",
          json.dumps(mats, ensure_ascii=False)[:200])
    evs = [json.loads(ln) for ln in (store.dir("mf-d") / "events.jsonl")
           .read_text(encoding="utf-8").splitlines() if ln.strip()]
    rb = [e for e in evs if e.get("event") == "rework.bounced"]
    check("rework.bounced 事件带 where/category/issue",
          len(rb) == 1 and rb[0].get("where") == "src/a.py"
          and rb[0].get("category") == "envelope_sha_mismatch"
          and rb[0].get("issue") == "sha256 与交付包不符"
          and rb[0].get("round") == 1, json.dumps(rb, ensure_ascii=False)[:200])

    # 二次打回（revising→revising 亦过 CAS）round=2
    r2 = MF.bounce(ctx, "u1", d)
    check("二次打回 round=2", r2.get("bounced") is True
          and r2.get("round") == 2, str(r2))
    check("exec-rework-2 信封",
          (ctx.bb.root / "dispatches" / "u1-exec-rework-2.json").is_file(),
          "")
    w1b = [w for w in store.load_workstreams("mf-d") if str(w.id) == "ws1"][0]
    check("rework_round=2", int(w1b.rework_round or 0) == 2,
          str(w1b.rework_round))

    # ws id 兜底归属（merged_verify 失败项给的是 ws id）
    add_ws(store, "mf-d", id="ws2", part="汇总", unit_id="u2",
           state=WorkstreamState.SUCCEEDED.value,
           write_set=["b.md"], worktree="/tmp/nowhere2")
    r3 = MF.bounce(ctx, "ws2", {"category": "merged_verify_command",
                                "issue": "rc=2"})
    check("ws id 兜底 bounce", r3.get("bounced") is True, str(r3))

    # 拒打回路径
    r_none = MF.bounce(ctx, "ghost", d)
    check("无行 → no_workstream", r_none.get("bounced") is False
          and r_none.get("why") == "no_workstream", str(r_none))
    add_ws(store, "mf-d", id="ws3", part="空写集", unit_id="u3",
           state=WorkstreamState.SUCCEEDED.value, write_set=[])
    r_empty = MF.bounce(ctx, "u3", d)
    check("空写集 → 拒", r_empty.get("bounced") is False
          and r_empty.get("why") == "empty_write_set", str(r_empty))


# ── [E] microfixed_files ────────────────────────────────────
def sect_e() -> None:
    print("\n[E] microfixed_files（终审材料标记源）")
    store, ctx = mk_ctx("mf-e")
    for f in ("docs/b.md", "docs/a.md", "docs/b.md"):
        MF.apply_microfix(ctx, "m", "u1", f, "旧\n", "新\n")
    files = MF.microfixed_files(ctx.bb)
    check("去重排序", files == ["docs/a.md", "docs/b.md"], str(files))
    bb_empty = Blackboard(Path(tempfile.mkdtemp(prefix="mf-e-empty-")))
    check("空账 → 空清单", MF.microfixed_files(bb_empty) == [],
          str(MF.microfixed_files(bb_empty)))


# ── [F] 挂点工作区写入 + handle_failures 分流 ────────────────
def sect_f() -> None:
    print("\n[F] write_fixes/env_recheck（临时目录）+ handle_failures 分流")
    store, ctx = mk_ctx("mf-f")
    wt = Path(tempfile.mkdtemp(prefix="mf-f-wt-"))
    mw = Path(tempfile.mkdtemp(prefix="mf-f-mw-"))
    t0 = "# 标题\n正文一\n正文二\n正文三\n正文四\n正文五\n正文六\n"
    (wt / "docs").mkdir(parents=True)
    (mw / "docs").mkdir(parents=True)
    (wt / "docs" / "a.md").write_bytes(t0.encode("utf-8"))
    add_ws(store, "mf-f", id="ws1", part="文档", unit_id="u1",
           state=WorkstreamState.SUCCEEDED.value,
           write_set=["docs/a.md"], worktree=str(wt))
    env = {"unit_id": "u1", "unit_kind": "workstream",
           "summary": summary_md(["docs/a.md"]),
           "files": [{"path": "docs/a.md", "sha256": sha(t0),
                      "bytes": len(t0.encode("utf-8")), "role": "doc"}],
           "artifacts": [], "evidence": [], "digest_ref": "", "tests": [],
           "notes": [], "produced_at": "", "model": ""}
    ctx.bb.write_delivery(env, base_dir=wt)

    # micro：合并区一行注释走样 → 还原（叶子原件为源）→ 复验过
    t1 = "# 标题（走样）\n" + t0[len(t0.splitlines()[0]) + 1:]
    (mw / "docs" / "a.md").write_text(t1, encoding="utf-8")
    ef = [{"unit_id": "u1", "path": "docs/a.md", "why": "sha256 与交付包不符"}]
    r = MF.handle_failures(ctx, mw, failures=[], env_failures=list(ef))
    check("micro 缺陷 → fixes 1 / bounced 0",
          len(r.get("fixes", [])) == 1 and len(r.get("bounced", [])) == 0,
          json.dumps(r, ensure_ascii=False)[:200])
    check("落账一行", len(ledger_rows(ctx.bb)) == 1,
          str(len(ledger_rows(ctx.bb))))
    written = MF.write_fixes(mw, r.get("fixes", []))
    check("write_fixes 写入", written == ["docs/a.md"], str(written))
    check("合并区已还原为交付原件",
          (mw / "docs" / "a.md").read_text(encoding="utf-8") == t0, "")
    check("env_recheck 全过", MF.env_recheck(ctx, mw, ef) is True, "")
    check("microfix.gate 事件", "microfix.gate" in ev_names(store, "mf-f"),
          str(ev_names(store, "mf-f")[-3:]))

    # substantive：4 行损伤 → 打回叶子（revising + rework+1 + 信封 + 事件）
    t2 = "# 标题\n正文一\n正文二\n"
    (mw / "docs" / "a.md").write_text(t2, encoding="utf-8")
    r2 = MF.handle_failures(ctx, mw, failures=[], env_failures=list(ef))
    check("substantive → fixes 0 / bounced 1",
          len(r2.get("fixes", [])) == 0 and len(r2.get("bounced", [])) == 1,
          json.dumps(r2, ensure_ascii=False)[:200])
    w1 = [w for w in store.load_workstreams("mf-f") if str(w.id) == "ws1"][0]
    check("叶子被打回 revising + rework_round=1",
          w1.state == WorkstreamState.REVISING.value
          and int(w1.rework_round or 0) == 1,
          f"{w1.state}/{w1.rework_round}")
    check("exec-rework-1 信封",
          (ctx.bb.root / "dispatches" / "u1-exec-rework-1.json").is_file(), "")
    check("env_recheck 仍不符（未修）", MF.env_recheck(ctx, mw, ef) is False, "")

    # MV 命令失败 → 按 ws id 归属打回；跨子树 → unresolved
    store, ctx2 = mk_ctx("mf-f2")
    wt2 = Path(tempfile.mkdtemp(prefix="mf-f2-wt-"))
    (wt2 / "src").mkdir(parents=True)
    (wt2 / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    add_ws(store, "mf-f2", id="ws9", part="代码", unit_id="u9",
           state=WorkstreamState.SUCCEEDED.value,
           write_set=["src/a.py"], worktree=str(wt2))
    r3 = MF.handle_failures(ctx2, wt2,
                            failures=[{"id": "ws9", "detail": "verify rc=2"}],
                            env_failures=[])
    check("MV 失败 → 打回 owning 叶子",
          len(r3.get("bounced", [])) == 1 and len(r3.get("fixes", [])) == 0,
          json.dumps(r3, ensure_ascii=False)[:200])
    w9 = [w for w in store.load_workstreams("mf-f2") if str(w.id) == "ws9"][0]
    check("ws9 revising", w9.state == WorkstreamState.REVISING.value, w9.state)
    r4 = MF.handle_failures(ctx2, wt2, failures=[],
                            env_failures=[{"unit_id": "ghost-topic",
                                           "path": "docs/x.md",
                                           "why": "sha256 与交付包不符"}])
    check("跨子树 → unresolved（不 import escalation）",
          len(r4.get("unresolved", [])) == 1 and len(r4.get("fixes", [])) == 0,
          json.dumps(r4, ensure_ascii=False)[:200])
    # 还原源缺失 → substantive 打回（不静默放行）
    store, ctx3 = mk_ctx("mf-f3")
    add_ws(store, "mf-f3", id="ws0", part="无源", unit_id="u0",
           state=WorkstreamState.SUCCEEDED.value,
           write_set=["docs/x.md"], worktree="")
    r5 = MF.handle_failures(ctx3, Path(tempfile.mkdtemp(prefix="mf-f3-mw-")),
                            failures=[],
                            env_failures=[{"unit_id": "u0", "path": "docs/x.md",
                                           "why": "sha256 与交付包不符"}])
    check("还原源缺失 → 打回", len(r5.get("bounced", [])) == 1
          and len(r5.get("fixes", [])) == 0,
          json.dumps(r5, ensure_ascii=False)[:200])
    # write_fixes 路径防御
    evil = [{"path": "../evil.txt", "new_text": "x"}]
    check("write_fixes 路径逃逸拒", MF.write_fixes(mw, evil) == []
          and not (mw.parent / "evil.txt").exists(), "")
    evil2 = [{"path": "/tmp/abs-escape.txt", "new_text": "x"}]
    check("write_fixes 绝对路径拒", MF.write_fixes(mw, evil2) == [], "")


def main() -> int:
    sect_a()
    sect_b()
    sect_c()
    sect_d()
    sect_e()
    sect_f()
    return summary()


if __name__ == "__main__":
    raise SystemExit(main())
