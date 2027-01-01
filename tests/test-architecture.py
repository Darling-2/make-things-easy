#!/usr/bin/env python3
"""架构不变量（A1–A6）。

为什么要单独测架构：这次重构的收益是"以后改一处不会漏一处"，
而这种收益**没有任何行为测试能保护**。三个月后有人为了省事在
pipeline 里再写一次 `import life` 拿 review_text，所有 356 条断言
仍然全绿，但解耦就没了。

所以这里断言的是**结构**：谁可以 import 谁、HTTP 只能从哪出、壳有多薄。
"""
from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

HOME = Path.home()
# 被测对象是**本文件所在的仓库副本**，不是"恰好装在 ~/agent-stack 的那份"。
# 原来写死 HOME/agent-stack：在镜像/worktree 里跑这份测试，AST 扫的是部署
# 副本——本地改坏了它照样全绿，绿灯绿的是别处的代码。两边在同一段时期是
# 同一份（Pi 上 ~/agent-stack 就是工作副本），所以这个错一直没被看见。
STACK = Path(__file__).resolve().parents[1]
if not (STACK / "src" / "agent_stack").is_dir():      # 兜底：测试被单独拷走时
    STACK = HOME / "agent-stack"
SRC = STACK / "src" / "agent_stack"
SCRIPTS = STACK / "scripts"
sys.path.insert(0, str(SRC.parent))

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


def py_files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*.py") if "__pycache__" not in p.parts]


def code_strings(p: Path) -> list[str]:
    """**代码里**的字符串常量（排除模块/类/函数的 docstring）。

    为什么不用 `"chat/completions" in src`：我在 llm/__init__.py 的
    docstring 里写了"只有 gateway.py 能拼 chat/completions"，
    文本扫描就把这个文件也算成"自拼请求"——**说到代码被当成就是代码**。
    同一个坑在这个项目里踩过两次（上一次是 shell=True）。
    """
    try:
        tree = ast.parse(p.read_text(encoding="utf-8"))
    except SyntaxError:
        return []
    docs: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef,
                             ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", [])
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                docs.add(id(body[0].value))
    return [n.value for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
            and id(n) not in docs]


def imports_of(p: Path) -> set[str]:
    """模块级 import 的顶层名字（含 `from x import y` 的 x）。"""
    try:
        tree = ast.parse(p.read_text(encoding="utf-8"))
    except SyntaxError:
        return set()
    out: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                out.add(a.name.split(".")[0])
        elif isinstance(n, ast.ImportFrom) and n.module:
            out.add(n.module.split(".")[0])
            if n.level:                      # 相对导入
                out.add("." + (n.module or ""))
    return out


print("\n[A1] 模型 HTTP 只能从中间件出")
# 棘轮式断言：已知例外**显式列出来**，只允许减少、不允许增加。
#
#   gateway.py         ← 中间件本体，唯一合法出口
#   omniroute-shim.py  ← **服务端**（给第三方应用补 /v1/models 门面），不是客户端
#   selftest / refresh-models / keys-view
#                      ← 诊断脚本，属于待迁移债务（见 docs/ARCHITECTURE-V4.md §16）
#   probe-top / probe-all
#                      ← **探活脚本，例外是刻意的**：它们要测的就是
#                        "这个 base_url + 这个 key + 这个模型名"这一条链路本身，
#                        套一层门面就测不到真实往返了。见 docs/MODEL-ROUTING.md §0
#                        末尾"唯一的例外是诊断脚本"。运行时仍然只许走 llm 门。
#
# 为什么用"集合相等"而不是"子集"：新增一个自拼请求的脚本必须显式改这个清单，
# 改清单就得在 PR 里被看见。子集判断会让它悄悄长大。
# 用 code_strings 之后 omniroute-shim.py 不再算数：它只在 docstring 里提到
# /chat/completions，代码里只服务 /v1/models（它是服务端，不是客户端）。
#   external_gateway.py ← 只生成 driver 条目的 endpoint 字符串
#                        （base_url + /chat/completions），不发请求；
#                        真正发 chat 的是 api_agent 驱动（drivers 层）。
CLIENT_ALLOW = {"gateway.py", "selftest.py", "refresh-models.py",
                "keys-view.py", "probe-top.py", "probe-all.py",
                "external_gateway.py"}
found = set()
for p in py_files(SRC) + py_files(SCRIPTS):
    if any("chat/completions" in s for s in code_strings(p)):
        found.add(p.name)
# 发布副本刻意排除了 keys-view / probe-top / probe-all 等本机诊断脚本；
# 允许清单与实际文件取交集，仍然拒绝"新增自拼请求"，但不把已排除的文件
# 当成缺口。
_allowed_present = CLIENT_ALLOW & {p.name for p in py_files(SRC) + py_files(SCRIPTS)}
check("自拼 chat 请求的脚本集合 == 已声明的例外",
      found == _allowed_present,
      f"多出来：{sorted(found - _allowed_present)}｜已消失：{sorted(_allowed_present - found)}")
# 例外分成两堆：待迁移债务（越少越好）与刻意例外（探活，不设上限但必须点名）。
_INTENTIONAL = {"probe-top.py", "probe-all.py"}
check("除中间件与探活脚本外，待迁移的只有 3 个",
      len(found - {"gateway.py"} - _INTENTIONAL) <= 3,
      str(sorted(found - {"gateway.py"} - _INTENTIONAL)))

alloc = (SCRIPTS / "model-allocator.py").read_text(encoding="utf-8")
check("model-allocator 不再自拼 chat 请求",
      not any("chat/completions" in s
              for s in code_strings(SCRIPTS / "model-allocator.py")))
check("探活只有一处实现（allocator 走 LLM.health）", "LLM.health(" in alloc)

print("\n[A2] 应用层不再互相依赖拿模型能力")
check("经典 pipeline.py 已删除（自治落地改走 Quad intake）",
      not (SCRIPTS / "pipeline.py").exists())
check("旧 life 进化环已退役（scripts/life.py 与 apps/life_*.py 移除）",
      not (SCRIPTS / "life.py").exists()
      and not list((SRC / "apps").glob("life_*.py")))
_auto_src = (SRC / "flow" / "autonomy.py").read_text(encoding="utf-8")
check("现役自主循环 autonomy 经 intake.submit 落地",
      "intake.submit(" in _auto_src)

print("\n[A3] 兼容壳必须薄")
for name in ("sandbox.py", "priv.py", "msgtypes.py"):
    n = len((SCRIPTS / name).read_text(encoding="utf-8").splitlines())
    check(f"scripts/{name} 是薄壳（{n} 行 < 40）", n < 40, f"{n} 行")

print("\n[A5] 真代码路径在冻结区")
fz = json.loads((STACK / "config" / "frozen.json").read_text(encoding="utf-8"))
frozen = set(fz.get("frozen") or [])
for rel in ("src/agent_stack/llm/**", "src/agent_stack/runtime/**",
            "src/agent_stack/config.py", "src/agent_stack/core/messages.py"):
    check(f"冻结覆盖 {rel}", rel in frozen)

print("\n[A7] 自主推进靠会话，不靠定时器")
# 用户明确要求：不要用定时任务去驱动整个系统——"那和定时调起来一个 agent
# 没有区别，而且还有重复并行的风险"。要的是一个**活着的会话**串行推进，
# 做完一件、审查通过、再开下一件。
import subprocess as _sp  # noqa: E402


def _unit_state(kind: str, name: str) -> tuple[str, bool]:
    """返回 (状态字符串, 能否判定)。

    `能否判定` 为 False 表示这台机器根本没有 systemd 用户总线（例如在无
    XDG_RUNTIME_DIR 的沙箱/CI 里跑），systemctl 直接连不上——那既不是"启用"
    也不是"停用"，是**无从验证**。真实生产机上总线在，判定照常生效，
    该红的还是会红（不削弱"定时器必须停、推进器必须常驻"这条不变量）。
    """
    try:
        r = _sp.run(["systemctl", "--user", kind, name],
                    capture_output=True, text=True, timeout=10)
    except Exception:  # noqa: BLE001
        return "", False
    err = (r.stderr or "").lower()
    if "failed to connect" in err or "not defined" in err or "dbus" in err:
        return "", False
    return (r.stdout or "").strip(), True


_loop, _bus_loop = _unit_state("is-enabled", "agent-life-loop.timer")
check("旧的定时器已停用（不能再用 timer 驱动）",
      (not _bus_loop) or _loop != "enabled",
      _loop if _bus_loop else "（本机无 systemd 用户总线，跳过运行时校验）")
# 判定问唯一事实源（ops.engine），这里不自己数第二遍——测试里写死引擎名，
# 和代码里写死引擎名是同一个病：它保护的是一份已经作废的假设。
from agent_stack.ops import engine as _EN                # noqa: E402
_bus = _EN.has_bus()
_r = _EN.resolve()
_flow_unit = _EN.ENGINE_UNITS.get("flow", "agent-flow.service")
_loop_state, _bus_loop = _unit_state("is-enabled", _flow_unit)
if not _bus or not _bus_loop:
    print("  – 跳过运行时校验（本机无 systemd 用户总线）")
elif _loop_state in ("", "not-found"):
    print(f"  – 跳过运行时校验（本机未安装 {_flow_unit}，非部署环境）")
else:
    check("推进器被启用（串行常驻会话）",
          (not _r["degraded"] and _r["unit"] in _EN.LOOP_UNITS),
          _r["why"] or f'{_r["unit"]} enabled={_bus}')


_bsrc = (SCRIPTS / "agent-bridge.py").read_text(encoding="utf-8")
check("桥的工作仅经受审 intake，无 CONDUCT 执行旁路",
      "intake.submit(" in _bsrc and 'startswith("CONDUCT")' not in _bsrc)

print("\n[A6] 包可导入且自洽")
try:
    import agent_stack
    import agent_stack.llm as LLM
    import agent_stack.runtime.sandbox as SBX
    ok_import = True
    detail = ""
except Exception as exc:  # noqa: BLE001
    ok_import = False
    detail = f"{type(exc).__name__}: {exc}"
check("包可导入", ok_import, detail)
if ok_import:
    check("llm 暴露统一接口",
          all(hasattr(LLM, k) for k in
              ("complete", "complete_json", "review", "pick", "parse_json",
               "token_mark", "lease")))
    check("跨家族选择生效（review 排除 openai）",
          LLM.family(LLM.pick("review", "openai")) != "openai")
    # 真正的回归：`gpt-oss` 在链里出现两次、写法不同（裸名 + openai/ 前缀）。
    # 家族别名没归一时，排除它仍会挑回同一个底座——而上面那条 openai
    # 断言恰好会通过（因为没有条目的 family 叫 openai），等于测了个空气。
    check("跨家族选择生效（review 排除 gpt-oss）",
          LLM.family(LLM.pick("review", "gpt-oss")) != "gpt-oss",
          LLM.pick("review", "gpt-oss"))

print("\n[A8] 旧 life 进化环退役，src/scripts 无残留 import")
# curiosity/idle/hypotheses 曾与 life 构成导入环；旧环已由 flow/autonomy
# 取代并整体删除。这里守住退役事实：脚本与 apps/life_* 不在磁盘上，
# 且任何现役模块不得再 import 它们（导入图无环由下方 _cycles 继续兜）。
_RETIRED_STAGE = ("life.py", "idle.py", "curiosity.py", "hypotheses.py",
                  "explorer.py", "fitness.py")
check("旧 life 进化环脚本均已删除",
      all(not (SCRIPTS / n).exists() for n in _RETIRED_STAGE))
_life_imports: list[str] = []
for _p in py_files(SCRIPTS) + py_files(SRC):
    try:
        _tree = ast.parse(_p.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError:
        continue
    for _node in ast.walk(_tree):
        _mods: list[str] = []
        if isinstance(_node, ast.Import):
            _mods = [a.name for a in _node.names]
        elif isinstance(_node, ast.ImportFrom) and _node.module:
            _mods = [_node.module]
        for _m in _mods:
            if (_m.split(".")[0] in
                    {"life", "idle", "curiosity", "hypotheses",
                     "explorer", "fitness"}
                    or _m.startswith("agent_stack.apps.life_")):
                _life_imports.append(
                    f"{_p.relative_to(STACK)}:{_m}")
check("src/scripts 不再 import 已退役 life 环模块",
      not _life_imports, "; ".join(_life_imports[:6]))

_GRAPH: dict[str, set[str]] = {}
_KNOWN = {p.stem for p in py_files(SCRIPTS)} | {p.stem for p in py_files(SRC)}
for p in py_files(SCRIPTS) + py_files(SRC):
    _GRAPH[p.stem] = {m for m in imports_of(p) if m in _KNOWN and m != p.stem}


def _cycles() -> list[list[str]]:
    found: list[list[str]] = []
    seen_keys: set[tuple] = set()

    def walk(node: str, stack: list[str], seen: set[str]) -> None:
        for nxt in sorted(_GRAPH.get(node, ())):
            if nxt in stack:
                ring = stack[stack.index(nxt):] + [nxt]
                key = tuple(sorted(set(ring)))
                if key not in seen_keys:
                    seen_keys.add(key)
                    found.append(ring)
            elif nxt not in seen:
                seen.add(nxt)
                walk(nxt, stack + [nxt], seen)

    for n in sorted(_GRAPH):
        walk(n, [n], set())
    return found


_rings = _cycles()
check("导入图无环", not _rings,
      "; ".join(" → ".join(r) for r in _rings[:3]))

print("\n[A9] core 层不反向依赖上层")
# extract_json 搬出来是为了断环，不是为了把环挪个地方：
# 如果 core/jsonx.py 反过来 import 了 scripts 里的东西，环还在，只是更难看见。
_core_upper = []
for p in py_files(SRC / "core"):
    for mod in imports_of(p):
        if mod in _KNOWN and mod not in {q.stem for q in py_files(SRC)}:
            _core_upper.append(f"core/{p.name} → {mod}")
check("core 只依赖 core 及标准库", not _core_upper, "; ".join(_core_upper[:3]))

print("\n[A10] JSON 解析只有一处实现")
# 同一个 `extract_json` 曾经在 life 和测试里各有一份影子实现，
# 改一处漏一处。现在权威实现在 core.jsonx，其它地方只能是 import。
_dup = [p.name for p in py_files(SCRIPTS) + py_files(SRC)
        if p.name != "jsonx.py"
        and any("def extract_json" in s for s in code_strings(p))]
check("没有第二份 extract_json 定义", not _dup, str(_dup))

print("\n[A11] v3 分层方向（agent_stack.<layer> 全路径，含函数内延迟 import）")
# 旧 A4 裸名表已删（批F）：它对 v3 全路径 import 一条都抓不到。
# 这里按
# **第二级**（layer）排，且用 ast.walk 遍历整棵树：**函数内的延迟 import
# 也算**。v3 大量用延迟 import 断环（base.py 的 `from agent_stack.core
# import capabilities` 就写在函数里），只查模块级会漏掉真正的向上依赖。
#
# 秩 = 这张依赖图的拓扑序（数字小=更基础，只许 import ≤ 自己的）：
#   contracts/ports/core/runtime  0   不依赖任何内部层
#   store                         1   → contracts
#   gateways                      2   → contracts, store
#   llm                           3   兼容壳，→ gateways.model
#   ops                           4   → core, llm, ports
#   agents                        5   → contracts/core/gateways/ops/ports/runtime/store
#   flow                          6   → agents, contracts, ports, runtime, store
#   apps                          7   最上层（命令行入口在 scripts/ + bin/）
# 迁移期 v3 复用 v2 的 core/ops，所以把 v2 层排进同一张表：方向朝下就合法，
# 朝上（比如 store 反过来 import agents）立刻红。环由 A8 单独抓。
# 分层秩唯一事实源在 scripts/arch-map.py（批F 收敛三套表为一套）：
# 这里直接加载它，改秩只改一处，arch-map 与本文件结论永不分叉。
import importlib.util as _ilu_layers
_spec_layers = _ilu_layers.spec_from_file_location(
    "arch_map_layers", STACK / "scripts" / "arch-map.py")
_am_layers = _ilu_layers.module_from_spec(_spec_layers)
_spec_layers.loader.exec_module(_am_layers)
V3_RANK = _am_layers.LAYER_RANK


def _abs_imports(p: Path) -> set[str]:
    """文件里所有 import 的**绝对**模块名（相对 import 按所在包解析）。"""
    try:
        tree = ast.parse(p.read_text(encoding="utf-8"))
    except SyntaxError:
        return set()
    pkg = ["agent_stack", *p.relative_to(SRC).parts[:-1]]
    out: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                out.add(a.name)
        elif isinstance(n, ast.ImportFrom):
            if n.level == 0:
                out.add(n.module or "")
            else:
                base = pkg[:len(pkg) - (n.level - 1)]
                tail = n.module.split(".") if n.module else []
                out.add(".".join(base + tail))
    return {m for m in out if m}


def _sub_layers(p: Path) -> set[str]:
    """该文件 import 到的 agent_stack 子层名（全路径第二级）。"""
    return {m.split(".")[1] for m in _abs_imports(p)
            if m.startswith("agent_stack.") and len(m.split(".")) >= 2}


_v3_violations: list[str] = []
for _layer in sorted(V3_RANK):
    _dir = SRC / _layer
    if not _dir.is_dir():
        continue
    for p in py_files(_dir):
        for _sub in _sub_layers(p):
            if _sub in V3_RANK and V3_RANK[_sub] > V3_RANK[_layer]:
                _v3_violations.append(
                    f"{_layer}/{p.relative_to(_dir).as_posix()} → {_sub}"
                    f"（{V3_RANK[_layer]}→{V3_RANK[_sub]} 向上）")
check("v3 没有向上依赖（含函数内延迟 import）", not _v3_violations,
      "; ".join(_v3_violations[:5]))

print("\n[A12] v4 组件与角色覆盖（arch-map 的同一份判定）")
# 文档会漂移，`scripts/arch-map.py` 读的是代码。这里把它的判定接进回归：
# 角色有模块没提示词、v4 组件被删、入口写错，都会在这一步变红，而不是等到
# 某天有人打开控制台发现 404。
import importlib.util as _ilu
_spec = _ilu.spec_from_file_location("arch_map", STACK / "scripts" / "arch-map.py")
_am = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_am)
_data = _am.scan()
_fails = _am.check(_data)
check("arch-map --check 通过（分层/角色/v4 组件/入口）", not _fails,
      "; ".join(_fails[:6]))
check("v4 组件都在模块图里",
      {"flow", "agents", "gateways", "apps"} <= {x["name"] for x in _data["layers"]},
      str([x["name"] for x in _data["layers"]]))

print("\n[A13] 测试必须测仓库里的代码，不能测替身")
# 为什么单独设这一条：这三份假绿能在全量测试里长期存在而没人发现——
#   1) `spec_from_file_location("~/life/archive/topic-*/workspace/
#      scripts/agent-dashboard.py")`：测的是某次 topic 跑完留下的**快照**。
#      仓库里的真函数后来怎么改都影响不到它，红的永远是那份归档。
#   2) `try: from gen.seed import seed_report / except: def seed_report():
#      return {"status":"ok","data":[1,2,3]}`，然后断言 data==[1,2,3]。
#      它测的是自己写的替身，且替身是**默认**路径（真模块根本不存在）。
#   3) 写死 `Path("~/agent-stack/scripts/backup.py")`：换机器、
#      换 worktree 都不报错，只是悄悄换了被测对象。
# 这三条共同点：不会让任何行为测试变红，只会让"我们有多少测试"这个数字虚高。
_TESTS = STACK / "tests"
_OUTSIDE = []
for p in py_files(_TESTS):
    for s in code_strings(p):
        if not (s.startswith("/") and len(s) < 120 and " " not in s):
            continue
        # 系统夹具与 URL 路径不是被测对象（/bin/sh、/etc/passwd 越界探针、
        # /api/obs 这类路由名）。只关心 HOME 下面的路径。
        if not s.startswith(str(HOME) + "/"):
            continue
        q = Path(s)
        if q.is_absolute() and STACK not in q.parents and q.parent.exists():
            _OUTSIDE.append(f"{p.name} → {s}")
check("测试里没有指向仓库外文件的字面路径", not _OUTSIDE, "; ".join(_OUTSIDE[:4]))


def _stub_fallbacks(p: Path) -> list[str]:
    """`try: import x / except: def x` —— 导入失败就用本地替身顶上。

    只认**有实现的替身**（def/class/非 None 赋值）。`except ImportError:
    SUP = None` 加一句 `skip(...)` 是诚实的平台降级（tests/unit/test_loopd.py
    在 Windows 上就这样），那不是替身，是把没验的东西明说成没验。
    """
    try:
        tree = ast.parse(p.read_text(encoding="utf-8"))
    except SyntaxError:
        return []
    out: list[str] = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Try) or not n.handlers:
            continue
        imported = set()
        for st in n.body:
            if isinstance(st, (ast.Import, ast.ImportFrom)):
                for a in ast.walk(st):
                    if isinstance(a, ast.alias):
                        imported.add((a.asname or a.name).split(".")[0])
        for h in n.handlers:
            for st in h.body:
                names: set[str] = set()
                if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef,
                                   ast.ClassDef)):
                    names.add(st.name)
                elif isinstance(st, ast.Assign):
                    is_none = (isinstance(st.value, ast.Constant)
                               and st.value.value is None)
                    if not is_none:
                        names = {t.id for t in st.targets
                                 if isinstance(t, ast.Name)}
                hit = names & imported
                if hit:
                    out.append(f"{p.name}:{st.lineno} 替身 {sorted(hit)}")
    return out


_STUBS = [x for p in py_files(_TESTS) for x in _stub_fallbacks(p)]
check("测试里没有 import 失败就自造替身的兜底", not _STUBS, "; ".join(_STUBS[:4]))

print("\n[A14] 架构文档的单测清单 == 磁盘上的单测")
# 为什么核这张表：V3 §11 手写过一份"每个单测钉住什么"的清单，重构之后它
# 列了 13 个而磁盘上有 24 个——**清单写下的那一刻就开始漂移**，而没人会去
# 数它。文档里"唯一架构文档""当前代码实际在做的事"这类话，只有被机器核对
# 时才成立，否则只是语气。
_doc = (STACK / "docs" / "ARCHITECTURE_ZH.md").read_text(encoding="utf-8")
_sec = _doc.split("### 14.1", 1)
_doc_names: set[str] = set()
if len(_sec) == 2:
    _body = _sec[1].split("\n## ")[0]
    for _m in re.finditer(r"^\|\s*`(test_\w+\.py)`", _body, re.M):
        _doc_names.add(_m.group(1))
else:
    check("§14.1 存在", False, "文档里没有 '### 14.1' 这一节")
_disk_names = {p.name for p in py_files(_TESTS / "unit") if p.name.startswith("test_")}
check("文档列出的单测 == tests/unit/ 里真的有的", _doc_names == _disk_names,
      f"文档多出：{sorted(_doc_names - _disk_names)}｜"
      f"文档漏列：{sorted(_disk_names - _doc_names)}")
_m_cnt = re.search(r"### 14\.1 单测清单（(\d+) 个", _doc)
check("标题里写的数量对得上", bool(_m_cnt) and int(_m_cnt.group(1)) == len(_disk_names),
      f"文档写 {_m_cnt.group(1) if _m_cnt else '?'}／磁盘 {len(_disk_names)}")
# 文档点名的两条"闸门自证"必须还在，否则这句介绍指向一个不存在的文件。
for _name in ("test-install-drift.py", "test-eol.py"):
    check(f"系统级闸门 {_name} 仍在", (_TESTS / _name).exists())

print("\n[A15] 文档里的链接必须指向真实文件")
# 为什么核这个：`systemd/retired/README.md` 指着一份 `docs/SELF-REVIEW.md`
# 讲"当时评审发现了什么"，而那份文档在 2026-11-02 的文档整理里已经删掉了
# （`git rm` 干净，只有 commit `0bc9f6c` 里还有）。读文档的人顺着链接走过去
# 找不到文件，只能选择"这段大概是编的"——一份文档只要有一次这样骗人，
# 其余真话也会被当成套话。归档文件的同时改掉指路，才算归档完成。
_dead: list[str] = []
_md_files = [STACK / "README.md"] + sorted((STACK / "docs").rglob("*.md")) + \
            sorted((STACK / "systemd").rglob("*.md"))
for _p in _md_files:
    if not _p.exists():
        continue
    for _ln, _line in enumerate(_p.read_text(encoding="utf-8").splitlines(), 1):
        for _m in re.finditer(r"\]\(([^)`#\s]+?\.md)(?:#[^)]*)?\)", _line):
            _t = _m.group(1)
            if _t.startswith(("http://", "https://", "file://", "~", "/")):
                continue
            if not (_p.parent / _t).resolve().exists():
                _dead.append(f"{_p.relative_to(STACK)}:{_ln} → {_t}")
check("没有指向不存在文件的 markdown 链接", not _dead, "; ".join(_dead[:6]))

print("\n[A16] legacy 与 engine identity 防扩散")
_LEGACY_IMPORT_ALLOW = {
    "src/agent_stack/flow/engine_router.py",
    "src/agent_stack/contracts/__init__.py",
}
_legacy_hits = set()
for _p in py_files(SRC) + py_files(SCRIPTS):
    try:
        _tree = ast.parse(_p.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError:
        continue
    for _node in ast.walk(_tree):
        _mods = []
        if isinstance(_node, ast.Import):
            _mods = [a.name for a in _node.names]
        elif isinstance(_node, ast.ImportFrom):
            _mods = [_node.module or ""]
            _mods += [f"{_node.module}.{a.name}" for a in _node.names]
        if any(any(part in {"unit_runner", "workstream", "pipeline"}
                   for part in mod.split(".")) for mod in _mods):
            _legacy_hits.add(_p.relative_to(STACK).as_posix())
check("legacy import 调用方不扩散", _legacy_hits <= _LEGACY_IMPORT_ALLOW,
      str(sorted(_legacy_hits - _LEGACY_IMPORT_ALLOW)))
_bare_engine = sum(
    _p.read_text(encoding="utf-8", errors="replace").count('"quad_step_v1"')
    for _p in py_files(SRC) + py_files(SCRIPTS)
    if _p.name != "engine_router.py")
check("裸 quad_step_v1 数量只减不增（棘轮 29）", _bare_engine <= 29,
      str(_bare_engine))


print("\n[A16b] arch-map 隔离面闸（B7）负向：故意 import 必须红")
# 正负向都钉：正向看当前仓库干净（_data["isolation"] 为空）；负向在临时目录
# 造两个坏文件——核心层 import swarm 隔离面、import 已退役 legacy 引擎模块——
# 证明 arch-map 的 scan_isolation()/check() 真的会报红，而不是一个永远绿的摆设。
check("arch-map 隔离面正向：当前仓库无 swarm/legacy 隔离违反",
      not (_data.get("isolation") or []), str(_data.get("isolation")))
import tempfile as _tempfile
import shutil as _shutil
_neg = Path(_tempfile.mkdtemp(prefix="archmap-neg-"))
try:
    _troot = _neg / "root"
    (_troot / "src" / "agent_stack" / "flow").mkdir(parents=True)
    (_troot / "scripts").mkdir()
    (_troot / "src" / "agent_stack" / "flow" / "bad_swarm.py").write_text(
        "from agent_stack.apps.swarm import views\n", encoding="utf-8")
    (_troot / "src" / "agent_stack" / "flow" / "bad_legacy.py").write_text(
        "from agent_stack.flow import unit_runner\n", encoding="utf-8")
    (_troot / "src" / "agent_stack" / "flow" / "bad_legacy2.py").write_text(
        "from agent_stack.flow.workstream import WorkUnit\n", encoding="utf-8")
    (_troot / "src" / "agent_stack" / "store").mkdir(parents=True)
    (_troot / "src" / "agent_stack" / "store" / "bad_layer.py").write_text(
        "from agent_stack.agents import base\n", encoding="utf-8")
    (_troot / "scripts" / "ok_dashboard.py").write_text(
        "from agent_stack.apps.swarm import views\n", encoding="utf-8")
    (_old_root, _am._ROOT) = (_am._ROOT, _troot)
    try:
        _iso = _am.scan_isolation()
        _neg_fails = _am.check({"violations": [], "isolation": _iso,
                                "entrypoints": [], "roles": []})
    finally:
        _am._ROOT = _old_root
finally:
    _shutil.rmtree(_neg, ignore_errors=True)
check("负向：核心层 import swarm 隔离面必须红",
      any(v["rule"] == "swarm_isolation"
          and v["file"].endswith("bad_swarm.py") for v in _iso), str(_iso))
check("负向：import 退役 legacy 引擎模块必须红",
      any(v["rule"] == "legacy_retired"
          and v["file"].endswith("bad_legacy.py") for v in _iso), str(_iso))
check("负向：import 批F退役模块（workstream）必须红",
      any(v["rule"] == "legacy_retired"
          and v["file"].endswith("bad_legacy2.py") for v in _iso), str(_iso))
# 分层负向：临时根里 store(1) import agents(5) 必须被 scan() 抓到
# （上面的 _troot 已被 finally 删除，这里重建一份最小根）
_neg_layer = Path(_tempfile.mkdtemp(prefix="archmap-layer-"))
try:
    (_neg_layer / "src" / "agent_stack" / "store").mkdir(parents=True)
    (_neg_layer / "scripts").mkdir()
    (_neg_layer / "src" / "agent_stack" / "store" / "bad_layer.py").write_text(
        "from agent_stack.agents import base\n", encoding="utf-8")
    _old_root2, _am._ROOT = _am._ROOT, _neg_layer
    try:
        _layer_bad = [v for v in _am.scan().get("violations") or []
                      if v["file"].endswith("bad_layer.py")]
    finally:
        _am._ROOT = _old_root2
finally:
    _shutil.rmtree(_neg_layer, ignore_errors=True)
check("负向：store→agents 反向依赖必须红（分层表覆盖 store 层）",
      bool(_layer_bad), str(_layer_bad))
_ok_swarm = [v for v in _iso if v["file"] == "scripts/ok_dashboard.py"]
check("负向对照：非白名单入口脚本 import swarm 同样红（只放行两个入口）",
      bool(_ok_swarm) and all(v["rule"] == "swarm_isolation"
                               for v in _ok_swarm), str(_ok_swarm))
# 批F 新闸负向：文档计数漂移 / 新上帝文件必须红
import importlib.util as _ilu2
def _load_script(name, rel):
    spec = _ilu2.spec_from_file_location(name, STACK / rel)
    mod = _ilu2.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod
_dc = _load_script("docscheck_shell", "scripts/docscheck.py")
check("docscheck 计数闸正向：当前文档计数与实测一致",
      not _dc.count_mismatches(), str(_dc.count_mismatches()))
_hy = _load_script("hygiene_gate", "scripts/hygiene.py")
check("hygiene 上帝文件闸正向：存量豁免内无增长",
      not _hy.god_file_violations(STACK), str(_hy.god_file_violations(STACK)))
_neg2 = Path(_tempfile.mkdtemp(prefix="gate-neg-"))
try:
    (_neg2 / "docs").mkdir(parents=True)
    (_neg2 / "tests" / "unit").mkdir(parents=True)
    (_neg2 / "src").mkdir()
    (_neg2 / "docs" / "PUBLICATION_MANIFEST.md").write_text(
        "当前跟踪文件总数：**99999**\n", encoding="utf-8")
    (_neg2 / "docs" / "TESTING-INVENTORY.md").write_text(
        "`tests/unit/`：**99999 个**\nlint 覆盖：**99999 个文件**\n",
        encoding="utf-8")
    (_neg2 / "src" / "agent_stack").mkdir(parents=True)
    (_neg2 / "config").mkdir()
    (_neg2 / "config" / "god-file-exemptions.json").write_text(
        "{}", encoding="utf-8")
    (_neg2 / "src" / "agent_stack" / "god.py").write_text(
        "x = 1\n" * 3001, encoding="utf-8")
    check("负向：文档计数写错必须红",
          len(_dc.count_mismatches(_neg2)) >= 2,
          str(_dc.count_mismatches(_neg2)))
    check("负向：新上帝文件无豁免必须红",
          any(v["file"].endswith("god.py")
              for v in _hy.god_file_violations(_neg2)),
          str(_hy.god_file_violations(_neg2)))
finally:
    _shutil.rmtree(_neg2, ignore_errors=True)
check("check() 把隔离违反转成失败项（非静默）",
      any("隔离面（swarm_isolation）" in f for f in _neg_fails)
      and any("隔离面（legacy_retired）" in f for f in _neg_fails),
      str(_neg_fails[:4]))

# 结构收敛新闸负向（2026-12-30）：相对导入/未知层 fail-closed + 豁免棘轮
print("\n[A16c] arch-map fail-closed 与 hygiene 棘轮负向")
_neg3 = Path(_tempfile.mkdtemp(prefix="archmap-fc-"))
try:
    _r3 = _neg3 / "src" / "agent_stack"
    (_r3 / "flow").mkdir(parents=True)
    (_r3 / "store").mkdir(parents=True)
    (_r3 / "newlayer").mkdir(parents=True)
    (_neg3 / "scripts").mkdir()
    (_r3 / "flow" / "bad_rel_swarm.py").write_text(
        "from ..apps.swarm import views\n", encoding="utf-8")
    (_r3 / "store" / "bad_rel_layer.py").write_text(
        "from .. import agents\n", encoding="utf-8")
    (_r3 / "newlayer" / "bad.py").write_text(
        "from agent_stack.apps import console\n", encoding="utf-8")
    (_r3 / "stray_top.py").write_text("x = 1\n", encoding="utf-8")
    (_r3 / "flow" / "bad_target.py").write_text(
        "from agent_stack import newlayer\n", encoding="utf-8")
    _old3, _am._ROOT = _am._ROOT, _neg3
    try:
        _iso3 = _am.scan_isolation()
        _vio3 = _am.scan().get("violations") or []
    finally:
        _am._ROOT = _old3
finally:
    _shutil.rmtree(_neg3, ignore_errors=True)
check("负向：相对导入 swarm 隔离面必须红",
      any(v["rule"] == "swarm_isolation"
          and v["file"].endswith("bad_rel_swarm.py") for v in _iso3),
      str(_iso3))
check("负向：from .. import agents 相对名反向依赖必须红",
      any(v["file"].endswith("bad_rel_layer.py") for v in _vio3), str(_vio3))
check("负向：未知新层未登记秩必须红（fail-closed）",
      any(v["file"].endswith("newlayer/bad.py") for v in _vio3), str(_vio3))
check("负向：顶层模块未登记 TOP_MODULE_RANK 必须红",
      any(v["file"].endswith("stray_top.py") for v in _vio3), str(_vio3))
check("负向：import 未登记层必须红",
      any(v["file"].endswith("bad_target.py") for v in _vio3), str(_vio3))
_neg4 = Path(_tempfile.mkdtemp(prefix="hygiene-ratchet-"))
try:
    (_neg4 / "src" / "agent_stack").mkdir(parents=True)
    (_neg4 / "config").mkdir()
    (_neg4 / "src" / "agent_stack" / "big.py").write_text(
        "x = 1\n" * 1600, encoding="utf-8")
    (_neg4 / "config" / "god-file-exemptions.json").write_text(
        '{"src/agent_stack/big.py": {"max_lines": 1500, "reason": "t"},'
        ' "src/agent_stack/gone.py": {"max_lines": 2000, "reason": "t"}}',
        encoding="utf-8")
    _ratchet = _hy.god_file_violations(_neg4)
    check("负向：豁免文件增长超上限必须红",
          any(v["file"].endswith("big.py") for v in _ratchet), str(_ratchet))
    check("负向：豁免条目指向不存在文件必须红",
          any(v["file"].endswith("gone.py") for v in _ratchet), str(_ratchet))
    (_neg4 / "config" / "god-file-exemptions.json").write_text(
        '{"src/agent_stack/big.py": {"max_lines": 9000, "reason": "t"}}',
        encoding="utf-8")
    check("负向：豁免上限高出实际超 30 行必须红（棘轮只许降）",
          any(v["file"].endswith("big.py")
              for v in _hy.god_file_violations(_neg4)),
          str(_hy.god_file_violations(_neg4)))
finally:
    _shutil.rmtree(_neg4, ignore_errors=True)

_neg5 = Path(_tempfile.mkdtemp(prefix="archmap-cycle-"))
try:
    (_neg5 / "src" / "agent_stack" / "flow").mkdir(parents=True)
    (_neg5 / "src" / "agent_stack" / "flow" / "cyc_a.py").write_text(
        "from agent_stack.flow import cyc_b\n", encoding="utf-8")
    (_neg5 / "src" / "agent_stack" / "flow" / "cyc_b.py").write_text(
        "from agent_stack.flow import cyc_a\n", encoding="utf-8")
    _old5, _am._ROOT = _am._ROOT, _neg5
    try:
        _cyc = _am.scan_cycles()
    finally:
        _am._ROOT = _old5
finally:
    _shutil.rmtree(_neg5, ignore_errors=True)
check("负向：新顶层 import 循环必须红（SCC 闸）",
      any(set(v["modules"]) == {"agent_stack.flow.cyc_a",
                                "agent_stack.flow.cyc_b"}
          for v in _cyc), str(_cyc))
check("循环闸正向：当前仓库无未登记 SCC",
      not (_data.get("cycles") or []), str(_data.get("cycles")))

# 未用 import 棘轮负向（2026-12-30 quad_runner 家族剪头配套）：
# 新文件未用、存量超基线、基线高于实际三向都必须红；再导出块不计。
_neg6 = Path(_tempfile.mkdtemp(prefix="archmap-unused-"))
try:
    (_neg6 / "flow").mkdir(parents=True)
    (_neg6 / "flow" / "fresh.py").write_text(
        "import os\nimport json\nprint(json)\n", encoding="utf-8")
    (_neg6 / "flow" / "reexport.py").write_text(
        "from agent_stack.flow import quad_context  # noqa: F401  再导出\n",
        encoding="utf-8")
    _old_base = _am.UNUSED_IMPORT_BASELINE
    _am.UNUSED_IMPORT_BASELINE = {"flow/fresh.py": 0,
                                  "flow/gone.py": 3}
    try:
        _unused_neg = _am.scan_unused_imports(_neg6)
    finally:
        _am.UNUSED_IMPORT_BASELINE = _old_base
finally:
    _shutil.rmtree(_neg6, ignore_errors=True)
check("负向：存量未用 import 超棘轮基线必须红",
      any(v["file"] == "flow/fresh.py" and "超棘轮基线" in v["why"]
          for v in _unused_neg), str(_unused_neg))
check("负向：基线高于实际（剪后未调低）必须红",
      any(v["file"] == "flow/gone.py" and "高于实际" in v["why"]
          for v in _unused_neg), str(_unused_neg))
check("正向：noqa F401 再导出块不计未用",
      not any(v["file"] == "flow/reexport.py" for v in _unused_neg),
      str(_unused_neg))
check("未用 import 闸正向：当前仓库在棘轮基线内",
      not _am.scan_unused_imports(),
      str(_am.scan_unused_imports()[:4]))

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
