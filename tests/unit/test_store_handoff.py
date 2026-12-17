#!/usr/bin/env python3
"""交接包存储层（`store/handoff.py`）测试。

`agents/handoff.py`（**造**包）依赖模型与会话，它的行为由
`tests/test-handoff.py` 覆盖；这个文件只钉「落盘与读回」：
文件名、seq 编号、原子替换、`.md` 伴生文件、坏文件读回、以及
**task_id 前缀撞名**。

撞名为什么值得单独测：文件名是 `<safe_task_id>-<seq:02d>.json`，
读回靠 `glob("<safe>-*.json")`。于是 `alpha-p1` 会看见
`alpha-p1-extra-07.json` —— `next_seq` 多算，`load` 直接返回**别人的**
交接包，而且没有任何一处会报错。这种 id 只在真实命名里出现
（`flow/workstream.py` 用 `f"{topic}-{ws.id}"`，`flow/assembly.py` 用
`f"{topic}-assembly"`），所以只有测试能钉住它。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.contracts import HandoffPackage              # noqa: E402
from agent_stack.store import handoff as HF                   # noqa: E402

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


def pkg(task_id: str, seq: int = 1, **kw) -> HandoffPackage:
    """一个**段齐全**的交接包（少一段 validate 就红，测不出存储层行为）。"""
    base = dict(
        task_id=task_id, seq=seq, role="executor", topic="demo",
        workstream="w1", created_at="2026-11-04T00:00:00Z", reason="context",
        goal=f"{task_id} 要做成什么",
        constraints=[f"只能改：{task_id}.md"],
        done=["写了 1 版"], pending=["补验证"],
        key_files=[{"path": f"{task_id}.md", "sha256": "a" * 8, "bytes": 12}],
        verify_commands=[{"cmd": f"test -s {task_id}.md", "rc": 0,
                          "note": "上次实际返回"}],
        decisions=[{"choice": "用 md", "reason": "够用"}],
        failed_attempts=[{"what": "改脚本", "why": "越界"}],
        external_deps=["hermes 在线"],
        next_step=f"重跑 {task_id} 的验证命令",
        forbidden=["不许改 .git"],
        evidence=["rc=0"],
        tokens_used=1000, window=131072,
    )
    base.update(kw)
    return HandoffPackage(**base)


TMP = Path(tempfile.mkdtemp(prefix="stack-handoff-"))
BASE = TMP / "handoffs"
BASE.mkdir(parents=True, exist_ok=True)

try:
    # ══════════════════════════════════════════════════════════
    print("\n[R] root()：目录能被环境变量指走（测试注入用）")
    saved = {k: os.environ.get(k) for k in
             ("AGENT_STACK_HANDOFF_DIR", "AGENT_STACK_HOME")}
    try:
        os.environ["AGENT_STACK_HANDOFF_DIR"] = str(BASE)
        check("AGENT_STACK_HANDOFF_DIR 优先", HF.root() == BASE, str(HF.root()))
        os.environ.pop("AGENT_STACK_HANDOFF_DIR")
        os.environ["AGENT_STACK_HOME"] = str(TMP)
        check("回落到 <HOME>/life/handoffs",
              HF.root() == TMP / "life" / "handoffs", str(HF.root()))
        os.environ.pop("AGENT_STACK_HOME")
        check("两者都没设时落在真实家目录下",
              HF.root() == Path.home() / "life" / "handoffs", str(HF.root()))
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # ══════════════════════════════════════════════════════════
    print("\n[S] save：命名、伴生 .md、原子替换")
    p = HF.save(pkg("t1", 1), base=BASE)
    check("返回落盘路径", p == BASE / "t1-01.json", str(p))
    check("seq=7 补零成 07", HF.save(pkg("t7", 7), base=BASE).name == "t7-07.json")
    check("seq=12 不写成 012",
          HF.save(pkg("t12", 12), base=BASE).name == "t12-12.json")
    check("同时写一份可读 .md", (BASE / "t1-01.md").exists())
    md = (BASE / "t1-01.md").read_text(encoding="utf-8")
    check(".md 就是 render 的产物（人排查不用解析 JSON）",
          "# 交接包 · t1 #1" in md and "## 下一步（第一个动作）" in md
          and "## 禁止事项" in md, md[:120])
    check("目录里没有残留 .tmp（先写 tmp 再 os.replace）",
          list(BASE.glob("*.tmp")) == [], str([x.name for x in BASE.iterdir()]))
    body = json.loads(p.read_text(encoding="utf-8"))
    check("JSON 是完整契约（键名即字段名，指纹没丢）",
          body.get("task_id") == "t1" and body.get("seq") == 1
          and body["key_files"][0]["sha256"] == "a" * 8, str(body)[:160])
    deep = TMP / "brand-new" / "nested"
    check("目录不存在时 save 自建并落盘", HF.save(pkg("t9", 1), base=deep).exists())

    # ══════════════════════════════════════════════════════════
    print("\n[L] load：读回、取最新、坏文件不崩")
    got = HF.load("t1", base=BASE)
    check("读回来的内容与原包等价", got == pkg("t1", 1),
          (str(got) if got else "None")[:200])
    check("嵌套段类型没被打平",
          got is not None and isinstance(got.constraints, list)
          and isinstance(got.key_files[0], dict), str(got)[:120])
    check("指定 seq 精确命中", HF.load("t1", seq=1, base=BASE).seq == 1)
    check("指定一个不存在的 seq → None（不许兜到别的 seq）",
          HF.load("t1", seq=5, base=BASE) is None)

    for s in (1, 2, 3):
        HF.save(pkg("t2", s), base=BASE)
    check("seq=0 表示「取最新的一份」", HF.load("t2", base=BASE).seq == 3)
    check("历史不被覆盖（交接链要能往回看）",
          all((BASE / f"t2-0{s}.json").exists() for s in (1, 2, 3)))
    check("补零让字典序等于数值序",
          sorted(x.name for x in (BASE).glob("t2-*.json"))[-1] == "t2-03.json")

    check("不存在的 task → None 而不是抛", HF.load("ghost", base=BASE) is None)
    (BASE / "broken-01.json").write_text("{ 半个 JSON", encoding="utf-8")
    check("损坏的包 → None 而不是抛（调用方据此回「没有交接包」）",
          HF.load("broken", base=BASE) is None)
    (BASE / "wrongtype-01.json").write_text("[1, 2, 3]", encoding="utf-8")
    check("内容不是 dict 时同样返回 None", HF.load("wrongtype", base=BASE) is None)

    # ══════════════════════════════════════════════════════════
    print("\n[N] next_seq：第一次是 1，之后接续")
    check("目录不存在 → 1", HF.next_seq("x", base=TMP / "nope") == 1)
    check("目录在但没包 → 1", HF.next_seq("fresh", base=BASE) == 1)
    check("t2 已有 03 → 下一个是 4", HF.next_seq("t2", base=BASE) == 4)
    check("t1 只有 01 → 下一个是 2", HF.next_seq("t1", base=BASE) == 2)
    check("next_seq 是只读的（不占号）",
          HF.next_seq("t2", base=BASE) == HF.next_seq("t2", base=BASE))

    # ══════════════════════════════════════════════════════════
    print("\n[C] 前缀撞名：alpha-p1 不该看见 alpha-p1-extra 的包")
    HF.save(pkg("alpha-p1", 1), base=BASE)
    HF.save(pkg("alpha-p1", 2), base=BASE)
    HF.save(pkg("alpha-p1-extra", 7), base=BASE)
    ns = HF.next_seq("alpha-p1", base=BASE)
    check("next_seq 只数自己的包", ns == 3,
          f"实得 {ns}（把 alpha-p1-extra-07 算进来了 → 新包从 08 起，"
          f"而 load 拿到的还是别人的）")
    newest = HF.load("alpha-p1", base=BASE)
    check("load 取回自己的最新包，不是别人的",
          newest is not None and newest.task_id == "alpha-p1" and newest.seq == 2,
          f"{getattr(newest, 'task_id', None)}#{getattr(newest, 'seq', None)}")
    check("长 id 自己也能取回", HF.load("alpha-p1-extra", base=BASE).seq == 7)
    HF.save(pkg("t", 1), base=BASE)
    HF.save(pkg("t-1", 9), base=BASE)
    check("短 id 不被「带数字后缀」的长 id 干扰",
          HF.next_seq("t", base=BASE) == 2
          and HF.load("t", base=BASE).task_id == "t",
          f"next_seq={HF.next_seq('t', base=BASE)}")
    # seq 按**整数**排：字典序在 99→100 处会把 "big-100.json" 排到
    # "big-99.json" 前面，于是"取最新"取到的是倒数第二份。
    HF.save(pkg("big", 99), base=BASE)
    HF.save(pkg("big", 100), base=BASE)
    check("seq 按数值取最新（不是字典序）",
          HF.load("big", base=BASE).seq == 100 and HF.next_seq("big", base=BASE) == 101,
          f"load={HF.load('big', base=BASE).seq} next={HF.next_seq('big', base=BASE)}")

    # ══════════════════════════════════════════════════════════
    print("\n[Z] task_id 进文件名必须过掉路径分隔符")
    check("_safe_task 吃掉 / 与 ..",
          HF._safe_task("../x") == ".._x" and HF._safe_task("a/b") == "a_b",
          f"{HF._safe_task('../x')!r} {HF._safe_task('a/b')!r}")
    evil = "../../escape/me"
    ep = HF.save(pkg(evil, 1), base=BASE)
    check("落点仍在交接目录内（没有 ../ 逃逸）",
          ep.resolve().parent == BASE.resolve(), str(ep))
    check("转义前的 id 仍能原样读回",
          HF.load(evil, base=BASE).task_id == evil)
    check("文件名里没有分隔符（点无害：后面必接 -NN.json）",
          "/" not in ep.name and ep.name.endswith("-01.json"), ep.name)
    check("只有点的 id 也关在目录里",
          HF.save(pkg("..", 1), base=BASE).resolve().parent == BASE.resolve())
    check("空 task_id 归到 unknown 而不是崩",
          HF.save(pkg("", 1), base=BASE).name.startswith("unknown-01"))

    # ══════════════════════════════════════════════════════════
    print("\n[A] 契约不漂移：save 写 to_dict，load 走 from_dict")
    one = pkg("rt", 1, pending=[], done=[])
    check("空 pending+done 会被 validate 抓到（判内容不是存储层的事）",
          "pending|done" in one.validate(), str(one.validate()))
    HF.save(one, base=BASE)
    back = HF.load("rt", base=BASE)
    check("空 list 段读回仍是 list（没变成 None）",
          isinstance(back.pending, list) and isinstance(back.done, list))
    check("预算字段读回是 int",
          back.tokens_used == 1000 and back.window == 131072)
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
