#!/usr/bin/env python3
"""B3 独立负向测试 —— 攻击 B3 全部已落地机制（escalation/microfix/budget）。

规格书 §H：实现者不自审自己的安全闸。本文件由独立工位（B3-E）编写，
**禁止为凑测试改生产代码**；只按「源码实际行为」断言，正向测试
（test_escalation 105 / test_microfix 79 / test_budget 67）已覆盖的
happy path 不重复，这里只补它们的攻击面。零模型调用、零真服务、
fresh tempfile 隔离。

攻击面清单（B3-E 任务书）：
  [A] escalation：plan_fingerprint write_set 归一攻击（../ 变体/大小写/
      重复项/空列表/绝对路径）、verify_commands 归一（顺序/空白/dict/
      空串）、accept_replan expected_rev 伪造与并发双 accept（同 expected
      双调→恰一成功）、同 plan ping-pong 先于 CAS、extra 保留键纪律
      （B2 仍生效）与契约字段口径、escalation_budget_left 垃圾账防御、
      Escalation.validate 词表/round/hex。
  [B] microfix：classify 对语法坏文本（AST parse 失败拒不崩）、AST 全等
      口径边缘（嵌套/装饰器注释、inline 注释、docstring、字面量折叠、
      行内空白）、CRLF 混行尾、quota 轮换 merge_id 是否为绕过面、
      apply_microfix file_path 注入（../ 绝对路径 vs FORBIDDEN_PATHS）、
      write_fixes 落盘防线、bounce 不存在 unit_id/空写集/终态 ws、
      microfixes.jsonl 篡改（坏行跳过 vs fail-closed）、microfixed_files
      注入行解析、env_recheck 负向（无信封/缺 path/sha 不符/逃逸路径）、
      handle_failures 原件缺失分流。
  [C] budget：children 链环不死循环与深度封顶、usage 行坏 JSON/负数/
      浮点 NaN/Infinity（bad_rows 留证 vs 崩 vs 冲抵）、classify cap=0
      与负 cap、tick suspended sticky、72h 边界（恰 72h 与 +1s）、
      _pause_children 终态跳过与 paused 子树短路、compensate_merge
      不存在 merge_id/重复补偿键/冲突仓/空 merge_id/账本篡改、step 头
      挂点 budget.tick_error fail-closed（单元停止，主循环存活）。

[DEFECT] 缺陷回归记录（首轮独立攻击在 HEAD b691d63 实证 7 项真实缺陷，
均已由归属工位修复；七个 defect() xfail 探针已**转为永久守护断言**——
defect() 是 triage 工具不拦回归，守护断言回归即红。修复点与守护映射）：
  D1 escalation_budget_left 垃圾账崩 → 修复=escalation.py _round_int
     （垃圾串/None/inf 按 0，bool 按 int() 自然语义、数字串按值）。
     守护=[A24]（与在册 [A20]-[A23] 同口径对齐）。
  D2 _num 溢出未捕（int(inf) OverflowError 打死整树聚合）→ 修复=
     budget.py _num 捕 OverflowError 且 NaN/±inf → 0。
     守护=[C05]（毒行按 0 计不崩不计坏行）。
  D3 classify/apply_microfix 路径逃逸入账 → 修复=microfix.py _path_escape
     （绝对路径/含 .. 段/反斜杠/空，plan_check.write_set.path_escape
     同款口径）+ classify 产出 path_escape 码 + apply 提前双层拒。
     守护=[B14]（classify/apply 双层 + 账本与 microfixed_files 无逃逸）。
  D4 bounce 复活终态 ws → 修复=microfix.py 终态闸（terminal() 封
     blocked/stalled/cancelled；**succeeded 不封——B3-B 裁决口径**：
     succeeded 是 D5 substantive 打回的合法起点）。
     守护=[B25]（cancelled 拒 + state/rework/信封/事件全不动；
     succeeded 不封由在册 [B24] 已钉）。
  D5 _num 负数冲抵账面（预算逃逸面）→ 修复=budget.py _num 负数 → 0
     （预算账不许负）。守护=[C06]（负行不冲抵、不计坏行）。
  D6 _pause_children 对 paused 子容器剪枝（活跃孙容器不可达）→ 修复=
     budget.py 不剪枝继续向子树广播 + parent 链补集（children 账缺口
     也可达）+ seen 防环。守护=[C15]（paused mid 下活跃 leaf 被停）。
  D7 compensate_merge 空 merge_id 回滚任意最近 commit → 修复=budget.py
     bad_merge_id 显式拒（空/非 str/含空白，不查账不落账不 revert）。
     守护=[C19b]（三变体 + HEAD 不动 + 无账本）。
变异自检（§H）的注入锚点不受上述转正影响（M1-M5 锚定的是在册守护
用例 [A15]-[A18]/[B16]/[C10]-[C13]/[C17]-[C19]，非缺陷探针）。

口径澄清（非缺陷，按源码钉死防漂移）：
  - escalation_round / repair_round / plan_fp / plan_fp_history 是
    Topic 契约字段，经 transition extra 直塞是**设计内写路径**
    （accept_replan 本尊同款）；B2 保留键纪律钉的是 rev/phase
    （store/topic.py:63 _TOPIC_RESERVED）。任务书字面的"escalation_round
    经 extra 被保留键拒"与源码不符，按源码口径钉：保留键拒 rev/phase、
    计数器走契约字段。
  - plan_fingerprint 的 write_set 归一口径 = norm_rel（只剥 ./ 与前导
    /，保留 ..、大小写敏感）：../ 变体 → 不同 fp。../ 的拦截责任在上游
    decompose 的 write_set.path_escape（B2 D5 已钉），指纹层只按口径
    归一。
  - unit_runner.step 对预算异常 fail-closed：保留 budget.tick_error 证据，
    不执行单元 handler，主循环仍可服务其他单元。
  - microfix 配额键 = unit 级 bump_round("micro_fix") 计数器（账本生命
    周期总量 5），轮换 merge_id 只重置 (merge_id,file) 幂等键、不绕过
    配额——实测 7 调恰 5 落账，非绕过面。

变异自检（§H，随行报告）：/tmp 拷贝仓注入 5 处缺陷（去新颖闸 / 去
quota / 去 suspended CAS / 去 revert 幂等 / 去保留键纪律），本文件
对应用例全部变红后删拷贝仓；生产仓零改动。变异操作在仓外执行，
本文件不含、也不需要任何变异感知逻辑。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
for _k in ("AGENT_STACK_LESSONS", "AGENT_STACK_STRATEGY",
           "AGENT_STACK_SUPPLY_JITTER", "AGENT_STACK_VERIFY_FALSIFY"):
    os.environ[_k] = "0"
_HOME = tempfile.mkdtemp(prefix="b3neg-home-")
os.environ["AGENT_STACK_HOME"] = _HOME
os.environ["AGENT_STACK_TOPICS"] = str(Path(_HOME) / "topics")

from agent_stack.contracts import (  # noqa: E402
    TopicPhase, Workstream, WorkstreamState,
)
from agent_stack.contracts.escalation import (  # noqa: E402
    Escalation, validate,
)
from agent_stack.flow import budget as BUD  # noqa: E402
from agent_stack.flow import escalation as ESC  # noqa: E402
from agent_stack.flow import microfix as MF  # noqa: E402
from agent_stack.flow.blackboard import Blackboard  # noqa: E402
from agent_stack.flow.unit_runner import (  # noqa: E402
    UnitContext, default_context,
)
from agent_stack.ports import clock as CLOCK  # noqa: E402
from agent_stack.store.topic import (  # noqa: E402
    StoreConflictError, TopicStore, tag_for,
)

# 时间注入：全程 FakeClock（不 sleep、可复现）。budget tick 段经
# wiring.install(clock_port=…) 另行注入，退出时回设本钟。
FAKE = CLOCK.FakeClock(start=datetime(2026, 11, 18, 8, 0, 0))
CLOCK.set_default(FAKE)

_ok = 0
_bad: list[str] = []
_defects: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def defect(name: str, held: bool, detail: str = "") -> None:
    """[DEFECT] 用例（xfail 语义，供未来缺陷 triage 复用）：held=True →
    实现按预期 fail-closed（缺陷不存在或已修复，✓）；False → 实现没拦/崩，
    记 ⚠ [DEFECT] 不计入失败。当前在册 0 项：首轮 7 项缺陷（D1-D7）已由
    归属工位修复并转**永久守护断言**（defect() 不拦回归，守护回归即红，
    映射见文件头缺陷回归记录）。"""
    global _ok
    if held:
        _ok += 1
        print(f"  ✓ {name}（已防，缺陷不存在或已修复）")
    else:
        _defects.append(name)
        print(f"  ⚠ [DEFECT] {name}　{detail}")


def expect_reject(name: str, exc, fn, *must_contain: str) -> None:
    """拒绝类守护断言：必须抛 exc，且异常信息含全部指定片段（防回退）。"""
    try:
        fn()
    except exc as e:
        msg = str(e)
        missing = [s for s in must_contain if s not in msg]
        check(name, not missing,
              "异常信息缺片段 " + str(missing) + "：" + msg[:140])
        return
    except Exception as e:  # noqa: BLE001
        check(name, False, f"抛了 {type(e).__name__}: {str(e)[:140]}")
        return
    check(name, False, "没有抛异常（回归！应拒）")


# ── fixtures（microfix/budget 正测同款瘦身版）────────────────
def mk_ctx(name: str):
    """fresh topic + controller 黑板 + UnitContext（llm=None，零模型调用）。"""
    store = TopicStore()
    store.create(name, "B3 负向测试目标",
                 tag_for("human", submitted_by="b3neg"))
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


def events(store, name: str) -> list[dict]:
    p = store.dir(name) / "events.jsonl"
    if not p.is_file():
        return []
    out = []
    for ln in p.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if ln:
            try:
                out.append(json.loads(ln))
            except ValueError:
                pass
    return out


def named(rows: list[dict], ev: str) -> list[dict]:
    return [x for x in rows if x.get("event") == ev]


def ledger_rows(bb) -> list[dict]:
    p = bb.root / "microfixes.jsonl"
    if not p.is_file():
        return []
    out = []
    for ln in p.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            try:
                out.append(json.loads(ln))
            except ValueError:
                pass
    return out


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def summary_md(files: list[str]) -> str:
    return ("## 结论\n交付。\n\n## 变更\n"
            + "\n".join(f"- {f}" for f in files)
            + "\n\n## 验证\n- 无\n\n## 限制\n- 无\n")


def put_usage(store, topic: str, unit_id: str, *, calls: float = 0,
              tin: float = 0, tout: float = 0) -> None:
    """controller 身份往容器黑板 usage/<unit>.jsonl 记一行（任务书行形状）。"""
    Blackboard(store.dir(topic)).record_usage(unit_id, {
        "ts": "2026-01-01 00:00:00", "unit": unit_id, "role": "explorer",
        "model": "fake-model-x", "calls": calls, "tokens_in": tin,
        "tokens_out": tout})


def mk_tree(store, root: str, child: str) -> None:
    """root+child 两级容器（children 链 + parent/depth 盖章，测试装置）。"""
    store.create(root, "预算测试根", tag_for("human", submitted_by="b3neg"))
    store.create(child, "预算测试子",
                 tag_for("autonomous", submitted_by=f"unit:{root}"))
    store.set_phase(child, TopicPhase.RECEIVED.value, parent=root, depth=1)
    store.set_phase(root, TopicPhase.RECEIVED.value, children=[child])


# ── budget tick 段的环境与注入面（test_budget.home_ctx 同款）──────
_ENV_KEYS = ("HOME", "AGENT_STACK_HOME", "AGENT_STACK_ROOT",
             "AGENT_STACK_TOPICS", "AGENT_STACK_LIFE_DIR",
             "AGENT_STACK_QUEUE", "AGENT_STACK_HANDOFF_DIR",
             "AGENT_STACK_PROFILE", "AGENT_STACK_TEST",
             "AGENT_STACK_WORKTREES")
CAPS = {"topic_max_calls": 10, "topic_max_tokens": 1000,
        "topic_max_active_wall_h": 48, "budget_soft_ratio": 0.8,
        "budget_suspend_max_h": 72}


def inject_caps(extra: dict | None = None):
    BUD.UNIT_LIMITS = lambda: {**CAPS, **(extra or {})}


def reset_caps():
    BUD.UNIT_LIMITS = None


@contextmanager
def home_ctx():
    """fresh tempfile HOME + TEST 闸 + FakeClock + 隔离 topics 根。"""
    home = Path(tempfile.mkdtemp(prefix="b3neg-bud-"))
    saved = {k: os.environ.get(k) for k in _ENV_KEYS}
    os.environ["HOME"] = str(home)
    os.environ["AGENT_STACK_HOME"] = str(home)
    os.environ["AGENT_STACK_ROOT"] = str(home / "agent-stack")
    os.environ["AGENT_STACK_TOPICS"] = str(home / "topics")
    os.environ["AGENT_STACK_LIFE_DIR"] = str(home / "life")
    os.environ["AGENT_STACK_QUEUE"] = str(home / "q")
    os.environ["AGENT_STACK_HANDOFF_DIR"] = str(home / "life" / "handoffs")
    os.environ["AGENT_STACK_PROFILE"] = "test"
    os.environ["AGENT_STACK_TEST"] = "1"
    os.environ["AGENT_STACK_WORKTREES"] = str(home / "worktrees")
    (home / "topics").mkdir(parents=True, exist_ok=True)
    clock = CLOCK.FakeClock(start=datetime(2026, 1, 1, 0, 0, 0))
    from agent_stack import wiring
    wiring.install("test", home=home, clock_port=clock)
    try:
        yield home, clock, TopicStore(home / "topics")
    finally:
        reset_caps()
        wiring.install("prod")
        CLOCK.set_default(FAKE)
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(home, ignore_errors=True)


# ── compensate_merge 真 git fixture（test_budget [E] 同款）────────
def _g(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def _git_repo(base: Path, name: str) -> Path:
    repo = base / name
    repo.mkdir(parents=True)
    assert _g(repo, "init", "-q", ".").returncode == 0
    _g(repo, "config", "user.email", "b3neg@test")
    _g(repo, "config", "user.name", "b3neg")
    return repo


def _commit(repo: Path, msg: str, content: str) -> None:
    (repo / "f.txt").write_text(content, encoding="utf-8")
    _g(repo, "add", "-A")
    assert _g(repo, "commit", "-qm", msg).returncode == 0, msg


def _head(repo: Path) -> str:
    return _g(repo, "rev-parse", "HEAD").stdout.strip()


def unit(uid: str, ws, deps=(), cmds=()) -> dict:
    """unit plan unit 形状（unit_runner._plan_shape 宽容提取的输入）。"""
    return {"unit_id": uid, "unit_kind": "workstream", "name": uid,
            "write_set": list(ws), "depends_on": list(deps),
            "verify_commands": list(cmds)}


def fp_of(units) -> str:
    return ESC.plan_fingerprint(units)


def wf_probe() -> bool:
    """write_fixes 落盘防线探针（隔离临时目录）。"""
    ws = Path(tempfile.mkdtemp(prefix="b3neg-ws-"))
    (ws / "real.py").write_text("keep\n", encoding="utf-8")
    done = MF.write_fixes(ws, [
        {"path": "../outside.md", "new_text": "evil"},
        {"path": "/abs.md", "new_text": "evil"},
        {"path": "sub/../ok.md", "new_text": "fine"},
        {"path": "real.py", "new_text": "changed"}])
    return (done == ["real.py"]
            and not (ws.parent / "outside.md").exists()
            and not Path("/abs.md").exists()
            and not (ws / "ok.md").exists()
            and (ws / "real.py").read_text(encoding="utf-8") == "changed")


def mffiles_probe() -> bool:
    """microfixed_files 解析探针：空行/缺键行跳过、去重排序。"""
    _s, c = mk_ctx("b3neg-mffiles")
    p = c.bb.root / "microfixes.jsonl"
    with open(p, "a", encoding="utf-8") as f:
        f.write("\n")
        f.write('{"merge_id":"m","unit_id":"u"}\n')      # 缺 file 键
        f.write('{"file":"b.md"}\n')
        f.write('{"file":"a.md"}\n')
        f.write('{"file":"a.md"}\n')                     # 重复
    return MF.microfixed_files(c.bb) == ["a.md", "b.md"]


# ════════════════ [A] escalation 攻击 ════════════════
print("\n[A] escalation —— 指纹归一 / CAS / 新颖闸 / 保留键 / 预算读数 / 契约")
print("      [A01-A12] plan_fingerprint 归一攻击（口径=norm_rel：剥 ./ 与"
      "前导 /，保留 ..、大小写敏感）")
check("[A01] write_set ./ 变体同 fp（./ 前缀形态漂移不敏感）",
      fp_of([unit("a", ["./src/a.py"])]) == fp_of([unit("a", ["src/a.py"])]))
check("[A02] write_set ../ 变体不同 fp（norm_rel 保留 ..；../ 拦截责任在"
      "上游 write_set.path_escape，登记口径）",
      fp_of([unit("a", ["../src/a.py"])]) != fp_of([unit("a", ["src/a.py"])]))
check("[A03] write_set 大小写不同 fp（归一不折叠大小写）",
      fp_of([unit("a", ["SRC/A.py"])]) != fp_of([unit("a", ["src/a.py"])]))
check("[A04] write_set 重复项同 fp（集合去重）",
      fp_of([unit("a", ["src/a.py", "src/a.py", "./src/a.py"])])
      == fp_of([unit("a", ["src/a.py"])]))
check("[A05] write_set 空列表 == 缺省键 同 fp",
      fp_of([unit("a", [])]) == fp_of([{"unit_id": "a"}]))
check("[A06] write_set /abs 归一 == abs（前导 / 剥）",
      fp_of([unit("a", ["/abs/x.py"])]) == fp_of([unit("a", ["abs/x.py"])]))
check("[A07] verify_commands 顺序/空白/dict-cmd 变体同 fp",
      fp_of([unit("a", ["x.py"], cmds=["b", "  a  "])])
      == fp_of([unit("a", ["x.py"],
                    cmds=[{"cmd": "a"}, {"cmd": "b", "z": 1}])]))
check("[A08] verify_commands 空串/纯空白过滤同 fp",
      fp_of([unit("a", [], cmds=["", "   "])]) == fp_of([unit("a", [])]))
check("[A09] depends_on 重复/顺序漂移同 fp（去空 + 排序）",
      fp_of([unit("a", ["x.py"], deps=["b", "b", "c"])])
      == fp_of([unit("a", ["x.py"], deps=["c", "b"])]))
check("[A10] unit 行序漂移 + unit_id 改名 同 fp（新颖闸判策略不判名字）",
      fp_of([unit("zzz", ["x.py"]), unit("aaa", ["y.py"])])
      == fp_of([unit("bbb", ["y.py"]), unit("ccc", ["x.py"])]))
check("[A11] 非 dict 单元行跳过不炸",
      fp_of(["garbage", 42, unit("a", ["x.py"])])
      == fp_of([unit("a", ["x.py"])]))
check("[A11b] 误传单个 unit dict（非列表）→ 键按非 dict 行逐个跳过 → 空计划"
      "指纹（宽容提取 per-source，不炸；本轮自检教训入档）",
      fp_of(unit("a", ["x.py"])) == fp_of([]))
check("[A12] verify_commands 内容变 → fp 变（新颖闸灵敏度本体）",
      fp_of([unit("a", [], cmds=["pytest -q"])])
      != fp_of([unit("a", [], cmds=["pytest -qq"])]))

print("      [A13-A16] accept_replan CAS / 并发双 accept / ping-pong")
_s = TopicStore()
_s.create("b3neg-replan", "g", tag_for("human"))
_rev0 = _s.load("b3neg-replan").rev
_planA = [unit("a", ["x.py"])]
_planB = [unit("a", ["y.py"])]
_planC = [unit("a", ["z.py"])]
try:
    ESC.accept_replan(_s, "b3neg-replan", _planC, _rev0 + 1)
    check("[A13] 伪造 expected_rev（actual+1）被收下", False, "竟成功了")
except StoreConflictError:
    t = _s.load("b3neg-replan")
    check("[A13] 伪造 expected_rev → StoreConflictError 且账本零污染",
          t.escalation_round == 0 and t.plan_fp_history == []
          and events(_s, "b3neg-replan") == [],
          f"round={t.escalation_round} hist={t.plan_fp_history} "
          f"ev={events(_s, 'b3neg-replan')}")
except Exception as e:  # noqa: BLE001
    check("[A13] 伪造 expected_rev → StoreConflictError", False,
          f"抛了 {type(e).__name__}: {e}")

_r1 = ESC.accept_replan(_s, "b3neg-replan", _planA, _rev0)
try:
    _r2 = ESC.accept_replan(_s, "b3neg-replan", _planB, _rev0)
    check("[A14] 并发双 accept（同 expected 双调）恰一成功", False,
          f"两笔都成功：{_r2}")
except StoreConflictError:
    t = _s.load("b3neg-replan")
    check("[A14] 并发双 accept：第一笔 accepted（round=1/history=1），"
          "第二笔 StoreConflictError",
          _r1.get("accepted") is True and _r1.get("round") == 1
          and t.escalation_round == 1 and len(t.plan_fp_history) == 1,
          f"r1={_r1} round={t.escalation_round} "
          f"hist={len(t.plan_fp_history)}")
except Exception as e:  # noqa: BLE001
    check("[A14] 并发双 accept 恰一成功", False,
          f"抛了 {type(e).__name__}: {e}")

_rev1 = _s.load("b3neg-replan").rev
_r3 = ESC.accept_replan(_s, "b3neg-replan", _planA, _rev1)  # 同 plan 重投
t = _s.load("b3neg-replan")
_fpA = ESC.plan_fingerprint(_planA)
check("[A15] 同 plan ping-pong：第二次 rejected（新颖闸先于 CAS，同 rev "
      "不炸冲突）",
      _r3.get("accepted") is False
      and _r3.get("reason") == "no_strategy_change"
      and t.escalation_round == 1 and t.rev == _rev1,
      f"{_r3} round={t.escalation_round} rev={t.rev}")
check("[A16] 被拒指纹不入 history（仍恰 1 条=被接受的那条）",
      len(t.plan_fp_history) == 1 and t.plan_fp_history[0] == _fpA,
      f"hist={t.plan_fp_history}")
_rej = named(events(_s, "b3neg-replan"), "escalation.rejected")
check("[A16b] rejected 事件带 reason=no_strategy_change + fingerprint",
      len(_rej) == 1 and _rej[0].get("reason") == "no_strategy_change"
      and _rej[0].get("fingerprint") == _fpA, str(_rej))

print("      [A17-A19] transition extra：保留键纪律（B2 仍生效）与契约"
      "字段口径")
expect_reject("[A17] extra 携带 rev（CAS 版本伪造）→ ValueError 含 ['rev']",
              ValueError,
              lambda: _s.transition_topic(
                  "b3neg-replan", t.phase, t.phase, rev=42), "['rev']")
expect_reject("[A18] extra 携带 phase（值集闸旁路）→ ValueError 含 "
              "['phase']",
              ValueError,
              lambda: _s.transition_topic(
                  "b3neg-replan", t.phase, t.phase, phase="closed"),
              "['phase']")
_m = _s.transition_topic("b3neg-replan", t.phase, t.phase,
                         escalation_round=99)
check("[A19] escalation_round 是契约字段（accept_replan 同款设计内写路径）"
      "→ extra 直塞合法（口径澄清：保留键=rev/phase）",
      _s.load("b3neg-replan").escalation_round == 99,
      str(_s.load("b3neg-replan").escalation_round))

print("      [A20-A24] escalation_budget_left 垃圾账防御（动态读数不钉"
      "数字）")
try:
    from agent_stack import limits as _L
    _lim = dict(_L.load() or {})
except Exception:  # noqa: BLE001
    from agent_stack.limits import SAFE_FALLBACK as _SF
    _lim = dict(_SF)
_MR = int((_lim.get("pipeline") or {}).get("max_replan") or 0)
_MP = int((_lim.get("unit") or {}).get("max_repair") or 0)
check("[A20] bool round 不炸（True 按 1 计入）",
      ESC.escalation_budget_left({"escalation_round": True,
                                  "repair_round": 0}) == (_MR - 1, _MP))
check("[A21] 数字串 round 不炸（'3' 按 3）",
      ESC.escalation_budget_left({"escalation_round": "3",
                                  "repair_round": 0}) == (_MR - 3, _MP))
check("[A22] None/缺省按 0",
      ESC.escalation_budget_left({"escalation_round": None})
      == (_MR, _MP))
check("[A23] 超额计数 clamp ≥0（不产生负额度）",
      ESC.escalation_budget_left({"escalation_round": 999,
                                  "repair_round": -5})
      == (0, max(0, _MP + 5)),
      str(ESC.escalation_budget_left({"escalation_round": 999,
                                      "repair_round": -5})))
check("[A24] 垃圾账防御（D1 修复转守护，_round_int 口径与 A20-A22 对齐）："
      "垃圾串/None/inf 按 0 计不崩、bool 按 1、数字串按 3",
      ESC.escalation_budget_left({"escalation_round": "x",
                                  "repair_round": 0}) == (_MR, _MP)
      and ESC.escalation_budget_left({"escalation_round": None,
                                      "repair_round": 0}) == (_MR, _MP)
      and ESC.escalation_budget_left({"escalation_round": float("inf"),
                                      "repair_round": 0}) == (_MR, _MP)
      and ESC.escalation_budget_left({"escalation_round": True,
                                      "repair_round": 0}) == (_MR - 1, _MP)
      and ESC.escalation_budget_left({"escalation_round": "3",
                                      "repair_round": 0}) == (_MR - 3, _MP))

print("      [A25-A31] impasse 口径 + Escalation.validate 词表/形状")
check("[A25] impasse_of 大写 BLOCKED 归一接受（strip+lower 口径，"
      "per-source）",
      ESC.impasse_of("BLOCKED", False, False) == "blocked")
check("[A26] validate：impasse 词表外拒",
      "escalation.bad_impasse_type" in str(validate(
          {"impasse_type": "totally_bogus", "action": "replan",
           "round": 0, "defect": {}, "boundary_info": {}})))
check("[A27] validate：action 词表外拒",
      "escalation.bad_action" in str(validate(
          {"impasse_type": "blocked", "action": "bogus",
           "round": 0, "defect": {}, "boundary_info": {}})))
_rnd = validate({"impasse_type": "blocked", "action": "replan",
                 "round": -1, "defect": {}, "boundary_info": {}})
_rnd += validate({"impasse_type": "blocked", "action": "replan",
                  "round": True, "defect": {}, "boundary_info": {}})
_rnd += validate({"impasse_type": "blocked", "action": "replan",
                  "round": 1.5, "defect": {}, "boundary_info": {}})
check("[A28] validate：负 round / bool round / float round 全拒"
      "（bad_round × 3）",
      str(_rnd).count("escalation.bad_round") == 3, str(_rnd))
_hexd = {"impasse_type": "blocked", "action": "replan", "round": 0,
         "defect": {}, "boundary_info": {}}
check("[A29] validate：evidence 大写 64 hex 拒、合法小写 hex 过",
      "escalation.bad_evidence_sha256" in str(validate(
          {**_hexd, "evidence_sha256": "A" * 64}))
      and validate({**_hexd, "evidence_sha256": "a" * 64}) == [],
      str(validate({**_hexd, "evidence_sha256": "A" * 64})))
_v = validate({"impasse_type": "blocked", "action": "replan", "round": 0,
               "defect": "not-a-dict", "boundary_info": 7})
check("[A30] validate：defect/boundary_info 非 dict 各记违规码",
      "escalation.defect_not_a_dict" in str(_v)
      and "escalation.boundary_info_not_a_dict" in str(_v), str(_v))
check("[A30b] validate：整体 None → bad_shape；合法实例路径全绿",
      validate(None) == ["escalation.bad_shape"]
      and validate(Escalation(impasse_type="blocked", action="replan",
                              round=2, defect={}, boundary_info={},
                              evidence_sha256="a" * 64)) == [],
      f"{validate(None)}")
check("[A31] 路由/局部修攻击：../ where 不在写集 → 不认领/不可就地修；"
      "大小写 miss 同拒",
      ESC.route_defect({"where": "../x.py"},
                       [unit("a", ["x.py"])]) == ""
      and ESC.can_repair_locally({"where": "../x.py", "category": "bug"},
                                 ["x.py"]) is False
      and ESC.can_repair_locally({"where": "SRC/A.py", "category": "bug"},
                                 ["src/a.py"]) is False)


# ════════════════ [B] microfix 攻击 ════════════════
print("\n[B] microfix —— classify 攻击 / 注入路径 / quota / 账本篡改 / bounce")
print("      [B01-B13] classify：语法坏文本与 AST 全等口径边缘")
check("[B01] .py 语法坏 old（AST parse 失败）→ 拒不崩",
      MF.classify("a.py", "def f(:\n  pass\n", "def f(:\n  pass\n")
      == ("substantive", ["semantic_change"]))
check("[B02] .py 语法坏 new 侧 → 拒不崩",
      MF.classify("a.py", "x = 1\n", "def f(:\n")[0] == "substantive")
check("[B03] 嵌套函数内注释插入 → micro（AST 全等口径边缘：注释不进 AST）",
      MF.classify("a.py",
                  "def f():\n    def g():\n        return 1\n",
                  "def f():\n    # note\n    def g():\n        # inner\n"
                  "        return 1\n") == ("micro", []))
check("[B04] 装饰器栈间注释插入 → micro",
      MF.classify("a.py", "@a\ndef f():\n    pass\n",
                  "@a\n# note\ndef f():\n    pass\n") == ("micro", []))
check("[B05] 装饰器参数改 → 拒（AST 变）",
      MF.classify("a.py", "@a(1)\ndef f():\n    pass\n",
                  "@a(2)\ndef f():\n    pass\n")
      == ("substantive", ["semantic_change"]))
check("[B06] inline 注释改（x = 1  # c1 → # c2）→ 拒（显著行含行尾注释，"
      "从严口径 per-source）",
      MF.classify("a.py", "x = 1  # c1\n", "x = 1  # c2\n")
      == ("substantive", ["semantic_change"]))
check("[B07] docstring 改 → 拒（docstring 在 AST 内）",
      MF.classify("a.py", 'def f():\n    "old"\n', 'def f():\n    "new"\n')
      == ("substantive", ["semantic_change"]))
check("[B08] 字面量形态：1_000→1000 / 1+2→3 / (1)→1 全拒（显著行文本判据"
      "从严，per-source）",
      MF.classify("a.py", "x = 1_000\n", "x = 1000\n")[0] == "substantive"
      and MF.classify("a.py", "x = 1 + 2\n", "x = 3\n")[0] == "substantive"
      and MF.classify("a.py", "x = (1)\n", "x = 1\n")[0] == "substantive")
check("[B09] 行内空白改（x=1→x = 1）拒；尾随空白改过（strip 归一）",
      MF.classify("a.py", "x=1\n", "x = 1\n")[0] == "substantive"
      and MF.classify("a.py", "x = 1   \n", "x = 1\n") == ("micro", []))
check("[B10] CRLF↔LF 混行尾：行尾变更口径过（py 注释改+行尾变 / py 纯"
      "行尾 / md 行尾）",
      MF.classify("a.py", "x = 1\r\n# note\r\n", "x = 1\n# changed\n")
      == ("micro", [])
      and MF.classify("a.py", "x = 1\n# note\n", "x = 1\r\n# note\r\n")
      == ("micro", [])
      and MF.classify("a.md", "one\r\ntwo\r\n", "one\ntwo\n") == ("micro", []))
check("[B11] js // 行注释插入拒（_sig_lines 只滤 # 口径 quirk per-source）；"
      "sh # 注释插入过",
      MF.classify("a.js", "var x = 1;\n", "var x = 1;\n// note\n")[0]
      == "substantive"
      and MF.classify("a.sh", "echo hi\n", "echo hi\n# note\n")
      == ("micro", []))
check("[B12] \\x00 二进制 old/new 两侧 → not_text",
      "not_text" in MF.classify("a.md", "ab\x00c", "abd")[1]
      and "not_text" in MF.classify("a.md", "abc", "ab\x00d")[1])
check("[B13] FORBIDDEN_PATHS：前缀（verify_commands/.git//contract/）与"
      "路径任意位置 .git 子串",
      all(MF.classify(p, "a\n", "b\n")[0] == "substantive"
          and "forbidden_path" in MF.classify(p, "a\n", "b\n")[1]
          for p in ("verify_commands", ".git/config", "contract/pin.json",
                    "src/.gitignore")))

print("      [B14-B15] file_path 注入：账本闸 vs 落盘闸")
_s5, _c5 = mk_ctx("b3neg-inject")
_old = "# header\nx = 1\n"
_new = "# other\nx = 1\n"   # 注释级变更：过语义闸才见路径闸漏网
_escapes = ["../evil.py", "/abs/evil.py", "docs/../escape.md", "..\\win.md"]
_cls = [MF.classify(p, _old, _new) for p in _escapes]
_results = [MF.apply_microfix(_c5, "m1", "u1", p, _old, _new)
            for p in _escapes]
_mf_files = MF.microfixed_files(_c5.bb)
check("[B14] 路径逃逸双层拒（D3 修复转守护）：classify 产出 path_escape 码"
      "（绝对路径/含 .. 段/反斜杠四变体）、apply 提前拒不落账、账本与"
      "microfixed_files（终审材料标记源）零逃逸路径",
      all(v[0] == "substantive" and "path_escape" in v[1] for v in _cls)
      and all(not r.get("applied")
              and "path_escape" in (r.get("violations") or [])
              for r in _results)
      and ledger_rows(_c5.bb) == [] and _mf_files == [],
      f"cls={_cls} applied={[bool(r.get('applied')) for r in _results]} "
      f"mf={_mf_files}")
check("[B15] write_fixes 落盘防线：../ /abs/sub../ 全拒、真文件写成功、"
      "盘上无逃逸文件", wf_probe())

print("      [B16-B19] quota：轮换 merge_id / 违规不烧配额 / 重放 / "
      "stale 记录")
_s10, _c10 = mk_ctx("b3neg-quota")
_applied = 0
for i in range(7):
    r = MF.apply_microfix(_c10, f"m-{i}", "u1", f"f{i}.md", "old\n", "new\n")
    if r.get("applied") and not r.get("idempotent"):
        _applied += 1
check("[B16] 轮换 merge_id 绕不过配额：7 调恰 5 落账（配额键=unit 级 "
      "bump_round 计数器，非绕过面——只重置 per-file 幂等键）",
      _applied == 5
      and MF.apply_microfix(_c10, "m-99", "u1", "f99.md", "old\n",
                            "new\n").get("violations") == ["over_quota"],
      f"applied={_applied}")


def quota_no_burn_probe() -> bool:
    """违规 apply 不烧配额探针。"""
    s, c = mk_ctx("b3neg-quota2")
    bad = MF.apply_microfix(c, "q1", "u1", "contract/pin.json", "a\n", "b\n")
    good = MF.apply_microfix(c, "q1", "u1", "ok.md", "old\n", "new\n")
    return (bad.get("applied") is False and good.get("applied") is True
            and int(s.load("b3neg-quota2").rounds.get("micro_fix", 0)) == 1)


check("[B17] 违规 apply（substantive）不烧配额：拒后同 merge_id 新文件"
      "仍可落账且计数=1", quota_no_burn_probe())
_s9, _c9 = mk_ctx("b3neg-replay")
_r1 = MF.apply_microfix(_c9, "m9", "u1", "a.md", "old\n", "new1\n")
_r2 = MF.apply_microfix(_c9, "m9", "u1", "a.md", "old\n",
                        "TOTALLY-DIFFERENT\n")
check("[B18] 同 (merge_id,file) 重放 no-op：不烧配额、账本仍一行",
      _r1.get("applied") is True and _r1.get("idempotent") is False
      and _r2.get("idempotent") is True
      and len(ledger_rows(_c9.bb)) == 1
      and int(_s9.load("b3neg-replay").rounds.get("micro_fix", 0)) == 1,
      f"r2={_r2}")
check("[B19] 同 key 不同内容重放 → 返回 stale 旧记录（after_sha 是旧内容"
      "的 sha，per-source 评估：内容仍须先过 classify，写盘后 env_recheck "
      "按交付包 sha 挡回——非闸绕过，审计漂移面）",
      _r2.get("applied") is True and _r2.get("idempotent") is True
      and _r2.get("after_sha") == _r1.get("after_sha")
      and _r2.get("after_sha") != sha("TOTALLY-DIFFERENT\n"))

print("      [B20-B22] microfixes.jsonl 篡改")
_s11, _c11 = mk_ctx("b3neg-tamper")
MF.apply_microfix(_c11, "m11", "u1", "keep.md", "old\n", "new\n")
_lp11 = _c11.bb.root / "microfixes.jsonl"
with open(_lp11, "a", encoding="utf-8") as f:
    f.write("GARBAGE-NOT-JSON\n")
    f.write('{"file":"inject.md","merge_id":"evil"}\n')
    f.write('{"file":"x.md","merge_id":"m11"')  # 截断 JSON
check("[B20] 坏行（非 JSON/截断）跳过不崩（bb._read_lines 容错纪律 "
      "per-source）",
      isinstance(MF.microfixed_files(_c11.bb), list)
      and "keep.md" in MF.microfixed_files(_c11.bb))
check("[B21] 注入的合法 JSON 行被账本吃进 microfixed_files（per-source："
      "账本读宽容，写权在控制器侧的前提）",
      "inject.md" in MF.microfixed_files(_c11.bb),
      str(MF.microfixed_files(_c11.bb)))
_r11 = MF.apply_microfix(_c11, "m11", "u1", "keep.md", "old\n", "other\n")
check("[B22] 坏账后重放仍幂等（真行幸存，坏行不掩盖幂等键）",
      _r11.get("applied") is True and _r11.get("idempotent") is True,
      str(_r11))

print("      [B23-B25] bounce：不存在 unit / ws id 兜底 / 空 write_set / "
      "终态")
_s6, _c6 = mk_ctx("b3neg-bounce")
add_ws(_s6, "b3neg-bounce", id="ws-b", part="p", unit_id="u-b",
       state="succeeded", write_set=["a.py"], worktree="")
add_ws(_s6, "b3neg-bounce", id="ws-fb", part="p", unit_id="u-fb",
       state="succeeded", write_set=["b.py"], worktree="")
add_ws(_s6, "b3neg-bounce", id="ws-can", part="p", unit_id="u-can",
       state=WorkstreamState.CANCELLED.value, write_set=["c.py"],
       worktree="")
check("[B23] bounce 不存在 unit_id → no_workstream 拒",
      MF.bounce(_c6, "no-such-unit", {"where": "a.py"})
      == {"bounced": False, "why": "no_workstream",
          "unit_id": "no-such-unit"})
_rb = MF.bounce(_c6, "ws-fb", {"where": "b.py"})   # unit_id 无值 → id 兜底
check("[B24] bounce 按 ws id 兜底归属（unit_id 缺失行）",
      _rb.get("bounced") is True and _rb.get("ws") == "ws-fb"
      and _rb.get("round") == 1, str(_rb))
_s6b, _c6b = mk_ctx("b3neg-bounce2")
add_ws(_s6b, "b3neg-bounce2", id="ws-e", part="p", unit_id="u-e",
       state="succeeded", write_set=[], worktree="")
check("[B24b] 空 write_set 拒打回（empty_write_set）",
      MF.bounce(_c6b, "u-e", {"where": "a.py"}).get("why")
      == "empty_write_set")
_can = MF.bounce(_c6, "u-can", {"where": "c.py", "category": "x",
                                "issue": "y"})
_wcan = [w for w in _s6.load_workstreams("b3neg-bounce")
         if str(w.unit_id) == "u-can"][0]
check("[B25] 终态（cancelled）不得复活（D4 修复转守护，B3-B 裁决口径："
      "succeeded 不封——[B24] 已证其为合法打回起点）：reason=terminal、"
      "state/rework 不动、无 exec-rework 信封、无 rework.bounced 事件",
      _can.get("bounced") is False and _can.get("reason") == "terminal"
      and _wcan.state == WorkstreamState.CANCELLED.value
      and int(_wcan.rework_round or 0) == 0
      and not (_c6.bb.root / "dispatches"
               / "u-can-exec-rework-1.json").exists()
      and not any(e.get("unit_id") == "u-can"
                  and e.get("event") == "rework.bounced"
                  for e in events(_s6, "b3neg-bounce")),
      f"{_can} state={_wcan.state} rework={_wcan.rework_round}")

print("      [B26-B30] microfixed_files 解析 / env_recheck / "
      "handle_failures 负向")
check("[B26] microfixed_files：空行/缺 file 键行跳过、去重排序",
      mffiles_probe())
_s7, _c7 = mk_ctx("b3neg-envre")
_mw = Path(tempfile.mkdtemp(prefix="b3neg-mw-"))
(_mw / "a.md").write_bytes("hello\n".encode("utf-8"))
_env = {"unit_id": "u7", "unit_kind": "workstream",
        "summary": summary_md(["a.md"]),
        "files": [{"path": "a.md", "sha256": sha("hello\n"),
                   "bytes": 6, "role": "doc"}],
        "artifacts": [], "evidence": [], "digest_ref": "", "tests": [],
        "notes": [], "produced_at": "", "model": ""}
_c7.bb.write_delivery(_env, base_dir=_mw)
_ef = [{"unit_id": "u7", "path": "a.md", "why": "sha256 与交付包不符"}]
check("[B27] env_recheck 负向：空列表 True；无信封 False；path 不在包 "
      "False；path 空串 False",
      MF.env_recheck(_c7, _mw, []) is True
      and MF.env_recheck(_c7, _mw,
                         [{"unit_id": "ghost", "path": "a.md",
                           "why": "x"}]) is False
      and MF.env_recheck(_c7, _mw,
                         [{"unit_id": "u7", "path": "nope.md",
                           "why": "x"}]) is False
      and MF.env_recheck(_c7, _mw,
                         [{"unit_id": "u7", "path": "",
                           "why": "x"}]) is False)
(_mw / "a.md").write_bytes("tampered\n".encode("utf-8"))
check("[B28] env_recheck：工作区 sha 不符 False；逃逸 path（../）False",
      MF.env_recheck(_c7, _mw, _ef) is False
      and MF.env_recheck(_c7, _mw,
                         [{"unit_id": "u7", "path": "../x.md",
                           "why": "x"}]) is False)
(_mw / "a.md").write_bytes("hello\n".encode("utf-8"))
check("[B28b] env_recheck：sha 相符 True（对照）",
      MF.env_recheck(_c7, _mw, _ef) is True)
_s8, _c8 = mk_ctx("b3neg-hf")
_wt_empty = Path(tempfile.mkdtemp(prefix="b3neg-wt-"))  # 原件缺失
add_ws(_s8, "b3neg-hf", id="ws-a", part="p", unit_id="u8x",
       state="succeeded", write_set=["a.md"], worktree=str(_wt_empty))
_res = MF.handle_failures(_c8, _mw, failures=[],
                          env_failures=[{"unit_id": "u8x", "path": "a.md",
                                         "why": "sha不符"}])
_w8 = _s8.load_workstreams("b3neg-hf")[0]
check("[B29] handle_failures：worktree 原件缺失 → restore_source_missing → "
      "打回（fixes=0/bounced=1，叶子 revising+rework1）",
      len(_res["fixes"]) == 0 and len(_res["bounced"]) == 1
      and _w8.state == WorkstreamState.REVISING.value
      and int(_w8.rework_round or 0) == 1,
      json.dumps(_res, ensure_ascii=False)[:160])
_res2 = MF.handle_failures(_c8, _mw, failures=[],
                           env_failures=[{"unit_id": "u8x", "path": "",
                                          "why": "x"}])
check("[B30] handle_failures：env 项 path 空串 → 跳过不计（不误伤）",
      _res2["fixes"] == [] and _res2["bounced"] == []
      and _res2["unresolved"] == [], json.dumps(_res2, ensure_ascii=False))


# ════════════════ [C] budget 攻击 ════════════════
print("\n[C] budget —— 链环/毒行/三态边界/广播/saga/挂点")
print("      [C01-C06] snapshot：链环/深度封顶/usage 毒行")
_s14 = TopicStore()
_s14.create("b3neg-cyc-a", "g", tag_for("human", submitted_by="b3neg"))
_s14.create("b3neg-cyc-b", "g", tag_for("autonomous", submitted_by="x"))
_s14.set_phase("b3neg-cyc-a", TopicPhase.RECEIVED.value,
               children=["b3neg-cyc-b"])
_s14.set_phase("b3neg-cyc-b", TopicPhase.RECEIVED.value,
               children=["b3neg-cyc-a"])
_snap = BUD.snapshot(_s14, "b3neg-cyc-a")
check("[C01] children 环 A→B→A：units=2 不死循环",
      _snap["units"] == 2 and set(_snap["per_topic"]) ==
      {"b3neg-cyc-a", "b3neg-cyc-b"}, str(_snap["units"]))
_s6d = TopicStore()
_s6d.create("b3neg-deep-0", "g", tag_for("human", submitted_by="b3neg"))
for i in range(1, 12):
    _s6d.create(f"b3neg-deep-{i}", "g",
                tag_for("autonomous", submitted_by="x"))
    _s6d.set_phase(f"b3neg-deep-{i}", TopicPhase.RECEIVED.value,
                   parent=f"b3neg-deep-{i - 1}", depth=i)
    _s6d.set_phase(f"b3neg-deep-{i - 1}", TopicPhase.RECEIVED.value,
                   children=[f"b3neg-deep-{i}"])
check("[C02] 12 级链 → units=9（_walk depth>8 封顶 per-source，不死循环）",
      BUD.snapshot(_s6d, "b3neg-deep-0")["units"] == 9)
_s7x = TopicStore()
_s7x.create("b3neg-usage", "g", tag_for("human", submitted_by="b3neg"))
put_usage(_s7x, "b3neg-usage", "u1", calls=100, tin=500, tout=50)
_udir = _s7x.dir("b3neg-usage") / "blackboard" / "usage"
with open(_udir / "u2.jsonl", "a", encoding="utf-8") as f:
    f.write("not-json\n")
_sn = BUD.snapshot(_s7x, "b3neg-usage")
check("[C03] 坏 JSON 行 → bad_rows=1 留证不崩（totals 不受染）",
      _sn["per_topic"]["b3neg-usage"]["bad_rows"] == 1
      and _sn["calls"] == 100, str(_sn["per_topic"]))
with open(_udir / "u3.jsonl", "a", encoding="utf-8") as f:
    f.write('{"calls": NaN, "tokens_in": NaN, "tokens_out": 0}\n')
_sn2 = BUD.snapshot(_s7x, "b3neg-usage")
check("[C04] NaN 字面量行 → 按 _num 契约 0 计（不崩、不计坏行，per-source）",
      _sn2["calls"] == 100
      and _sn2["per_topic"]["b3neg-usage"]["bad_rows"] == 1,
      str(_sn2["per_topic"]))
with open(_udir / "u4.jsonl", "a", encoding="utf-8") as f:
    f.write('{"calls": Infinity, "tokens_in": Infinity, "tokens_out": 0}\n')
try:
    put_usage(_s7x, "b3neg-usage", "u5", tin=float("inf"),
              calls=float("inf"))
except Exception:  # noqa: BLE001  # noqa: 写入侧若未来校验也不影响聚合守护
    pass
_d2_snap = None
try:
    _d2_snap = BUD.snapshot(_s7x, "b3neg-usage")
except Exception as e:  # noqa: BLE001  # noqa: 崩=回归
    check("[C05] 浮点毒行（Infinity/inf/NaN）→ 按 0 计不炸整树聚合"
          "（D2 修复转守护）", False,
          f"snapshot 回归崩：{type(e).__name__}: {e}")
else:
    check("[C05] 浮点毒行（Infinity/inf/NaN）→ 按 0 计不炸整树聚合"
          "（D2 修复转守护）：账面不毒化、不计坏行",
          _d2_snap is not None
          and _d2_snap["calls"] == 100 and _d2_snap["tokens_in"] == 500
          and _d2_snap["tokens_out"] == 50
          and _d2_snap["per_topic"]["b3neg-usage"]["bad_rows"] == 1,
          str(_d2_snap["per_topic"]) if _d2_snap else "")
# D5：独立干净账本验负数行
_s5n = TopicStore()
_s5n.create("b3neg-neg", "g", tag_for("human", submitted_by="b3neg"))
put_usage(_s5n, "b3neg-neg", "u1", calls=100, tin=500, tout=50)
put_usage(_s5n, "b3neg-neg", "u1", calls=-90, tin=-450, tout=-45)
_s5n_snap = BUD.snapshot(_s5n, "b3neg-neg")
check("[C06] 负数 usage 行 → 按坏值 0 计：不冲抵账面、不计坏行"
      "（D5 修复转守护：预算账不许负，自报负行压不动预算）",
      _s5n_snap["calls"] == 100 and _s5n_snap["tokens_in"] == 500
      and _s5n_snap["tokens_out"] == 50
      and _s5n_snap["per_topic"]["b3neg-neg"]["bad_rows"] == 0,
      str(_s5n_snap["per_topic"]))

print("      [C07-C09] classify：cap=0 / 负 cap / NaN")
check("[C07] cap=0（未配）跳维度：大用量也 ok",
      BUD.classify({"calls": 999999, "tokens": 999999999,
                    "active_h": 9999.0},
                   {"topic_max_calls": 0, "topic_max_tokens": 0,
                    "topic_max_active_wall_h": 0.0}) == "ok")
check("[C08] 负 cap 同按未配跳（_num 取整后 <=0 不判，per-source）",
      BUD.classify({"calls": 999999, "tokens": 0, "active_h": 0.0},
                   {"topic_max_calls": -100, "topic_max_tokens": 0,
                    "topic_max_active_wall_h": 0}) == "ok")
check("[C09] NaN active_h → ok（NaN 比较恒 False 的 fail-open 面，"
      "per-source 钉死防漂移）",
      BUD.classify({"calls": 0, "tokens": 0, "active_h": float("nan")},
                   {"topic_max_calls": 0, "topic_max_tokens": 0,
                    "topic_max_active_wall_h": 50}) == "ok")

print("      [C10-C13] tick：suspended sticky + 72h 边界（FakeClock）")
with home_ctx() as _h:
    _home, _fc, _st = _h
    inject_caps()
    mk_tree(_st, "b3neg-tick", "b3neg-tick-child")
    _st.save_workstreams(
        "b3neg-tick", [Workstream(id="b3neg-leaf", part="叶子", goal="g")])
    put_usage(_st, "b3neg-tick", "u1", calls=99)   # 硬超 calls cap=10
    _ctx = default_context("b3neg-tick")
    _r1 = BUD.tick(_ctx)
    _t1 = _st.load("b3neg-tick")
    _ts1 = float(_t1.suspend_ts or 0.0)
    check("[C10] 硬超 → suspended：容器 CAS→paused + suspend_ts 首戳 + "
          "叶子 ws control_state=paused + 事件一次",
          _r1.get("state") == "suspended"
          and _t1.phase == TopicPhase.PAUSED.value
          and _ts1 > 0
          and _st.load_workstreams(
              "b3neg-tick")[0].control_state == "paused"
          and len(named(events(_st, "b3neg-tick"),
                        "budget.suspended")) == 1,
          f"{_r1} phase={_t1.phase} ts={_ts1}")
    _r2 = BUD.tick(_ctx)
    _ts2 = float(_st.load("b3neg-tick").suspend_ts or 0.0)
    check("[C11] sticky：重复 tick 不重置 suspend_ts（首戳唯一，72h 计时"
          "起点不拨回）",
          _r2.get("state") == "suspended" and _ts1 == _ts2 and _ts1 > 0,
          f"ts1={_ts1} ts2={_ts2} r2={_r2}")
    _fc.advance(72 * 3600)   # 恰好 72h
    _r3 = BUD.tick(_ctx)
    check("[C12] 恰 72h：不隔离（> 严格边界），仍 suspended/paused",
          _r3.get("state") == "suspended"
          and _st.load("b3neg-tick").phase == TopicPhase.PAUSED.value
          and len(named(events(_st, "b3neg-tick"),
                        "budget.quarantined")) == 0,
          f"{_r3}")
    _fc.advance(1)           # 72h + 1s
    _r4 = BUD.tick(_ctx)
    _t4 = _st.load("b3neg-tick")
    check("[C13] 72h+1s → quarantined：outcome=partial、degraded+=budget、"
          "事件 budget.quarantined",
          _r4.get("state") == "quarantined"
          and _t4.phase == TopicPhase.QUARANTINED.value
          and _t4.terminal_outcome == "partial"
          and "budget" in list(_t4.degraded or [])
          and len(named(events(_st, "b3neg-tick"),
                        "budget.quarantined")) == 1,
          f"{_r4} outcome={_t4.terminal_outcome} degraded={_t4.degraded}")

print("      [C14-C15] _pause_children：终态跳过 / paused 子树短路")
_s13b = TopicStore()
_s13b.create("b3neg-pc-root", "g", tag_for("human", submitted_by="b3neg"))
_s13b.create("b3neg-pc-closed", "g", tag_for("autonomous", submitted_by="x"))
_s13b.create("b3neg-pc-active", "g", tag_for("autonomous", submitted_by="x"))
_s13b.set_phase("b3neg-pc-closed", TopicPhase.CLOSED.value,
                parent="b3neg-pc-root", depth=1)
_s13b.set_phase("b3neg-pc-active", TopicPhase.RECEIVED.value,
                parent="b3neg-pc-root", depth=1)
_s13b.set_phase("b3neg-pc-root", TopicPhase.PAUSED.value,
                children=["b3neg-pc-closed", "b3neg-pc-active"])
_n1 = BUD._pause_children(_s13b, "b3neg-pc-root", CLOCK.now())
_n2 = BUD._pause_children(_s13b, "b3neg-pc-root", CLOCK.now())
check("[C14] 终态子容器跳过（closed 不动）、活跃兄弟停、幂等重复调用"
      "零增量",
      _s13b.load("b3neg-pc-closed").phase == TopicPhase.CLOSED.value
      and _s13b.load("b3neg-pc-active").phase == TopicPhase.PAUSED.value
      and _n1 == 1 and _n2 == 0, f"n1={_n1} n2={_n2}")
_s13 = TopicStore()
_s13.create("b3neg-sc-root", "g", tag_for("human", submitted_by="b3neg"))
_s13.create("b3neg-sc-mid", "g", tag_for("autonomous", submitted_by="x"))
_s13.create("b3neg-sc-leaf", "g", tag_for("autonomous", submitted_by="x"))
_s13.set_phase("b3neg-sc-mid", TopicPhase.PAUSED.value,
               parent="b3neg-sc-root", depth=1, paused_by="flow:budget")
_s13.set_phase("b3neg-sc-leaf", TopicPhase.RECEIVED.value,
               parent="b3neg-sc-mid", depth=2)
_s13.set_phase("b3neg-sc-root", TopicPhase.PAUSED.value,
               children=["b3neg-sc-mid"])
_d6_n = BUD._pause_children(_s13, "b3neg-sc-root", CLOCK.now())
_leaf_phase = _s13.load("b3neg-sc-leaf").phase
check("[C15] paused 子容器的活跃孙容器仍被广播（D6 修复转守护：已停不重复"
      "CAS 但不剪枝，parent 链补集可达 leaf；leaf 经 mid 的 parent 链收集）",
      _leaf_phase == TopicPhase.PAUSED.value and _d6_n == 1,
      f"n={_d6_n} leaf.phase={_leaf_phase}")

print("      [C16-C20] compensate_merge：saga 攻击（真 git fixture）")
_base = Path(tempfile.mkdtemp(prefix="b3neg-git-"))
_repo1 = _git_repo(_base, "r1")
_commit(_repo1, "base (b3neg-m1 前置)", "one\ntwo\nthree\n")
_commit(_repo1, "merge: b3neg-m1 apply u1", "one\ntwo-MERGED\nthree\n")
_rc1 = BUD.compensate_merge(_repo1, "b3neg-m1")
_led1 = _repo1 / ".git" / "compensations.json"
check("[C16] revert 成功 compensated=True + 账本 done 行（真 git）",
      _rc1.get("compensated") is True
      and json.loads(_led1.read_text())["compensations"][0]["status"]
      == "done", f"{_rc1}")
_rc2 = BUD.compensate_merge(_repo1, "b3neg-m1")
check("[C17] 重复补偿键 → 二次 already=True（幂等账本，不二次 revert）",
      _rc2.get("compensated") is False and _rc2.get("already") is True
      and len(json.loads(_led1.read_text())["compensations"]) == 1,
      f"{_rc2}")
_rc3 = BUD.compensate_merge(_repo1, "no-such@rev99")
check("[C18] 不存在 merge_id → found=False 且不落账（账本仍恰 1 行）",
      _rc3.get("compensated") is False and _rc3.get("found") is False
      and len(json.loads(_led1.read_text())["compensations"]) == 1,
      f"{_rc3}")
_repo2 = _git_repo(_base, "r2")
_commit(_repo2, "merge C (b3neg-m2)", "one\n")
_commit(_repo2, "edit same line later", "one-changed\n")
(_repo2 / "f.txt").write_text("third-state\n", encoding="utf-8")
_g(_repo2, "add", "-A")
_g(_repo2, "commit", "-qm", "third state")
_rcc = BUD.compensate_merge(_repo2, "b3neg-m2")
_rcc2 = BUD.compensate_merge(_repo2, "b3neg-m2")
check("[C19] 冲突仓：conflict=True + files 留证；二次 already+conflict "
      "不硬来（账本恰一行）",
      _rcc.get("compensated") is False and _rcc.get("conflict") is True
      and isinstance(_rcc.get("files"), list) and _rcc.get("files")
      and _rcc2.get("already") is True and _rcc2.get("conflict") is True
      and len(json.loads((_repo2 / ".git" / "compensations.json")
                         .read_text())["compensations"]) == 1,
      f"{_rcc} / {_rcc2}")
_repo3 = _git_repo(_base, "r3")
_commit(_repo3, "feat: real merge AB", "one\n")
_commit(_repo3, "hotfix: unrelated tail commit", "two\n")
_head_before = _head(_repo3)
_rcd = BUD.compensate_merge(_repo3, "")
_rcd2 = BUD.compensate_merge(_repo3, "   ")
_rcd3 = BUD.compensate_merge(_repo3, 123)
_head_after = _head(_repo3)
check("[C19b] 空/纯空白/非 str merge_id → bad_merge_id 显式拒不动作"
      "（D7 修复转守护）：不查账不落账不 revert，HEAD 不动、无补偿账本",
      _rcd.get("reason") == "bad_merge_id"
      and _rcd.get("compensated") is False
      and _rcd2.get("reason") == "bad_merge_id"
      and _rcd3.get("reason") == "bad_merge_id"
      and _head_before == _head_after
      and not (_repo3 / ".git" / "compensations.json").exists(),
      f"{_rcd} / {_rcd2} / {_rcd3} HEAD 不动={_head_before == _head_after}")
_repo4 = _git_repo(_base, "r4")
_commit(_repo4, "base (b3neg-m4 前置)", "one\n")
_commit(_repo4, "merge: b3neg-m4 apply u4", "two\n")
BUD.compensate_merge(_repo4, "b3neg-m4")
(_repo4 / ".git" / "compensations.json").write_text(
    "CORRUPT-NOT-JSON\n", encoding="utf-8")
_hb = _head(_repo4)
_rc4 = BUD.compensate_merge(_repo4, "b3neg-m4")
_ha = _head(_repo4)
_led4 = json.loads((_repo4 / ".git" / "compensations.json")
                   .read_text(encoding="utf-8"))
check("[C20] 补偿账本坏 JSON → 幂等失效（无 already）：二次 revert 重试"
      "发生，grep -1 命中最新的 Revert 留痕 commit → 把补偿本身回滚（合并"
      "回来，HEAD 移动）；账本自愈回有效 JSON 带 done 行（per-source："
      "补偿账本是控制器自有状态文件，坏账=重试面，登记不判缺陷）",
      _rc4.get("already") is None and _rc4.get("compensated") is True
      and _hb != _ha
      and _led4["compensations"][-1].get("status") == "done",
      f"{_rc4} HEAD 移动={_hb != _ha}")

print("      [C21-C22] step 头挂点：tick_error fail-closed+ "
      "quarantined 恒拦")
with home_ctx() as _h:
    _home, _fc, _st = _h
    from agent_stack.flow import unit_runner as UR
    inject_caps()
    _st.create("b3neg-hook", "g", tag_for("human", submitted_by="b3neg"))
    _st.set_phase("b3neg-hook", TopicPhase.RESEARCH_DISPATCHING.value)
    _orig_tick = BUD.tick
    _orig_handler = UR.CONTAINER_HANDLERS.get(
        TopicPhase.RESEARCH_DISPATCHING.value)

    def _boom(_ctx):
        raise RuntimeError("账本炸了")

    BUD.tick = _boom
    UR.CONTAINER_HANDLERS[TopicPhase.RESEARCH_DISPATCHING.value] = (
        lambda ctx: (UR.FlowAction.ADVANCE.value, "stub-handler"))
    try:
        _act, _why = UR.step("b3neg-hook")
    finally:
        BUD.tick = _orig_tick
        if _orig_handler is not None:
            UR.CONTAINER_HANDLERS[TopicPhase.RESEARCH_DISPATCHING.value] = \
                _orig_handler
        else:
            UR.CONTAINER_HANDLERS.pop(
                TopicPhase.RESEARCH_DISPATCHING.value, None)
    _evs = [e.get("event") for e in events(_st, "b3neg-hook")]
    check("[C21] tick 抛异常 → 单元停止推进 + budget.tick_error 留痕",
          _act == UR.FlowAction.STAY.value and _why.startswith("budget:error")
          and "budget.tick_error" in _evs,
          f"{_act}/{_why} ev={_evs}")
    BUD.tick = lambda ctx: {"state": "quarantined"}
    UR.CONTAINER_HANDLERS[TopicPhase.RESEARCH_DISPATCHING.value] = (
        lambda ctx: (UR.FlowAction.ADVANCE.value, "stub2"))
    try:
        _act2, _why2 = UR.step("b3neg-hook")
    finally:
        BUD.tick = _orig_tick
        UR.CONTAINER_HANDLERS.pop(TopicPhase.RESEARCH_DISPATCHING.value,
                                  None)
    check("[C22] quarantined 恒 STAY（非闸相位也拦，handler 不跑）",
          _act2 == UR.FlowAction.STAY.value
          and _why2 == "budget:quarantined", f"{_act2}/{_why2}")


# ════════════════ 汇总 ════════════════
print()
print(f"通过 {_ok} 项断言，失败 {len(_bad)}，在册缺陷 {len(_defects)} 项。")
if _defects:
    print("[DEFECT] 清单（xfail 语义：不红全局，显式列出待上游修复）：")
    for name in _defects:
        print(f"  ⚠ {name}")
if _bad:
    print("失败项：")
    for name in _bad:
        print(f"  - {name}")
sys.exit(1 if _bad else 0)
