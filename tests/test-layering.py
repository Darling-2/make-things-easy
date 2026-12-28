#!/usr/bin/env python3
"""分层护栏：新代码必须走端口，不许把收口点重新拆散。零 token、不联网。

为什么需要"只许降不许升"的断言
------------------------------
2026-11-01 收口时，`subprocess.run` 有 79 处、直接 JSON 读写有 194 处。
一次全改完风险太大（每个调用点的 timeout/env/异常语义都略有不同），
所以按模块分批迁移。但**分批迁移最大的风险是边迁边长**——
新写的代码又直接调 subprocess，一年后回到原点。

这里把当前水位钉住：**只允许降低，不允许升高**。
谁想加一处直接调用，就得先删一处旧的（或者先把它迁到端口里）。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
SCRIPTS = STACK / "scripts"

# 当前水位（2026-11-01 收口后）。只许往下调。
CEILING_EXEC = 0
# 188 → 189（2026-11-02）：`dash-shot.py` 生成**单文件 HTML 快照**用了一次
# `write_text`。这条规则的本意是"状态读写必须走 StatePort"，而写一个生成的
# HTML 文件不是状态——但它按文本计数，所以只能把天花板抬一格并写清原因。
# 189 → 190（2026-11-02）：`pipeline._status_path` 用 `json.loads` 还原 git
# `--porcelain` 里带引号的**文件名**（含空格/非 ASCII 时 git 会加引号）。
# 这不是状态读写，是解析外部命令输出；plan.json / meta.json 的读写已经
# 改走 PSTATE，没有新增状态直写。**再往上加必须有同样具体的理由**，
# 否则就是把护栏拆了。
# 190 → 189（2026-11-06）：`flow._escalate_failed` 的 needs-human 读写迁进
# StatePort（新增 `JsonState.write_lines`）。判死的 topic 是"该有人来处理"的
# 清单，各调用点自己 `write_text` 的话，半截文件等于这批待办从来没上报过。
# 189 → 192（2026-11-13，v6.5）：三个新文件，各一次合法直接读写——
# core/execution.py 读 config/runtime.json（执行引擎适配缝的出厂配置，
# 与 workflow_profile 读配置同型，不属于状态）；flow/proposal_lineage.py
# 读写 <life>/proposals/lineage.jsonl（只追加的持久血统账，JSONL 是账本
# 形态本身，没有 StatePort 可走）；scripts/bootstrap-check.py 首跑体检读
# 配置 JSON（它刻意不 import agent_stack，见其 docstring）。未新增任何
# 状态直写——meta.json/plan.json 等仍走 PSTATE。
# 192 → 193（2026-11-13，v6.5.2）：scripts/patch-selfheal.py 读
# config/selfheal.json（自愈的受管清单映射，与 bootstrap-check 读配置同型，
# 不属于状态读写）；台账（selfheal/upstream-watch/needs-human）全部走
# PSTATE.JsonState，未新增状态直写。
# 193 → 194（2026-11-13，同日补记）：scripts/depgraph.py（依赖图工具，
# 并行会话同日新增）读 config/ 下依赖清单一处——与上述同型，非状态直写。
# 194 → 195（2026-11-13）：agent-dashboard.py 登录端点
# _handle_login 解析 HTTP 请求体一处——解析**进来的请求**不是状态读写
# （与 pipeline 解析 git --porcelain 输出同一豁免理由）。

# 2026-11-13：新增 scripts/model-supply-sync.py（供给重建：读 DB + 写三份
# 配置）把水位从 195 抬到 200。这是**一次性**抬升，后续新代码仍只许降。
# 200 → 205（2026-11-14，v6.10.0）：自进化三件（freeze_benchmark/
# self_evolve）的**产物与报告** IO——verdict.json/替换包是输出工件
# 不是状态（状态账 needs-human/autonomy 仍全走 PSTATE）；基准快照
# 本体走 PSTATE，账读（baseline/verdict 列表）走 json.loads 直读 glob
# 目录（JsonState 无 glob 能力）。
# 205 → 208（2026-11-14，v6.14.0）：system_status.py（状态卡：指标 json 读+状态卡写）与 memory_manager.py（记忆条目直读）——
# 都是「读给别人看」的报告/索引 IO，状态账仍走 PSTATE。
# 208 → 222（2026-11-17，v6.25.0）：eval_scripted.py（B0b 回放台：剧本/投影/record/compare 的
# 报告型 JSON IO，与 v6.14.0 的 system_status/memory_manager 同类——读给别人看，状态账仍走 PSTATE）。
# 222 → 265（2026-11-18，paper-2027）：paper_datasets.py（数据集适配器：manifest/题集 JSON IO）
# 265 → 266（2026-11-19，B4-r1）：flow/promotion.py（promotion intent 崩溃矩阵逐行读账需容忍撕裂，JsonState 读坏文件=整文件当没有、做不到行级容忍——直接 json.loads 是行级账本的最低要求）
# 与 react_baseline/mast_annotate/paper_common（评测器族收割与标注 IO）——
# 均为「读给别人看/评测记录」报告型 IO，与 v6.14.0/v6.25.0 先例同类；状态账仍走 PSTATE。
# 266 → 270（2026-12-28）：scripts/demo.py（零密钥 30 秒演示脚本）在一次性临时
# 工作区写 3 个假 executor 产物、读 unit 事件日志做汇总打印——与 eval_paper.py
# 同类的演示/报告型 IO；真正的 topic/unit 状态仍全部走 QuadStore/StatePort。
CEILING_STATE = 270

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


def _count(pattern: str) -> int:
    n = 0
    for p in SCRIPTS.glob("*.py"):
        n += len(re.findall(pattern, p.read_text(encoding="utf-8", errors="replace")))
    return n


def _count_calls(module: str, attr: str) -> int:
    """按 AST 数**真实调用**，不数文档字符串里的同名文字。

    为什么不用 grep：`pipeline.py` 的 docstring 里有一句
    "以前这里是 `subprocess.run(c, shell=True)`"——那是解释为什么**不**用它，
    用 grep 会把它算成一处违规。
    """
    import ast
    n = 0
    for p in SCRIPTS.glob("*.py"):
        try:
            tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == attr
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == module):
                n += 1
    return n


print("\n[L1] 执行必须走 ExecPort（现在是 0，以后也不许涨）")
exec_n = _count_calls("subprocess", "run")
check(f"subprocess.run 真实调用 = {exec_n}（上限 {CEILING_EXEC}）",
      exec_n <= CEILING_EXEC,
      "新增了直接调用：请改用 `from agent_stack.ports import exec as PEXEC`")

print("\n[L2] 状态读写必须走 StatePort（只许降不许升）")
state_n = _count(r"json\.loads?\(|\.write_text\(")
check(f"直接 JSON 读写 ≤ {CEILING_STATE}（当前 {state_n}）", state_n <= CEILING_STATE,
      "新增了直接读写：请改用 `from agent_stack.ports import state as PSTATE`")

print("\n[L3] 契约层与端口层必须在冻结区")
frozen = json.loads((STACK / "config" / "frozen.json").read_text(encoding="utf-8"))
items = frozen.get("frozen") or []
# v3 起 contracts 是包（按领域拆分）。冻整个包而不是单个文件：
# 否则新拆出去的文件自动落在冻结区之外，而"拆文件"看起来是纯重构。
for want in ("src/agent_stack/contracts/**", "src/agent_stack/ports/**",
             "src/agent_stack/core/outcome.py"):
    check(f"{want} 在冻结区", want in items, str([i for i in items if "agent_stack" in i]))

print("\n[L4] 契约与端口不许依赖领域模块（否则又变成一张网）")
# contracts 包只能 import 标准库 + 自己的子模块；ports 只能 import 标准库 + 自己
_FORBID = r"^\s*(from|import)\s+(life|topic|agent_bridge|agent_stack\.(agents|flow|gateways))"
_cfiles = sorted((STACK / "src" / "agent_stack" / "contracts").glob("*.py"))
check("contracts 包至少有一个模块", bool(_cfiles), "目录为空说明搬迁没做对")
_bad = []
for _f in _cfiles:
    if re.search(_FORBID, _f.read_text(encoding="utf-8"), re.M):
        _bad.append(_f.name)
check("contracts/** 不依赖领域模块", not _bad, f"发现反向依赖：{_bad}")

_psrc = (STACK / "src" / "agent_stack" / "ports" / "exec.py").read_text(encoding="utf-8")
check("exec.py 不依赖领域模块",
      not re.search(r"^\s*(from|import)\s+(life|topic)", _psrc, re.M),
      "发现反向依赖")

print("\n[L5] 端口可以被替换（组合根/测试要能注入）")
sys.path.insert(0, str(STACK / "src"))
try:
    from agent_stack.ports import exec as PEXEC
    from agent_stack.ports import state as PSTATE

    class _FakeExec:
        def run(self, cmd, **_kw):
            from agent_stack.ports.exec import ExecResult
            return ExecResult(0, "fake", "", False, 0.0)

    old_e = PEXEC._default
    PEXEC.set_default(_FakeExec())
    check("exec 默认实现可替换", PEXEC.run(["x"]).out == "fake")
    PEXEC.set_default(old_e)
    real = PEXEC.run([sys.executable, "-c", "print('real')"])
    check("恢复后仍是真实实现", real.out.strip() == "real", real.all[:120])

    import tempfile
    old_s = PSTATE._default
    PSTATE.set_default(PSTATE.JsonState(Path(tempfile.mkdtemp())))
    PSTATE.write("x.json", {"a": 1})
    check("state 默认实现可替换", PSTATE.read("x.json") == {"a": 1})
    PSTATE.set_default(old_s)
except Exception as exc:  # noqa: BLE001
    check("端口可注入", False, f"{type(exc).__name__}: {exc}")

print("\n[L6] 组合根：唯一决定「用哪个实现」的地方")
try:
    from agent_stack import wiring
    d = wiring.build("test")
    check("build 能给出四个端口",
          all([d.exec, d.state, d.event, d.clock]), str(d.describe()))
    check("test profile 用 FakeClock（时间可控）",
          type(d.clock).__name__ == "FakeClock", str(d.describe()))
    deps = wiring.install("test")
    check("install 之后默认实现被替换",
          type(PSTATE._default).__name__ == type(deps.state).__name__)
    wiring.install("prod")          # 还原成生产实现，别污染后续测试
    check("能切回生产实现",
          type(PSTATE._default).__name__ == "JsonState")
except Exception as exc:  # noqa: BLE001
    check("组合根可用", False, f"{type(exc).__name__}: {exc}")

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
