#!/usr/bin/env python3
"""会话记忆（U1）：命名会话的命名规则、命令拼装、并发锁。

为什么这个单元值得单独测：`-z` 每次都是全新会话，agent 记不住上一句说过
什么、也记不住自己上一轮改过哪个文件。这不是"省资源"，是把**记忆**这项
基础能力砍掉了。修复的关键是让同一个 (agent, topic) 每次落到**同一个会话名**，
并且命令拼装必须正确——顺序错一个参数，hermes 直接 unrecognized arguments，
而失败信息看起来像"模型不可用"，很容易被当成上游故障糊过去。

这里测的是纯逻辑：不发请求、不花 token。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent  # 本测试所在的仓库根（worktree 也适用）
sys.path.insert(0, str(STACK / "scripts"))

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


print("\n[A] 会话命名")
import importlib.util as _iu  # noqa: E402

_spec = _iu.spec_from_file_location("bridge", STACK / "scripts" / "agent-bridge.py")
B = _iu.module_from_spec(_spec)
_spec.loader.exec_module(B)

check("没有 topic 时落到 agent 级会话",
      B.session_for("worker") == "agent-worker", B.session_for("worker"))

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    for topic in ("alpha", "beta"):
        (root / "topics" / topic / "workspace").mkdir(parents=True)
        (root / "topics" / topic / "queue" / "worker").mkdir(parents=True)

    msg_a = root / "topics" / "alpha" / "queue" / "worker" / "t-1.json"
    msg_a.write_text("{}", encoding="utf-8")
    msg_b = root / "topics" / "beta" / "queue" / "worker" / "t-2.json"
    msg_b.write_text("{}", encoding="utf-8")

    sa = B.session_for("worker", msg_a)
    sb = B.session_for("worker", msg_b)
    check("topic 消息按 topic 分会话", sa == "topic-alpha-worker", sa)
    check("不同 topic 不共用一个会话", sa != sb, f"{sa} vs {sb}")
    check("同一 (agent,topic) 名字稳定（可跨进程复用）",
          B.session_for("worker", msg_a) == sa)
    check("同 topic 不同 agent 不共用",
          B.session_for("tester", msg_a) != sa,
          B.session_for("tester", msg_a))

check("非法字符被清掉",
      "/" not in B.session_for("a/b c") and " " not in B.session_for("a/b c"),
      B.session_for("a/b c"))
check("长度受限（不超 64）", len(B.session_for("x" * 200)) <= 64)

print("\n[B] 命令拼装")
cmd = B.agent_cmd("worker", "terminal,file", "qwen/qwen3.8-27b", "你好",
                  session="agent-worker")
check("带会话时用 chat -c", "chat" in cmd and "-c" in cmd, str(cmd))
check("会话名接在 -c 后面", cmd[cmd.index("-c") + 1] == "agent-worker", str(cmd))
check("带 --create-if-missing（首次自动建）", "--create-if-missing" in cmd)
check("保留 --oneshot（跑完即退，不常驻）", "--oneshot" in cmd)
check("用结构化输出（--format stream-json）",
      "--format" in cmd and cmd[cmd.index("--format") + 1] == "stream-json",
      str(cmd))
check("用 -q 传 prompt（不是 -z）", "-q" in cmd and "-z" not in cmd, str(cmd))
check("prompt 紧跟在 -q 后面", cmd[cmd.index("-q") + 1] == "你好")
check("全局参数 -m 排在子命令 chat 之前",
      cmd.index("-m") < cmd.index("chat"), str(cmd))
check("全局参数 -t 排在 chat 之前", cmd.index("-t") < cmd.index("chat"), str(cmd))
check("--profile 在最前", cmd[1] == "--profile", str(cmd))

bare = B.agent_cmd("worker", "", "", "你好")
check("无会话时才退回 -z", "-z" in bare and "chat" not in bare, str(bare))
check("无 model 时不带 -m", "-m" not in bare, str(bare))
check("无 toolsets 时不带 -t", "-t" not in bare, str(bare))

print("\n[D] stream-json 解析（回答不能被启动日志淹没）")
_stream = "\n".join([
    "Model restored from session: nvidia/x (llmhub)",
    '{"type": "text", "text": "蓝色"}',
    '{"type": "text", "text": "海豚"}',
    '{"type": "result", "session_id": "20261031_032546_a8a507", '
    '"exit_code": 0, "text": "蓝色海豚", '
    '"tokens": {"input": 10, "output": 2, "total": 12}}',
    "",
    "session_id: 20261031_032546_a8a507",
])
p = B.parse_stream(_stream)
check("取到最终回答（不是启动日志）", p["text"] == "蓝色海豚", repr(p["text"]))
check("取到 session_id", p["session_id"] == "20261031_032546_a8a507", p["session_id"])
check("取到 token 用量", p["tokens"].get("total") == 12, str(p["tokens"]))
check("取到 exit_code", p["exit_code"] == 0, str(p["exit_code"]))

p2 = B.parse_stream('{"type":"result","text":"只有结果","exit_code":2}')
check("result 里没 exit_code 以外字段也能解析", p2["text"] == "只有结果", str(p2))
check("失败退出码透传", p2["exit_code"] == 2, str(p2["exit_code"]))

p3 = B.parse_stream("完全不是 JSON 的输出")
check("非 JSON 输出整段退回（不吞回答）", p3["text"] == "完全不是 JSON 的输出",
      repr(p3["text"]))
p4 = B.parse_stream("")
check("空输出返回空文本且不抛异常", p4["text"] == "" and p4["exit_code"] is None)
p5 = B.parse_stream('{"type":"text","text":"半截"}\n{坏 JSON\n')
check("坏行跳过、不崩", p5["text"] != "" and p5["exit_code"] is None, str(p5))

print("\n[C] 会话锁（并发的前置条件）")
os.environ["BRIDGE_SESSION_LOCK_WAIT"] = "0"
lk1 = B.session_lock("ut-lock-test")
check("第一次能拿到锁", lk1 is not None)
lk2 = B.session_lock("ut-lock-test")
check("同名会话第二次拿不到（会被串行化）", lk2 is None, str(lk2))
if lk1 is not None:
    lk1.close()
lk3 = B.session_lock("ut-lock-test")
check("释放后可以再拿到", lk3 is not None)
if lk3 is not None:
    lk3.close()
lk4 = B.session_lock("ut-lock-other")
check("不同会话名互不阻塞", lk4 is not None)
if lk4 is not None:
    lk4.close()

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
