#!/usr/bin/env python3
"""吞异常闸门与逐字重复闸的判定语义——正反两个方向都要测。

为什么单独测闸门本身：2026-11-04 那次 lint 常年"通过"，实际放过了
116 处统一贴着"防御性清理：失败可忽略"的静默失败。旧实现只查
"标记在不在"，于是**给闸门喂一句套话就等于喂了理由**。这个缺陷不会让
任何业务测试变红——它只让闸门自己变绿。所以闸门必须自带负向测试：
每一类"看起来像理由但其实不是"的写法，都要有一条用例证明它会被拦住。
2026-11-15 加 dup-logic（逐字重复函数）后同样照此办理：真重复必须拦，
形状相同但语义不同的绝不误伤。
"""
from __future__ import annotations

import ast
import sys
import tempfile
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "scripts"))

import lint as L  # noqa: E402

P = F = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global P, F
    if cond:
        P += 1
        print(f"  ✓ {name}")
    else:
        F += 1
        FAILED.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


def kinds(src: str) -> list[str]:
    """把一段源码写成临时文件跑 check_swallowed，返回命中类型列表。"""
    with tempfile.TemporaryDirectory() as td:
        f = Path(td) / "x.py"
        f.write_text(src, encoding="utf-8")
        return [p["kind"] for p in L.check_swallowed(f)]


# ── 1. 真处理掉异常的，一律不算问题 ──────────────────────────
check("except 体里有 log() → 放行", not kinds(
    "try:\n    a()\nexcept Exception:\n    log('失败')\n"))
check("except 体里有 print() → 放行", not kinds(
    "try:\n    a()\nexcept OSError:\n    print('x')\n"))
check("except 体做实事（回退变量/调函数）→ 不在管辖范围", not kinds(
    "try:\n    a()\nexcept ValueError:\n    return fallback\n"
    "try:\n    b()\nexcept ValueError:\n    c = compute_default()\n"))
check("诚实的理由 → 放行", not kinds(
    "try:\n    a()\n"
    "except OSError:  # noqa: swallow（缓存读不到就走远程，只慢一次）\n    pass\n"))

# ── 2. 每一类"假理由"都必须拦住 ────────────────────────────
got = kinds("try:\n    a()\nexcept Exception:\n    pass\n")
check("完全没有标记 → swallowed", got == ["swallowed"], str(got))

got = kinds("try:\n    a()\nexcept Exception:  # noqa: swallow\n    pass\n")
check("贴了标记但没写理由 → swallow_no_reason", got == ["swallow_no_reason"],
      str(got))

got = kinds("try:\n    a()\nexcept Exception:  # noqa: swallow（失败可忽略）\n    pass\n")
check("套话（在黑名单里）→ swallow_generic", got == ["swallow_generic"], str(got))

got = kinds("try:\n    a()\n"
            "except Exception:  # noqa: swallow（防御性清理：失败可忽略）\n    pass\n")
check("当年放过 116 处的那句原话 → 仍判 swallow_generic",
      got == ["swallow_generic"], str(got))

got = kinds("try:\n    a()\nexcept Exception:  # noqa: swallow（已关）\n    pass\n")
check("短到说不清的话 → swallow_thin", got == ["swallow_thin"], str(got))

got = kinds("try:\n    a()\nexcept Exception:  # noqa: swallow（同上）\n    pass\n")
check("指向邻行的\"同上\" → swallow_pointer", got == ["swallow_pointer"], str(got))

got = kinds("try:\n    a()\nexcept Exception:  # noqa: swallow（同上（内核没有该节点））\n    pass\n")
check("\"同上\"后面补了半句也照样判 pointer", got == ["swallow_pointer"], str(got))

# ── 3. 橡皮图章：同一句话贴多处 ────────────────────────────
HONEST = "这一处丢的是它自己的东西，换掉就不成立了"
ONE = ('try:\n    a()\nexcept Exception:  # noqa: swallow（%s）\n    pass\n' % HONEST)
with tempfile.TemporaryDirectory() as td:
    files = []
    for i in range(5):
        f = Path(td) / f"f{i}.py"
        f.write_text(ONE, encoding="utf-8")
        files.append(f)
    probs = L.check_reason_reuse(files)
    check("同一句理由出现在 5 处 → swallow_blanket",
          [p["kind"] for p in probs] == ["swallow_blanket"], str(probs))

    # 阈值内不报：两三处确实是同一样东西时，复用是诚实的
    few = []
    for i in range(3):
        f = Path(td) / f"g{i}.py"
        f.write_text(ONE, encoding="utf-8")
        few.append(f)
    check("同一句理由只出现 3 处 → 不报（阈值内）",
          L.check_reason_reuse(few) == [])

    # 各自不同的理由永不触发复用闸门
    uniq = []
    for i in range(6):
        f = Path(td) / f"h{i}.py"
        f.write_text(('try:\n    a()\nexcept Exception:  # noqa: swallow'
                      '（第 %d 处丢的是第 %d 样东西）\n    pass\n' % (i, i)),
                     encoding="utf-8")
        uniq.append(f)
    check("六处理由各不相同 → 不报复用", L.check_reason_reuse(uniq) == [])

    # 没写理由的站点不该被算进"复用"（它已经由 check_swallowed 报过了）
    bad = []
    for i in range(6):
        f = Path(td) / f"k{i}.py"
        f.write_text("try:\n    a()\nexcept Exception:\n    pass\n", encoding="utf-8")
        bad.append(f)
    check("完全没标记的站点不参与复用统计（避免一条消息盖住真问题）",
          L.check_reason_reuse(bad) == [])

# ── 4. 括号解析不吃空格/半角 ───────────────────────────────
got = kinds("try:\n    a()\nexcept Exception:  # noqa: swallow(半角括号也说清了丢弃内容)\n    pass\n")
check("半角括号的理由也认，且够长就放行", got == [], str(got))
got = kinds("try:\n    a()\nexcept Exception:  # noqa: BLE001  # noqa: swallow（多重标记后仍要读理由）\n    pass\n")
check("行内还有别的 noqa 时仍能找到理由", got == [], str(got))

# ── 5. 逐字重复闸（dup-logic，2026-11-15 加）────────────────
# 正反两个方向：真重复必须拦，"形状相同但语义不同"绝不误伤。
def _dup_worker(tag: str) -> str:
    # 一段 ≥40 节点的真实逻辑（两份逐字相同 → 归一化指纹一致）。
    # tag 只进函数名、不进 body：名字不是 body 指纹的一部分（这正是
    # "换名不换体仍是重复"的口径），body 里的任何差异都会让两份"不同"。
    return f'''
def worker_{tag}(items, cfg):
    total = 0
    for it in items:
        if it.get("kind") == cfg["kind"]:
            total += it["weight"] * cfg["factor"]
        elif it.get("kind") == "skip":
            continue
        else:
            total += 1
    if total > cfg["cap"]:
        total = cfg["cap"]
    for extra in cfg.get("extras", []):
        total += extra
    if not items:
        total = -1
    return {{"total": total, "kind": cfg["kind"], "cap": cfg["cap"],
            "n": len(items), "note": "batch worker"}}
'''


def _dup_collector(tag: str) -> str:
    # 第二段互不相同的 ≥40 节点逻辑：测"两组重复"时用。
    return f'''
def collector_{tag}(rows, spec):
    seen_names = set()
    kept = []
    for row in rows:
        name = row.get("name", "")
        if name in seen_names:
            continue
        if row.get("state") == spec["wanted"]:
            seen_names.add(name)
            kept.append({{"name": name, "rank": row.get("rank", 0),
                         "src": spec["tag"]}})
    if len(kept) > spec["limit"]:
        kept = kept[:spec["limit"]]
    if spec.get("sort"):
        kept = sorted(kept, key=lambda k: k["rank"])
    return {{"kept": kept, "scanned": len(rows), "wanted": spec["wanted"]}}
'''


def _biggest_fn(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    fns = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]
    return max(fns, key=lambda n: sum(1 for _ in ast.walk(n)))


with tempfile.TemporaryDirectory() as td:
    fa = Path(td) / "a.py"
    fb = Path(td) / "b.py"
    fa.write_text(_dup_worker("a"), encoding="utf-8")
    fb.write_text(_dup_worker("b"), encoding="utf-8")

    check("测试夹具自身 ≥ DUP_MIN_NODES（闸门口径没被夹具骗过）",
          sum(1 for _ in ast.walk(_biggest_fn(fa))) >= L.DUP_MIN_NODES)

    # 豁免标记：def 行带 noqa: dup + 理由 → 不报
    fc = Path(td) / "c.py"
    fc.write_text(
        _dup_worker("c").replace("def worker_c(",
                                 "def worker_c(  # noqa: dup（刻意同型占位）"),
        encoding="utf-8")
    check("def 行带 noqa: dup（理由）→ 豁免",
          L.check_duplicates([fa, fc]) == [])

    # 形状相同、语义不同（改常量/改分支）→ 绝不误伤
    fd = Path(td) / "d.py"
    fd.write_text(_dup_worker("a").replace('cfg["cap"]', 'cfg["limit"]')
                          .replace('"skip"', "'ignore'"),
                  encoding="utf-8")
    check("改了名字与字面量的相似函数 → 不报（保留名字口径的意义）",
          L.check_duplicates([fa, fd]) == [])

    # 检出与天花板是一体两面：把天花板压到 0，一组重复就是超标
    # （生产环境天花板=1，剩的是 runner/workstream 里被 epic 占用的那组）。
    old = L.DUP_CEILING
    try:
        L.DUP_CEILING = 0
        probs = L.check_duplicates([fa, fb])
        check("两份逐字相同（换名不换体）→ dup-logic + dup-ceiling",
              [p["kind"] for p in probs] == ["dup-logic", "dup-ceiling"],
              str(probs))

        # 组数 ≤ 天花板 → 静默：存量被显式记录并接受，别天天红
        L.DUP_CEILING = 1
        check("组数在天花板内 → 静默（增长才是事故）",
              L.check_duplicates([fa, fb]) == [])

        # 两组重复 > 天花板 1 → 两条 dup-logic + 一条 dup-ceiling
        fa.write_text(_dup_worker("a") + _dup_collector("a"), encoding="utf-8")
        fb.write_text(_dup_worker("b") + _dup_collector("b"), encoding="utf-8")
        check("第二段夹具也 ≥ DUP_MIN_NODES",
              sum(1 for _ in ast.walk(_biggest_fn(fb))) >= L.DUP_MIN_NODES)
        probs = L.check_duplicates([fa, fb])
        check("两组重复超天花板 → dup-logic ×2 + dup-ceiling",
              [p["kind"] for p in probs] == ["dup-logic", "dup-logic", "dup-ceiling"],
              str(probs))
    finally:
        L.DUP_CEILING = old

    # 小函数（<40 节点）不参与比对——三行助手天然相似，报了全是噪音
    fs1 = Path(td) / "s1.py"
    fs2 = Path(td) / "s2.py"
    tiny = "def small(x):\n    return x + 1\n"
    fs1.write_text(tiny, encoding="utf-8")
    fs2.write_text(tiny, encoding="utf-8")
    check("小函数重复 → 不报（低于节点下限）",
          L.check_duplicates([fs1, fs2]) == [])

# ── 6. 管辖对齐（2026-12-30）：回退常量 / 全标记查理由 / AST log ──
# 审计实测：1381 处标记只有约 616 处在旧管辖内；return 常量与
# 赋值默认值 381 处站点完全漏检（return None 的 value 是
# ast.Constant，旧判定 `x.value is None` 只认裸 return）。
for name, src in [
    ("宽异常 return None 未标记", "try:\n    a()\nexcept Exception:\n    return None\n"),
    ("宽异常 return {} 未标记", "try:\n    a()\nexcept Exception:\n    return {}\n"),
    ("裸 except return False 未标记", "try:\n    a()\nexcept:\n    return False\n"),
    ("窄异常 return None 未标记（仓外文件无基线）",
     "try:\n    a()\nexcept ValueError:\n    return None\n"),
    ("赋值默认值 x = {} 未标记", "try:\n    a()\nexcept OSError:\n    x = {}\n"),
    ("注解赋值默认值未标记", "try:\n    a()\nexcept OSError:\n    x: dict = {}\n"),
    ("回退常量元组未标记", "try:\n    a()\nexcept Exception:\n    return -1, ''\n"),
    ("注释里写 log( 冒充留痕", "try:\n    a()\nexcept Exception:  # log(失败)\n    pass\n"),
    ("字符串里写 log( 冒充留痕",
     "try:\n    a()\nexcept Exception:\n    x = 'log(失败)'\n"),
]:
    got = kinds(src)
    check(f"{name} → swallowed", got == ["swallowed"], str(got))

for name, src in [
    ("log() + return None → 已留痕放行",
     "try:\n    a()\nexcept Exception:\n    log('失败')\n    return None\n"),
    ("logger.warning() + return {} → 放行",
     "try:\n    a()\nexcept Exception:\n    logger.warning('失败')\n    return {}\n"),
    ("ctx.log() + pass → 放行",
     "try:\n    a()\nexcept Exception:\n    ctx.log('失败')\n"),
    ("诚实理由 + return 常量 → 放行",
     "try:\n    a()\nexcept Exception:  # noqa: swallow（缓存读不到走远程，只慢一次）\n"
     "    return None\n"),
]:
    check(name, not kinds(src), str(kinds(src)))

# 贴了标记就全部查理由——体里做实事/有 log 也不免检
for name, src, want in [
    ("非 trivial 体 + 套话理由",
     "try:\n    a()\nexcept Exception:  # noqa: swallow（失败可忽略）\n    c = 1\n",
     "swallow_generic"),
    ("有 log 但标记没写理由",
     "try:\n    a()\nexcept Exception:  # noqa: swallow\n    log('x')\n",
     "swallow_no_reason"),
    ("非 trivial 体 + 同上理由",
     "try:\n    a()\nexcept Exception:  # noqa: swallow（同上）\n    c = 1\n",
     "swallow_pointer"),
]:
    got = kinds(src)
    check(f"{name} → {want}", got == [want], str(got))

# 复用闸同样覆盖非 trivial 体的标记
with tempfile.TemporaryDirectory() as td:
    files = []
    for i in range(5):
        f = Path(td) / f"m{i}.py"
        f.write_text("try:\n    a()\nexcept Exception:  # noqa: swallow"
                     "（这一处丢的是它自己的东西，换掉就不成立了）\n    c = 1\n",
                     encoding="utf-8")
        files.append(f)
    check("非 trivial 体同一句理由贴 5 处 → swallow_blanket",
          [p["kind"] for p in L.check_reason_reuse(files)] == ["swallow_blanket"])

# 嵌套函数里定义的 log 不算留痕（AST 判定不进嵌套作用域）
tree = ast.parse("try:\n    a()\nexcept Exception:\n"
                 "    def f():\n        log('x')\n    pass\n")
handler = [n for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler)][0]
check("嵌套函数里的 log() 不算已留痕", not L._has_log_call(handler.body))
tree = ast.parse("try:\n    a()\nexcept Exception:\n    catalog('x')\n")
handler = [n for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler)][0]
check("catalog() 含 log( 字样但不是日志调用", not L._has_log_call(handler.body))

# 棘轮基线：基线内放行、超基线红、登记多于实际红、总量超天花板红
with tempfile.TemporaryDirectory() as td:
    f = Path(td) / "x.py"
    one = "try:\n    a()\nexcept ValueError:\n    return None\n"
    old_stack, old_base, old_total = L.STACK, L.SWALLOW_BASELINE, L.SWALLOW_BASELINE_TOTAL
    try:
        L.STACK = Path(td)
        L.SWALLOW_BASELINE = {"x.py": {"ValueError|return None": 1}}
        L.SWALLOW_BASELINE_TOTAL = 1
        f.write_text(one, encoding="utf-8")
        check("窄异常回退常量在基线内 → 放行",
              L.check_swallowed(f) == [], str(L.check_swallowed(f)))
        f.write_text(one + one.replace("a()", "b()"), encoding="utf-8")
        got = [p["kind"] for p in L.check_swallowed(f)]
        check("同指纹站点超基线 → swallowed", got == ["swallowed"], str(got))
        f.write_text("x = 1\n", encoding="utf-8")
        got = [p["kind"] for p in L.check_swallowed(f)]
        check("基线登记多于实际 → swallow_baseline_stale",
              got == ["swallow_baseline_stale"], str(got))
        L.SWALLOW_BASELINE_TOTAL = 0
        got = [p["kind"] for p in L.check_baseline_total()]
        check("基线总量超天花板 → swallow_baseline_grew",
              got == ["swallow_baseline_grew"], str(got))
    finally:
        L.STACK, L.SWALLOW_BASELINE, L.SWALLOW_BASELINE_TOTAL = (
            old_stack, old_base, old_total)

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
