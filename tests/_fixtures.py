"""共享测试夹具 —— 本仓库**不用 pytest**。

78 个 `tests/test-*.py` 都是独立脚本：各自抄一份 `check()` 计数器、各自
`tempfile.mkdtemp()` 搭 HOME、各自写假实现。重复本身不是罪，但三样东西
重复得最容易出错：

  1. **环境隔离**：HOME / AGENT_STACK_TOPICS / AGENT_STACK_QUEUE /
     AGENT_STACK_HANDOFF_DIR 是**进程级**变量，测试之间会串。忘了还原，
     后一个测试就写进前一个已删的临时目录，或更糟——写进真实 `~/topics`、
     `~/life`、消息队列。`tmp_home()` 把"设进去 + 还原"收在一处。
  2. **假端口**：假实现要和真实现**同形状**，接口一变就吵
     （TypeError/AttributeError），而不是静默通过。这里的 FakeExec /
     FakeSessionStore / FakeLLM 都按真接口签名写。
  3. **check/summary**：省掉每个文件重抄计数器与退出码。

为什么不是 `conftest.py`：conftest 是 pytest 的**自动加载**约定，本机没装
pytest（`python3 -c "import pytest"` 失败）。叫 conftest 会让人以为它会自动
生效，其实永远不会被加载——那比没有更坏。所以这是一个**显式 import** 的
普通模块：

    sys.path.insert(0, os.path.join(ROOT, "tests"))
    from _fixtures import Harness, tmp_home, FakeExec, FakeLLM, FakeSessionStore
"""

from __future__ import annotations

import os
import inspect
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

# 让脚本无论从哪跑都能 import agent_stack（与 tests/unit/* 的 sys.path 一致）。
_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from agent_stack.ports import clock as PCLOCK          # noqa: E402
from agent_stack.ports.exec import ExecResult          # noqa: E402

__all__ = ["Harness", "tmp_home", "FakeExec", "FakeLLM", "FakeSessionStore",
           "FakeClock", "ExecResult", "same_shape", "write_fake_cli",
           "isolated_agents_config"]

# 假时钟直接复用端口层的那一个（wiring 的 test profile 用的也是它），
# 不另造一份——两份 FakeClock 迟早行为分叉。
FakeClock = PCLOCK.FakeClock


def offline_model_config():
    import atexit
    import json
    from agent_stack import config
    root = Path(tempfile.mkdtemp(prefix="offline-model-config-"))
    source = Path(__file__).resolve().parents[1] / "config"
    for p in source.glob("*.json"):
        shutil.copyfile(p, root / p.name)
    registry = json.loads((root / "providers.json").read_text(encoding="utf-8"))
    keys = []
    for name, spec in registry.get("providers", {}).items():
        if spec.get("key_env") in ("GATEWAY_KEY", "MAGPIE_KEY"):
            keys.append(f"{spec['key_env']}=offline-test-key")
        if spec.get("key_file"):
            path = root / f"{name}-auth.json"
            field = spec["key_file"].get("field", "access_token")
            path.write_text(json.dumps({field: "offline-test-key"}), encoding="utf-8")
            spec["key_file"]["path"] = str(path)
    (root / "providers.json").write_text(json.dumps(registry), encoding="utf-8")
    (root / "stack.env").write_text("\n".join(keys) + "\n", encoding="utf-8")
    entries = json.loads((root / "model-rank.json").read_text(encoding="utf-8"))["entries"]
    catalog = {"models": [{"model": e["model"], "src": "gateway-catalog"}
                          for e in entries if e.get("provider") != "nous"]}
    (root / "model-catalog.json").write_text(json.dumps(catalog), encoding="utf-8")
    config.CONFIG = root
    atexit.register(shutil.rmtree, root, ignore_errors=True)
    return root


class Harness:
    """check/summary 计数器。`summary()` 默认失败即 `sys.exit(1)`。"""

    def __init__(self, title: str = ""):
        self.title = title
        self.passed = 0
        self.failed: list[str] = []

    def check(self, name: str, cond: bool, detail: str = "") -> bool:
        if cond:
            self.passed += 1
            print(f"  ✓ {name}")
        else:
            self.failed.append(name)
            print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))
        return bool(cond)

    def summary(self, *, exit_on_fail: bool = True) -> int:
        print("\n" + "=" * 50)
        print(f"通过 {self.passed} / 失败 {len(self.failed)}")
        if self.failed:
            print("失败项：" + ", ".join(self.failed))
            if exit_on_fail:
                sys.exit(1)
            return 1
        print("全部通过")
        return 0


_ENV_KEYS = ("HOME", "USERPROFILE", "AGENT_STACK_HOME", "AGENT_STACK_ROOT",
             "AGENT_STACK_TOPICS", "AGENT_STACK_LIFE_DIR",
             "AGENT_STACK_QUEUE", "AGENT_STACK_HANDOFF_DIR",
             "AGENT_STACK_PROFILE")


@contextmanager
def tmp_home(prefix: str = "stack-test-", *, install: bool = False,
             profile: str = "test"):
    """把 HOME 与所有 `AGENT_STACK_*` 根目录指向临时目录，退出时**还原**。

    `AGENT_STACK_ROOT` 也一起钉住。少了这一条，`python3 tests/run-local.py`
    跑出来的"临时目录"其实半真半假：run-local 会把 ROOT 设成仓库，
    于是所有在 tmp_home 里读角色提示词的测试读到的是**生产 roles/*.md**，
    自己写的假提示词根本不会被读到（2026-11-04 实测：单跑
    `tests/unit/test_fresh_attempt.py` 全绿，进聚合器就红，因为聚合器给了
    ROOT）。谁的调用点在 `_stack_root()`（读 env 的时机是**调用时**），
    谁的考卷就在生产树上。

    `install=True` 时顺带 `wiring.install(profile, home=...)`，把端口默认
    实现也指到临时目录；退出时 `wiring.install("prod")` 还原，避免把临时
    state 留给后续测试。
    """
    home = Path(tempfile.mkdtemp(prefix=prefix))
    saved = {k: os.environ.get(k) for k in _ENV_KEYS}
    queue = home / ".hermes" / "autonomous" / "message_queue"
    os.environ["HOME"] = str(home)
    os.environ["USERPROFILE"] = str(home)  # Windows Path.home() 认它不认 HOME
    os.environ["AGENT_STACK_HOME"] = str(home)
    os.environ["AGENT_STACK_ROOT"] = str(home / "agent-stack")
    os.environ["AGENT_STACK_TOPICS"] = str(home / "topics")
    os.environ["AGENT_STACK_LIFE_DIR"] = str(home / "life")
    os.environ["AGENT_STACK_QUEUE"] = str(queue)
    os.environ["AGENT_STACK_HANDOFF_DIR"] = str(home / "life" / "handoffs")
    os.environ["AGENT_STACK_PROFILE"] = profile
    for d in (home / "topics", queue, home / "life" / "handoffs"):
        d.mkdir(parents=True, exist_ok=True)
    try:
        if install:
            from agent_stack import wiring
            wiring.install(profile, home=home)
        yield home
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        if install:
            from agent_stack import wiring
            wiring.install("prod")
        shutil.rmtree(home, ignore_errors=True)


class FakeExec:
    """假 `ExecPort`。按命令子串脚本化返回，记录所有调用。

    签名与 `SubprocessExec.run` 一致（`run(cmd,*,cwd,timeout,env,...)`），
    返回 `ExecResult`。接口一变就吵，不会静默通过。
    """

    def __init__(self, default: ExecResult | None = None,
                 script: dict[str, ExecResult] | None = None):
        self.default = default or ExecResult(0, "", "", False, 0.0)
        self.script = dict(script or {})
        self.calls: list[list[str]] = []

    def run(self, cmd, *, cwd=None, timeout=None, env=None, **_kw) -> ExecResult:
        argv = [str(x) for x in cmd] if isinstance(cmd, (list, tuple)) else [str(cmd)]
        self.calls.append(argv)
        joined = " ".join(argv)
        for needle, res in self.script.items():
            if needle in joined:
                return res
        return self.default


class FakeSessionStore:
    """假 `SessionStore`（ports/session）。内存字典，**数据形状与真实现一致**
    （`{"version":1,"sessions":{key:[{"id":...}]}}`），且带 `get`/`record`，
    所以 `as_session_store()` 会原样返回它（鸭子类型），不会被换成真实现。
    """

    def __init__(self, root: Path | str | None = None):
        self.root = Path(root) if root else Path(".")
        self._d: dict[str, dict] = {}

    def load(self, topic: str) -> dict:
        return self._d.setdefault(str(topic), {"version": 1, "sessions": {}})

    def get(self, topic: str, key: str) -> str:
        hist = (self.load(topic).get("sessions") or {}).get(str(key)) or []
        return str(hist[-1].get("id") or "") if hist else ""

    def history(self, topic: str, key: str) -> list[dict]:
        return list((self.load(topic).get("sessions") or {}).get(str(key)) or [])

    def record(self, topic: str, key: str, sid: str, model: str = "",
               note: str = "") -> None:
        if not sid:
            return
        sess = self.load(topic).setdefault("sessions", {})
        hist = sess.setdefault(str(key), [])
        if hist and hist[-1].get("id") == sid:
            return                       # 与真实现同：同会话不重复记
        hist.append({"id": str(sid), "model": str(model),
                     "note": str(note), "at": "fake"})


class FakeLLM:
    """假模型网关。只实现**注入点真正用到**的方法：complete / complete_json /
    review / pick / family / parse_json。响应脚本化（固定值即可覆盖大多数
    纯逻辑测试）。prompts 记录下来供断言"到底问了模型什么"。

    参数表用 `**_kw` 兜住：真网关（`gateways/model/__init__.py`）以后加关键字
    参数时，这里不该成为红的原因。要断言某个参数**传到了**，就把参数名显式写进
    桩里并记下来（`tests/test-handoff.py` 的 `Llm` 那样），同时用 `same_shape`
    核它没比真接口窄——把签名写窄了又不核，新参数进来时抛的是 TypeError，而
    调用点常常正把它当"上游挂了"吞掉（`handoff.summarize` 就是），
    于是红的是三条不相干的断言。
    """

    def __init__(self, *, complete: str = "", json: dict | None = None,
                 review: dict | None = None, model: str = "fake-model",
                 family: str = "fake"):
        self._complete = complete
        self._json = dict(json or {})
        self._review = dict(review or {"ok": True})
        self._model = model
        self._family = family
        self.prompts: list[str] = []

    def complete(self, prompt, *, kind: str = "chat", model: str = "", **_kw) -> str:
        self.prompts.append(str(prompt))
        return self._complete

    def complete_json(self, prompt, *, kind: str = "chat", model: str = "", **_kw) -> dict:
        self.prompts.append(str(prompt))
        return dict(self._json)

    def review(self, payload, *, exclude_family: str = "", kind: str = "review", **_kw) -> dict:
        self.prompts.append(str(payload))
        return dict(self._review)

    def pick(self, kind: str = "chat", exclude_family: str = "", live: bool = False) -> str:
        return self._model

    # 租约面与真网关同形（agents/session.py 取模型走 acquire；拿不到模型
    # 会暂缓会话而不是退回 profile 默认模型）。桩里缺这几个方法会让
    # acquire 抛 AttributeError → 会话被判"取模型失败"而暂缓。
    def acquire(self, agent: str = "", **_kw) -> dict:
        return {"model": self._model}

    def release(self, agent: str = "") -> None:
        return None

    def renew(self, agent: str = "") -> bool:
        return True

    def report_failure(self, model: str = "", provider: str = "",
                       reason: str = "") -> int:
        return 0

    def family(self, model) -> str:
        return self._family

    def parse_json(self, text) -> dict:
        from agent_stack.gateways.model import parse_json
        return parse_json(text)


def same_shape(h: Harness, fake, real, method: str) -> bool:
    """假实现的某个方法必须**不比真的窄**：真的多一个参数，假的就得跟着多一个。

    为什么单独核这一条：本模块的立身之语是"接口一变就吵（TypeError），而不是
    静默通过"。2026-11-06 实测这句话是假的——`complete_json` 加了归因参数
    `agent=`，三处手写的窄桩没跟上，`TypeError` 落在 `handoff.summarize`
    外面那层为"上游 502"写的 `except` 里，被翻译成了"摘要为空、一次都没问"。
    于是吵的地方不吵了，红的是三条不相干的断言，而失败信息看起来像交接逻辑坏了。

    窄桩本身不是错（数调用次数就得窄到能数），错的是**没人看得出它是窄了**。
    这条检查把"看不出来"去掉：参数集一变小就红，红在真正的原因上。
    """
    try:
        fp = inspect.signature(getattr(fake, method)).parameters
        rp = inspect.signature(getattr(real, method)).parameters
    except (AttributeError, TypeError, ValueError) as exc:
        return h.check(f"{type(fake).__name__}.{method} 的签名可比", False,
                       f"{type(exc).__name__}: {exc}")
    kinds = (inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in fp.values()):
        missing: list[str] = []          # 收 **kw 的桩永远不窄
    else:
        missing = [n for n, p in rp.items() if p.kind in kinds and n not in fp]
    return h.check(f"{type(fake).__name__}.{method} 不比真的窄",
                   not missing,
                   f"真接口多这些参数，桩接不住：{missing}｜调用点传过来就是 "
                   "TypeError，而它可能被上游的 except 吞成「什么都没发生」")


def write_fake_cli(path, body: str):
    """写一个能真执行的假 CLI（``body`` 是 Python 代码），返回可执行入口路径。

    为什么不用 ``#!<sys.executable>``：内核 shebang 只按**第一个空格**切解释器
    路径，Python 装在带空格的目录（如 macOS 的
    ``…/Application Support/Doubao/sandbox_runtime/…/python3``）时 exec 直接
    ENOENT——测试里的假 CLI 于是全部"探测失败"（2026-12-27 本机实测 5 个
    测试因此红）。POSIX 用 ``/bin/sh`` 包装并正确引用解释器路径；Windows 写
    ``.py`` + ``.bat``。正文写到同目录的 ``<name>.py``，入口仍是 ``path``。
    """
    import shlex
    import stat as _stat

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    script = p.with_name(p.name + ".py")
    script.write_text(str(body).rstrip("\n") + "\n", encoding="utf-8")
    if os.name == "nt":
        bat = p.with_name(p.name + ".bat")
        bat.write_text("@echo off\r\n"
                       f'"{sys.executable}" "%~dp0{script.name}" %*\r\n',
                       encoding="utf-8", newline="")
        return bat
    p.write_text("#!/bin/sh\n"
                 f"exec {shlex.quote(sys.executable)} "
                 f"{shlex.quote(str(script))} \"$@\"\n",
                 encoding="utf-8")
    p.chmod(p.stat().st_mode | _stat.S_IEXEC)
    return p


@contextmanager
def isolated_agents_config(path=None):
    """让用例看到**出厂默认**的 agents 配置（等价于本机没有 config/agents.json）。

    为什么需要：``config/agents.json`` 不入库，本机把它从 ``default=cli``
    改成真实 CLI（codebuddy/doubao/copilot…）后，假设“默认壳 = 原生 CLI、
    会话走模型层”的用例会随开发机的配置红/绿（2026-12-27 实测 7 个测试）。
    用例应自己决定用哪套驱动配置，而不是继承开发者机器上的文件。只改
    agents drivers 模块的读取路径与缓存，不碰其它 config/*。
    """
    from agent_stack.agents import drivers as DRIVERS

    old = (DRIVERS._config_path, DRIVERS._CACHE)
    missing = (Path(path) if path else
               Path(tempfile.gettempdir()) / f"agent-stack-no-agents-{os.getpid()}.json")
    DRIVERS._config_path = lambda: missing
    DRIVERS._CACHE = None
    try:
        yield
    finally:
        DRIVERS._config_path, DRIVERS._CACHE = old
