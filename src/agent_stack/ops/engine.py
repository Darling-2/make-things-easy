"""engine.py —— 自主循环"谁在开车"的**唯一**判定处。

系统只有一个推进器：`agent-flow.service`（`scripts/flow.py --loop` →
`flow.runner`）。曾经的第二推进器 v2 `agent-conductor.service` 已退役，
双引擎切换机制一并移除——历史版本在 git 里（tag：v2-final / v3-final /
v4-final / v5-final），不在工作区里。

本模块仍然存在，因为它回答三件**与引擎个数无关**的事：

1. `resolve()`：从 systemd 的**真实状态**里问出现在该谁开车。
   不新建 `config/loop-engine.json` 之类的第二份状态——两份状态迟早分叉，
   而所有下游组件都按配置文件汇报，于是报表在说谎。
   开关就是 enable/disable 本身，重启后也成立。
2. `claim()` / `holder()`：跨进程租约（flock）。`claim()` 的内核锁是事实；
   `holder()` 只读租约文件的最后记录，不能证明锁当前仍被持有。运维在 shell
   里直接调试、或 systemd stop/start 的窗口期，意图和事实会不一致。
3. `state_file()`：推进器累计状态写/读哪份文件。
4. `running_stale()`：**在跑的进程是不是旧代码**（按 import 闭包比较；
   2026-11-04 实测：文件落盘 ≠ 生效，Python 启动时已把模块读进内存）。

判不了就说判不了：无 systemd 用户总线时返回 None 并退化到 DEFAULT_ENGINE，
`why` 写清"无从判定"——把"连不上"当成"没启用"会让状态页说谎。
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from agent_stack.ops import services
from agent_stack.ports import filelock as FILELOCK
from agent_stack.runtime.paths import home as _paths_home

#: 引擎名 → 单元名。加一个引擎 = 加一条表项；下游一律从这里取名字。
ENGINE_UNITS = {"flow": "agent-flow.service"}
#: 没装 systemd、或没启用时的默认司机。
#: 这一条是**迁移期**的默认值（v3 还没跑通过真实 topic），
#: 不是"永远用 v2"——切换之后 enabled 状态就是答案，这里只是兜底。
DEFAULT_ENGINE = "flow"

#: 单元名 → 引擎名（`resolve` 报的是 active 单元，要能反查回去）。
UNIT_ENGINE = {v: k for k, v in ENGINE_UNITS.items()}

#: 推进器在协作图 / 日报里的**节点名**。放在这里而不是各页面里写死：
#: 写死 "conductor" 的话，切到 v3 之后图上挂着一个其实没在跑的 conductor，
#: 而真正在推东西的那个没有名字——报表会变成一张看起来合理的假图。
PERSONA = {"flow": "flow"}

#: 推进器自己那份累计状态（done/fails/trips/stage/topic）。
#: v2 叫 `conductor.json`，v3 叫 `flow.json`——**分开**是有意的：切了引擎
#: 之后老账本还在，日报/看板上"这一段时间跑了多少件"才不会拿 v2 的累计
#: 冒充 v3 的成绩。读的时候按 `resolve()` 给的那份读，别两份都读再合并。
STATE_FILES = {"flow": "flow.json"}

LOOP_UNITS = tuple(ENGINE_UNITS.values())


def bus_env(base: dict | None = None) -> dict:
    """补齐非登录 shell 里缺的 systemd 用户总线坐标。

    ``base`` is merged into the returned environment.  On macOS/Windows the
    native service managers do not use ``XDG_RUNTIME_DIR``; callers still get
    the supplied overrides without inventing a Linux socket path.

    为什么要补：cron、不带 `-t` 的 ssh、CI、测试聚合器里 `XDG_RUNTIME_DIR` 与
    `DBUS_SESSION_BUS_ADDRESS` 常常是空的，systemctl 连不上总线 → `resolve()`
    报"无从判定" → status/doctor 按出厂默认（legacy=conductor）汇报，于是
    **真在跑的那个被标成"备用引擎"并喊"两个推进器同在跑"**，而该它开的那格
    红着另一个。实测 2026-11-06：只有一个推进器在跑，doctor 喊双跑，而十几行
    之后租约那行正确写着 `flow pid=…`——同一份自检相邻两行互相打脸。
    `bin/agent-stack` 的 `svc_state` 早就补了这两条变量，Python 这一侧没跟上，
    所以连 `tests/unit/test_engine.py` 都只有在带总线的 shell 里才全绿。

    补不上就原样返回：**没有总线插座**（容器、没起 user systemd 的机器、
    Windows）时不许谎称有——那正是本模块"判不了就说判不了"那一节要防的。
    """
    env = dict(os.environ)
    if base:
        env.update({str(k): str(v) for k, v in base.items()})
    rd = env.get("XDG_RUNTIME_DIR") or ""
    if not rd:
        try:
            rd = f"/run/user/{os.getuid()}"      # 只是候选，下面验盘上真有
        except AttributeError:                    # 没有 getuid 的平台没这套约定
            return env
        if not Path(rd).is_dir():
            return env
        env["XDG_RUNTIME_DIR"] = rd
    if not env.get("DBUS_SESSION_BUS_ADDRESS") and (Path(rd) / "bus").exists():
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={Path(rd) / 'bus'}"
    return env


def _sh(argv: list[str], timeout: float = 10.0) -> tuple[int, str]:
    """跑 systemctl。`run` 参数在调用点注入，测试不需要真 systemd。

    定义位置有硬约束：它被下面好几个函数当**默认参数值**用（`run=_sh`），
    而默认值在 `def` 执行的那一刻求值——放在下面会让整个模块 import 就炸
    （NameError: _sh），于是六个消费者一起挂。
    """
    try:
        r = subprocess.run(argv, capture_output=True, text=True,
                           timeout=timeout, env=bus_env())
        return r.returncode, (r.stdout or "").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, f"{type(exc).__name__}: {exc}"


def _uses_linux_service(run) -> bool:
    """Use Linux parsing when injected tests ask for systemd output.

    The production default is ``_sh``; on macOS/Windows that default must not
    be sent to systemctl.  An explicitly injected runner is a Linux test
    double and keeps the old parser semantics on every development platform.
    """
    return sys.platform == "linux" or run is not _sh


def persona_for(unit: str) -> str:
    """这个单元在图上叫什么；不是推进器就返回空串。"""
    return PERSONA.get(UNIT_ENGINE.get(str(unit or ""), ""), "")


def state_file(engine: str = "", run=_sh) -> Path:
    """当前推进器该写的状态文件路径。`engine` 留空 = 按 `resolve()` 的结果。

    两处都用得到：推进器自己写、下游（看板/日报/管理者）读。让两边调
    同一个函数，才不会出现"写进 flow.json、去读 conductor.json，于是永远
    显示空"这种看起来很健康的假象。
    """
    e = engine or resolve(run=run)["engine"]
    return home() / "life" / STATE_FILES.get(e, STATE_FILES[DEFAULT_ENGINE])


def halted() -> Path:
    """急停旗。两个引擎、所有入口都认这同一个文件。"""
    return home() / "life" / "HALTED"


def home() -> Path:
    """运行家目录。**每次调用都读环境变量**，不在模块级钉死。

    测试靠 `AGENT_STACK_HOME` 指到临时目录；模块级常量会让"导入之后再设
    环境变量"这条路失效，而聚合器正是先 import 再跑的。
    """
    return _paths_home()  # 唯一推导在 runtime.paths，勿再手写 env 兜底


def lease_path() -> Path:
    """跨引擎租约文件。放在 `life/` 下和 conductor/supervisor 的锁同区。"""
    return home() / "life" / "loop.lease"


#: `is-system-running` 在"总线在、但机器状态不好"时的输出。
#: 这些是**答案**，不是"问不到"，所以算有总线。
_SYSTEM_STATES = ("offline", "degraded", "initializing", "stopping",
                  "aborted", "maintenance")


def has_bus(run=_sh) -> bool:
    """这台机器有没有可用的用户服务总线。

    Linux 保留旧的 systemd 用户总线语义；macOS/Windows 分别检查 launchd /
    Task Scheduler 后端是否存在。``run`` 仅用于 Linux 测试注入。
    """
    if _uses_linux_service(run):
        return services._linux_has_bus(run=run)
    return services.has_bus()


#: `is-enabled` 各种输出的归类。"启用"= 开机后应当开车。
_ENABLED_YES = ("enabled", "enabled-runtime", "static", "alias", "linked")
_ENABLED_NO = ("disabled", "masked", "indirect", "not-found", "inactive")
#: `is-active`：`activating` 也算在跑—— systemd 正在起它，此刻并不空闲。
_ACTIVE_YES = ("active", "activating", "reloading")
_ACTIVE_NO = ("inactive", "failed", "deactivating", "deactivated", "not-found")

#: 连不上总线时 systemctl 的输出形状（"Failed to connect to bus: …"）。
_UNDETERMINED = ("", "Failed", "Connection", "Cannot", "Unknown", "not found")


def _classify(out: str, yes: tuple[str, ...], no: tuple[str, ...]) -> bool | None:
    if out in yes:
        return True
    if out in no:
        return False
    # 既不在"是"也不在"否"的取值里 = 这台机器根本没给答案。
    # 当成 False 会谎报"没在跑"，当成 True 会谎报"在跑"，所以返回 None。
    return None


def is_enabled(unit: str, run=_sh) -> bool | None:
    """Enabled state; ``None`` means the backend could not answer."""
    if _uses_linux_service(run):
        return services._linux_enabled_state(unit, run=run)
    return services.status(unit).enabled


def is_active(unit: str, run=_sh) -> bool | None:
    """Active state; ``None`` means the backend could not answer."""
    if _uses_linux_service(run):
        return services._linux_active_state(unit, run=run)
    return services.status(unit).active


def resolve(run=_sh) -> dict:
    """现在谁在开车。

    返回 `{"engine", "unit", "running", "degraded", "why"}`：
      · `engine`   —— `flow` / `legacy`。以 **enable** 为准（它是意图，且
                       重启后仍然成立）。
      · `running`  —— 该引擎的单元当前是否 active（意图是否已落地）。
      · `degraded` —— True 表示这次判定不可靠：两个都启用了、两个都在跑、
                       或者根本没有总线。调用方要把 `why` 显示出来，
                       不许静默挑一个。
    """
    if not has_bus(run=run):
        return {"engine": DEFAULT_ENGINE, "unit": ENGINE_UNITS[DEFAULT_ENGINE],
                "running": None, "degraded": True,
                "why": "无 systemd 用户总线，按出厂默认（flow）汇报；"
                       "不代表另一台机器上没在跑"}

    en = {e: is_enabled(u, run=run) for e, u in ENGINE_UNITS.items()}
    ac = {e: is_active(u, run=run) for e, u in ENGINE_UNITS.items()}
    on = [e for e, v in en.items() if v is True]
    live = [e for e, v in ac.items() if v is True]

    why: list[str] = []
    degraded = False
    if len(live) > 1:
        # **这是唯一会真踩脚的状态**，必须吵，不能只是"记一笔"。
        degraded = True
        # 原因里写**单元名**而不是引擎名：运维看到就要能直接拿去
        # `systemctl --user stop …`，还要能对照 `holder()` 里谁占着租约。
        why.append("两个推进器**同时在跑**（" + "、".join(ENGINE_UNITS[e] for e in live) +
                   "）：认领 topic 的租约只允许一个推进事物化，"
                   "另一个应在下一轮自行退出——若没退，看它的日志")
    if len(on) > 1:
        degraded = True
        why.append("两个推进器都启用了（" + "、".join(ENGINE_UNITS[e] for e in on) + "）："
                   "enable 状态本身已经矛盾，请检查 systemd enable 状态归一")
    if not on:
        degraded = True
        why.append("两个推进器都没启用：自主循环不会自己跑")

    # 选择次序：启用者优先；两个都启用时取**正在跑的**那个（它才是事实）；
    # 一个都没启用时取正在跑的（有人手工 start 了没 enable 的单元）；
    # 什么都没有 → 出厂默认，并已经用上面的 why 说明"没启用"。
    if len(on) == 1:
        engine = on[0]
    elif len(on) > 1:
        engine = next((e for e in live if e in on), on[0])
    elif live:
        engine = live[0]
    else:
        engine = DEFAULT_ENGINE
    return {"engine": engine, "unit": ENGINE_UNITS[engine],
            "running": ac.get(engine), "degraded": degraded,
            "why": "；".join(why)}


def loop_unit(run=_sh) -> str:
    """当前该盯的单元名。**给只想"管住推进器"的调用方用的便利口**。

    判不了的时候退回 `ENGINE_UNITS[DEFAULT_ENGINE]` —— 与 `resolve()` 的
    兜底一致，避免出现第二种"默认司机"。
    """
    return resolve(run=run)["unit"]


# ── 跨引擎租约 ──────────────────────────────────────────────
def _open_lease(path: Path | None = None):
    p = Path(path) if path else lease_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    return open(p, "a+")


def claim(loop: str, path: Path | None = None, run=_sh):
    """认领"我在开车"。返回打开的文件句柄（**必须持有到进程结束**），
    被别人占着就返回 None。

    为什么锁不交给 systemd：`enable` 是开机之后的意图，`systemctl stop` 之后
    还有一个"进程正在收尾"的窗口（一次会话可能跑几十分钟），这段时间里
    enable 状态已经说了"我不开了"，而 topic 还在被它推。租约锁的是**这段
    真实占用**，与 systemd 的时刻无关。

    `flock(LOCK_EX | LOCK_NB)`：拿不到就立刻返回，不排队、不自旋。
    句柄必须由调用方一直拿着——文件描述符一关，锁就没了，于是
    "推进器还活着但锁自己放了"会变成第二个推进器合法上位，
    而这是最坏的一种双跑（看起来像正常接管）。
    """
    fh = _open_lease(path)
    try:
        FILELOCK.lock(fh, blocking=False)
    except OSError:
        fh.close()
        return None
    # 先截断再写：上一任司机可能留了更长的内容，直接覆盖会留下尾巴，
    # 而 `holder()` 读到的是"半新半旧"的一行 JSON——那比读不到更糟。
    payload = json.dumps({"loop": loop, "pid": os.getpid(),
                          "at": time.strftime("%Y-%m-%d %H:%M:%S")},
                         ensure_ascii=False)
    fh.truncate(0)
    fh.seek(0)
    fh.write(payload)
    fh.flush()
    if os.name == "nt":
        # Windows 字节锁是强制锁：锁住第 0 字节后，其他句柄读 lease 会
        # PermissionError。锁仍留在 lease 上（互斥），owner 另写旁路供
        # holder() 在持锁期间读；未持锁时 holder 仍以 lease 正文为准。
        try:
            _lease_owner_path(Path(path) if path else lease_path()).write_text(
                payload, encoding="utf-8")
        except OSError:  # noqa: swallow（旁路写失败不改变已经拿到的锁）
            pass
    return fh


def _lease_owner_path(p: Path) -> Path:
    return p.with_name(p.name + ".owner")


def _read_owner(p: Path) -> dict:
    d = json.loads(p.read_text(encoding="utf-8") or "{}")
    return d if isinstance(d, dict) else {}


def holder(path: Path | None = None) -> dict:
    """租约文件最后记录的 owner。`{}` = 没有可读记录，不代表内核锁空闲。

    文件内容在进程退出后会保留；它也可能损坏，而内核锁仍被持有。因此调用方
    只能把此值作为诊断线索，不能据此判断正在运行的 owner 或安全启动。
    是否拿到锁只以 `claim()` 的结果为准。
    """
    p = Path(path) if path else lease_path()
    try:
        return _read_owner(p)
    except Exception:  # noqa: BLE001
        if os.name == "nt":
            try:
                return _read_owner(_lease_owner_path(p))
            except Exception:  # noqa: BLE001  # noqa: swallow（旁路也没有=没人）
                return {}
        return {}  # noqa: swallow（没有文件/半个 JSON 都算"没人"）


#: 看门狗。它自己也"知道该谁开车"（盯推进器的 pidfd、退出就拉），
#: 所以**它是不是新代码**直接决定 `switch` 会不会被它打败。
WATCHDOG_UNIT = "agent-supervisor.service"


def _proc_age(pid: int, proc: Path | None = None) -> float | None:
    """进程已经跑了多少秒（相对量）。

    只用 `/proc` 的相对值：`uptime` 与 `/proc/<pid>/stat` 的第 22 个字段
    （进程启动时刻，单位是开机起的时钟滴）。这样就不必解析 systemd 那种
    带本地化人名的时间戳，也不必把开机时刻换算成绝对 epoch——两处时区
    一致才是真比较，而这里天然一致。
    `comm` 字段可以含空格和右括号，所以从**最后一个** `)` 之后切。
    """
    root = Path(proc) if proc else Path("/proc")
    try:
        hertz = os.sysconf("SC_CLK_TCK") or 100
        stat = (root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
        fields = stat[stat.rindex(")") + 2:].split()
        started = int(fields[19]) / float(hertz)
        uptime = float((root / "uptime").read_text(encoding="utf-8").split()[0])
        return uptime - started
    except (OSError, ValueError, IndexError, AttributeError):
        # AttributeError 是 Windows：那里没有 `os.sysconf`，也没有 `/proc`。
        # macOS 也没有 /proc，但可以用 ps 的相对 elapsed time 兜底；显式
        # 传入测试 proc 根时仍严格只认替身，不偷偷读本机进程。
        if proc is None and sys.platform == "darwin":
            return _darwin_proc_age(pid)
        # 判不了就说判不了，不许退化成"那就是新的"。
        return None


def _darwin_proc_age(pid: int) -> float | None:
    """Parse macOS ``ps -o etime=`` as elapsed seconds."""
    try:
        result = subprocess.run(
            ["ps", "-o", "etime=", "-p", str(pid)],
            capture_output=True, text=True, timeout=5, check=False,
        )
        text = (result.stdout or "").strip()
        if result.returncode != 0 or not text:
            return None
        days = 0
        if "-" in text:
            day_part, text = text.split("-", 1)
            days = int(day_part)
        parts = text.split(":")
        if len(parts) == 3:
            hours, minutes, seconds = parts
        elif len(parts) == 2:
            hours, minutes, seconds = "0", parts[0], parts[1]
        else:
            return None
        return float(days * 86400 + int(hours) * 3600
                     + int(minutes) * 60 + float(seconds))
    except (OSError, ValueError, subprocess.SubprocessError):  # noqa: swallow（ps 跑不起来或输出格式意外时返回 None，进程年龄按未知处理）
        return None


#: 只当**解释器**用的可执行文件：它们的 mtime 说明不了"这个服务跑的是哪版代码"。
_INTERPRETERS = ("python", "python3", "python3.11", "python3.12", "python3.13",
                 "python3.14", "bash", "sh", "dash", "zsh", "node", "ruby", "perl")


def script_of(unit: str, run=_sh) -> Path:
    """这个单元的 `ExecStart` 真正跑的**脚本文件**；判不了返回空 `Path`。

    `--value` 打出来的不是裸命令行，而是 systemd 的内部结构：
    `{ path=/usr/bin/python3 ; argv[]=/usr/bin/python3 -u /…/supervisor.py ; … }`，
    所以先取 `argv[]=` 那一段，取不到就退回整串（老 systemd 是裸命令行），
    两种长相走同一条规则。

    为什么不是"第一个存在的文件"：解释器型单元的第一个 token 是
    `/usr/bin/python3`，它当然存在、当然比进程旧——那样每次部署都报
    `current`，而真正改的是它后面那个 .py。**脚本是参数，不是 argv[0]**。
    反过来，编译型服务（`ExecStart=/usr/local/bin/x --flag`）没有参数路径，
    入口就是可执行文件本身，这时它的 mtime 才是答案。
    """
    if _uses_linux_service(run):
        raw = services._linux_exec_start(unit, run=run)
    else:
        raw = services.exec_start(unit)
    return _script_from_exec_start(raw or "")


def _script_from_exec_start(exec_start: str) -> Path:
    """Extract the real entry script from a raw ExecStart/command line."""
    out = exec_start or ""
    seg = out.split("argv[]=", 1)[1] if "argv[]=" in out else out
    toks = [t.strip("\"'") for t in seg.split(";", 1)[0].split()]
    if not toks:
        return Path()
    exe = Path(toks[0].lstrip("-@:+!"))          # systemd 的前缀修饰符
    for t in toks[1:]:
        if "/" in t or "\\" in t:
            p = Path(t)
            # 参数里点了个路径而它不存在：入口文件已经没了或还没装。
            # 这时拿解释器的新旧顶上去，等于给出一个自信的"是新的"。
            return p if p.is_file() else Path()
    exe_name = exe.name.lower().removesuffix(".exe")
    if exe.is_file() and exe_name not in _INTERPRETERS:
        return exe
    return Path()


def _repo_root() -> Path:
    """仓库根走 runtime.paths 唯一推导（手写 parents[3] 不认
    AGENT_STACK_ROOT、安装布局下指向 site-packages 上层）。入口脚本
    在这个根里面时，这个服务的代码**不只**是那个入口脚本。"""
    from agent_stack.runtime.paths import stack_root
    return stack_root()

#: 会被这些服务 import 进去的目录。`tests` 不在里面（改了测试不需要重启任何
#: 服务），`__pycache__` / `.localtest` 在 `repo_sources()` 里显式排除。
_SOURCE_DIRS = ("src", "scripts", "lib", "plugins")


def _rel(p: Path, root: Path | None = None) -> str:
    """报告里给相对路径（`src/agent_stack/ops/engine.py`），仓库外的文件退回文件名。
    一行终端输出里，绝对路径读成"哪个文件"的成本比相对路径高，而两者指同一个东西。"""
    try:
        return Path(p).relative_to(Path(root) if root else _repo_root()).as_posix()
    except (ValueError, OSError):
        return p.name


def repo_sources(root: Path | None = None) -> list[Path]:
    """这个仓库里**所有**可能被服务吃进内存的 `.py`（代码全集）。

    判"某个跑着的服务旧没旧"用的是 `unit_sources()`（按 import 闭包收窄）；
    全集留在这里是两件事的落脚点：闭包遇到动态装载时要放大到的范围，以及
    "这个仓库的代码一共有哪些"。

    为什么入口脚本一个文件不够：v3 的正文全在 `src/agent_stack/**`，`scripts/`
    里那两个入口只是薄壳。只比壳会产生一种最难发现的假绿灯——部署了包里的一处
    改动、服务也照样在跑、`running_stale` 说 current，而内存里那份模块还是旧的。
    2026-11-04 实测到一例：往 `gateways/external/api.py` 加了一条 `_HOWTO`，
    落盘 6 分钟后 hermes-gateway（已跑 6.7 小时）仍被判 current。

    只要 `.py`：`roles/*.md`、文档、配置改了都不需要重启谁；连 `.pyc` 一起算
    会让每次运行都报陈旧（解释器自己就会写它）。
    """
    root = Path(root) if root else _repo_root()
    out: list[Path] = []
    for d in _SOURCE_DIRS:
        base = root / d
        if not base.is_dir():
            continue
        for p in base.rglob("*.py"):
            if "__pycache__" in p.parts or ".localtest" in p.parts:
                continue
            out.append(p)
    return out


#: 入口不在这个仓库、但会把**这个仓库的代码**吃进内存的单元。
#: `hermes-gateway` 跑的是 hermes 自己的可执行文件，而它加载的
#: `~/.hermes/plugins/agent_stack/__init__.py` 里写着 `STACK = ~/agent-stack`
#: 并 `sys.path.insert(STACK/"src")`——外部工具的真身（`gateways/external`）
#: 住在我们的 `src/` 里。只比入口文件时，部署一次外部工具的改动，这个单元
#: 永远报 current，而内存里那份模块确实是旧的（2026-11-04 实测：`_HOWTO`
#: 落盘 6 分钟后仍判 current）。名字只在这里出现一次，shell 也从这里取。
LOADED_UNITS: tuple[str, ...] = ("hermes-gateway.service",)

#: 入口在仓库里、长期驻留内存的其余用户单元。bridge.path 每次事件新起进程，
#: 不存在“盘上新、内存旧”；真正需要问进程年龄的是这两个常驻服务。
RESIDENT_UNITS: tuple[str, ...] = (
    "agent-autonomy.service", "agent-dashboard.service")


def resident_units(run=_sh) -> tuple[str, ...]:
    """常驻单元里**该被问一句"你跑的是不是当前代码"**的那些，去重后按顺序给。

    三类缺一不可：
      · 推进器 `loop_unit()` —— v3 的正文全住在 `src/` 里，它是被改得最勤、
        也最容易"盘上是新的、内存里是旧的"那个；
      · 看门狗 `WATCHDOG_UNIT` —— 入口在仓库里，靠入口规则判；
      · `LOADED_UNITS` —— 入口在仓库外、但把我们的代码 import 进内存；
      · `RESIDENT_UNITS` —— 入口在仓库内、同样长期驻留内存的自治/看板单元。

    为什么单独列一张名单，而不是让调用方各自拼：以前 doctor 的新旧那一格只问
    `LOADED_UNITS`，于是"改了 `src/`、推进器还在跑两小时前的那份内存"这种最该
    喊出来的情况，自检照样打"全部通过"（2026-11-04 实测：`agents/base.py`
    落盘 08:29，agent-flow 还是 07:59 起的进程，doctor 全绿）。名单的唯一
    事实源还是 engine，shell 只负责问。
    """
    out: list[str] = []
    for u in (loop_unit(run=run), WATCHDOG_UNIT, *LOADED_UNITS, *RESIDENT_UNITS):
        if u and u not in out:
            out.append(u)
    return tuple(out)


def _loads_repo(unit: str, script: Path, root: Path) -> bool:
    """这个单元的入口在不在**我们**的代码范围里：入口是本仓库的文件，或它
    在 `LOADED_UNITS` 里（入口在外面但 import 我们的包）。"""
    if str(unit).removesuffix(".service") in \
            tuple(u.removesuffix(".service") for u in LOADED_UNITS):
        return True
    try:
        # macOS 的 /var 是 /private/var 的符号链接；比较前两侧都要 resolve，
        # 否则临时目录里的入口会被误判为仓库外。
        root_resolved = Path(root).resolve()
        return script.resolve().is_relative_to(root_resolved)
    except (OSError, ValueError):   # resolve 失败（符号链环、权限）→ 不猜
        return False


#: 名字是**算出来的**装载方式：静态看不出目标 → 放大到整个 `src/`。
_NAME_LOADERS = ("import_module", "__import__", "run_module")
#: 按路径/按点号名载入，目标一定以字面量躺在同一条调用里 → 能精确抓到。
#: `load` 是兼容壳 `scripts/_shell.py` 的入口名（`load("agent_stack.x.y")`）。
_PATH_LOADERS = ("spec_from_file_location", "SourceFileLoader", "run_path",
                 "load")
#: 放大（"名字算出来的装载，目标抓不到"）时收进来的包根：我们自己的进程按名字
#: 能找到的只有这两处。`plugins/` 不在这里——它是投递给 Hermes 的那份（见
#: `_NAME_ROOTS` 与 `unit_sources` 里的 `esc_roots`）。
_PKG_ROOTS = ("src", "lib")
#: 点号名（`agent_stack.flow`、裸的 `delegation`）能落在哪些目录里。
#: `scripts/` 在内：入口脚本 import 兄弟脚本靠的是"导入方自己那一层"（Python
#: 把脚本所在目录放进 `sys.path[0]`），shim 与 daily_review 还显式
#: `sys.path.insert(0, STACK/"scripts")`，所以 `from delegation import …` 真的
#: 会读 `scripts/delegation.py`。
#: **不含 `plugins/`**：那是 Hermes 的插件目录，而且 Hermes 按路径加载它、还把
#: 模块改名成 `hermes_plugins.agent_stack`（2026-11-04 实测：`_load_directory_module`
#: 用 `submodule_search_locations` + `_directory_module_name`）。我们自己的进程
#: 把 `src` 插进 `sys.path`，所以 `import agent_stack` 绑的是 `src/agent_stack/`。
#: 把 `plugins/` 当名字搜索根的后果是**每个常驻单元都认领了那份 shim**，再顺着
#: shim 的 `from delegation import …` 认领 `scripts/delegation.py`——flow 并不
#: 加载它（只有 Hermes 进程和 bridge/tell/room 这些**独立进程**加载）。
_NAME_ROOTS = ("src", "scripts", "lib")


def _call_name(node: ast.Call) -> str:
    f = node.func
    if isinstance(f, ast.Attribute):
        return f.attr
    if isinstance(f, ast.Name):
        return f.id
    return ""


def _literals(node: ast.AST) -> list[str]:
    """这个子树里所有字符串常量。f-string 的字面片段也是 `Constant`，
    所以 `import_module(f"agent_stack.gateways.model.{_n}")` 交出的是
    `"agent_stack.gateways.model."`——一个能用的**前缀**，比放弃强。"""
    return [n.value for n in ast.walk(node)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def _target_relative_py(lit: str, root: Path) -> list[Path]:
    p = root / lit.replace("\\", "/")
    return [p] if p.is_file() else []


def _target_bare_py(lit: str, root: Path) -> list[Path]:
    stem = lit[:-3]
    out: list[Path] = []
    for d in _SOURCE_DIRS:
        base = root / d
        if base.is_dir():
            out.extend(p for p in base.rglob(f"{stem}.py")
                       if "__pycache__" not in p.parts and p.is_file())
    return out


def _target_dotted(parts: list[str], lit: str, importer: Path,
                   root: Path) -> list[Path]:
    rel = Path(*parts)
    out = []
    for base in [root / d for d in _NAME_ROOTS] + [importer.parent]:
        if not base.is_dir():
            continue
        for cand in (base / f"{rel}.py", base / rel / "__init__.py"):
            if cand.is_file():
                out.append(cand)
        if lit.endswith("."):          # 前缀 → 子树
            tree = base / rel
            if tree.is_dir():
                out.extend(p for p in tree.rglob("*.py")
                           if "__pycache__" not in p.parts)
    return out


def _target_files(lit: str, importer: Path, root: Path) -> list[Path]:
    """一条字面量能指到仓库里的哪些文件。认三种长相：仓库内路径、裸文件名、
    点号名（`a.b.c`，或以 `.` 结尾表示整棵子树）。
    同名文件有多个时**全部收入**：多算一个文件的新旧不会骗人，
    少算一个就是把"跑的是旧代码"报成"是新的"。"""
    lit = lit.strip()
    if not lit:
        return []
    if lit.endswith(".py") and ("/" in lit or "\\" in lit):
        return _target_relative_py(lit, root)
    if lit.endswith(".py"):
        return _target_bare_py(lit, root)
    parts = [x for x in lit.strip(".").split(".") if x]
    if not parts or not all(x.isidentifier() for x in parts):
        return []
    return _target_dotted(parts, lit, importer, root)


def _imported_names(node: ast.AST, importer: Path) -> list[str]:
    """`import a.b` / `from a.b import c` / `from .x import y` 能指到的点号名。

    两条不显然的规则：
      · `from a.b import c` 里的 `c` 可能是子模块，也可能是符号——两种都摆进
        解析器，指不到文件的那个自然被丢掉，代价只是多试一次；
      · 相对导入换成"导入方所在目录::点号名"的写法（`_resolve` 按目录解析），
        因为它按定义不走包根。
    """
    out: list[str] = []
    for n in ast.walk(node):
        if isinstance(n, ast.Import):
            for a in n.names:
                # `import a.b.c` 会把 `a/__init__.py`、`a/b/__init__.py` 一起
                # 装进内存，所以每一级前缀都要算——只算最末一级会漏掉"只改了
                # 包壳"的那次部署，而包壳里往往是 re-export 与初始化。
                parts = a.name.split(".")
                out.extend(".".join(parts[:i]) for i in range(1, len(parts) + 1))
        elif isinstance(n, ast.ImportFrom):
            if n.level:
                base = importer.parent
                for _ in range(n.level - 1):
                    base = base.parent
                loc = base.as_posix()
                if n.module:
                    out.append(f"{loc}::{n.module}")
                    out.extend(f"{loc}::{n.module}.{a.name}" for a in n.names)
                else:                       # `from . import x`：x 就是子模块
                    out.extend(f"{loc}::{a.name}" for a in n.names)
            elif n.module:
                parts = n.module.split(".")
                out.extend(".".join(parts[:i]) for i in range(1, len(parts) + 1))
                out.extend(f"{n.module}.{a.name}" for a in n.names)
    return out


def _resolve(name: str, importer: Path, root: Path) -> list[Path]:
    """点号名（或 `dir::a.b` 这种相对写法）→ 文件。"""
    if "::" in name:                      # 相对导入：按目录找，不按包根
        loc, _, rest = name.partition("::")
        parts = [x for x in rest.split(".") if x]
        if not parts:
            return []
        rel = Path(*parts)
        cand = [Path(loc) / f"{rel}.py", Path(loc) / rel / "__init__.py"]
        # `from .base import Contract` 里的 `base` 也可能是个包目录
        return [p for p in cand if p.is_file()]
    return _target_files(name, importer, root)


def _scan_source(p: Path):
    """解析单个源文件并收集导入/装载名。

    解析不动（OSError/SyntaxError/ValueError）返回 None，调用方据此放大范围；
    否则返回 (names, dynamic)，dynamic=True 表示抓到动态装载，需要把全部
    带点号的字面量也作为候选。
    """
    try:
        tree = ast.parse(p.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):  # noqa: BLE001  # 放大，不放行
        # `SyntaxError` **不是** `ValueError` 的子类（很多人以为它是），只写
        # ValueError 的解析器会把语法错的文件当异常抛出整个判定——实测在
        # [11] 那条"解析不动的文件按最大范围算"上炸过一次。
        return None
    names = _imported_names(tree, p)
    dyn = False
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        fn = _call_name(n)
        if fn in _NAME_LOADERS:
            a = n.args[0] if n.args else None
            if isinstance(a, ast.Constant) and isinstance(a.value, str):
                names.append(a.value)      # 字面量能解析就不算动态
            else:
                dyn = True
        elif fn in _PATH_LOADERS:
            names.extend(_literals(n))
    if dyn:
        names.extend(s for s in _literals(tree) if "." in s)
    return names, dyn


def _seed_in_repo(p: Path | None, base: Path, queue: list[Path]) -> None:
    """只把仓库内存在的 .py 种入扫描队列；仓库外/解析不清的路径跳过。"""
    if not p:
        return
    p = Path(p)
    if not p.is_file():
        return
    try:
        if not p.resolve().is_relative_to(base):
            return
    except (OSError, ValueError):  # noqa: BLE001  # noqa: swallow（路径算不清 → 不猜，只按仓库内语义收窄）
        return
    queue.append(p)


def _handle_loaded_unit_shim(unit: str, root: Path, base: Path,
                             queue: list[Path],
                             esc_roots: list[str]) -> bool:
    """外部入口单元：把 plugins/ 加入放大范围，并尝试播种其 shim。

    返回 True 表示 shim 缺失、需要放大整个包根（判不出 import 时 fail-closed）。
    """
    if str(unit).removesuffix(".service") not in \
            tuple(u.removesuffix(".service") for u in LOADED_UNITS):
        return False
    # 外部入口（hermes）真正吃进去的是这个 shim，它再 sys.path.insert(STACK/"src")。
    # shim 不在（还没装、或装在别处）时**退回全集**：入口在仓库外，看不见它
    # import 了什么，这时"判不出"绝不能被写成"是新的"。
    shim = root / "plugins" / "agent_stack" / "__init__.py"
    if shim.is_file():
        _seed_in_repo(shim, base, queue)
        escalate = False
    else:
        escalate = True
    # 只有这个单元会把 `plugins/` 整棵读进去：那份目录是 install.sh 投递给
    # Hermes 的插件（`plugins/agent_stack` → `~/.hermes/plugins/`，
    # `plugins/web/local_http` → hermes 的 bundled 目录），我们的进程按名字
    # 找不到它（见 `_NAME_ROOTS`）。让 flow / supervisor / conductor 也认领
    # plugins/，等于每次改插件都在三个不相干的单元头上各造一条假警报。
    esc_roots.append("plugins")
    return escalate


def _drain_import_queue(queue: list[Path], got: set[Path],
                        root: Path) -> bool:
    """BFS 解析已种文件的 import 图；读不动或出现动态装载时返回 escalate。"""
    escalate = False
    while queue:
        p = queue.pop()
        if p in got:
            continue
        got.add(p)
        scanned = _scan_source(p)
        if scanned is None:
            escalate = True
            continue
        names, dyn = scanned
        if dyn:
            escalate = True
        for name in names:
            # 解析不到的点号名多半是标准库/第三方（`json`、`argparse`），
            # 它们不在这个仓库里，也就不会影响"要不要重启"。
            for t in _resolve(name, p, root) or _target_files(name, p, root):
                if t not in got:
                    queue.append(t)
    return escalate


def _expand_escalation(root: Path, esc_roots: list[str],
                       got: set[Path]) -> None:
    """动态装载抓不到目标时，把指定包根下全部 .py 收进范围。"""
    for d in esc_roots:
        pkg = root / d
        if pkg.is_dir():
            got.update(p for p in pkg.rglob("*.py")
                       if "__pycache__" not in p.parts
                       and ".localtest" not in p.parts)


def unit_sources(unit: str, script: Path,
                 root: Path | None = None) -> list[Path]:
    """这个单元的**进程**能装进内存的仓库 `.py` —— `running_stale` 的比较范围。

    为什么不用 `repo_sources()`（全集）：全集里 161 个文件有 30 个是
    "带连字符的独立进程脚本"（`scripts/agent-bridge.py`、`refresh-models.py`、
    `daily_review.py`…）。它们在 Python 里**根本不是合法模块名**，任何常驻
    进程都 import 不到；它们只以自己的进程跑（或被别的脚本 `subprocess` 拉起来，
    那时子进程读的是盘上的新代码，正是不需要重启谁的情形）。
    用全集的后果是狼来了：2026-11-04 实测，只改 `agent-bridge.py` 一个文件，
    doctor 同时喊 `agent-flow`、`agent-supervisor`、`hermes-gateway` 三个单元
    "跑的是旧代码，要重启"——三个都错。天天被假警报喊的判定，最后一句真话也没人信。

    怎么保证**不会因为精确而漏报**（漏报才是 2026-11-04 那两条 fix 的初衷）：
      · 只走 AST，不看运行时的 `sys.path` 猜测；
      · 文件读不动或解析不动（语法错、编码怪）→ 直接放大，不放行；
      · 出现"名字算出来的"装载（`import_module(var)` / `__import__(pkg)`）
        → 把整个 `src/` 收进范围（v3 的正文就在那儿，这也是唯一还能被这类
        动态名指到的地方）；同文件里所有像模块名的字面量（`_RUNNABLE` 那种表）
        也逐条解析，宁可多收；
      · 按路径装载的字面量（`spec_from_file_location(..., "metrics.py")`、
        f-string 的前缀 `agent_stack.gateways.model.`）→ 精确解析成文件或子树；
      · 仓库外的入口**不算"解析不动"**：它是外部进程的黑盒，我们为它立了合同
        （`LOADED_UNITS` → 从 shim 起算），合同不在盘上时才放大；
      · 判不了的单元（入口在仓库外且不在 `LOADED_UNITS`）由调用方给空集，
        这里不猜。
    """
    root = Path(root) if root else _repo_root()
    base = root
    try:
        base = root.resolve()
    except (OSError, ValueError):  # noqa: BLE001  # noqa: swallow（resolve 不了就用原样路径，下面的判定只会更保守）
        pass
    got: set[Path] = set()
    queue: list[Path] = []
    escalate = False        # 有一次动态装载抓不到目标 → 整个包根都算它的代码

    # 只种**仓库里**的 .py。仓库外的入口不参与：`hermes-gateway.service` 的
    # ExecStart 是仓库外二进制，塞进来 ast.parse 必失败 → 放大到整个包根；
    # 入口自身 mtime 由 running_stale 单独比，这里不收不影响新旧结论。
    _seed_in_repo(script, base, queue)
    esc_roots = list(_PKG_ROOTS)      # 放大时收哪些目录，见 plugins 处理
    escalate = _handle_loaded_unit_shim(
        unit, root, base, queue, esc_roots) or escalate

    escalate = _drain_import_queue(queue, got, root) or escalate
    if escalate:
        _expand_escalation(root, esc_roots, got)
    return sorted(got)


def running_stale(unit: str, run=_sh, proc: Path | None = None,
                  now=None, sources: list[Path] | None = None,
                  root: Path | None = None) -> dict:
    """跑着的这个服务，是不是**启动之后代码又被改过**。

    返回 `{"unit", "state", "pid", "age_s", "script", "changed", "msg"}`，
    `state` 四选一：
      · `stale`    —— 文件比进程新，内存里跑的还是旧代码，要重启才生效；
      · `current`  —— 进程比文件新；
      · `stopped`  —— 没有主进程，谈不上新旧；
      · `unknown`  —— 问不到 MainPID，或读不到进程年龄/入口脚本。
                       **绝不把"读不到"说成"是新的"**。

    比较的基准是**这个单元真正 import 的那些文件里最新的一个**（见
    `unit_sources`）：只看入口脚本时，改在 `src/agent_stack/**` 里的东西
    永远不会让任何服务变"陈旧"，而 v3 的正文恰好全住在那儿。反过来，拿整个
    仓库的 `.py` 当基准会造出**假警报**——`scripts/agent-bridge.py` 这种带连字符
    的独立进程脚本谁都 import 不到，改它却让三个常驻单元同时报陈旧。`changed`
    说清是哪一个文件决定了这个结论——运维要的是文件名，不是一句"它旧了"。

    `stopped` 与 `unknown` 必须分开：`rc != 0` 是"systemctl 连不上/单元不存在"，
    那一刻服务**可能正跑着**。把它报成"没在跑（谈不上新旧）"，看门狗检查就会
    在没总线的 shell（cron、不带 -t 的 ssh）里给出一个自信的绿灯——和这条判定
    要防的事故是同一类。

    为什么值得单独判一次：`git diff` 干净、md5 一致、全量测试全绿，三件事
    同时成立而线上跑的还是两天前的代码——这段空档里所有"已经修好了"的汇报
    都是关于仓库的，不是关于系统的。
    """
    now = time.time() if now is None else now
    if _uses_linux_service(run):
        pid, queried = services._linux_pid_state(unit, run=run)
    else:
        pid, queried = services.pid_state(unit)
    if not queried:
        return {"unit": unit, "state": "unknown", "pid": 0, "age_s": None,
                "script": "",
                "msg": ("问不到 MainPID（服务后端查询失败）"
                        "——没有用户总线、后端不可用或单元不存在时不猜新旧")}
    if pid is None or pid <= 0:
        return {"unit": unit, "state": "stopped", "pid": 0, "age_s": None,
                "script": "", "msg": "没有主进程（未运行/单元不存在），谈不上代码新旧"}
    age = _proc_age(pid, proc=proc)
    script = script_of(unit, run=run)
    if age is None or not script.is_file():
        return {"unit": unit, "state": "unknown", "pid": pid, "age_s": age,
                "script": str(script), "msg": "读不到进程年龄或入口脚本，无法判定新旧"}
    mod_age = now - script.stat().st_mtime
    newest = script
    # 入口在仓库里 → 整个包的 `.py` 都算这个服务的代码（见 `repo_sources`）。
    # `sources=None` 才自动扫：单测传 `[]` 就退回"只看入口脚本"的老语义，
    # 两种语义在同一次调用里各测各的，不靠临时目录碰巧没有 src/。
    if sources is None:
        root_ = Path(root) if root else _repo_root()
        sources = (unit_sources(unit, script, root_)
                   if _loads_repo(unit, script, root_) else [])
    for p in sources or []:
        try:
            a = now - p.stat().st_mtime
        except OSError:  # noqa: swallow（部署中途文件被删：跳过这一条，不改结论；把它当"很新"会让每次部署都报陈旧）
            continue
        if a < mod_age:
            mod_age, newest = a, p
    if mod_age < age:
        label = _rel(newest, root)
        return {"unit": unit, "state": "stale", "pid": pid, "age_s": int(age),
                "script": str(script), "changed": str(newest),
                "msg": (f"{label} 在这个进程（pid {pid}，已跑 {int(age)}s）"
                        f"启动后 {int(age - mod_age)}s 被改过 → 跑的是旧代码，"
                        f"重启 {unit} 才生效")}
    return {"unit": unit, "state": "current", "pid": pid, "age_s": int(age),
            "script": str(script), "changed": str(newest),
            "msg": (f"{_rel(newest, root)} 比这个进程（pid {pid}，已跑 "
                    f"{int(age)}s）旧，是新的")}


__all__ = ["ENGINE_UNITS", "UNIT_ENGINE", "PERSONA", "DEFAULT_ENGINE", "LOOP_UNITS",
           "STATE_FILES", "WATCHDOG_UNIT", "home", "lease_path", "bus_env", "has_bus",
           "is_enabled", "is_active", "persona_for", "state_file", "halted",
           "resolve", "loop_unit", "claim", "holder",
           "script_of", "repo_sources", "unit_sources",
           "LOADED_UNITS", "RESIDENT_UNITS", "resident_units",
           "running_stale"]
