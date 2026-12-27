#!/usr/bin/env python3
"""agent 间通信网关（`gateways/message/queue.py`）的数据层测试。

为什么单独一个文件
------------------
这个模块是 v3 里"agent 间通话"那条出口的数据层。它的每条规则都对应一次
真实故障，而这些故障**不会让任何测试变红**：

  * 不写 `.wake`（或对已存在的文件原地改内容）→ `send` 返回成功、
    `agent-bridge.path` 的 inotify（非递归监听）看不见 create 事件 →
    表现为"消息发出去了，对方一直没动"。
  * `pending()` 用错触发口径 → backlog 恒为 0，队列"看起来永远健康"。
  * 回写状态时不拿 `raw` 当底 → 第三方写的键（平台回执）凭空消失。
  * `hops_of` 把正文里提到的 `[[hops:9]]` 当成深度 → 委派闸门误判。

全程临时目录 + 真文件 IO：不起 hermes、不起桥、不连网关。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.contracts import MessageType                 # noqa: E402
from agent_stack.gateways.message import queue as Q           # noqa: E402
from agent_stack.gateways.message import hermes_compat as C  # noqa: E402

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


TMP = Path(tempfile.mkdtemp(prefix="stack-mq-"))
R = TMP / "queue"
R.mkdir(parents=True, exist_ok=True)


def put(recipient: str, mid: str, body) -> Path:
    """直接落一个消息文件，用来构造"第三方写的"历史消息。"""
    d = R / recipient
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{mid}.json"
    p.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    return p


def disk(m: Q.QueuedMessage) -> dict:
    return json.loads(m.path.read_text(encoding="utf-8"))


try:
    # ══════════════════════════════════════════════════════════
    print("\n[R] queue_root：环境变量优先")
    saved = {k: os.environ.get(k) for k in
             ("AGENT_STACK_QUEUE", "AGENT_STACK_HOME")}
    try:
        os.environ["AGENT_STACK_QUEUE"] = str(R)
        os.environ["AGENT_STACK_HOME"] = str(TMP)
        check("AGENT_STACK_QUEUE 优先于 HOME", Q.queue_root() == R,
              str(Q.queue_root()))
        os.environ.pop("AGENT_STACK_QUEUE")
        check("没设 QUEUE 时回落到 <HOME>/.hermes/autonomous/message_queue",
              Q.queue_root() == TMP / ".hermes" / "autonomous" / "message_queue",
              str(Q.queue_root()))
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # ══════════════════════════════════════════════════════════
    print("\n[S] send：落盘位置 + 磁盘契约 + 敲门")
    m = Q.send("worker-1", "做这件事", sender="planner",
               type=MessageType.TASK_ASSIGNMENT.value, priority="high", root=R)
    f = R / "worker-1" / f"{m.message_id}.json"
    check("落在 <root>/<收件人>/<message_id>.json", f.exists(), str(f))
    d = disk(m)
    check("磁盘契约的基础键齐",
          {"sender", "recipient", "type", "content", "priority",
           "timestamp", "message_id", "read"} <= set(d), str(sorted(d)))
    check("sender/type/priority 原样写入",
          (d["sender"], d["type"], d["priority"]) ==
          ("planner", "task_assignment", "high"), str(d))
    check("新消息未读且无 state（这样才可被认领）",
          d["read"] is False and d.get("state", "") == "", str(d))
    check("timestamp 是 UTC ISO", d["timestamp"].endswith("+00:00"),
          d["timestamp"])
    check("返回值就是读回来的同一条",
          (m.recipient, m.content, m.type, m.read) ==
          ("worker-1", "做这件事", "task_assignment", False))
    check("path 指回那个文件", m.path == f, str(m.path))

    m2 = Q.send("worker-1", "带附加键",
                extra={"sender": "spoofed", "platform_receipt": "rcpt-9"}, root=R)
    d2 = disk(m2)
    check("extra 不许覆盖核心键（否则能伪造 sender）",
          d2["sender"] == "agent-stack", d2["sender"])
    check("extra 的新键照写", d2.get("platform_receipt") == "rcpt-9", str(d2))
    check("两条消息的 id 不同", m.message_id != m2.message_id)

    # ══════════════════════════════════════════════════════════
    print("\n[W] wake：必须在被监听目录里产生 create 事件")
    wake = R / ".wake"
    check("send 之后 .wake 在队列**根**目录", wake.exists(), str(wake))
    check("收件人子目录里没有 .wake（放错位置等于没敲）",
          not (R / "worker-1" / ".wake").exists())
    # create 还是 modify 不能用 inode 判：ext4 释放的 inode 号常被立刻复用，
    # 实测 ino1 == ino2（见 tests/test-delivery-wiring.py 的同期结论）。
    # 硬链接计数能判：先让探针文件与 `.wake` 同指一个 inode，若 wake 是
    # 先删后建，探针的 nlink 掉回 1、内容不变；若是原地改，nlink 仍为 2、
    # 探针里会被写进时间戳。
    probe = TMP / "wake-probe"
    probe.write_text("PROBE", encoding="utf-8")
    os.unlink(wake)
    os.link(probe, wake)
    nlink_before = os.stat(probe).st_nlink
    Q.wake(root=R)
    check("wake 是**先删后建**，不是原地改内容（探针 nlink 掉回 1）",
          nlink_before == 2 and os.stat(probe).st_nlink == 1,
          f"nlink {nlink_before}→{os.stat(probe).st_nlink}；"
          f"非递归 inotify 看不见 modify，这就是 2026-11-02「send 一路成功、"
          f"桥的 journal 一片空白」的根因")
    check("原地改的话探针内容会被覆写成时间戳；这里探针仍是原样",
          probe.read_text(encoding="utf-8") == "PROBE")
    check("wake 之后 .wake 里有时间戳（文件确实被重建）",
          float(wake.read_text(encoding="utf-8")) > 0)
    check("wake 不动消息文件",
          len(list((R / "worker-1").glob("*.json"))) == 2)
    woke = "raised"
    try:
        Q.wake(root=TMP / "gone" / "deeper")
        woke = "ok"
    except OSError as exc:
        woke = repr(exc)
    check("父目录不存在时 wake 不抛（敲门坏了不该拖累发消息）",
          woke == "ok", woke)

    # ══════════════════════════════════════════════════════════
    print("\n[P] pending：只有「触发类 + 未读 + 未认领」才算积压")
    for t in MessageType:
        Q.send("pbox", f"一条 {t.value}", type=t.value, root=R)
    trig = set(MessageType.triggering())
    check("触发口径来自 contracts，本模块不重定义",
          trig == {"request", "task_assignment"}, str(sorted(trig)))
    pend = Q.pending("pbox", root=R)
    check("pending 只收触发类",
          {x.type for x in pend} == trig, str({x.type for x in pend}))
    check("非触发类（response/status_report/broadcast）不进积压",
          len(pend) == 2, str(len(pend)))
    check("mark_read 返回 True", Q.mark_read(pend[0]) is True)
    after = {x.message_id for x in Q.pending("pbox", root=R)}
    check("读过的那条不再是积压（claim-then-execute 的前提）",
          pend[0].message_id not in after, str(after))
    left = Q.pending("pbox", root=R)[0]
    check("set_state 返回 True", Q.set_state(left, "running", worker="bridge") is True)
    check("置了 state 的不再被重复认领",
          Q.pending("pbox", root=R) == [],
          str([x.message_id for x in Q.pending("pbox", root=R)]))
    check("但 inbox 仍看得见全部历史", len(Q.inbox("pbox", root=R)) == 5)
    check("新消息能让积压从 0 变回正数（不是恒 0）",
          len(Q.pending("worker-1", root=R)) == 2)

    # ══════════════════════════════════════════════════════════
    print("\n[I] inbox / counts：坏文件跳过、新在前")
    put("ibox", "broken", {})
    (R / "ibox" / "broken.json").write_text("{ 这不是 JSON", encoding="utf-8")
    put("ibox", "not-a-dict", [1, 2, 3])
    put("ibox", "ok-1", {"message_id": "ok-1", "type": "request",
                         "content": "旧", "read": False})
    time.sleep(0.02)
    put("ibox", "ok-2", {"message_id": "ok-2", "type": "request",
                         "content": "新", "read": False})
    msgs = Q.inbox("ibox", root=R)
    check("坏 JSON / 不是 dict 的文件被跳过而不是抛",
          [x.message_id for x in msgs] == ["ok-2", "ok-1"],
          str([x.message_id for x in msgs]))
    check("缺键按默认值补，不抛 KeyError",
          msgs[-1].sender == "" and msgs[-1].state == ""
          and msgs[-1].attempts == 0 and msgs[-1].priority == "normal")
    check("recipient 缺失时回落到目录名",
          msgs[0].recipient == "ibox", msgs[0].recipient)
    check("message_id 缺失时回落到文件名",
          Q.QueuedMessage.from_file(put("ibox", "no-mid",
                                        {"content": "x"})).message_id == "no-mid")
    check("未知键留在 raw 里（回写时的底）",
          Q.QueuedMessage.from_file(put("ibox", "with-unknown",
                                        {"receipt_id": "r-7"})).raw.get("receipt_id")
          == "r-7")
    check("不存在的收件箱返回空列表", Q.inbox("ghost", root=R) == [])
    full = Q.inbox("ibox", root=R)
    check("limit 只截数量、不改变「新在前」的顺序",
          [x.message_id for x in Q.inbox("ibox", limit=1, root=R)]
          == [full[0].message_id], f"{full[0].message_id}")
    c = Q.counts(root=R)
    check("counts 按收件人目录统计数量（含坏文件，它只数文件）",
          c.get("worker-1") == 2 and c.get("pbox") == 5
          and c.get("ibox") == len(list((R / "ibox").glob("*.json"))), str(c))
    check("counts 的键就是收件人目录集合",
          set(c) == {p.name for p in R.iterdir() if p.is_dir()}, str(sorted(c)))
    check("counts 不把 .wake 算成一个收件箱", ".wake" not in c, str(c))
    check("根目录不存在时 counts 返回空",
          Q.counts(root=TMP / "nothing") == {})

    # ══════════════════════════════════════════════════════════
    print("\n[T] set_state：拿 raw 当底，未知键不许丢")
    sm = Q.send("statebox", "跑一次", root=R)
    Q.mark_read(sm)
    check("mark_read 之后 read=True",
          Q.QueuedMessage.from_file(sm.path).read is True)
    fresh = Q.QueuedMessage.from_file(sm.path)
    check("set_state 写回 state 与附加字段",
          Q.set_state(fresh, "failed_terminal", rc=3, worker="bridge-7") is True
          and (lambda g: (g.state, g.raw.get("rc"), g.raw.get("worker")) ==
               ("failed_terminal", 3, "bridge-7"))(Q.QueuedMessage.from_file(sm.path)))
    check("正文没被回写覆盖",
          Q.QueuedMessage.from_file(sm.path).content == "跑一次")
    check("值为 None 的字段不写入（不抹掉已有键）",
          Q.set_state(Q.QueuedMessage.from_file(sm.path), "succeeded", rc=None) is True
          and Q.QueuedMessage.from_file(sm.path).raw.get("rc") == 3)
    check("state 确实被更新",
          Q.QueuedMessage.from_file(sm.path).state == "succeeded")
    orph = Q.QueuedMessage(recipient="x", message_id="y")
    check("没有 path 时 mark_read / set_state 返回 False 而不是抛",
          Q.mark_read(orph) is False and Q.set_state(orph, "running") is False)
    check("写文件用原子替换，目录里没有残留 .tmp",
          list((R / "statebox").glob("*.tmp")) == [],
          str([p.name for p in (R / "statebox").iterdir()]))
    check("LIVE_STATES 口径：claimed/running 算活着，终态不算",
          all(Q.QueuedMessage(state=s).live for s in ("claimed", "running"))
          and not any(Q.QueuedMessage(state=s).live
                      for s in ("succeeded", "failed_terminal", "")))
    check("DONE_STATES 是终态两枚",
          Q.DONE_STATES == {"succeeded", "failed_terminal"})

    # ══════════════════════════════════════════════════════════
    print("\n[H] 委派深度：只认正文开头那个标记")
    check("无标记 = 0 跳", Q.hops_of("直接做事") == 0)
    check("读得到深度", Q.hops_of("[[hops:3]] 继续") == 3)
    check("正文里「提到」这个标记不算深度",
          Q.hops_of("请解释 [[hops:9]] 是什么意思") == 0)
    check("标记在 40 字符之后不算深度",
          Q.hops_of("pad" * 14 + "[[hops:2]]") == 0)
    check("非数字回 0 而不是抛", Q.hops_of("[[hops:abc]] x") == 0)
    check("缺右括号回 0", Q.hops_of("[[hops:2 x") == 0)
    check("空正文回 0", Q.hops_of("") == 0)
    check("strip 只剥开头那一个",
          Q.strip_hops("[[hops:2]] 说 [[hops:9]]") == "说 [[hops:9]]")
    check("无标记时 strip 原样返回", Q.strip_hops("普通正文") == "普通正文")
    check("with_hops 拼在开头", Q.with_hops("正文", 2) == "[[hops:2]] 正文")
    check("重复 with_hops 不叠加标记",
          Q.with_hops(Q.with_hops("正文", 1), 3) == "[[hops:3]] 正文")
    check("负深度夹到 0", Q.with_hops("正文", -5) == "[[hops:0]] 正文")
    check("深度往返一致", Q.hops_of(Q.with_hops("正文", 4)) == 4)
    # 触发 + 深度串起来：委派链上的消息既能被认领，也带着可读的深度
    deep = Q.send("deleg", Q.with_hops("子任务", 2), root=R)
    check("带深度标记的消息照样进 pending",
          deep.message_id in {x.message_id for x in Q.pending("deleg", root=R)})
    got = Q.pending("deleg", root=R)[0]
    check("认领方读得到真实深度，且能还原正文",
          (Q.hops_of(got.content), Q.strip_hops(got.content)) == (2, "子任务"),
          repr(got.content))

    print("\n[D] max_depth")
    os.environ.pop("AGENT_STACK_MAX_DEPTH", None)
    check("默认 5", Q.max_depth() == 5)
    check("可传自定义默认", Q.max_depth(2) == 2)
    os.environ["AGENT_STACK_MAX_DEPTH"] = "9"
    check("环境变量生效", Q.max_depth() == 9)
    os.environ["AGENT_STACK_MAX_DEPTH"] = "banana"
    check("非法值回落默认而不是崩", Q.max_depth(3) == 3)

    # ══════════════════════════════════════════════════════════
    print("\n[E] hermes_compat：无 Hermes 时 tell/room 的本地队列回退")
    qroot = TMP / "compat-mq"
    saved_q = os.environ.get("AGENT_STACK_QUEUE")
    os.environ["AGENT_STACK_QUEUE"] = str(qroot)
    try:
        check("MESSAGE_TYPES 与契约枚举同口径",
              set(C.MESSAGE_TYPES) == {t.value for t in MessageType},
              str(C.MESSAGE_TYPES))
        m = C.Message(sender="alice", recipient="bob", type="request",
                      content="你好", priority="high")
        check("Message 自动补 message_id 与 timestamp",
              bool(m.message_id) and len(m.timestamp) >= 19,
              f"{m.message_id}/{m.timestamp}")
        mid = C.send_message("bob", m)
        got = C.receive_messages("bob")
        check("send_message 落盘且 receive_messages 读得回",
              len(got) == 1 and got[0].sender == "alice"
              and got[0].content == "你好" and got[0].priority == "high"
              and got[0].message_id == mid and got[0].read is False, str(got))
        check("落盘位置与 queue.inbox 同一份契约",
              {x.message_id for x in Q.inbox("bob", root=qroot)} == {mid})
        # 读面时间戳按本机时区展示（磁盘是 UTC +00:00）
        check("时间戳转成本机时区格式",
              len(got[0].timestamp) == 19 and "T" in got[0].timestamp
              and "+" not in got[0].timestamp, got[0].timestamp)
        check("mark_read 按 id 生效", C.mark_read(mid) is True
              and C.receive_messages("bob")[0].read is True)
        check("mark_read 未知 id 返回 False", C.mark_read("nope") is False)
        check("mark_read 空 id 返回 False", C.mark_read("") is False)
        C.send_message("carol", C.Message(sender="alice", recipient="carol",
                                          content="hi"))
        C.send_message("_broadcast", C.Message(sender="alice", recipient="*",
                                               type="status_report",
                                               content="[room] hi"))
        check("list_agents 列出有队列的 agent，不含下划线目录",
              C.list_agents() == ["bob", "carol"], str(C.list_agents()))
        ids = C.broadcast(C.Message(sender="alice", recipient="*",
                                    type="status_report", content="全员"))
        check("broadcast 给每个 agent 各投一份",
              len(ids) == 2 and all(
                  any(x.content == "全员" for x in C.receive_messages(a))
                  for a in ("bob", "carol")), str(ids))
        hist = C.get_broadcast_messages()
        check("get_broadcast_messages 读 _broadcast 历史",
              len(hist) == 1 and hist[0].content == "[room] hi", str(hist))
        check("queue_root 跟随 AGENT_STACK_QUEUE",
              C.queue_root() == qroot, str(C.queue_root()))
    finally:
        if saved_q is None:
            os.environ.pop("AGENT_STACK_QUEUE", None)
        else:
            os.environ["AGENT_STACK_QUEUE"] = saved_q
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
