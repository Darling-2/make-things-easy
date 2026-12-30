#!/usr/bin/env python3
"""engine.py —— "谁在开车"的判定与跨引擎租约。

这块逻辑本身很薄，但它管的是**最贵的一种事故**：两个推进器同时认领同一批
topic。而"别让两个同时跑"原先只写在 `systemd/agent-flow.service` 的注释里，
同时 `agent-bridge` 收到 CONDUCT 就硬起 conductor、`supervisor` 盯着 conductor
的 pidfd 并在它退出时拉起来 —— 注释拦不住任何一个。

这里钉七件事：
  1. systemd 输出的分类：连不上总线**不等于**没在跑，`systemctl` 不存在也
     不等于"有总线、状态怪"（判不了要说"判不了"）。
  2. `resolve()` 的选车次序，以及三种矛盾状态必须 `degraded` + 说清原因。
  3. 租约的互斥：占着就不给第二个人；放掉才给；内容截断重写不留尾巴。
  4. 日报按引擎分档，档位必须与 `ENGINE_UNITS` 一致。
  5. 静态：除 engine.py 之外，任何 .py 的**字符串常量**里不许出现单元名
     （docstring 不算）；shell 里出现了也只许是兜底值，不许当命令参数
     ——否则"唯一事实源"只是一句自我声明。
  6. 换引擎 = 换账本：`state_file()` 跟着 `resolve()` 走，两本账不能同名；
     急停旗则**必须**同名（一面旗对所有引擎成立）。
  7. 部署 ≠ 生效：`running_stale()` 判"跑着的进程比它的代码旧"。范围两头都要钉：
     只看 `ExecStart` 那个壳会漏（v3 正文全在 `src/`，见 [10]）；拿整个仓库当
     范围会造**假警报**（谁都 import 不到的独立进程脚本让三个常驻单元各喊一次，
     见 [11] `unit_sources`）；而"精确"自己也有两种错法——仓库外那个**存在且读
     不动**的入口（Hermes 的二进制）不等于我们有抓不到的动态装载，`plugins/`
     也不是我们进程按名字找得到的包根（见 [11b] 与真仓库那几条）。
     四种状态里"读不到"永远是 `unknown`，**绝不
     退化成 current**——2026-11-04 那次切换就是被一个跑着旧代码的看门狗在
     1 秒内撤销的，而当时 `git diff` 干净、md5 一致、全量测试全绿。

租约使用 POSIX `fcntl.flock`，因此在 Linux 与 macOS 上都可真实运行；
Windows 仍由文件锁端口的平台实现决定。systemd 命令全部通过注入的假
runner 验证，不依赖本机用户总线。
"""

from __future__ import annotations

import ast
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.ops import engine as EN                                # noqa: E402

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


def fake_run(states: dict, bus: bool = True):
    """假 systemctl：`states` 是 {单元名: (enabled输出, active输出)}。"""
    def run(argv, timeout=10.0):
        if argv[:3] == ["systemctl", "--user", "is-system-running"]:
            return ((0, "running") if bus
                    else (1, "Failed to connect to bus: No such file or directory"))
        kind, unit = argv[2], argv[3]
        if unit not in states:
            return (4, "not-found") if kind == "is-enabled" else (3, "inactive")
        e, a = states[unit]
        out = e if kind == "is-enabled" else a
        yes = EN._ENABLED_YES if kind == "is-enabled" else EN._ACTIVE_YES
        return (0 if out in yes else 3, out)
    return run


FLW = EN.ENGINE_UNITS["flow"]
LEG = "agent-conductor.service"  # 已退役单元：仅当 systemctl 分类与租约互斥的样本名

print("\n[1] systemctl 输出的分类：判不了 ≠ 没在跑")
for out, want in (("enabled", True), ("enabled-runtime", True), ("static", True),
                  ("disabled", False), ("masked", False), ("not-found", False)):
    check(f"is_enabled({out!r}) = {want}",
          EN.is_enabled(LEG, run=lambda a, t=10.0, o=out: (0 if want else 3, o)) is want,
          str(EN.is_enabled(LEG, run=lambda a, t=10.0, o=out: (0 if want else 3, o))))
for out, want in (("active", True), ("activating", True), ("reloading", True),
                  ("inactive", False), ("failed", False)):
    check(f"is_active({out!r}) = {want}",
          EN.is_active(LEG, run=lambda a, t=10.0, o=out: (0 if want else 3, o)) is want)
# **这一条是"报表说谎"的根源**：连不上总线时输出是一句话，不是 disabled。
for out in ("Failed to connect to bus: No such file or directory",
            "Connection reset by peer", ""):
    check(f"连不上/空输出（{out[:24]!r}）判为 None，不判为 False",
          EN.is_enabled(LEG, run=lambda a, t=10.0, o=out: (1, o)) is None,
          str(EN.is_enabled(LEG, run=lambda a, t=10.0, o=out: (1, o))))

print("\n[2] resolve：意图（enable）优先，事实（active）纠偏")
r = EN.resolve(run=fake_run({FLW: ("enabled", "active")}))
check("启用的引擎就是司机（意图优先）", r["engine"] == "flow" and r["unit"] == FLW, json.dumps(r, ensure_ascii=False))
check("正常状态不 degraded", r["degraded"] is False and r["why"] == "", r["why"])
r = EN.resolve(run=fake_run({FLW: ("enabled", "inactive")}))
check("已启用但还没 start → running=False（不谎称在跑）",
      r["engine"] == "flow" and r["running"] is False, json.dumps(r, ensure_ascii=False))
r = EN.resolve(run=fake_run({FLW: ("disabled", "active")}))
check("没启用但在跑（手工 start）→ 认它，且 degraded",
      r["engine"] == "flow" and r["degraded"] is True, json.dumps(r, ensure_ascii=False))
check("原因说清'没启用'", "没启用" in r["why"], r["why"])
r = EN.resolve(run=fake_run({FLW: ("disabled", "inactive")}))
check("什么都没有 → 出厂默认 + degraded + running=False",
      r["engine"] == EN.DEFAULT_ENGINE and r["degraded"] is True and r["running"] is False,
      json.dumps(r, ensure_ascii=False))
r = EN.resolve(run=fake_run({}, bus=False))
check("没总线 → 不假装知道在跑（running=None）",
      r["engine"] == EN.DEFAULT_ENGINE and r["running"] is None and r["degraded"] is True,
      json.dumps(r, ensure_ascii=False))
check("没总线时原因写明'无从判定'", "无 systemd" in r["why"], r["why"])
check("has_bus 认得'连不上'", EN.has_bus(run=fake_run({}, bus=False)) is False)
check("has_bus 认得 degraded 总线（那是状态不是断连）",
      EN.has_bus(run=lambda a, t=10.0: (1, "degraded")) is True)
# `rc == -1` 是 `_sh` 没跑成命令（**systemctl 这个二进制不存在**或超时），
# 不是总线状态。以前只看输出前缀，FileNotFoundError 会掉进"一个没列出的
# 状态"→ 判为有总线 → 在没有 systemd 的机器上走进错误分支并给出自信的答案。
check("systemctl 不存在（rc=-1）判为没总线，不判为'有但状态怪'",
      EN.has_bus(run=lambda a, t=10.0: (
          -1, "FileNotFoundError: [Errno 2] No such file or directory: 'systemctl'")) is False)
check("超时同样算问不到（不是'总线在，只是慢'）",
      EN.has_bus(run=lambda a, t=10.0: (-1, "TimeoutExpired")) is False)

print("\n[3] 租约：占着就不给，放掉才给")
tmp = Path(tempfile.mkdtemp(prefix="engine-lease-"))
os.environ["AGENT_STACK_HOME"] = str(tmp)
check("lease_path 跟着 AGENT_STACK_HOME 走（import 之后改也算）",
      EN.lease_path() == tmp / "life" / "loop.lease", str(EN.lease_path()))
check("认领之前租约目录还不存在（下面的绿灯不是靠残留状态拿到的）",
      EN.lease_path().parent.exists() is False)
h1 = EN.claim("flow")
check("第一次认领成功", h1 is not None)
check("claim 自己把 life/ 建出来（不该由调用方负责 mkdir）",
      EN.lease_path().parent.is_dir())
check("占着时第二个人拿不到", EN.claim("legacy") is None)
d = EN.holder()
check("holder 报出占用者是谁", d.get("loop") == "flow" and d.get("pid") == os.getpid(),
      json.dumps(d, ensure_ascii=False))
check("holder 带时间（运维要知道占了多久）", bool(str(d.get("at") or "")), json.dumps(d))
# 尾巴测试：先塞一段比 JSON 更长的垃圾，再 claim——不截断就会留下半行旧内容，
# 而 `holder()` 读到的是"新头旧尾"拼出来的假名字。
h1.close()
p = EN.lease_path()
p.write_text("x" * 400, encoding="utf-8")
h2 = EN.claim("legacy")
check("放掉之后可以重新认领", h2 is not None)
check("重写不留尾巴（holder 解析得干干净净）",
      EN.holder().get("loop") == "legacy" and set(EN.holder()) == {"loop", "pid", "at"},
      json.dumps(EN.holder(), ensure_ascii=False))
h2.close()
h3 = EN.claim("flow")
check("close 之后锁真的没了", h3 is not None)
check("进程内第二个 fd 也挡得住（flock 认的是打开描述，不是 pid）",
      EN.claim("flow") is None)
h3.close()
h4 = EN.claim("legacy")
check("全部释放后另一个引擎能上位", h4 is not None)
check("holder() 读不出时返回空 dict（不当成'没人占着'）",
      EN.holder(tmp / "nope.lock") == {})
h4.close()

print("\n[4] 日报：每个引擎都得有自己的读法，切换那天不许漏")


def assign_keys(rel: str, name: str) -> set[str]:
    """从源码里取一个 `name = {...}` 字典的**键名集合**。

    用 AST 而不是 import：`scripts/nightly-report.py` 顶层会拉一串运行时依赖，
    把它 import 进来等于让单元测试依赖那台机器的环境——单元测试要的是
    "这张表和那张表对齐了吗"，不需要日报真的跑起来。
    """
    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    for node in tree.body:
        if (isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == name for t in node.targets)
                and isinstance(node.value, ast.Dict)):
            return {k.value for k in node.value.keys
                    if isinstance(k, ast.Constant) and isinstance(k.value, str)}
    raise AssertionError(f"{rel} 里找不到 {name} = {{...}}")


specs = assign_keys("scripts/nightly-report.py", "_SPECS")
check("日报按引擎分档，档位与 ENGINE_UNITS 一模一样（加引擎忘了改日报=那天没报表）",
      specs == set(EN.ENGINE_UNITS), f"日报={sorted(specs)} 引擎={sorted(EN.ENGINE_UNITS)}")
check("日报只有 flow 一档（单引擎没有'上一任的账'）",
      specs == {"flow"}, str(sorted(specs)))

print("\n[5] 静态：单元名只许出现在 engine.py")


def code_strings(path: Path) -> list[str]:
    """该文件里的字符串常量，**排除 docstring**（注释与文档不是执行点）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    doc_nodes: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(
                    getattr(body[0], "value", None), ast.Constant) \
                    and isinstance(body[0].value.value, str):
                doc_nodes.add(id(body[0].value))
    return [n.value for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
            and id(n) not in doc_nodes]


hits: list[str] = []
targets = [p for p in list((ROOT / "scripts").glob("*.py"))
           + list((ROOT / "src" / "agent_stack").rglob("*.py"))]
for path in targets:
    if path.name == "engine.py":
        continue
    for s in code_strings(path):
        if "agent-conductor" in s or "agent-flow.service" in s:
            hits.append(f"{path.relative_to(ROOT).as_posix()}: {s[:60]!r}")
            break
check("没有任何 .py 的执行点硬编码推进器单元名", not hits, "; ".join(hits[:8]))
# 反向：证明这条扫描不是空转。engine.py 自己必须被抓到，而它的 docstring
# 里同样写着这两个名字（中文说明），那些**不该**算执行点。
_self = [s for s in code_strings(ROOT / "src" / "agent_stack" / "ops" / "engine.py")
         if "agent-conductor" in s or "agent-flow.service" in s]
check("扫描器真的抓得到单元名（不是空清单）", set(_self) == {FLW}, str(_self))
check("docstring 不算执行点（抓到的每个都是纯单元名）",
      all("\n" not in s and s.endswith(".service") for s in _self), str(_self)[:120])
check("扫描范围非空（scripts+src 至少 100 个文件，空清单会让上一条变假绿）",
      len(targets) > 100, f"{len(targets)} 个文件")

# shell 那一层用不了 AST，但它才是**真按下 systemctl 的地方**：以前
# `agent-conductor.service` 直接写在 bin/agent-stack 的 halt/resume/doctor
# 六处，`switch flow` 之后 status 还在盯 conductor、halt 停不掉真正在跑的那个。
# 所以这条锁延伸到 .sh：单元名只许出现在"问不出 engine 时的兜底"里。
_FALLBACK = ("|| echo", "|| printf", ":-")


def shell_offenders(path: Path) -> list[str]:
    out: list[str] = []
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        s = line.strip()
        if s.startswith("#"):
            continue                      # 注释与文档不是执行点
        hit = next((n for n in (FLW,) if n in line), "")
        if not hit:
            continue
        pre = line[: line.index(hit)]
        if not any(m in pre for m in _FALLBACK) or "systemctl" in pre:
            out.append(f"{path.name}:{i}: {s[:70]}")
    return out


_shell_hits = (shell_offenders(ROOT / "bin" / "agent-stack")
               + shell_offenders(ROOT / "install.sh"))
check("shell 不许把推进器单元名当命令参数（只许当兜底值）",
      not _shell_hits, "; ".join(_shell_hits[:6]))
# 反向探针：上面那条如果永远返回空清单，就又是一句自我声明。
# `echo "…agent-conductor.service"` 也要抓：屏幕上打一个从代码里来的名字、
# 而不是从 engine 问来的名字，切换之后一样会说谎，只是说得软一点。
probe_dir = Path(tempfile.mkdtemp(prefix="drift-probe-")) / "probe.sh"
for text, want in (("  systemctl --user start agent-flow.service\n", True),
                   ('  u="$(systemctl --user is-enabled agent-flow.service)"\n', True),
                   ('  echo "推进器: agent-flow.service"\n', True),
                   ("  for u in ${_loops:-agent-flow} agent-supervisor; do\n", False),
                   ("""print(" ".join(EN.LOOP_UNITS))' || echo agent-flow.service; }
""", False),
                   ("# 以前 agent-flow.service 写在六处\n", False)):
    probe_dir.write_text(text, encoding="utf-8")
    caught = bool(shell_offenders(probe_dir))
    check(f"探针 {text.strip()[:32]!r} → 该{'抓' if want else '放'}",
          caught is want, f"caught={caught} {shell_offenders(probe_dir)}")

print("\n[6] 表本身")
check("引擎表只有一个推进器（单引擎）", len(EN.ENGINE_UNITS) == 1 and set(EN.ENGINE_UNITS.values()) == {FLW})
check("反查表与正表一致", all(EN.UNIT_ENGINE[v] == k for k, v in EN.ENGINE_UNITS.items()))
check("默认引擎在表里", EN.DEFAULT_ENGINE in EN.ENGINE_UNITS)
check("__all__ 里没有拼错的名字（每个都真存在）",
      all(hasattr(EN, n) for n in EN.__all__),
      str([n for n in EN.__all__ if not hasattr(EN, n)]))

print("\n[7] 账本文件名与急停旗：换引擎要换账，急停要共用一面旗")
check("STATE_FILES 覆盖每个引擎（漏一个 = 那个引擎写盘时 KeyError 或读错本账）",
      set(EN.STATE_FILES) == set(EN.ENGINE_UNITS),
      f"{sorted(EN.STATE_FILES)} vs {sorted(EN.ENGINE_UNITS)}")
check("PERSONA 覆盖每个引擎（协作图/日报上的节点名）",
      set(EN.PERSONA) == set(EN.ENGINE_UNITS), str(sorted(EN.PERSONA)))
check("账本文件唯一（单引擎没有'上一任的账'可冒充）",
      set(EN.STATE_FILES.values()) == {"flow.json"})
check("state_file('flow') 落在 flow.json",
      EN.state_file("flow") == tmp / "life" / "flow.json", str(EN.state_file("flow")))
check("state_file() 不传引擎时跟着 resolve() 走（读侧与写侧同一个判定）",
      EN.state_file(run=fake_run({FLW: ("enabled", "active")})) == tmp / "life" / "flow.json",
      str(EN.state_file(run=fake_run({FLW: ("enabled", "active")}))))
check("不认识的引擎名退回出厂那本，不抛（调用方拿到文件名比崩掉有用）",
      EN.state_file("没有这个引擎") == tmp / "life" / EN.STATE_FILES[EN.DEFAULT_ENGINE])
check("halted() 指的就是 ~/life/HALTED（与 CLI/急停写的是同一个文件）",
      EN.halted() == tmp / "life" / "HALTED", str(EN.halted()))
for _e, _u in EN.ENGINE_UNITS.items():
    check(f"persona_for({_u}) 给得出名字（图上不能有个没名字的推进器）",
          EN.persona_for(_u) == EN.PERSONA[_e], EN.persona_for(_u))
check("非推进器单元没有 persona（返回空串，不是'conductor'）",
      EN.persona_for("agent-supervisor.service") == "",
      EN.persona_for("agent-supervisor.service"))

print("\n[8] 部署 ≠ 生效：跑着的进程可能比仓库旧")
# 这一节是 2026-11-04 补的，起因是一次**当场翻车**的切换：`git diff` 干净、
# 部署文件 md5 一致、全量测试 78 绿——三件事同时成立，而 supervisor 还是
# 两天前起的那版代码。它收到 pidfd 退出事件后按**自己那版**的答案把
# conductor 重新拉了起来，`switch flow` 一秒内被撤销，租约还在 legacy 手里。
# 上面三种证据没有一种能问出"内存里这份代码是哪天的"，所以判定要单独有。
WD = EN.WATCHDOG_UNIT
proc = Path(tempfile.mkdtemp(prefix="engine-proc-"))
scr = Path(tempfile.mkdtemp(prefix="engine-scr-")) / "supervisor.py"
scr.write_text("# 单元 ExecStart 指着的脚本\n", encoding="utf-8")
# 合成 /proc 替身是纯文件（fake_proc 按 HZ 写 tick），在 Windows 上也能读；
# 唯一的 POSIX 依赖是 os.sysconf 取时钟滴答。Windows 没有该调用，这里补一个
# 与 fake_proc 写入口径一致的只读常量桩（不改变被测的 mtime↔年龄判定）。
# 真实 Windows 进程年龄在 src 里没有 /proc/ps 兜底，见本节约末的契约断言。
if not hasattr(os, "sysconf"):
    os.sysconf = lambda name: 100 if name == "SC_CLK_TCK" else 0  # noqa: E731
HZ = os.sysconf("SC_CLK_TCK")
NOW = 1700000000.0          # 固定的"现在"：断言不许跟着墙钟漂


def fake_proc(pid: int, age_s: float, comm: str = "agent supervisor") -> None:
    """/proc 替身。把"已跑 age_s 秒"换算成开机起的时钟滴——与实现同一套单位，
    所以这里不需要知道本机 HZ 到底是 100 还是别的。"""
    up = 9000.0
    d = proc / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    fields = ["S"] + ["0"] * 18 + [str(int((up - age_s) * HZ))]
    (d / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n",
                            encoding="utf-8")
    (proc / "uptime").write_text(f"{up} 12000.0\n", encoding="utf-8")


def fake_show(pid: int, exec_start: str, rc: int = 0):
    """假 `systemctl show -p MainPID|ExecStart`（只认这两个属性）。"""
    def run(argv, timeout=10.0):
        if argv[:4] == ["systemctl", "--user", "show", "-p"]:
            if argv[4] == "MainPID":
                return (rc, str(pid))
            if argv[4] == "ExecStart":
                return (0, exec_start)
        return (1, "")
    return run


def stale_of(pid, exec_start, age_s, mod_age_s, p=proc):
    """造一个"进程跑了 age_s 秒、脚本 mod_age_s 秒前被改过"的场景。"""
    fake_proc(pid, age_s)
    os.utime(scr, (NOW - mod_age_s, NOW - mod_age_s))
    return EN.running_stale(WD, run=fake_show(pid, exec_start), proc=p, now=NOW)


CMD_LINE = f"/usr/bin/python3 -u {scr} --loop"
# systemd 的 `show -p ExecStart --value` 打的不是裸命令行，而是内部结构体
# （2026-11-04 在设备上实测）。测试要用**真实长相**，否则解析器只在假数据上绿。
DUMP = ("{ path=/usr/bin/python3 ; argv[]=" + CMD_LINE +
        " ; ignore_errors=no ; start_time=[Wed 2026-11-04 04:49:33 +08] ;"
        " stop_time=[n/a] ; pid=3870033 ; code=(null) ; status=0/0 }")
r = stale_of(4242, DUMP, age_s=60, mod_age_s=30)
check("进程 60s、脚本 30s 前被改 → stale（内存里是旧代码）",
      r["state"] == "stale", json.dumps(r, ensure_ascii=False))
check("stale 的话点名'重启才生效'（光说旧没用，得给出动作）",
      "重启" in r["msg"], r["msg"])
check("报出 pid 与入口脚本（运维照着能直接查，不用自己拼命令）",
      r["pid"] == 4242 and r["script"] == str(scr) and r["age_s"] == 60,
      json.dumps(r, ensure_ascii=False))
r = stale_of(4242, DUMP, age_s=60, mod_age_s=120)
check("脚本比进程旧 → current（部署真的生效了）",
      r["state"] == "current", json.dumps(r, ensure_ascii=False))
check("current 不说'要重启'（不制造没人需要的动作）",
      "重启" not in r["msg"], r["msg"])
# 边界：改文件与起进程在同一刻 —— 加载的就是这份文件，算生效。
# 单独钉一条：比较符号写成 `<=` 会让每次"重启完立刻查"都报陈旧。
r = stale_of(4242, DUMP, age_s=60, mod_age_s=60)
check("同一刻（mod_age == age）算 current，不算 stale",
      r["state"] == "current", json.dumps(r, ensure_ascii=False))
# 服务没在跑：MainPID 给 "0"（inactive 的已知单元）或空（单元不存在）。
for pid_txt in ("0", ""):
    r = EN.running_stale(WD, run=lambda a, t=10.0, p=pid_txt:
                         (0, p) if a[4] == "MainPID" else (0, DUMP),
                         proc=proc, now=NOW)
    check(f"MainPID={pid_txt!r} → stopped（不是 current：没进程就谈不上代码新旧）",
          r["state"] == "stopped", json.dumps(r, ensure_ascii=False))
# 但 `rc != 0` **不是**"没在跑"：那一刻服务可能正跑着，只是问不到
# （cron / 不带 -t 的 ssh 里没有 XDG_RUNTIME_DIR）。报成 stopped 会给出
# 一个自信的绿灯，而这条判定存在的理由正是"别给绿灯"。
r = EN.running_stale(WD, run=fake_show(4242, DUMP, rc=1), proc=proc, now=NOW)
check("问不到 MainPID（rc≠0）→ unknown，不冒充 stopped",
      r["state"] == "unknown" and "MainPID" in r["msg"], json.dumps(r, ensure_ascii=False))
# 判不了的两条路：**读不到进程年龄**和**认不出入口脚本**。
r = EN.running_stale(WD, run=fake_show(4242, DUMP),
                     proc=Path(tempfile.mkdtemp(prefix="engine-empty-")), now=NOW)
check("/proc 里没有这个 pid → unknown，绝不退化成 current",
      r["state"] == "unknown", json.dumps(r, ensure_ascii=False))
if sys.platform == "win32":
    # Windows 无 /proc，且显式 proc 根之外也没有 ps 兜底：真实 pid 的年龄
    # 必须读不到（None），running_stale 据此返回 unknown。这是平台缺口的
    # 真实契约——不能用上面的合成 tick 桩冒充"Windows 能判进程新旧"。
    check("Windows 真实进程年龄无来源时 _proc_age=None（不臆造新旧）",
          EN._proc_age(4242, proc=None) is None,
          str(EN._proc_age(4242, proc=None)))
    rw = EN.running_stale(WD, run=fake_show(4242, DUMP), proc=None, now=NOW)
    check("Windows 年龄读不到时 running_stale=unknown（不是 current/stale）",
          rw["state"] == "unknown" and "年龄" in rw["msg"],
          json.dumps(rw, ensure_ascii=False))
r = stale_of(4242, f"/usr/bin/python3 {scr} --loop", age_s=60, mod_age_s=30)
r = EN.running_stale(WD, run=fake_show(4242, "/usr/bin/python3 /没有/这个.py"),
                     proc=proc, now=NOW)
check("入口脚本不存在 → unknown（不按单元名猜一个文件来判新旧）",
      r["state"] == "unknown" and "入口脚本" in r["msg"],
      json.dumps(r, ensure_ascii=False))
r = EN.running_stale(WD, run=lambda a, t=10.0: (1, "Failed to connect to bus"),
                     proc=proc, now=NOW)
check("systemctl 完全问不到 → unknown（四种状态之外没有第五种）",
      r["state"] == "unknown" and "不猜新旧" in r["msg"], json.dumps(r, ensure_ascii=False))
check("每个状态都给一句话（调用方直接打印，不许出现空 msg）",
      all(EN.running_stale(WD, run=fake_show(*a), proc=proc, now=NOW)["msg"]
          for a in ((0, DUMP), (4242, DUMP))), "有空 msg")

print("\n[9] 入口脚本从 ExecStart 认，进程年龄只用 /proc 的相对值")
check("script_of 取的是 ExecStart 里那个**存在的**文件",
      EN.script_of(WD, run=fake_show(1, DUMP)) == scr,
      str(EN.script_of(WD, run=fake_show(1, DUMP))))
check("ExecStart 指向不存在的文件 → 空 Path（不是最后一个参数）",
      EN.script_of(WD, run=fake_show(1, "/usr/bin/python3 /没有/这个.py")) == Path())
check("问不到 ExecStart → 空 Path，不抛",
      EN.script_of(WD, run=lambda a, t=10.0: (1, "Failed to connect to bus")) == Path())
check("参数里的 -u / -- 这类旗标不会被当成脚本路径",
      EN.script_of(WD, run=fake_show(1, CMD_LINE)) == scr)
check("裸命令行与 systemd 结构体两种长相认出来的是同一个文件",
      EN.script_of(WD, run=fake_show(1, CMD_LINE)) == EN.script_of(WD, run=fake_show(1, DUMP)) == scr,
      f"{EN.script_of(WD, run=fake_show(1, DUMP))} vs {scr}")
# 这一条是 2026-11-04 实测抓出来的真 bug：结构体里 `path=/usr/bin/python3`
# 也在同一行，"取第一个存在的文件"就会返回**解释器**——python3 永远比进程旧，
# 于是每次部署都报 current，这个判定当场变成假绿灯。
check("解释器存在也不许顶替脚本：只跑 -c 内联代码 → 空 Path",
      EN.script_of(WD, run=fake_show(1, '/usr/bin/python3 -c "print(1)"')) == Path(),
      str(EN.script_of(WD, run=fake_show(1, '/usr/bin/python3 -c "print(1)"'))))
daemon = scr.parent / "mydaemon"
daemon.write_text("# 编译型服务的入口\n", encoding="utf-8")
daemon.chmod(0o755)
check("编译型服务没有参数路径时，入口就是可执行文件本身",
      EN.script_of(WD, run=fake_show(1, f"{daemon} --watch")) == daemon,
      str(EN.script_of(WD, run=fake_show(1, f"{daemon} --watch"))))
check("ExecStart 里带引号的路径也认",
      EN.script_of(WD, run=fake_show(1, f"/usr/bin/python3 '{scr}'")) == scr)
fake_proc(5151, 123.0)
check("_proc_age 给的是相对秒数（不解析绝对时间戳，与开机时刻同一时基）",
      abs(EN._proc_age(5151, proc=proc) - 123.0) < 1.0, str(EN._proc_age(5151, proc=proc)))
fake_proc(5252, 60.0, comm="weird) comm")
check("comm 里有空格和右括号照样算得对（从**最后一个** ) 之后切）",
      abs(EN._proc_age(5252, proc=proc) - 60.0) < 1.0, str(EN._proc_age(5252, proc=proc)))
check("pid 不存在返回 None，不抛（状态页不该为一个查不到的进程崩）",
      EN._proc_age(999999, proc=proc) is None)
check("看门狗不是推进器（switch 停的是 LOOP_UNITS，不能顺手把它当司机停）",
      WD not in EN.LOOP_UNITS and WD.endswith(".service"), WD)
check("看门狗没有 persona（它不是五个角色之一，图上是基础设施）",
      EN.persona_for(WD) == "", EN.persona_for(WD))

print("\n[10] 只看入口脚本会把**包里的改动**永远报成 current")
# 2026-11-04 实测：往 `src/agent_stack/gateways/external/api.py` 加了一条
# `_HOWTO`，落盘 6 分钟之后 hermes-gateway（那时已跑 6.7 小时）仍被判 current；
# 同一天部署的 v3 正文改动也一样——`scripts/flow.py` 只是薄壳，正文全在
# `src/agent_stack/**`。判定只看 `ExecStart` 那个文件时，**最常改的那批文件
# 根本不在比较范围里**，于是每次部署都绿灯，而这条判定存在的理由恰恰是
# "别给绿灯"。这一节钉六件事：包里的新文件要能让服务变陈旧、编译产物与测试
# 不能算数、范围外的单元不许被我们的仓库牵连、以及怎么退回老语义。
repo = Path(tempfile.mkdtemp(prefix="engine-repo-"))
entry = repo / "scripts" / "loop.py"
entry.parent.mkdir(parents=True, exist_ok=True)
# 入口写成正经的薄壳：正文靠 import 进内存。[11] 那节按 import 闭包收窄范围，
# 一份"谁也没 import 谁"的假仓库会让收窄看起来像漏报。
entry.write_text("import agent_stack.gateways.api  # 正文在这里\n",
                 encoding="utf-8")
pkg = repo / "src" / "agent_stack" / "gateways" / "api.py"
pkg.parent.mkdir(parents=True, exist_ok=True)
pkg.write_text("# 正文：真正被 import 的就是这个\n", encoding="utf-8")


def _mtime(p: Path, age_s: float) -> None:
    os.utime(p, (NOW - age_s, NOW - age_s))


def _stale(pid: int, age_s: float, entry_age: float, pkg_age: float, **kw):
    fake_proc(pid, age_s)
    _mtime(entry, entry_age)
    _mtime(pkg, pkg_age)
    return EN.running_stale(WD, run=fake_show(pid, f"/usr/bin/python3 -u {entry}"),
                            proc=proc, now=NOW, root=repo, **kw)


r = _stale(6161, age_s=60, entry_age=120, pkg_age=30)
check("入口脚本比进程旧、但**包里的文件**比进程新 → stale",
      r["state"] == "stale", json.dumps(r, ensure_ascii=False))
check("点名的是那个真正改过的文件，不是入口壳",
      r["changed"].endswith("api.py") and "src/agent_stack" in r["msg"],
      f"changed={r['changed']}｜msg={r['msg']}")
check("话里给出动作（重启哪个单元），光说旧没用",
      "重启" in r["msg"] and WD in r["msg"], r["msg"])
r = _stale(6262, age_s=60, entry_age=120, pkg_age=300)
check("全部比进程旧 → current（不制造没人需要的重启）",
      r["state"] == "current" and r["changed"] == str(entry),
      json.dumps(r, ensure_ascii=False))
# 噪声控制：解释器自己会写 `__pycache__/*.pyc`，测试改了不需要重启任何服务。
# 这两类算进来的话，"部署后要重启"会变成"每次运行后都要重启"——一个永远红、
# 于是很快被人忽略的灯，和它要防的失守是同一类。
pyc = pkg.parent / "__pycache__" / "api.cpython-312.py"
pyc.parent.mkdir(parents=True, exist_ok=True)
pyc.write_text("x", encoding="utf-8")
_mtime(pyc, 5)
check("__pycache__ 不进比较范围，而包里的正文要进（解释器每次运行都写它）",
      pkg in EN.repo_sources(repo) and pyc not in EN.repo_sources(repo),
      str(EN.repo_sources(repo))[:200])
r = _stale(6363, age_s=60, entry_age=120, pkg_age=120)
check("只有 __pycache__ 比进程新 → 仍然 current",
      r["state"] == "current", json.dumps(r, ensure_ascii=False))
tst = repo / "tests" / "t.py"
tst.parent.mkdir(parents=True, exist_ok=True)
tst.write_text("# 测试\n", encoding="utf-8")
_mtime(tst, 5)
check("tests/ 不进比较范围（改测试不需要重启谁）",
      tst not in EN.repo_sources(repo))
r = _stale(6464, age_s=60, entry_age=120, pkg_age=120)
check("只有 tests/ 比进程新 → 仍然 current",
      r["state"] == "current", json.dumps(r, ensure_ascii=False))
# 范围之外不许牵连：入口不在这个仓库里的单元（比如 hermes 自己的服务），
# 我们的部署**不是**它的代码变更，把它判成 stale 会让人去重启一个无关进程。
r = _stale(6565, age_s=60, entry_age=120, pkg_age=5)
check("同一个场景不传 sources → stale（新语义确实接管了）",
      r["state"] == "stale", json.dumps(r, ensure_ascii=False))
r = _stale(6565, age_s=60, entry_age=120, pkg_age=5, sources=[])
check("传 sources=[] 退回只看入口的老语义（两种语义在同一次调用里各测各的）",
      r["state"] == "current", json.dumps(r, ensure_ascii=False))
outside = Path(tempfile.mkdtemp(prefix="engine-outside-")) / "daemon.py"
outside.write_text("# 别的仓库的入口\n", encoding="utf-8")
_mtime(outside, 120)
fake_proc(6666, 60.0)
_mtime(pkg, 5)                       # 我们的仓库刚刚部署过
r = EN.running_stale(WD, run=fake_show(6666, f"/usr/bin/python3 -u {outside}"),
                     proc=proc, now=NOW, root=repo)
check("入口在仓库外的单元不被我们的 mtime 牵连（不让人重启无关进程）",
      r["state"] == "current" and r["changed"] == str(outside),
      json.dumps(r, ensure_ascii=False))
# 上面那条的镜像：有一类单元**入口在外面、代码在里面**——hermes-gateway 跑
# hermes 自己的可执行文件，而它加载的插件 import 的是我们的 `src/`。
# 这类单元必须被仓库的部署判成 stale，否则外部工具改动永远显示"已生效"。
ext = EN.LOADED_UNITS[0]
fake_proc(6767, 60.0)
r = EN.running_stale(ext, run=fake_show(6767, f"/usr/bin/python3 -u {outside}"),
                     proc=proc, now=NOW, root=repo)
check("LOADED_UNITS 里的单元：入口在仓库外也按仓库的部署判新旧",
      r["state"] == "stale" and r["changed"].endswith("api.py"),
      json.dumps(r, ensure_ascii=False))
check("LOADED_UNITS 的长相与其余单元一致（都带 .service，shell 直接拿去问）",
      all(u.endswith(".service") for u in EN.LOADED_UNITS), str(EN.LOADED_UNITS))
check("推进器与看门狗不在 LOADED_UNITS 里（它们靠入口那条规则，不重复计入）",
      WD not in EN.LOADED_UNITS
      and not (set(EN.LOOP_UNITS) & set(EN.LOADED_UNITS)),
      f"{WD} / {EN.LOOP_UNITS}")

# ── [11] 全集会造出**假警报**：范围要按 import 闭包收窄，且不因收窄而漏报 ──
# 2026-11-04 实测：只改 `scripts/agent-bridge.py` 一个文件，doctor 同时喊
# `agent-flow`、`agent-supervisor`、`hermes-gateway` 三个单元"跑的是旧代码，
# 要重启"。三个都错：那个文件名带连字符，在 Python 里**不是合法模块名**，
# 任何常驻进程都 import 不到它，它只以自己的进程跑（`Type=oneshot`）。
# 天天被假警报喊的判定，最后一句真话也没人信——所以这一节两头都钉：
# 收窄真的发生（下面的 current），以及收窄**不许**漏掉真被装载的东西
# （动态装载放大、按路径载入的字面量、解析不动的文件按最大范围算）。
bridge = repo / "scripts" / "agent-bridge.py"
bridge.write_text("# 独立进程：只能被 systemd / subprocess 拉起来跑\n",
                  encoding="utf-8")
sib = repo / "scripts" / "sibling.py"
sib.write_text("# 名字合法，但入口没有 import 它\n", encoding="utf-8")
_mtime(bridge, 5)
_mtime(sib, 5)


def _rels(base: Path, paths) -> set[str]:
    """闭包结果换成相对写法；仓库外那部分留个记号，不让 `relative_to` 抛。

    变异跑里这不是洁癖：把"仓库外的入口不许种进闭包"那条判定拿掉，`unit_sources`
    会把 Hermes 的二进制自己端回来，`relative_to` 当场 ValueError → 整份测试崩在
    traceback 上，而变异要的是**指定的那条断言变红**。
    """
    out: set[str] = set()
    for p in paths:
        try:
            out.add(Path(p).relative_to(base).as_posix())
        except ValueError:
            out.add(f"<仓库外 {Path(p).name}>")
    return out


_clo = _rels(repo, EN.unit_sources(WD, entry, repo))
check("闭包里有入口本身和它真正 import 进去的正文",
      {"scripts/loop.py", "src/agent_stack/gateways/api.py"} <= _clo,
      str(sorted(_clo)))
check("带连字符的独立脚本进不了任何进程的闭包（Python 里它不是模块名）",
      "scripts/agent-bridge.py" not in _clo, str(sorted(_clo)))
check("没被 import 的兄弟脚本同样不在范围里",
      "scripts/sibling.py" not in _clo, str(sorted(_clo)))
r = _stale(6868, age_s=60, entry_age=120, pkg_age=120)
check("只改这两个脚本 → current（不再让三个无关单元各重启一次）",
      r["state"] == "current" and r["changed"] == str(entry),
      json.dumps(r, ensure_ascii=False))
# 反向探针：上面那条 green 必须是"范围收窄"带来的，不能是因为这两个文件
# 其实比进程旧。按全集（老语义）算一次，同样的时间线必须判成 stale。
r_all = EN.running_stale(
    WD, run=fake_show(6868, f"/usr/bin/python3 -u {entry}"), proc=proc,
    now=NOW, root=repo, sources=EN.repo_sources(repo))
check("反向探针：拿全集算同样时间线 → stale（证明上一条的 current 来自收窄）",
      r_all["state"] == "stale" and r_all["changed"].endswith(".py"),
      json.dumps(r_all, ensure_ascii=False))

# ── [11b] 仓库外那个入口**存在且读不动**时，不许当成"我们有动态装载" ──
# 上面那条"外部入口"用的是 `Path("/非/仓库/入口.py")`——它不存在，`seed()` 第一行
# 就跳过了，于是整条放大分支从来没被测过。真机不是这样：`hermes-gateway.service`
# 的 ExecStart 是 `~/.hermes/hermes-agent/.hermes/bin/hermes`，一个**存在**的、
# 不是 Python 的文件。老代码把它塞进闭包队列 → `ast.parse` 失败 → `escalate` →
# 整个包根都算这个进程的代码。后果是 2026-11-04 那条假警报：只改
# `src/agent_stack/ops/engine.py`，doctor 就喊 hermes-gateway 要重启——而按
# Hermes 自己的加载方式（`_load_directory_module` 把插件起名成
# `hermes_plugins.agent_stack`），那个进程里 `agent_stack` 绑的是 `src/`，
# engine 从来不在它的闭包里。
x_repo = Path(tempfile.mkdtemp(prefix="engine-external-entry-"))
x_shim = x_repo / "plugins" / "agent_stack" / "__init__.py"
x_body = x_repo / "src" / "agent_stack" / "body.py"
x_far = x_repo / "src" / "agent_stack" / "unrelated.py"
x_web = x_repo / "plugins" / "web" / "local_http" / "__init__.py"
for _p in (x_shim, x_body, x_far, x_web):
    _p.parent.mkdir(parents=True, exist_ok=True)
x_shim.write_text("import agent_stack.body\n", encoding="utf-8")
x_body.write_text("# shim 真正 import 进去的正文\n", encoding="utf-8")
x_far.write_text("# 谁也没 import 它\n", encoding="utf-8")
x_web.write_text("# Hermes 的另一份插件：只有放大时才该进来\n", encoding="utf-8")
x_out = Path(tempfile.mkdtemp(prefix="engine-outside-"))
ext_bin = x_out / "hermes"          # 存在、在仓库外、不是 Python
ext_bin.write_text("#!/bin/sh\nexec python3 - \"$@\"\n", encoding="utf-8")
_x = _rels(x_repo, EN.unit_sources(EN.LOADED_UNITS[0], ext_bin, x_repo))
check("仓库外那个读不动的入口只按 shim 算：没 import 的文件不许被端进来",
      {"plugins/agent_stack/__init__.py", "src/agent_stack/body.py"} <= _x
      and "src/agent_stack/unrelated.py" not in _x, str(sorted(_x)))
check("闭包里的每个文件都在这份仓库内（外部入口自己不进来，也不拽进一片）",
      not any(x.startswith("<仓库外") for x in _x), str(sorted(_x)))
fake_proc(7272, 60.0)
for _p, _a in ((ext_bin, 3000), (x_shim, 3000), (x_body, 3000),
               (x_web, 3000), (x_far, 5)):
    _mtime(_p, _a)
r = EN.running_stale(EN.LOADED_UNITS[0],
                     run=fake_show(7272, f"{ext_bin} gateway run"),
                     proc=proc, now=NOW, root=x_repo)
check("只改这个进程 import 不到的文件 → current（真机上这条曾经是 stale）",
      r["state"] == "current", json.dumps(r, ensure_ascii=False))
r_all = EN.running_stale(EN.LOADED_UNITS[0],
                         run=fake_show(7272, f"{ext_bin} gateway run"),
                         proc=proc, now=NOW, root=x_repo,
                         sources=EN.repo_sources(x_repo))
check("反向探针：全集算同一条时间线 → stale（上一条的 current 来自闭包，不是巧合）",
      r_all["state"] == "stale" and r_all["changed"].endswith("unrelated.py"),
      json.dumps(r_all, ensure_ascii=False))
x_shim.unlink()          # 合同不在盘上：判不出，按最大范围算（放大，不放行）
_x2 = _rels(x_repo, EN.unit_sources(EN.LOADED_UNITS[0], ext_bin, x_repo))
check("shim 缺失时放大，且外部入口那一格连 plugins/ 一起收（那目录真是 Hermes 读的代码）",
      {"src/agent_stack/unrelated.py", "plugins/web/local_http/__init__.py"} <= _x2,
      str(sorted(_x2)))
x_shim.write_text("import agent_stack.body\n", encoding="utf-8")

dyn_repo = Path(tempfile.mkdtemp(prefix="engine-dyn-"))
d_entry = dyn_repo / "scripts" / "loop.py"
d_entry.parent.mkdir(parents=True, exist_ok=True)
d_entry.write_text("import agent_stack.dynmod\nimport agent_stack.loader\n",
                   encoding="utf-8")
d_pkg = dyn_repo / "src" / "agent_stack"
d_pkg.mkdir(parents=True, exist_ok=True)
d_dyn = d_pkg / "dynmod.py"
d_dyn.write_text("import importlib\nNAME = 'x'\nimportlib.import_module(NAME)\n",
                 encoding="utf-8")
d_far = d_pkg / "faraway.py"          # 闭包抓不到，但动态名可能指到任何地方
d_far.write_text("# 没人 import 它\n", encoding="utf-8")
d_load = d_pkg / "loader.py"
d_load.write_text("import importlib.util\n"
                  "importlib.util.spec_from_file_location('m', 'loaded.py')\n",
                  encoding="utf-8")
d_lit = dyn_repo / "scripts" / "loaded.py"
d_lit.write_text("# 被按路径载入的那个脚本\n", encoding="utf-8")
_d = _rels(dyn_repo, EN.unit_sources(WD, d_entry, dyn_repo))
check("文件里有 import_module(变量) → 放大到整个 src/：宁可多报，不许漏报",
      "src/agent_stack/faraway.py" in _d, str(sorted(_d)))
check("放大只放大包根，不顺手把独立脚本也算进来",
      "scripts/agent-thing.py" not in _d and "scripts/loaded.py" in _d,
      str(sorted(_d)))
check("按路径装载的字面量（spec_from_file_location 的文件名）能被抓到",
      "scripts/loaded.py" in _d, str(sorted(_d)))
syn_repo = Path(tempfile.mkdtemp(prefix="engine-syntax-"))
s_entry = syn_repo / "scripts" / "loop.py"
s_entry.parent.mkdir(parents=True, exist_ok=True)
s_entry.write_text("import agent_stack.broken\n", encoding="utf-8")
s_pkg = syn_repo / "src" / "agent_stack"
s_broken = s_pkg / "broken.py"
s_broken.parent.mkdir(parents=True, exist_ok=True)
s_broken.write_text("def ((:\n", encoding="utf-8")      # 语法错，AST 读不动
s_far = s_pkg / "far.py"
s_far.write_text("# 读不懂不等于不需要重启\n", encoding="utf-8")
_s = _rels(syn_repo, EN.unit_sources(WD, s_entry, syn_repo))
check("闭包里的文件解析不动（语法错/编码怪）→ 按最大范围算",
      "src/agent_stack/far.py" in _s, str(sorted(_s)))

# `import a.b.c` 在解释器里会连着把 `a/__init__.py`、`a/b/__init__.py` 一起
# 装进内存。只算最末一级的那些人，会把"只改了包壳"的一次部署报成 current——
# 而包壳里往往是 re-export 和初始化，恰恰是最常跟着改的地方。
pre_repo = Path(tempfile.mkdtemp(prefix="engine-prefix-"))
p_entry = pre_repo / "scripts" / "loop.py"
p_entry.parent.mkdir(parents=True, exist_ok=True)
p_entry.write_text("import pkg_a.sub.deep\n", encoding="utf-8")
p_deep = pre_repo / "src" / "pkg_a" / "sub" / "deep.py"
p_deep.parent.mkdir(parents=True, exist_ok=True)
p_deep.write_text("# 最末一级\n", encoding="utf-8")
p_sub = p_deep.parent / "__init__.py"
p_sub.write_text("# 中间那层的包壳\n", encoding="utf-8")
p_top = p_deep.parent.parent / "__init__.py"
p_top.write_text("# 顶层包壳：re-export 在这儿\n", encoding="utf-8")
_p = _rels(pre_repo, EN.unit_sources(WD, p_entry, pre_repo))
check("import a.b.c 把每一级包壳都算进闭包（只算最末一级会漏掉改包壳的那次部署）",
      {"src/pkg_a/__init__.py", "src/pkg_a/sub/__init__.py",
       "src/pkg_a/sub/deep.py"} <= _p, str(sorted(_p)))
fake_proc(6969, 60.0)
_mtime(p_entry, 120)
_mtime(p_deep, 120)
_mtime(p_sub, 120)
_mtime(p_top, 5)                      # 只有顶层包壳刚刚被改
r = EN.running_stale(WD, run=fake_show(6969, f"/usr/bin/python3 -u {p_entry}"),
                     proc=proc, now=NOW, root=pre_repo)
check("只改包壳的那次部署也会被判陈旧（而不是'入口没动 → current'）",
      r["state"] == "stale"
      and Path(r["changed"]).as_posix().endswith("pkg_a/__init__.py"),
      json.dumps(r, ensure_ascii=False))

# 真仓库的三条不变量：收窄**确实发生**、bridge 那种独立脚本**确实不在**、
# 而 v3 正文与外部工具的入口文件**一个都不许漏**。
_r = EN._repo_root()
_real = _rels(_r, EN.unit_sources("agent-flow.service", _r / "scripts" / "flow.py", _r))
_all = _rels(_r, EN.repo_sources(_r))
_src = {x for x in _all if x.startswith("src/")}
check("真仓库：flow 的闭包比全集小（精确真的发生了，不是换个说法的全集）",
      0 < len(_real) < len(_all), f"{len(_real)} / {len(_all)}")
check("真仓库：src/ 一个都不许漏（v3 的正文全在那儿，2026-11-04 那两条 fix 的初衷）",
      _src <= _real, f"缺 {sorted(_src - _real)[:4]}")
check("真仓库：agent-bridge.py 不在 flow 的闭包里（就是这次那条假警报）",
      "scripts/agent-bridge.py" not in _real, str(sorted(_real))[:160])
_gw = _rels(_r, EN.unit_sources(EN.LOADED_UNITS[0], ext_bin, _r))
# 这里曾经是 `Path("/非/仓/库/入口.py")`——一个**不存在**的路径。`seed()` 第一行
# 就把它跳过了，于是"仓库外的入口读不动会不会引发放大"这件事从来没被测过，
# 137 条一路绿灯，而真机上那条假警报天天在响。换成 `ext_bin`（存在、在仓库外、
# 不是 Python）就是真机的形状。
check("真仓库：hermes-gateway 的闭包仍然覆盖外部工具的真身（fix#25/#26 的那一格）",
      "src/agent_stack/gateways/external/api.py" in _gw, str(sorted(_gw))[:200])
check("真仓库：外部入口那一格也按 shim 的 import 算，不把整个仓库端上去",
      len(_gw) < len(_all) and "scripts/agent-bridge.py" not in _gw,
      f"{len(_gw)} / {len(_all)}")
check("真仓库：shim 按裸名 import 的 scripts/delegation.py 在 gateway 的闭包里"
      "（它真的被读进这个进程，改它就得重启）",
      "scripts/delegation.py" in _gw, str(sorted(_gw))[:200])
check("真仓库：ops/engine.py 不在 gateway 的闭包里（2026-11-04 那条假警报的本体）",
      "src/agent_stack/ops/engine.py" not in _gw, str(sorted(_gw))[:200])
_sup = _rels(_r, EN.unit_sources(WD, _r / "scripts" / "supervisor.py", _r))
# 入口用仓库内的路径，不用 `script_of(WD)`：后者问的是 systemd，答案永远指向
# `~/agent-stack`，而变异跑在 `~/mut-stack` 的副本里。那时候
# "入口在不在被检的这份仓库内"判假 → 闭包直接空掉，一条本该钉住收窄的检查变成
# 只在真机才绿的环境依赖（静态闭包检查不该需要问 systemd）。
check("真仓库：收窄之后的看门狗仍认得它 import 的 engine（收窄不许把它切掉）",
      {"src/agent_stack/ops/engine.py", "src/agent_stack/ports/exec.py"} <= _sup,
      str(sorted(_sup)))
check("真仓库：看门狗不认领推进器的正文（assembler 只在 flow 那条链上）",
      "src/agent_stack/agents/assembler.py" not in _sup, str(sorted(_sup))[:200])
_sup_entry = EN.script_of(WD)
if _sup_entry.name:
    check("看门狗的入口仍是 `scripts/supervisor.py`（上面硬编码那份不许悄悄改名，只比文件名）",
          _sup_entry.name == "supervisor.py", str(_sup_entry))
else:
    print("  – 跳过：本机未安装 agent-supervisor.service（systemctl 查不到 ExecStart）")
check("真仓库：plugins/ 只算外部入口那一格，flow 与看门狗都不认领 Hermes 的插件",
      "plugins/agent_stack/__init__.py" in _gw
      and not any(x.startswith("plugins/") for x in _real | _sup),
      f"flow={sorted(x for x in _real if x.startswith('plugins/'))[:3]} "
      f"gw={sorted(x for x in _gw if x.startswith('plugins/'))[:3]}")
check("真仓库：delegation.py 只算 gateway，不算 flow（flow 只 spawn 子进程读盘上的新代码）",
      "scripts/delegation.py" not in _real, str(sorted(_real))[:200])
_noshim = _rels(repo, EN.unit_sources(EN.LOADED_UNITS[0], Path(), repo))
check("LOADED_UNITS 的 shim 找不到 → 退回包根全集（看不见它 import 了什么就不放行）",
      "src/agent_stack/gateways/api.py" in _noshim, str(sorted(_noshim)))

# ── [8] 该被问"跑的是不是当前代码"的名单 ─────────────────────
# `LOADED_UNITS` 只装"入口在外面、代码在里面"的那一类，这本身是对的；
# 错的是 doctor 拿它当**全部**。实测 2026-11-04：`agents/base.py` 08:29 落盘，
# agent-flow 还是 07:59 起的那份内存，而 doctor 只问 LOADED_UNITS → "全部通过"。
print("\n[8] resident_units：部署≠生效这一格该问谁")
_flow_run = fake_run({FLW: ("enabled", "active")})
res_flow = EN.resident_units(run=_flow_run)
check("推进器在名单里，而且跟着当前选的车走",
      res_flow[0] == FLW, f"{res_flow}")
check("看门狗与外部单元一个不少（三类都得被问到）",
      WD in res_flow and set(EN.LOADED_UNITS) <= set(res_flow), str(res_flow))
check("自主探索与看板常驻单元不被遗漏",
      {"agent-autonomy.service", "agent-dashboard.service"} <= set(res_flow),
      str(res_flow))
_saved_resident = EN.RESIDENT_UNITS
try:
    EN.RESIDENT_UNITS = ()
    _without_resident = EN.resident_units(run=_flow_run)
finally:
    EN.RESIDENT_UNITS = _saved_resident
check("反向探针：清空常驻单元名单会漏掉 autonomy/dashboard",
      not {"agent-autonomy.service", "agent-dashboard.service"}
      <= set(_without_resident), str(_without_resident))
check("名单不重复（同一个单元问两遍会打两行，两行还可能互相矛盾）",
      len(res_flow) == len(set(res_flow)), str(res_flow))
check("判不出车时也要有名单（兜底到默认引擎，不许返回空让 doctor 跳过这一格）",
      EN.resident_units(run=fake_run({}, bus=False))[0] in EN.LOOP_UNITS,
      str(EN.resident_units(run=fake_run({}, bus=False))))


def _cli_asks(text: str) -> bool:
    """doctor 那一格是不是向 engine **要名单**，而不是自己挑一类。"""
    return ("for u in EN.resident_units()" in text
            and "for u in EN.LOADED_UNITS" not in text)


_cli = (ROOT / "bin" / "agent-stack").read_text(encoding="utf-8")
check("bin/agent-stack 的进程新旧那一格问的是 resident_units",
      _cli_asks(_cli), "仍是 loaded_stale/LOADED_UNITS 那一版")
# 反向探针：如果 `_cli_asks` 对任何东西都返回 True，上面那条就是死闸。
_old = _cli.replace("for u in EN.resident_units()", "for u in EN.LOADED_UNITS")
check("反向探针：只问 LOADED_UNITS 的旧写法确实被判成不合格",
      not _cli_asks(_old), "")
check("反向探针：名单被整个删掉时也判不合格（空执行点不算绿）",
      not _cli_asks(_cli.replace("for u in EN.resident_units():", "")), "")

print("\n" + "=" * 50)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "；".join(_bad))
    sys.exit(1)
print("test_engine 通过")
