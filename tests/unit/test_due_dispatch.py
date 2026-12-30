#!/usr/bin/env python3
"""到期维护的派发：判定顺序、systemd 形状、以及**两个引擎都真的调它**。

这一节测的不是"维护任务跑得对不对"（那是 due.py 自己的事），而是
"推进器有没有把到期表问一遍"。切到 v3 之后这件事没人做，而它是这样坏的：

    `scripts/conductor.py` 里有一段 `_due_step()`，只在"确实没活"时调用。
    v3（`scripts/flow.py`）照着抄了租约、急停、心跳、累计账，**唯独没抄这一句**。
    实测 2026-11-04 18:00：备份超期 63h、夜间汇总 49h、队列 GC 63h、
    模型清单 115h。推进器有心跳、topic 照走、doctor 全绿——
    一个"看起来在工作、其实把不可恢复的那件事停了两天"的进程。

所以这里钉五件事：
  1. 判定顺序（停止 → 有没有在跑 → 才读到期的），错一个就会双跑或收工途中派活；
  2. 派发的命令形状（`--collect` / `Nice` / `--` 分隔 / 跑的是哪个 due 文件）；
  3. 到期表的口径（`--json` 的 `overdue_h`、`force --reason`）——doctor 那条
     新闸门只有字段可读才能判红；
  4. **调用点存在**（flow 与 conductor 各一处），防"下一次又抄漏"；
  5. `drift_check` 这一项本身（同一类"闸门存在但没人开"的坑，见任务 #33）。

全程不执行任何真维护任务：账本、事件目录和被跑的脚本都换成临时目录里的
fixture。`force queue_gc` 那种"顺手把生产的队列 GC 跑了"的测试本身就是事故。

跨平台：`due_state` / `spawn_due` 走 systemd，但这里只测**argv 与状态解析**
（用假 ExecPort），真派发在设备上跑。
"""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from agent_stack.ops import loopd as LOOPD          # noqa: E402
from agent_stack.ops import services as SVC        # noqa: E402
from agent_stack.ports import exec as PEXEC         # noqa: E402

import due as DUE                                    # noqa: E402

_ok = 0
_bad: list[str] = []

tmp = Path(tempfile.mkdtemp(prefix="due-dispatch-"))
os.environ["AGENT_STACK_HOME"] = str(tmp)


def check(name: str, cond, detail: str = "") -> None:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")


DUE_TASK = {"name": "backup", "reason": "距上次 63h", "every_h": 18,
            "cmd": ["/bin/true"], "timeout": 600, "why": "状态备份"}


class FakeDue:
    """到期表桩。记录每个方法被调了几次，用来看**判定顺序**。

    `__file__` 是给 `spawn_due` 用的：它拿这个决定"异步跑的是哪个文件"，
    真实场景里传的是 `due` 模块本身。
    """

    __file__ = str(ROOT / "scripts" / "due.py")

    def __init__(self, task=None, raises=False):
        self.task = task
        self.raises = raises
        self.calls: list[str] = []

    def next_due(self, *, eligible=None):
        self.calls.append("next_due")
        if self.raises:
            raise RuntimeError("到期表读不出")
        if self.task is not None and eligible is not None and not eligible(self.task):
            return None
        return self.task


class FakeExec:
    """假执行端口：记下 argv，返回可控制的 (rc, out)。"""

    def __init__(self, rc=0, out=""):
        self.rc, self.out = rc, out
        self.argvs: list[list] = []

    def run(self, cmd, **kw):
        self.argvs.append([str(x) for x in cmd])
        return PEXEC.ExecResult(self.rc, self.out, "", self.rc != 0, 0.1)


def _due_main(args: list[str]) -> tuple[int, str]:
    """跑 `due.main()` 并吃掉它的输出。

    用**进程内**调用而不是 subprocess：测的是参数解析与账本口径，而起一个新
    进程会把 `DUE.STATE` 那些临时目录设置丢掉——它写的就是生产的 due.json。
    """
    buf = io.StringIO()
    _argv = sys.argv
    sys.argv = ["due.py", *args]
    try:
        with contextlib.redirect_stdout(buf):
            rc = DUE.main()
    finally:
        sys.argv = _argv
    return rc, buf.getvalue()


print("\n[1] 判定顺序：停止 → 有没有在跑 → 才读到期的")
lines: list[str] = []
fx = FakeExec()
_old_exec = PEXEC._default
PEXEC.set_default(fx)
try:
    # 收工途中：连到期表都不该读。transient 单元不属于主进程，
    # "急停"如果只停推进器自己，维护会在人按下停止之后继续调模型、继续写盘。
    d = FakeDue(DUE_TASK)
    r = LOOPD.idle_maintenance(due=d, log=lines.append,
                               stopped=lambda: True, busy=lambda: False,
                               spawn=lambda _d, t: (True, t["name"]))
    check("停止中一律不派活（也不读到期表）", r == "" and d.calls == [],
          f"{r!r}｜{d.calls}")

    # 已经有一件在跑：不派第二件。timer 的死因就是并行两件抢同一份磁盘和额度。
    d = FakeDue(DUE_TASK)
    r = LOOPD.idle_maintenance(due=d, log=lines.append, busy=lambda: True,
                               spawn=lambda _d, t: (True, t["name"]))
    check("已有维护在跑时不派第二件（也不读到期表）",
          r == "" and d.calls == [], f"{r!r}｜{d.calls}")

    # 没在跑、也没到期：安静返回，不打日志。
    lines.clear()
    d = FakeDue(None)
    r = LOOPD.idle_maintenance(due=d, log=lines.append, busy=lambda: False,
                               spawn=lambda _d, t: (True, t["name"]))
    check("没到期就什么都不做（不刷日志）",
          r == "" and d.calls == ["next_due"] and lines == [], f"{r!r}｜{lines}")

    # 正常派发：返回任务名，日志里要看得见"派到哪去了、去哪看进度"。
    lines.clear()
    d = FakeDue(DUE_TASK)
    r = LOOPD.idle_maintenance(due=d, log=lines.append, busy=lambda: False,
                               spawn=lambda _dd, t: (True, "agent-due.service"))
    check("到期就派出去，并把任务名还给调用方（循环据此立刻再看一眼）",
          r == "backup", f"{r!r}")
    check("日志说清派给了哪个单元（不然没人知道去哪看进度）",
          any("agent-due" in x and "backup" in x for x in lines), " | ".join(lines))

    # 到期表读不出：跳过本轮并说明。**不能抛**——抛上去整条 topic 流程就停了，
    # 而"这张表今天读不出"和"这批产物有缺陷"完全不是一回事。
    lines.clear()
    r = LOOPD.idle_maintenance(due=FakeDue(raises=True), log=lines.append,
                               busy=lambda: False)
    check("到期表抛异常时返回空并记录原因（不许把主循环带下去）",
          r == "" and any("到期检查失败" in x for x in lines), " | ".join(lines))

    # 派不出去：返回空 + 说明，下一轮重试。维护不是正确性问题，
    # 但它坏了必须看得见，否则又是"备份停了两天而 doctor 全绿"。
    lines.clear()
    r = LOOPD.idle_maintenance(due=FakeDue(DUE_TASK), log=lines.append,
                               busy=lambda: False,
                               spawn=lambda _d, t: (False, "Failed to connect to bus"))
    check("派不出去时记一条，并且不谎报成功",
          r == "" and any("派不出去" in x and "bus" in x for x in lines),
          " | ".join(lines))

    print("\n[2] 服务层状态解析（S3b：services.status，不再伪造 systemctl 输出）")
    _orig_status = SVC.status

    def _fake_status(out: str):
        def _status(unit):
            if out in ("active", "activating", "reloading"):
                return types.SimpleNamespace(
                    active=True, installed=True, substate=out, detail="")
            if out in ("inactive", "failed", "deactivating"):
                # S3a 的 Linux 后端在非运行态不回填 substate；failed 由
                # failed_units() 单独补，这里 due_busy 只关心是否在跑。
                return types.SimpleNamespace(
                    active=False, installed=True, substate="", detail="installed")
            # 总线不可达/输出无法识别：active 与 installed 都是 None。
            return types.SimpleNamespace(
                active=None, installed=None, substate="",
                detail="systemd bus unavailable")
        return _status

    for out, expect in (("active", True), ("activating", True),
                        ("inactive", False), ("failed", False),
                        ("unknown", False)):
        SVC.status = _fake_status(out)
        check(f"state={out} → busy={expect}",
              LOOPD.due_busy() is expect, str(LOOPD.due_busy()))
    SVC.status = _fake_status("unknown")
    check("总线不可达（active=None）解析成 unknown——把'查不到'读成'没在跑'会每秒再派一件",
          LOOPD.due_state() == "unknown", LOOPD.due_state())

    fe = FakeExec(0, "")
    PEXEC.set_default(fe)
    okp, where = LOOPD.spawn_due(FakeDue(), DUE_TASK)
    argv = fe.argvs[0] if fe.argvs else []
    joined = " ".join(argv)
    check("派发成功时说出单元名", okp is True and LOOPD.DUE_UNIT in where, where)
    check("用 systemd-run --user 且带 --collect（跑完自动清掉，due_busy 才有干净读数）",
          argv[:4] == ["systemd-run", "--user", "--quiet", "--collect"], joined[:120])
    check("单元名固定：一次只跑一件，'现在有没有维护在跑'必须有一个确定问法",
          f"--unit={LOOPD.DUE_UNIT}.service" in argv, joined[:260])
    check("Nice 压低优先级：派出去之后就归 systemd 管了，"
          "'维护让路给真实工作'只能在派这一刻兑现",
          "--property=Nice=10" in argv, joined[:260])
    check("-- 之后就是 `python3 <due 文件> force <name> --reason <文本>`，"
          "前面留一个 `--` 分隔（理由里带空格与中文，不许被当成服务属性解析）",
          argv[-7] == "--" and argv[-5:] == [str(Path(FakeDue.__file__).resolve()),
                                             "force", "backup", "--reason", argv[-1]],
          " ".join(argv[-7:])[:260])
    check("跑的是**传进来的那个** due 文件，不是拼出来的路径"
          "（拼路径会出现'查的是一张表、跑的是另一张'）",
          str(Path(FakeDue.__file__).resolve()) in argv, " ".join(argv[-6:])[:200])
    check("命令用绝对路径的 python（transient 单元不继承派发者的环境，"
          "systemd-run 的 env 实测只有 HOME）",
          Path(argv[-6]).is_absolute(), argv[-6])
    check("理由带上'推进器派发'和到期原因（事后能还原这件为什么做的）",
          any("推进器派发" in x and "63h" in x for x in argv), str(argv[-1])[:200])
    check("描述里带任务名（查单元状态时一眼看到是谁在跑）",
          any(x.startswith("--description=") and "backup" in x for x in argv),
          " ".join(x for x in argv if x.startswith("--description"))[:120])

    PEXEC.set_default(FakeExec(1, "Unit agent-due.service was already loaded"))
    okp, where = LOOPD.spawn_due(FakeDue(), DUE_TASK)
    check("单元名已被占用时不谎报派出（busy 漏判时的第二道证据）",
          okp is False and "already loaded" in where, f"{okp}｜{where}")

    PEXEC.set_default(FakeExec(127, ""))
    okp, where = LOOPD.spawn_due(FakeDue(), DUE_TASK)
    check("systemd-run 不存在时说不清也不崩", okp is False, f"{okp}｜{where}")
finally:
    # 全局执行端口必须还原：它是进程级单例，留着假端口，后面每个在同一进程里
    # 跑的真测试都会把命令"跑"进一个空列表——本文件第一版就因此让 [3] 的
    # fixture 任务拿到 rc=127（假的"命令不存在"），而断言看起来像业务失败。
    PEXEC.set_default(_old_exec)
    if "_orig_status" in globals():
        SVC.status = _orig_status

print("\n[3] 到期表的口径（doctor 的新闸门靠这些字段判红）")
# 账本、事件目录和工作目录都换成临时目录：这一节会真写 due.json、真起一个
# 子进程，绝不碰生产那份。`STACK` 不换的话 fixture 会 `cwd=~/agent-stack`
# ——在没有那个目录的机器上 rc=126，看起来像"维护跑失败了"，其实是没目录。
_real_state, _real_events, _real_stack = DUE.STATE, DUE.EVENTS, DUE.STACK
DUE.STATE = tmp / "due.json"
DUE.EVENTS = tmp / "events"
DUE.STACK = tmp
DUE.TASKS["fixture"] = {"every_h": 6, "cmd": [sys.executable, "-c",
                                              "print('hi from fixture')"],
                        "timeout": 30, "why": "测试用，不碰生产"}
try:
    DUE.STATE.write_text(json.dumps({
        "backup": {"last_run": "2026-01-01 00:00:00", "last_rc": 0}}),
        encoding="utf-8")
    rc, out = _due_main(["status", "--json"])
    rows = json.loads(out)
    check("status --json 每行都带 overdue_h / every_h / due / name"
          "（doctor 判红要有可读字段）",
          rc == 0 and bool(rows) and all({"overdue_h", "every_h", "due", "name"}
                                         <= set(x) for x in rows),
          json.dumps(rows[:1], ensure_ascii=False))
    bk = next(x for x in rows if x["name"] == "backup")
    check("到期时 overdue_h 是真实小时数（'超过一个整周期'靠它）",
          bk["due"] is True and isinstance(bk["overdue_h"], (int, float)),
          json.dumps(bk, ensure_ascii=False))
    nr = next(x for x in rows if x["name"] == "queue_gc")
    check("从未跑过的 overdue_h=None（比任何数字都严重，不能是 0）",
          nr["due"] is True and nr["overdue_h"] is None,
          json.dumps(nr, ensure_ascii=False))

    # 派发路径就是 `force <name> --reason …`；用的是 fixture 任务，
    # 绝不真跑备份/队列 GC。rc 必须是 0：这一条同时证明"账本写的是真跑完的结果"。
    rc, _ = _due_main(["force", "fixture", "--reason", "推进器派发"])
    rec = json.loads(DUE.STATE.read_text(encoding="utf-8"))["fixture"]
    check("force --reason 把派发原因写进账本（否则事后全是'手动'）",
          rc == 0 and rec.get("reason") == "推进器派发"
          and rec.get("last_rc") == 0,
          json.dumps(rec, ensure_ascii=False))
    check("跑完留事件文件（日报/管理者读的是它，不是 due.json 的修改时间）",
          (DUE.EVENTS / "due-fixture.json").exists(),
          str(sorted(p.name for p in DUE.EVENTS.glob("*.json"))))
    _rc, _ = _due_main(["force", "fixture"])
    rec2 = json.loads(DUE.STATE.read_text(encoding="utf-8"))["fixture"]
    check("不带 --reason 仍记成'手动'（人跑的和维护派发的不是一回事）",
          rec2.get("reason") == "手动", json.dumps(rec2, ensure_ascii=False))
    rc, out = _due_main(["force", "no-such-task"])
    check("未知任务名被拒（派发路径不能把拼错的名字跑成成功）",
          rc == 1 and "没有这个任务" in out, out[:120])
    rc, out = _due_main(["force", "no-such-task", "--reason", "x"])
    check("带 --reason 也不改变'未知就拒'（参数解析不能把校验挤掉）",
          rc == 1, f"rc={rc}｜{out[:120]}")
finally:
    DUE.STATE, DUE.EVENTS, DUE.STACK = _real_state, _real_events, _real_stack
    DUE.TASKS.pop("fixture", None)

print("\n[4] 接线证明：推进器得问这张表（上次就是抄漏了这一句）")
_flow = ((ROOT / "scripts" / "flow.py").read_text(encoding="utf-8")
         + (ROOT / "scripts" / "flow_loop.py").read_text(encoding="utf-8"))  # loop 段迁 flow_loop，锚点查拼接


def _bodies(src: str) -> dict:
    """{函数名: 去掉 docstring 之后的函数体源码}。

    为什么要 AST：直接对整份文件做 `in` 判断会把**说明为什么改**的那段文档
    字符串当成代码——本文件第一版就因此红了一次，理由是"conductor 还在就地
    阻塞跑维护"，而那句话其实出现在它自己的 docstring 里。一个会把注释读成
    代码的闸门，同样会把注释里的"已修复"读成修复。

    只用在"这句话同时可能出现在散文里"的断言上；`stop.wait(...)` 那种
    精确到括号的行级钉子留在原文上查（`ast.unparse` 会把 `""` 规范化成 `''`、
    会把多余的括号去掉，按它的输出比字符串是必输的）。
    """
    out: dict[str, str] = {}
    for n in ast.walk(ast.parse(src)):
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = [x for x in n.body
                if not (isinstance(x, ast.Expr)
                        and isinstance(x.value, ast.Constant)
                        and isinstance(x.value.value, str))]
        out[n.name] = ast.unparse(ast.Module(body=body, type_ignores=[]))
    return out


check("v3 的空转分支调 idle_maintenance（缺一行 = 切引擎 = 停掉全部维护）",
      "LOOPD.idle_maintenance(" in _flow,
      "flow.py 里没有调用点 → 切到 v3 就等于停掉全部维护")
check("v3 只在**没产出**那一支调（维护让路给真实工作）",
      '"" if out else LOOPD.idle_maintenance(' in _flow, "调用条件不对")
check("v3 把停止旗交给它（transient 单元不随主进程死，只能靠不派）",
      "stopped=lambda: stop.is_set() or LOOPD.halted()" in _flow, "没传 stopped")
check("派出去之后立刻再看一眼（可能同时到期几件）",
      "stop.wait(1 if (out or did) else nap)" in _flow, "睡眠条件没带维护结果")

_runner_src = (ROOT / "src" / "agent_stack" / "flow" / "runner.py").read_text(
    encoding="utf-8")
_rb = _bodies(_runner_src)
_fb = _bodies(_flow)
check("忙时维护钩子真有调用点（以前只在 Context 挂着、run_once 从没调用）",
      "ctx.maintenance()" in _rb.get("run_once", ""),
      "runner.run_once 没有调用 ctx.maintenance()")
check("flow 的忙时钩子自节流（maint_last，5 分钟一次）且保留 4h 门槛",
      "maint_last" in _fb.get("_busy_maintenance", "")
      and "min_overdue_h=4.0" in _fb.get("_busy_maintenance", ""),
      "_busy_maintenance 没有节流状态")
check("暂停容器的控制面步进相位没变不进 out（不把暂停稳态当忙空转）",
      "if control and t2.phase == t.phase" in _rb.get("_step_one", ""),
      "runner._step_one 缺少稳态控制步不进 out 的门")

print("\n[5] drift_check：投递≠生效那道闸门现在有人开了")
dc = DUE.TASKS.get("drift_check")
check("到期表里登记了 drift_check（`install.sh --check` 原来没有任何自动调用点）",
      dc is not None, str(sorted(DUE.TASKS)))
check("跑的是 install.sh --check", dc is not None
      and any(x.endswith("install.sh") for x in dc["cmd"])
      and "--check" in dc["cmd"], json.dumps(dc, ensure_ascii=False))
check("**必须**带 --check：这条路径会在任何空闲时刻跑，不带就是把配置写回去、"
      "把服务重启一遍，而那时 topic 可能正跑到一半",
      dc is not None and "--check" in dc["cmd"], json.dumps(dc, ensure_ascii=False))
check("超时有兜底（只读检查正常 1.6s，给它 180s 已经宽到不会误杀）",
      dc is not None and 0 < int(dc["timeout"]) <= 300, str(dc))
_doc = (ROOT / "bin" / "agent-stack").read_text(encoding="utf-8")
check("doctor 会读到期表的 rc 并且对 drift 报红（跑了但失败，与没人跑是两回事）",
      "*drift_check*" in _doc and "投递≠生效" in _doc, "doctor 里没有 drift 那条红路径")
check("doctor 分得开'积压（agent-due 正在跑一件）'和'没人做（钩子断了）'——"
      "否则一件 3600s 的全量探活会让这一行永远假红，而永远红的一行等于没有这一行",
      "到期维护积压" in _doc and "没人做" in _doc, "只有一种口径")
check("doctor 用 --json 的字段而不是 grep 表格（表格列宽一改判定就失效）",
      'due.py" status --json' in _doc or "status --json" in _doc, "没走 --json")

print("\n[G] 饥饿保护：忙系统的维护兜底（min_overdue_h）")
# 2026-11-09 07:47 机器重启后推进器连忙 17h：重试/自愈链让 out 永远非空，
# "只有没活才派维护"就成了"永远不派"——旧账超期 17-58h，manager_patrol 从未
# 跑过。忙时的第二个调用点用 min_overdue_h 区分"没到期"和"饿过头"。
_hungry = {"name": "backup", "reason": "距上次 30h", "age_h": 30.0, "need_h": 18.0}
r = LOOPD.idle_maintenance(due=FakeDue(_hungry), log=lines.append,
                           busy=lambda: False,
                           spawn=lambda _d, t: (True, t["name"]),
                           min_overdue_h=24.0)
check("超期 12h < 阈值 24h → 不派（让位给真实工作）", r == "", f"{r!r}")
_hot = {"name": "backup", "reason": "距上次 63h", "age_h": 87.0, "need_h": 18.0}
r = LOOPD.idle_maintenance(due=FakeDue(_hot), log=lines.append,
                           busy=lambda: False,
                           spawn=lambda _d, t: (True, t["name"]),
                           min_overdue_h=24.0)
check("超期 69h ≥ 阈值 → 忙时也派", r == "backup", f"{r!r}")
_never = {"name": "manager_patrol", "reason": "从未跑过", "age_h": 1e9, "need_h": 2.0}
r = LOOPD.idle_maintenance(due=FakeDue(_never), log=lines.append,
                           busy=lambda: False,
                           spawn=lambda _d, t: (True, t["name"]),
                           min_overdue_h=24.0)
check("从未跑过（age_h=1e9）→ 忙时优先派", r == "manager_patrol", f"{r!r}")
r = LOOPD.idle_maintenance(due=FakeDue(_hungry), log=lines.append,
                           busy=lambda: False,
                           spawn=lambda _d, t: (True, t["name"]),
                           min_overdue_h=0.0)
check("min_overdue_h=0 保持原语义：到期就派，不问超期程度", r == "backup", f"{r!r}")
_short = {"name": "manager_patrol", "reason": "距上次 6h", "age_h": 6.0, "need_h": 1.5}
r = LOOPD.idle_maintenance(due=FakeDue(_short), log=lines.append,
                           busy=lambda: False,
                           spawn=lambda _d, t: (True, t["name"]),
                           min_overdue_h=24.0)
check("短周期按 2×周期 提前强派（超期 4.5h ≥ min(24, 3h)——绝对 24h 口径下永远轮不到）",
      r == "manager_patrol", f"{r!r}")
_mid = {"name": "nightly_report", "reason": "距上次 24.3h", "age_h": 24.3, "need_h": 9.0}
r = LOOPD.idle_maintenance(due=FakeDue(_mid), log=lines.append,
                           busy=lambda: False,
                           spawn=lambda _d, t: (True, t["name"]),
                           min_overdue_h=24.0)
check("9h 周期超期 15.3h（1.7 个周期）< 2×9h → 仍让位（门槛不是越严越好）",
      r == "", f"{r!r}")
_long = {"name": "nightly_report", "reason": "距上次 28h", "age_h": 28.0, "need_h": 9.0}
r = LOOPD.idle_maintenance(due=FakeDue(_long), log=lines.append,
                           busy=lambda: False,
                           spawn=lambda _d, t: (True, t["name"]),
                           min_overdue_h=24.0)
check("9h 周期超期 19h ≥ 2×9h → 忙时强派（错过两个节拍就是饿过头）",
      r == "nightly_report", f"{r!r}")
check("flow 忙时真的挂了饥饿保护分支（防以后被当冗余删掉）",
      "min_overdue_h=24.0" in _flow, "flow.py 没有饥饿保护调用点")

from unittest.mock import patch

with patch.object(DUE, "TASKS", {
    "long": {"every_h": 24, "cmd": [], "timeout": 1, "why": "long"},
    "short": {"every_h": 2, "cmd": [], "timeout": 1, "why": "short"},
}), patch.object(DUE, "_load", return_value={}), \
        patch.object(DUE, "_event_due", return_value=set()), \
        patch.object(DUE, "_scale", return_value=1.0), \
        patch.object(DUE, "_age_h", side_effect=lambda name, st: {"long": 46, "short": 7}[name]):
    r = LOOPD.idle_maintenance(due=DUE, busy=lambda: False,
                               spawn=lambda _d, t: (True, t["name"]),
                               min_overdue_h=24.0)
    check("未达强派门槛的长周期任务不能挡住已饥饿的短周期任务",
          r == "short", repr(r))
    r = LOOPD.idle_maintenance(due=DUE, busy=lambda: False,
                               spawn=lambda _d, t: (True, t["name"]))
    check("空闲时仍优先最超期任务", r == "long", repr(r))

print("\n[6] 状态卡：life 目录不存在时也会自建并写出（首次部署/新 HOME）")
_ss_task = DUE.TASKS.get("system_status")
check("到期表里登记了 system_status", _ss_task is not None,
      str(sorted(DUE.TASKS)))
_ss_path = ROOT / "scripts" / "system_status.py"
check("状态卡脚本存在", _ss_path.is_file(), str(_ss_path))
_sstmp = tempfile.mkdtemp(prefix="status-card-")
_old_home = os.environ.get("AGENT_STACK_HOME")
_old_life = os.environ.get("AGENT_STACK_LIFE_DIR")
try:
    _fresh_life = Path(_sstmp) / "no" / "such" / "life"
    os.environ["AGENT_STACK_HOME"] = str(Path(_sstmp) / "home")
    os.environ["AGENT_STACK_LIFE_DIR"] = str(_fresh_life)
    _spec = importlib.util.spec_from_file_location("_system_status_t", _ss_path)
    _mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    _rc = _mod.main()
    _card = _fresh_life / "SYSTEM-STATUS.md"
    check("life 目录不存在时自建并写出状态卡（不能 FileNotFoundError 了事）",
          _rc == 0 and _card.is_file()
          and "系统状态卡" in _card.read_text(encoding="utf-8"),
          f"rc={_rc} exists={_card.is_file()}")
    _card_txt = _card.read_text(encoding="utf-8") if _card.is_file() else ""
    import re as _re
    _refs = _re.findall(r"docs/[A-Za-z0-9_.\-/]+\.md", _card_txt)
    check("状态卡引用的文档都存在（失效引用=误导读卡的 agent）",
          bool(_refs) and all((ROOT / r).is_file() for r in _refs),
          f"refs={_refs}")
    check("状态卡不再写已删文档与过时 T3 口径",
          "SELF-EVOLUTION" not in _card_txt and "T3" not in _card_txt,
          _card_txt[-300:])
finally:
    for _k, _v in (("AGENT_STACK_HOME", _old_home),
                   ("AGENT_STACK_LIFE_DIR", _old_life)):
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v
    shutil.rmtree(_sstmp, ignore_errors=True)

print("\n[7] docscheck 代码→文档引用闸（负向：故意写失效引用必须红）")
from agent_stack.ops import docscheck as _DC  # noqa: E402
check("现仓 src/scripts 无失效 docs 引用（豁免表外）",
      _DC.stale_code_doc_refs(stack=ROOT) == [],
      str(_DC.stale_code_doc_refs(stack=ROOT))[:300])
_fx = Path(tempfile.mkdtemp(prefix="docscheck-fx-"))
try:
    (_fx / "src").mkdir(parents=True)
    (_fx / "scripts").mkdir()
    (_fx / "docs").mkdir()
    (_fx / "docs" / "REAL.md").write_text("# real\n", encoding="utf-8")
    (_fx / "src" / "a.py").write_text(
        "# 见 docs/REAL.md 与 docs/GONE.md\n"
        "# 交付物 docs/media-evidence.md 豁免\n", encoding="utf-8")
    _hits = _DC.stale_code_doc_refs(stack=_fx)
    check("负向 fixture：失效引用被抓、真文档与豁免交付物不误报",
          len(_hits) == 1 and "docs/GONE.md" in _hits[0]["title"]
          and _hits[0]["id"] == "code-stale-doc-ref", str(_hits))
finally:
    shutil.rmtree(_fx, ignore_errors=True)

print("\n" + "=" * 52)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("test_due_dispatch 通过")
