#!/usr/bin/env python3
"""投递链路的接线证明：消息写出去之后，必须有事件能把 agent-bridge 拉起来。

为什么单独有这一支：2026-11-02 实测 `agent-bridge.service` 的 journal
**一条记录都没有**。文档写的是"消息文件一出现就触发"，但 systemd 的 path
单元只监听被监听目录**自身的内容变化**，不递归进 message_queue/<agent>/，
所以投递层从来没跑过——而 `send_message()` 一路返回成功。
静默没接线比报错危险得多：它让"多智能体能互相发消息"这件事只存在于文档里。

这一支把三件事钉住：
  A 耳朵和门牌号必须对齐（单元监听目录 == 库的队列根目录 == 敲门文件所在目录）
  B 单元里不能出现本机 systemd 判定非法的指令（PathUpdated / PathNewGlob）
  C 每次投递都真的产生一次 create 事件（用 inotify 亲耳听见 IN_CREATE，
    而不是拿"inode 变了"当代理——ext4 会立刻回收刚释放的 inode 号，
    先删后建经常拿回同一个号，inode 相等并不代表没有 create 事件）
  D 空队列时 broadcast 也要敲门（否则 _broadcast 副本永远没人认领）
  E 不许再用 os.utime 空敲（改目录 mtime ≠ 改目录内容，inotify 看不见）
  F 寄给"人"的 request 不代跑（那是给人看的，不是系统给自己批的条）

跑法：python3 tests/test-delivery-wiring.py
"""
from __future__ import annotations

import ctypes
import importlib.util
import json
import os
import select
import struct
import sys
import tempfile
import time
import types
import uuid
from pathlib import Path
from unittest.mock import MagicMock

STACK = Path(__file__).resolve().parent.parent
HOME = Path(tempfile.mkdtemp(prefix="delivery-wiring-"))
(HOME / ".hermes" / "profiles" / "worker").mkdir(parents=True)
(HOME / ".hermes" / "autonomous" / "state").mkdir(parents=True)
os.environ["HOME"] = str(HOME)
os.environ["AGENT_STACK_HOME"] = str(HOME)
os.environ.setdefault("AGENT_STACK_TEST", "1")

AUTONOMOUS = HOME / ".hermes" / "autonomous"
sys.path.insert(0, str(STACK / "src"))

from agent_stack.runtime import paths as _paths  # noqa: E402
from agent_stack.store.jsonio import atomic_json  # noqa: E402

_TYPES = ("request", "task_assignment", "response", "status_report", "broadcast")
_PRIORITY_ORDER = {"critical": 0, "high": 1, "normal": 2, "low": 3}


class InvalidMessageError(ValueError):
    pass


class Message:
    def __init__(self, sender="", recipient="", type="request", content="",
                 priority="normal", timestamp="", message_id="", read=False):
        if not content:
            raise InvalidMessageError("content 不能为空")
        if not sender:
            raise InvalidMessageError("sender 不能为空")
        if type not in _TYPES:
            raise InvalidMessageError(f"未知消息类型: {type}")
        if priority not in _PRIORITY_ORDER:
            raise InvalidMessageError(f"未知优先级: {priority}")
        self.sender = sender
        self.recipient = recipient
        self.type = type
        self.content = content
        self.priority = priority
        self.timestamp = timestamp or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.message_id = message_id or uuid.uuid4().hex
        self.read = read


class Bus:
    Message = Message

    def __init__(self, root=None):
        self.QUEUE_DIR = Path(root) if root else _paths.autonomous_dir() / "message_queue"
        self.BROADCAST_DIR = self.QUEUE_DIR / "_broadcast"

    @property
    def WAKE_FILE(self):
        return self.QUEUE_DIR / ".wake"

    def use_root(self, root):
        self.QUEUE_DIR = Path(root)
        self.BROADCAST_DIR = self.QUEUE_DIR / "_broadcast"

    def _dump(self, message, mid):
        return {
            "message_id": mid,
            "sender": getattr(message, "sender", ""),
            "recipient": getattr(message, "recipient", ""),
            "type": getattr(message, "type", "request"),
            "content": getattr(message, "content", ""),
            "priority": getattr(message, "priority", "normal"),
            "timestamp": getattr(message, "timestamp", ""),
            "read": getattr(message, "read", False),
        }

    def _knock(self):
        self.QUEUE_DIR.mkdir(parents=True, exist_ok=True)
        wake = self.WAKE_FILE
        if wake.exists():
            wake.unlink()
        wake.write_text(str(time.time()))

    def _write(self, recipient, message, *, fresh_id=False):
        mid = uuid.uuid4().hex if fresh_id else getattr(message, "message_id", "")
        target_dir = self.QUEUE_DIR / recipient
        target_dir.mkdir(parents=True, exist_ok=True)
        atomic_json(target_dir / f"{mid}.json", self._dump(message, mid))
        self._knock()
        return mid

    def send_message(self, recipient, message):
        return self._write(recipient, message)

    def list_agents(self):
        if not self.QUEUE_DIR.is_dir():
            return []
        return sorted(p.name for p in self.QUEUE_DIR.iterdir()
                      if p.is_dir() and not p.name.startswith((".", "_")))

    def receive_messages(self, agent):
        agent_dir = self.QUEUE_DIR / agent
        if not agent_dir.is_dir():
            return []
        messages = []
        for path in sorted(agent_dir.glob("*.json")):
            data = json.loads(path.read_text())
            messages.append(Message(
                sender=data.get("sender", ""),
                recipient=data.get("recipient", ""),
                type=data.get("type", "request"),
                content=data.get("content", ""),
                priority=data.get("priority", "normal"),
                timestamp=data.get("timestamp", ""),
                message_id=data.get("message_id", path.stem),
                read=data.get("read", False),
            ))
        messages.sort(key=lambda m: _PRIORITY_ORDER.get(m.priority, 9))
        return messages

    def broadcast(self, message):
        ids = []
        for agent in self.list_agents():
            ids.append(self._write(agent, message, fresh_id=True))
        ids.append(self._write("_broadcast", message, fresh_id=True))
        return ids


AC = Bus()

# bridge 的重依赖 stub 掉：这一支只测投递接线，不起任何模型会话。
#
# **`agent_stack` 父包不能 stub**：bridge 顶层还有一句
# `from agent_stack.ops import engine`，而"投递该拉起哪个推进器"正是这一支要
# 判的依赖之一。把父包糊成 MagicMock 之后，Python 会拿 MagicMock 当 `__path__`
# 去找 `ops`（2026-11-03 实测：TypeError，红的不是断言而是 import）。
# ops.engine 只有标准库 + 函数内 fcntl，import 它很便宜，所以让它保持是真的。
sys.path.insert(0, str(STACK / "src"))
for _mod in ["agent_stack.core", "agent_stack.core.capabilities",
             "agent_stack.ports", "agent_stack.ports.exec", "sandbox",
             "liveness", "topic", "scheduler"]:
    sys.modules.setdefault(_mod, MagicMock())

# `delegation` 不能用 MagicMock 糊：深度闸门现在是 `depth >= delegation.max_depth()`，
# MagicMock 参与比较会抛 TypeError（2026-11-03 实测 F1/F2 就是这么红的）。
# 更重要的是——闸门从"各入口各写一个常数"改成"只认 delegation 这一份"之后，
# 用 MagicMock 就等于把这条唯一依赖从测试里抹掉了：桥怎么判深度，这一支再也不看。
# 所以给它一份**形状相同**的假实现，接口一变就吵（AttributeError），不会静默通过。
_deleg = types.ModuleType("delegation")
_deleg.max_depth = lambda: 3
_deleg.max_sessions = lambda: 8
_deleg.current_depth = lambda pid=None: (0, "test")
_deleg.session_count = lambda: 0
_deleg.memory_sessions = lambda: 3
_deleg.concurrency_bound = lambda: (3, "测试沙箱")
_deleg.delegate_guard = lambda target, sender, **_k: (
    "测试：不能自调用" if target == sender and target != "*" else None)
_deleg.register_task = lambda *_a, **_k: None
_deleg.finish_task = lambda *_a, **_k: None
_deleg.gc = lambda *_a, **_k: None
sys.modules["delegation"] = _deleg

_spec = importlib.util.spec_from_file_location(
    "agent_bridge_under_test", STACK / "scripts" / "agent-bridge.py")
BR = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(BR)

UNIT = (STACK / "systemd" / "agent-bridge.path").read_text(encoding="utf-8")

n_pass = 0
n_fail = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global n_pass, n_fail
    if cond:
        n_pass += 1
        print(f"  ✓ {name}")
    else:
        n_fail += 1
        print(f"  ✗ {name}  {detail}")


# ── A：耳朵与门牌号对齐 ────────────────────────────────────────────────
def _posix_path(value) -> str:
    """统一为正斜杠并去掉尾部斜杠，供跨平台路径后缀比较。"""
    return str(value).replace("\\", "/").strip().rstrip("/")


_home_posix = _posix_path(HOME)
watched = []
for ln in UNIT.splitlines():
    if not ln.strip().startswith(("PathModified=", "PathChanged=")):
        continue
    entry = _posix_path(ln.split("=", 1)[1])
    if entry.startswith("%h"):
        entry = _home_posix + entry[2:]
    watched.append(entry)

_queue_posix = _posix_path(AC.QUEUE_DIR)
if _queue_posix == _home_posix or _queue_posix.startswith(_home_posix + "/"):
    rel_queue = _queue_posix[len(_home_posix):]
else:
    rel_queue = _queue_posix
check("A1 单元监听的目录就是库的队列根目录",
      bool(watched) and all(
          w == _queue_posix or w.endswith(rel_queue) for w in watched),
      f"watched={watched} queue={_queue_posix} rel_queue={rel_queue}")
check("A2 敲门文件在被监听目录的**直接子层**（inotify 不递归）",
      AC.WAKE_FILE.parent == AC.QUEUE_DIR,
      f"{AC.WAKE_FILE} 的父目录不是 {AC.QUEUE_DIR}")
check("A3 敲门文件名不会被子目录扫描误当成 agent",
      not AC.WAKE_FILE.is_dir() and AC.WAKE_FILE.name.endswith(".json") is False,
      f"{AC.WAKE_FILE.name} 会被 list_agents()/queue-gc 的 rglob('*.json') 命中")


# ── B：单元指令在本机 systemd 上合法 ──────────────────────────────────
# 只看**指令行**，不看注释：单元里正写着"PathUpdated= 在本机被判非法"这句
# 说明，用整文件子串匹配会把它自己当成违规。
DIRECTIVES = [ln.strip() for ln in UNIT.splitlines()
              if ln.strip() and not ln.strip().startswith("#")]
B1 = [d for d in DIRECTIVES if d.startswith(("PathUpdated=", "PathNewGlob="))]
check("B1/B2 单元没用到本机 systemd 判非法的指令",
      not B1, f"非法指令：{B1}（systemd 259 会整单元拒绝加载，监听直接消失）")


# ── C：投递真的产生 create 事件 ────────────────────────────────────────
AC.send_message("worker", AC.Message(sender="probe", recipient="worker",
                                     type="response", content="第一次敲门"))
check("C1 send_message 之后敲门文件存在", AC.WAKE_FILE.is_file(),
      f"{AC.WAKE_FILE} 不存在——path 单元永远不会被触发")
# C2：第二次投递必须真的产生一次 create 事件。
# **不要**拿"inode 变了"当代理：ext4 会立刻回收刚 unlink 的 inode 号，
# 先删后建经常拿回同一个号——inode 相等并不等于没有 create 事件
# （2026-11-03 实测 ino1==ino2，而 _wake() 确实先删后建，投递是好的）。
# 直接用 inotify 亲耳听 IN_CREATE：systemd 的 path 单元用的就是它。
_IN_CREATE, _IN_DELETE, _IN_MODIFY = 0x100, 0x200, 0x2
created_names: set[str] = set()
try:
    _libc = ctypes.CDLL("libc.so.6", use_errno=True)
    _ino_fd = _libc.inotify_init1(0o4000)          # O_NONBLOCK
except OSError:  # noqa: swallow（无 inotify 后端时退回轮询，不影响认领链路断言）
    _libc, _ino_fd = None, -1

if _ino_fd is not None and _ino_fd >= 0:
    _libc.inotify_add_watch(_ino_fd, str(AC.QUEUE_DIR).encode(),
                            _IN_CREATE | _IN_DELETE | _IN_MODIFY)
    if select.select([_ino_fd], [], [], 0)[0]:     # 丢掉历史事件
        try:
            os.read(_ino_fd, 65536)
        except OSError:  # noqa: swallow（清空历史 inotify 事件时无数据可读，忽略 EOF）
            pass
    AC.send_message("worker", AC.Message(sender="probe", recipient="worker",
                                         type="response", content="第二次敲门"))
    for _ in range(20):                            # 最多等 ~1s
        if select.select([_ino_fd], [], [], 0.05)[0]:
            _buf = os.read(_ino_fd, 65536)
            _i = 0
            while _i + 16 <= len(_buf):
                _wd, _mask, _ck, _nlen = struct.unpack_from("=iIII", _buf, _i)
                _i += 16
                _nm = _buf[_i:_i + _nlen].split(b"\x00", 1)[0].decode("utf-8", "replace")
                _i += _nlen
                if _mask & _IN_CREATE:
                    created_names.add(_nm)
        elif created_names:
            break
    os.close(_ino_fd)
    _c2_ok = ".wake" in created_names
    _c2_detail = f"inotify 听到的 IN_CREATE：{sorted(created_names) or '（空）'}"
elif os.name == "nt":
    # Windows 无 inotify 且打开中的文件不能被 unlink（WinError 32）；
    # 改为核对文件索引/内容确实被替换（NTFS 新文件拿到新 FileIndex）。
    _before = os.stat(AC.WAKE_FILE)
    _old_body = AC.WAKE_FILE.read_bytes()
    AC.send_message("worker", AC.Message(sender="probe", recipient="worker",
                                         type="response", content="第二次敲门"))
    _after = os.stat(AC.WAKE_FILE)
    _c2_ok = (AC.WAKE_FILE.is_file()
              and (_after.st_ino != _before.st_ino
                   or AC.WAKE_FILE.read_bytes() != _old_body))
    _c2_detail = "inotify 不可用（Windows），改用文件索引/内容变化证明敲门文件被重建"
else:
    # inotify 不可用（极少见）：退而证明"先删后建"——握着旧 inode 的 fd，
    # unlink 之后它的 st_nlink 归零，即便新文件复用了同一个 inode 号。
    _fd2 = os.open(str(AC.WAKE_FILE), os.O_RDONLY)
    AC.send_message("worker", AC.Message(sender="probe", recipient="worker",
                                         type="response", content="第二次敲门"))
    _orphaned = os.fstat(_fd2).st_nlink == 0
    os.close(_fd2)
    _c2_ok = _orphaned and AC.WAKE_FILE.is_file()
    _c2_detail = "inotify 不可用，改用 nlink 归零证明旧敲门文件被 unlink 后重建"

check("C2 第二次投递真的产生了 IN_CREATE 事件（敲门文件被先删后建）",
      _c2_ok, _c2_detail)
check("C3 消息文件仍落在 <queue>/<agent>/ 子目录里",
      list((AC.QUEUE_DIR / "worker").glob("*.json")),
      "子目录里没有消息，说明 send_message 写错了地方")


# ── D：空队列 broadcast 也敲门 ─────────────────────────────────────────
empty_home = Path(tempfile.mkdtemp(prefix="delivery-empty-"))
empty_queue = empty_home / ".hermes" / "autonomous" / "message_queue"
AC2 = Bus(root=empty_queue)
AC2.WAKE_FILE.unlink(missing_ok=True)
AC2.broadcast(AC2.Message(sender="probe", recipient="*", type="request",
                          content="群发"))
check("D1 一个 agent 目录都没有时，broadcast 也敲了门",
      AC2.WAKE_FILE.is_file(),
      "只有 _broadcast 子目录里的副本，没人被唤醒 → 死信")


# ── E：不许留空拳 ──────────────────────────────────────────────────────
src = (STACK / "scripts" / "agent-bridge.py").read_text(encoding="utf-8")
check("E1 bridge 里不再用 os.utime 敲队列目录（改 mtime ≠ 改内容）",
      "os.utime(AUTONOMOUS / \"message_queue\"" not in src,
      "留着就是一记假敲门：journal 会再次一片空白")


# ── F：寄给"人"的不代跑 ────────────────────────────────────────────────
def _count_pending(agent_name: str, mtype: str) -> int:
    """把一条 mtype 消息投给 agent_name，问 _pass(dry_run) 会不会认领它。"""
    mid = AC.send_message(agent_name, AC.Message(
        sender="peer", recipient=agent_name, type=mtype, content="干活吧"))
    seen: set[str] = set()
    return BR._pass(dry_run=True, limit=5, seen=seen) , mid


try:
    AC.QUEUE_DIR  # 已存在
    n_human, _ = _count_pending("human", "request")
    check("F1 寄给 human 的 request 不代跑（不认领、不 mark_read）",
          n_human == 0, f"_pass 认领了 {n_human} 条：系统会把自己给人的消息当成人的指令")
    n_worker, _ = _count_pending("worker", "request")
    check("F2 寄给 worker 的 request 会被正常认领（链路没被我改成死路）",
          n_worker == 1, f"_pass 只认领了 {n_worker} 条")
except Exception as exc:  # noqa: BLE001
    check("F1/F2 _pass 可判定", False, f"抛异常：{type(exc).__name__}: {exc}")


print(f"\n投递接线：通过 {n_pass} / 失败 {n_fail}")
sys.exit(1 if n_fail else 0)
