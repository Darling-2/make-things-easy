#!/usr/bin/env python3
"""会话实时状态层：账本折叠 / 流式判活 / 标准 hook 上报 / hook 安装 / 控制台覆盖。

钉住的是「运行中状态来自真实事件」这条链：
  [A] session_live：事件 → 状态映射、token 隔离、终态/新鲜度/耗时
  [B] local.run_process：流式读输出、周期上报活跃度、空闲停滞看门狗、总超时不变
  [C] hooks/agent-session-hook.py：标准 hook payload（snake/camel）→ 规范化记录、永远 exit 0
  [D] ops/agent_hooks：codebuddy/copilot/codex 配置构造与安装，保留他人条目不覆盖
  [E] console live_agents：实时账本覆盖「已开始」标签/摘要，会话收口后残影消失
  [F] session.run：会话层写开始/结束账本并给 codebuddy 注入 --settings
  [G] 外部驱动（HTTP/信箱/API 壳）同样写实时账本
  [H] 语义状态优先于无输出心跳、账本截断后 started_epoch 反推、整组杀进程树
  [I] 会话级看门狗补心跳/防重复、重试换 token 隔离旧终态、沙箱停滞阈值、外部驱动异常收口

全程临时目录与假脚本，不调真实 CLI/网络。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import timedelta
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import console_sessions as CS
from agent_stack.agents.drivers import local as LOCAL
from agent_stack.ops import agent_hooks as AH
from agent_stack.store import session_live as SLIVE
from agent_stack.store.topic import TopicStore, tag_for

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")


_BASE = tempfile.mkdtemp(prefix="session-live-")
_KEYS = ("AGENT_STACK_HOME", "AGENT_STACK_TOPICS", "AGENT_STACK_LIFE_DIR",
         "AGENT_STACK_DELIVERABLES")
_OLD_ENV = {k: os.environ.get(k) for k in _KEYS}

try:
    os.environ["AGENT_STACK_HOME"] = _BASE
    os.environ["AGENT_STACK_TOPICS"] = str(Path(_BASE) / "topics")
    os.environ["AGENT_STACK_LIFE_DIR"] = str(Path(_BASE) / "life")
    os.environ["AGENT_STACK_DELIVERABLES"] = str(Path(_BASE) / "deliverables")
    (Path(_BASE) / "life").mkdir(parents=True, exist_ok=True)
    Path(os.environ["AGENT_STACK_TOPICS"]).mkdir(parents=True, exist_ok=True)
    root = Path(_BASE) / "topics"

    print("\n[A] session_live：事件折叠与状态映射")
    ledger = SLIVE.live_path(root, "t1")
    check("[A] 账本路径在主题目录下（与转录同父目录）",
          ledger == root / "t1" / "session_live.jsonl", str(ledger))
    key = "root:unitA:e0:executor:task:t1"
    w = SLIVE.LiveWriter(ledger, key=key, token="tok-a", role="executor",
                         topic="t1")
    t0 = time.time() - 10
    w.emit("session.start", ts=t0, session_id="sid-1", model="m1",
           driver="cli")
    w.emit("session.activity", ts=t0 + 1, activity_state="thinking",
           last_kind="reasoning", bytes=12, pid=1234)
    st = SLIVE.topic_status(root, "t1", now=t0 + 2)[key]
    check("[A] 活跃度 thinking → 思考中/推理中，保留 session_id",
          st["state"] == "thinking" and st["label"] == "思考中"
          and st["tone"] == "accent" and st["detail"] == "推理中"
          and st["session_id"] == "sid-1"
          and st["alive"] and not st["terminal"]
          and st["elapsed_s"] == 2.0,
          str(st))

    w.emit("PreToolUse", ts=t0 + 2, tool="bash", session_id="sid-1")
    st = SLIVE.topic_status(root, "t1", now=t0 + 3)[key]
    check("[A] PreToolUse → 调用工具：bash",
          st["state"] == "tool" and st["label"] == "调用工具"
          and st["detail"] == "调用工具：bash" and st["tool"] == "bash",
          str(st))
    w.emit("PostToolUseFailure", ts=t0 + 3, tool="bash")
    st = SLIVE.topic_status(root, "t1", now=t0 + 4)[key]
    check("[A] PostToolUseFailure → 工具失败（warn）",
          st["state"] == "tool_failed" and st["tone"] == "warn"
          and st["detail"] == "工具失败：bash", str(st))
    w.emit("PermissionRequest", ts=t0 + 4)
    st = SLIVE.topic_status(root, "t1", now=t0 + 5)[key]
    check("[A] PermissionRequest → 等待确认", st["state"] == "waiting_permission"
          and st["tone"] == "warn", str(st))
    w.emit("Notification", ts=t0 + 5)
    st = SLIVE.topic_status(root, "t1", now=t0 + 6)[key]
    check("[A] Notification → 等待输入", st["state"] == "waiting_input", str(st))
    w.emit("Stop", ts=t0 + 6)
    st = SLIVE.topic_status(root, "t1", now=t0 + 7)[key]
    check("[A] Stop → 本轮结束（非终态，仍算活着）",
          st["state"] == "idle" and st["tone"] == "muted"
          and not st["terminal"] and st["alive"], str(st))

    # token 隔离：换新 token 后旧 token 的迟到事件不覆写新轮状态。
    w2 = SLIVE.LiveWriter(ledger, key=key, token="tok-b", role="executor",
                          topic="t1")
    w2.emit("session.start", ts=t0 + 8, session_id="sid-2")
    w.emit("PostToolUse", ts=t0 + 9, tool="old")  # 旧 token 迟到
    st = SLIVE.topic_status(root, "t1", now=t0 + 10)[key]
    check("[A] 旧 token 迟到事件被忽略，新轮保持 starting/sid-2",
          st["state"] == "starting" and st["session_id"] == "sid-2"
          and st["token"] == "tok-b", str(st))
    check("[A] 换 token 的 session.start 不继承旧轮模型/驱动/心跳",
          st["model"] == "" and st["driver"] == "" and st["pid"] is None
          and st["heartbeat_epoch"] is None, str(st))
    check("[A] last_session_id 按 token 过滤",
          SLIVE.last_session_id(root, "t1", key, "tok-b") == "sid-2"
          and SLIVE.last_session_id(root, "t1", key, "tok-a") == "sid-1")

    # 新轮 start 不带 session_id 时也不能继承上一轮的旧会话号。
    w_reset_old = SLIVE.LiveWriter(ledger, key="k-reset", token="tok-old",
                                   role="executor", topic="t1")
    w_reset_old.emit("session.start", ts=t0, session_id="old-sid",
                     model="m-old", driver="cli")
    w_reset_old.emit("session.activity", ts=t0 + 1, heartbeat_s=5,
                     bytes=5, pid=88)
    w_reset_new = SLIVE.LiveWriter(ledger, key="k-reset", token="tok-new",
                                   role="executor", topic="t1")
    w_reset_new.emit("session.start", ts=t0 + 2)
    st_r = SLIVE.topic_status(root, "t1", now=t0 + 3)["k-reset"]
    check("[A] 新轮不带 session_id 时不继承旧轮 sid/pid/心跳",
          st_r["session_id"] == "" and st_r["model"] == ""
          and st_r["driver"] == "" and st_r["pid"] is None
          and st_r["heartbeat_epoch"] is None and st_r["alive"], str(st_r))

    w2.emit("SessionEnd", ts=t0 + 11, session_id="sid-2")
    st = SLIVE.topic_status(root, "t1", now=t0 + 12)[key]
    check("[A] SessionEnd → 已结束（终态，不算活着）",
          st["state"] == "ended" and st["terminal"] and not st["alive"], str(st))
    # hook 的 SessionEnd 是软终态：进程真实 session.end 仍可覆盖成 done。
    w2.emit("session.end", ts=t0 + 13, rc=0, session_id="sid-2")
    st = SLIVE.topic_status(root, "t1", now=t0 + 14)[key]
    check("[A] hook SessionEnd(ended) 可被真实 session.end 覆盖为 done",
          st["state"] == "done" and st["event"] == "session.end"
          and st["terminal"], str(st))
    w3 = SLIVE.LiveWriter(ledger, key="k2", token="tok-c", role="executor",
                          topic="t1")
    w3.emit("session.start", ts=t0, session_id="s2")
    w3.emit("session.end", ts=t0 + 1, rc=0, elapsed=1.0, session_id="s2")
    st = SLIVE.topic_status(root, "t1", now=t0 + 2)["k2"]
    check("[A] session.end rc=0 → 已完成/ok/终态",
          st["state"] == "done" and st["label"] == "已完成"
          and st["tone"] == "ok" and st["terminal"], str(st))
    # 终态防复活：同轮迟到的 hook/活动事件不能把 session.end 的 done 翻回去。
    w3.emit("PreToolUse", ts=t0 + 2, tool="late")
    st_done = SLIVE.topic_status(root, "t1", now=t0 + 3)["k2"]
    check("[A] session.end 之后的同轮迟到事件被忽略（终态不复活）",
          st_done["state"] == "done" and st_done["event"] == "session.end"
          and st_done["detail"] == "", str(st_done))
    # 旧 token 即使写了一条时间更早的 session.start 也不能接管当前轮。
    w_old_start = SLIVE.LiveWriter(ledger, key="k2", token="tok-old",
                                   role="executor", topic="t1")
    w_old_start.emit("session.start", ts=t0 - 100, session_id="stale")
    st_done2 = SLIVE.topic_status(root, "t1", now=t0 + 3)["k2"]
    check("[A] 旧 token 且时间更早的 session.start 不接管",
          st_done2["state"] == "done" and st_done2["session_id"] == "s2",
          str(st_done2))
    w4 = SLIVE.LiveWriter(ledger, key="k3", token="tok-d", topic="t1")
    w4.emit("session.start", ts=t0)
    w4.emit("session.end", ts=t0 + 1, rc=124, error="超时 60s")
    st = SLIVE.topic_status(root, "t1", now=t0 + 2)["k3"]
    check("[A] session.end rc=124 → 超时终止/bad，detail 带 error",
          st["state"] == "timeout" and st["label"] == "超时终止"
          and st["tone"] == "bad" and "60s" in st["detail"], str(st))
    w5 = SLIVE.LiveWriter(ledger, key="k4", token="tok-e", topic="t1")
    w5.emit("session.start", ts=t0)
    w5.emit("session.end", ts=t0 + 1, rc=-15, stopped=True)
    st = SLIVE.topic_status(root, "t1", now=t0 + 2)["k4"]
    check("[A] 被停止 → 已停止/muted", st["state"] == "stopped"
          and st["tone"] == "muted" and st["terminal"], str(st))
    st_old = SLIVE.topic_status(root, "t1", now=t0 + 4000)["k2"]
    check("[A] 超过新鲜度窗口不再算 alive",
          st_old["fresh"] is False and st_old["alive"] is False
          and st_old["age_s"] == 3999.0, str(st_old))

    # 心跳判活：有本地心跳的会话 3 个心跳周期内无新帧就标非活跃；
    # 纯 hook 会话没有心跳，仍按总体新鲜度判断。
    w_hb = SLIVE.LiveWriter(ledger, key="k-hb", token="tok-hb", topic="t1")
    w_hb.emit("session.start", ts=t0)
    w_hb.emit("session.activity", ts=t0 + 1, activity_state="streaming",
              last_kind="text", bytes=10, pid=999, heartbeat_s=5)
    st_hb_ok = SLIVE.topic_status(root, "t1", now=t0 + 10)["k-hb"]
    st_hb_dead = SLIVE.topic_status(root, "t1", now=t0 + 20)["k-hb"]
    check("[A] 心跳 3 周期内仍活跃，超时后 fresh 但 alive=False",
          st_hb_ok["alive"] is True and st_hb_ok["heartbeat_fresh"] is True
          and st_hb_ok["heartbeat_age_s"] == 9.0
          and st_hb_dead["fresh"] is True
          and st_hb_dead["alive"] is False
          and st_hb_dead["heartbeat_fresh"] is False,
          f"ok={st_hb_ok} dead={st_hb_dead}")
    w_hookonly = SLIVE.LiveWriter(ledger, key="k-hook-only", token="tok-ho",
                                  topic="t1")
    w_hookonly.emit("session.start", ts=t0)
    w_hookonly.emit("PreToolUse", ts=t0 + 1, tool="bash")
    st_ho = SLIVE.topic_status(root, "t1", now=t0 + 20)["k-hook-only"]
    check("[A] 纯 hook 会话无心跳字段：按新鲜度仍算活跃",
          st_ho["alive"] is True and st_ho["heartbeat_fresh"] is None
          and st_ho["heartbeat_age_s"] is None, str(st_ho))

    # 尾部回读：账本再大也只读最后 max_bytes 字节，不从头扫全文件。
    tail_file = Path(_BASE) / "tail.jsonl"
    tail_file.write_text("\n".join(
        json.dumps({"seq": i, "pad": "x" * 80}) for i in range(12))
        + "\n{broken tail\n", encoding="utf-8")
    tail_rows = SLIVE.read_records(tail_file, limit=100, max_bytes=300)
    check("[A] read_records 只回读尾部且容忍半行/坏行",
          len(tail_rows) < 12 and tail_rows
          and tail_rows[-1].get("seq") == 11
          and all(isinstance(r, dict) for r in tail_rows),
          str(tail_rows))
    check("[A] 账本不存在返回空列表不抛",
          SLIVE.read_records(Path(_BASE) / "missing.jsonl") == [])

    print("\n[B] local.run_process：流式活跃度与停滞看门狗")
    bdir = Path(_BASE) / "local"
    bdir.mkdir(parents=True, exist_ok=True)
    live_file = bdir / "live.jsonl"
    env = {**os.environ,
           "AGENT_STACK_LIVE_LEDGER": str(live_file),
           "AGENT_STACK_LIVE_TOKEN": "tok-local",
           "AGENT_STACK_LIVE_KEY": "root:u:e0:executor:task:t1",
           "AGENT_STACK_LIVE_HEARTBEAT_S": "0.5",
           "AGENT_STACK_SESSION_STALL_S": "0"}
    sleepy = ("import sys,time\n"
              "for i in range(4):\n"
              "    print('line', i, flush=True)\n"
              "    time.sleep(0.25)\n")
    rc, out = LOCAL.run_process([sys.executable, "-c", sleepy], bdir,
                                env=env, timeout=15)
    check("[B] 正常命令返回 rc=0 且输出完整",
          rc == 0 and all(f"line {i}" in out for i in range(4)),
          f"rc={rc} out={out!r}")
    recs = SLIVE.read_records(live_file)
    acts = [r for r in recs if r.get("event") == "session.activity"]
    check("[B] 运行期间写入 session.activity（有状态/字节/pid/心跳周期）",
          len(acts) >= 2
          and all(r.get("key") == "root:u:e0:executor:task:t1" for r in acts)
          and any(int(r.get("bytes") or 0) > 0 for r in acts)
          and any(isinstance(r.get("pid"), int) and r["pid"] > 0 for r in acts)
          and all(float(r.get("heartbeat_s") or 0) == 0.5 for r in acts),
          str(acts[:3]))

    stall_file = bdir / "stall.jsonl"
    stall_env = {**env,
                 "AGENT_STACK_LIVE_LEDGER": str(stall_file),
                 "AGENT_STACK_SESSION_STALL_S": "0.8"}
    hanger = ("import sys,time\n"
              "print('started', flush=True)\n"
              "time.sleep(10)\n")
    t_start = time.monotonic()
    rc, out = LOCAL.run_process([sys.executable, "-c", hanger], bdir,
                                env=stall_env, timeout=30)
    took = time.monotonic() - t_start
    check("[B] 空闲停滞：提前终止并报 rc=124/停滞",
          rc == 124 and "停滞" in out and "started" in out and took < 6,
          f"rc={rc} took={took:.2f} out={out!r}")
    srecs = SLIVE.read_records(stall_file)
    stalled = [r for r in srecs
               if r.get("event") == "session.activity"
               and r.get("activity_state") == "stalled"]
    check("[B] 停滞事件写入账本（activity_state=stalled）",
          len(stalled) >= 1, str(srecs[-3:]))

    total_env = {k: v for k, v in env.items()
                 if k != "AGENT_STACK_LIVE_LEDGER"}
    total_env["AGENT_STACK_SESSION_STALL_S"] = "0"
    t_start = time.monotonic()
    rc, out = LOCAL.run_process(
        [sys.executable, "-c", "import time; time.sleep(10)"], bdir,
        env=total_env, timeout=1)
    took = time.monotonic() - t_start
    check("[B] 总超时语义保留：rc=124 且带超时说明",
          rc == 124 and "超时" in out and took < 4,
          f"rc={rc} took={took:.2f} out={out!r}")

    print("\n[C] 标准 hook 上报器（hooks/agent-session-hook.py）")
    hook = ROOT / "hooks" / "agent-session-hook.py"
    hledger = bdir / "hook.jsonl"
    henv = {**os.environ,
            "AGENT_STACK_LIVE_LEDGER": str(hledger),
            "AGENT_STACK_LIVE_TOKEN": "tok-hook",
            "AGENT_STACK_LIVE_KEY": "root:u:e0:executor:task:t1",
            "AGENT_STACK_SELF": "executor",
            "AGENT_STACK_TOPIC": "demo"}
    payload = {"hookEventName": "PreToolUse", "sessionId": "sid-hook",
               "toolName": "bash", "prompt": "TOP-SECRET-PROMPT",
               "tool_input": {"command": "echo SECRET"}}
    p = subprocess.run([sys.executable, str(hook)],
                       input=json.dumps(payload).encode(), capture_output=True,
                       env=henv, timeout=10)
    hrecs = SLIVE.read_records(hledger)
    raw_text = hledger.read_text(encoding="utf-8")
    check("[C] camelCase payload → 规范化 PreToolUse 记录",
          p.returncode == 0 and p.stdout.decode().strip() == "{}"
          and len(hrecs) == 1
          and hrecs[0]["event"] == "PreToolUse"
          and hrecs[0]["session_id"] == "sid-hook"
          and hrecs[0]["tool"] == "bash"
          and hrecs[0]["source"] == "hook"
          and hrecs[0]["key"] == "root:u:e0:executor:task:t1",
          f"rc={p.returncode} out={p.stdout!r} recs={hrecs}")
    check("[C] 不落 prompt/tool_input 等敏感正文",
          "TOP-SECRET" not in raw_text and "SECRET" not in raw_text
          and "prompt" not in raw_text and "tool_input" not in raw_text,
          raw_text[:300])
    p2 = subprocess.run(
        [sys.executable, str(hook)],
        input=json.dumps({"hook_event_name": "session_end"}).encode(),
        capture_output=True,
        env={**henv, "AGENT_STACK_HOOK_EVENT": "SessionEnd"}, timeout=10)
    hrecs2 = SLIVE.read_records(hledger)
    check("[C] snake_case + 事件名兜底（SessionEnd）",
          p2.returncode == 0 and len(hrecs2) == 2
          and hrecs2[-1]["event"] == "SessionEnd", str(hrecs2[-1:]))
    before = hledger.read_text(encoding="utf-8")
    no_env = {k: v for k, v in os.environ.items()
              if not k.startswith("AGENT_STACK_LIVE_")}
    p3 = subprocess.run([sys.executable, str(hook)], input=b"{}",
                        capture_output=True, env=no_env, timeout=10)
    check("[C] 缺少账本环境变量：仍 exit 0 / 输出 {} / 不写文件",
          p3.returncode == 0 and p3.stdout.decode().strip() == "{}"
          and hledger.read_text(encoding="utf-8") == before,
          f"rc={p3.returncode} out={p3.stdout!r}")

    print("\n[D] ops/agent_hooks：配置构造、安装保留他人条目")
    home = Path(_BASE) / "home"
    (home / ".codex").mkdir(parents=True, exist_ok=True)
    codex_file = home / ".codex" / "hooks.json"
    codex_file.write_text(json.dumps({
        "custom_top": "keep-me",
        "hooks": {
            "Stop": [{"hooks": [{"type": "command",
                                 "command": "orca-hook.sh stop"}]}],
            "UserPromptSubmit": [{"hooks": [{"type": "command",
                                             "command": "orca-hook.sh prompt"}]}],
        },
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (home / ".copilot" / "hooks").mkdir(parents=True, exist_ok=True)
    orca_copilot = home / ".copilot" / "hooks" / "orca.json"
    orca_copilot.write_text('{"version":1,"hooks":{}}\n', encoding="utf-8")

    sp = ROOT / "hooks" / "agent-session-hook.py"
    py = "/usr/bin/python3"
    cb = AH.codebuddy_settings_payload(sp, py)
    check("[D] codebuddy payload 覆盖声明事件且带脚本标记",
          set(cb.get("hooks") or {}) == set(AH.CODEBUDDY_EVENTS)
          and all("agent-session-hook.py" in e[0]["hooks"][0]["command"]
                  for e in cb["hooks"].values()),
          str(cb)[:300])
    first = AH.install_codex(home=home, script_path=sp, python_exe=py)
    data = json.loads(codex_file.read_text(encoding="utf-8"))
    stop_list = data["hooks"]["Stop"]
    check("[D] codex 安装：保留 Orca 条目并追加我们的 Stop 条目",
          first["events"] == len(AH.CODEX_EVENTS)
          and data.get("custom_top") == "keep-me"
          and len(stop_list) == 2
          and any("orca-hook.sh" in json.dumps(g) for g in stop_list)
          and any("agent-session-hook.py" in json.dumps(g) for g in stop_list)
          and "agent-session-hook.py" in json.dumps(data["hooks"]["SessionStart"]),
          str(data)[:500])
    AH.install_codex(home=home, script_path=sp, python_exe=py)
    data2 = json.loads(codex_file.read_text(encoding="utf-8"))
    check("[D] codex 重复安装幂等（不叠加自己的条目）",
          len(data2["hooks"]["Stop"]) == 2,
          str(data2["hooks"]["Stop"]))
    AH.install_copilot(home=home, script_path=sp, python_exe=py)
    cop = json.loads((home / ".copilot" / "hooks" / "agent-stack.json")
                     .read_text(encoding="utf-8"))
    check("[D] copilot 独立文件写入且不碰 orca.json",
          cop.get("version") == 1
          and set(cop.get("hooks") or {}) == set(AH.COPILOT_EVENTS)
          and all("bash" in e[0] and "timeoutSec" in e[0]
                  for e in cop["hooks"].values())
          and orca_copilot.read_text(encoding="utf-8")
          == '{"version":1,"hooks":{}}\n', str(cop)[:300])
    st_d = AH.status(home=home, stack=ROOT)
    check("[D] status 报告脚本存在与 codex/copilot 已安装",
          st_d["script_exists"] is True
          and st_d["codex"]["installed"] is True
          and st_d["copilot"]["installed"] is True
          and st_d["codebuddy"]["mode"] == "injected_per_run", str(st_d))
    AH.uninstall_codex(home=home)
    AH.uninstall_copilot(home=home)
    after = json.loads(codex_file.read_text(encoding="utf-8"))
    check("[D] 卸载只删自己的：Orca 两条保留、copilot 文件删除",
          len(after["hooks"].get("Stop") or []) == 1
          and any("orca-hook.sh" in json.dumps(g)
                  for g in after["hooks"]["Stop"])
          and len(after["hooks"].get("UserPromptSubmit") or []) == 1
          and "agent-session-hook.py" not in json.dumps(after)
          and not (home / ".copilot" / "hooks" / "agent-stack.json").exists()
          and orca_copilot.exists(), str(after)[:300])

    print("\n[E] console live_agents：实时错状态覆盖「已开始」")
    from agent_stack.store.quad import QuadStore

    st = TopicStore(root)
    st.create("live", "实时状态测试", tag_for("human"))
    st.set_phase("live", "received", engine_version="quad_step_v1",
                 unit_id="root")
    qs = QuadStore(st, "live")
    qs.init_root("root", "实时状态测试", {"root_goal": "实时状态测试"})
    unit_dir = qs.root / "root"
    (unit_dir / "phase1_plan.json").write_text(json.dumps({
        "tasks": [
            {"id": "t1", "kind": "executor",
             "goal": "实现 strutil.py", "deliverable": "strutil.py"},
            {"id": "t2", "kind": "executor",
             "goal": "实现 notes.py", "deliverable": "notes.py"},
            {"id": "t3", "kind": "executor",
             "goal": "实现 cli.py", "deliverable": "cli.py"},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    st.set_phase("live", "running")
    now_ts = time.time()
    base_dt = datetime.fromtimestamp(now_ts).replace(microsecond=0)

    def _ts(sec: int) -> str:
        return (base_dt + timedelta(seconds=sec)).strftime("%Y-%m-%d %H:%M:%S")

    (unit_dir / "events.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in [
        {"ts": _ts(-20), "event": "unit.budget.reserve",
         "role": "executor", "reservation_id": "r-exec"},
        {"ts": _ts(-10), "event": "unit.task_prompt.delivered",
         "task_id": "t1", "role": "executor"},
        {"ts": _ts(-8), "event": "unit.budget.reserve",
         "role": "C1", "reservation_id": "r-c1"},
        {"ts": _ts(-40), "event": "unit.task_prompt.delivered",
         "task_id": "t3", "role": "executor"},
    ]) + "\n", encoding="utf-8")
    lroot = st.dir("live")
    lfile = lroot / "session_live.jsonl"
    K1 = "root:root:e0:executor:task:t1"
    K2 = "root:root:e0:executor:task:t2"
    lw1 = SLIVE.LiveWriter(lfile, key=K1, token="tok-l1", role="executor",
                           topic="live")
    lw1.emit("session.start", ts=now_ts - 8, session_id="sid-l1")
    lw1.emit("PreToolUse", ts=now_ts - 2, tool="bash")
    lw2 = SLIVE.LiveWriter(lfile, key=K2, token="tok-l2", role="executor",
                           topic="live")
    lw2.emit("session.start", ts=now_ts - 4, session_id="sid-l2")
    lw2.emit("session.activity", ts=now_ts - 1, activity_state="thinking",
             last_kind="reasoning")
    lw_c1 = SLIVE.LiveWriter(lfile, key="root:root:checker", token="tok-c1",
                             role="checker", topic="live")
    lw_c1.emit("session.start", ts=now_ts - 7, session_id="sid-c1")
    lw_c1.emit("PreToolUse", ts=now_ts - 1.5, tool="read")
    K3 = "root:root:executor:task:t3"
    lw3 = SLIVE.LiveWriter(lfile, key=K3, token="tok-l3", role="executor",
                           topic="live")
    lw3.emit("session.start", ts=now_ts - 40, session_id="sid-l3")
    lw3.emit("session.activity", ts=now_ts - 30, activity_state="streaming",
             last_kind="text", bytes=5, pid=4242, heartbeat_s=5)
    live = CS.live_agents(st, "live", now=now_ts)
    by_tid = {c.get("task_id"): c for c in live if c.get("task_id")}
    c1 = by_tid.get("t1") or {}
    c2 = by_tid.get("t2") or {}
    check("[E] 任务卡被实时事件覆盖：调用工具 / live 字段 / session_id",
          c1.get("live") is True and c1.get("live_state") == "tool"
          and c1.get("status_label") == "调用工具"
          and c1.get("tone") == "accent"
          and c1.get("summary") == "调用工具：bash"
          and c1.get("session_id") == "sid-l1"
          and isinstance(c1.get("elapsed"), (int, float)),
          str(c1))
    check("[E] 账本有活动但任务事件未落 → 补卡并显示思考中",
          c2.get("live") is True and c2.get("live_state") == "thinking"
          and c2.get("status_label") == "思考中"
          and c2.get("summary") == "推理中"
          and c2.get("title") == "实现 notes.py", str(c2))
    gates = [c for c in live if c.get("role") == "C1"]
    check("[E] 检查闸门预留卡匹配 checker 会话的实时工具状态",
          len(gates) == 1 and gates[0].get("live") is True
          and gates[0].get("live_state") == "tool"
          and gates[0].get("status_label") == "调用工具"
          and gates[0].get("summary") == "调用工具：read"
          and gates[0].get("session_id") == "sid-c1", str(gates))
    c3 = by_tid.get("t3") or {}
    check("[E] 心跳超时会话不再冒充已开始：状态未知/warn",
          c3.get("live") is True and c3.get("live_state") == "stale"
          and c3.get("status_label") == "状态未知"
          and c3.get("tone") == "warn"
          and "心跳超时" in str(c3.get("summary") or "")
          and c3.get("session_id") == "sid-l3", str(c3))
    lw1.emit("session.end", ts=now_ts - 0.5, rc=0, session_id="sid-l1")
    after_live = CS.live_agents(st, "live", now=now_ts + 1)
    tids = [c.get("task_id") for c in after_live]
    check("[E] 本卡派发后的 session.end rc=0 → 已收口卡不再显示",
          "t1" not in tids and "t2" in tids, str(after_live))

    print("\n[F] session.run：会话层写开始/结束账本并给 codebuddy 注入 --settings")
    from agent_stack.agents import drivers as DRIVERS
    from agent_stack.agents import session as S
    from agent_stack.ports.session import SessionStore
    from agent_stack.runtime import shutdown as SHUTDOWN

    log = Path(_BASE) / "fake_cb_argv.jsonl"
    fake = Path(_BASE) / ("fake_codebuddy.py" if os.name == "nt"
                          else "fake_codebuddy")
    fake.write_text(
        ("" if os.name == "nt" else "#!/usr/bin/env python3\n")
        + "import json, sys\n"
        f"open({str(log)!r}, 'a', encoding='utf-8').write("
        "json.dumps(sys.argv[1:]) + '\\n')\n"
        "print(json.dumps([{'type':'result','subtype':'success',"
        "'is_error':False,'result':'DONE live','session_id':'cb_live_sid'}],"
        " ensure_ascii=False))\n", encoding="utf-8")
    if os.name != "nt":
        fake.chmod(0o755)
    fake_command = sys.executable if os.name == "nt" else str(fake)
    fake_argv_template = ([
        sys.executable, str(fake), "-p", "{prompt}",
        "--output-format", "json", "-y",
        {"when": "resume", "argv": ["--resume", "{resume}"]},
    ] if os.name == "nt" else None)
    cb_driver = {"type": "cli", "command": fake_command,
                 "family": "codebuddy", "resume": True}
    if fake_argv_template is not None:
        cb_driver["argv_template"] = fake_argv_template
    cfg = Path(_BASE) / "agents-live.json"
    cfg.write_text(json.dumps({
        "schema_version": 1, "default": "codebuddy", "roles": {},
        "drivers": {"codebuddy": cb_driver},
    }, ensure_ascii=False), encoding="utf-8")
    old_cfg = DRIVERS._config_path, DRIVERS._CACHE
    DRIVERS._config_path = lambda: cfg
    DRIVERS._CACHE = None
    SHUTDOWN.clear()
    S.set_llm(None, None)
    try:
        store = SessionStore(Path(_BASE) / "cb-topics")
        res_f = S.run("executor", "干活", Path(_BASE), timeout=20,
                      session=("t-live", "root:root:e0:executor:task:t1"),
                      store=store)
        check("[F] 假 codebuddy 会话成功并解析结果",
              res_f.rc == 0 and res_f.out == "DONE live"
              and res_f.session_id == "cb_live_sid",
              f"rc={res_f.rc} out={res_f.out!r} err={res_f.error!r}")
        argv = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
        has_settings = "--settings" in argv
        settings = (json.loads(argv[argv.index("--settings") + 1])
                    if has_settings and argv.index("--settings") + 1 < len(argv)
                    else {})
        check("[F] argv 追加 --settings 且 hooks 含声明事件/脚本标记",
              has_settings
              and set(settings.get("hooks") or {}) == set(AH.CODEBUDDY_EVENTS)
              and all("agent-session-hook.py" in e[0]["hooks"][0]["command"]
                      for e in settings["hooks"].values()),
              str(argv))
        st_f = SLIVE.topic_status(store.root, "t-live")
        key_f = "root:root:e0:executor:task:t1"
        recs_f = SLIVE.read_records(SLIVE.live_path(store.root, "t-live"))
        evs = [r.get("event") for r in recs_f]
        check("[F] 账本记录 session.start / session.end 且终态 done",
              "session.start" in evs and "session.end" in evs
              and st_f.get(key_f, {}).get("state") == "done"
              and st_f.get(key_f, {}).get("session_id") == "cb_live_sid"
              and st_f.get(key_f, {}).get("terminal") is True
              and not st_f.get(key_f, {}).get("alive"),
              str(st_f))
    finally:
        DRIVERS._config_path, DRIVERS._CACHE = old_cfg
        SHUTDOWN.clear()
        S.set_llm(None, None)

    print("\n[G] 外部驱动（HTTP/信箱/API 壳）同样写实时账本")
    from agent_stack.agents import session_dispatch as SD

    class _FakeRes:
        ok = True
        rc = 0
        out = "DONE ext"
        error = ""
        elapsed = 0.2
        model = "m-ext"
        input_tokens = 1
        output_tokens = 2
        files: list = []
        stopped = False
        meta: dict = {}
        session_id = "sid-ext"
        conversation: list = []

    class _FakeRemote:
        name = "fake-remote"
        default_model = ""

        def run(self, req):
            return _FakeRes()

    class _BadRemote:
        name = "bad-remote"
        default_model = ""

        def run(self, req):
            raise RuntimeError("upstream down")

    ext_store = SessionStore(Path(_BASE) / "ext-topics")
    k_ext = "root:root:e0:executor:task:t9"
    r_ext = SD._run_via_driver(
        _FakeRemote(), role="executor", prompt="p", cwd=Path(_BASE),
        timeout=5, difficulty="normal", session=("t-ext", k_ext),
        store=ext_store, model="", log=lambda m: None, fresh=False,
        fresh_note="", resume_id="", topic_k="t-ext", skey=k_ext,
        sandbox=False, toolsets="")
    st_ext = SLIVE.topic_status(ext_store.root, "t-ext").get(k_ext) or {}
    check("[G] 外部驱动成功路径写 start/end，终态 done 带会话号",
          r_ext.rc == 0 and r_ext.out == "DONE ext"
          and st_ext.get("state") == "done"
          and st_ext.get("driver") == "fake-remote"
          and st_ext.get("session_id") == "sid-ext"
          and st_ext.get("terminal") is True,
          f"rc={r_ext.rc} err={r_ext.error} st={st_ext}")
    k_bad = "root:root:e0:executor:task:t10"
    r_bad = SD._run_via_driver(
        _BadRemote(), role="executor", prompt="p", cwd=Path(_BASE),
        timeout=5, difficulty="normal", session=("t-ext", k_bad),
        store=ext_store, model="", log=lambda m: None, fresh=False,
        fresh_note="", resume_id="", topic_k="t-ext", skey=k_bad,
        sandbox=False, toolsets="")
    st_bad = SLIVE.topic_status(ext_store.root, "t-ext").get(k_bad) or {}
    check("[G] 外部驱动异常也收口成 failed/终态（不残影）",
          r_bad.rc == 1 and st_bad.get("state") == "failed"
          and st_bad.get("terminal") is True
          and "upstream down" in str(st_bad.get("error") or ""),
          f"rc={r_bad.rc} st={st_bad}")
    print("\n[H] 状态优先级、截断后的耗时反推、进程树整组收尸")
    # H1: CodeBuddy 这类 JSON 输出 CLI 中途无 stdout，等待心跳不能把 hook
    # 写下的 running/tool/waiting_permission 语义状态盖回「已开始」。
    k_sem = "root:root:e0:executor:task:tsem"
    led_sem = SLIVE.live_path(root, "t-sem")
    w_sem = SLIVE.LiveWriter(led_sem, key=k_sem, token="tok-sem",
                             role="executor", topic="t-sem")
    t_sem = time.time() - 30
    w_sem.emit("session.start", ts=t_sem, session_id="sid-sem", model="m-sem")
    w_sem.emit("UserPromptSubmit", ts=t_sem + 1, hook_event="UserPromptSubmit")
    w_sem.emit("session.activity", ts=t_sem + 6, activity_state="waiting",
               last_kind="", quiet_s=5, heartbeat_s=5, pid=4321)
    st_sem = SLIVE.fold_records(SLIVE.read_records(led_sem))[k_sem]
    check("[H] waiting 心跳不覆盖 hook 的 running 语义状态",
          st_sem["state"] == "running" and st_sem["label"] == "处理中"
          and st_sem["event"] == "UserPromptSubmit"
          and st_sem["heartbeat_epoch"] == t_sem + 6
          and st_sem["session_id"] == "sid-sem",
          f"st={st_sem}")
    w_sem.emit("PreToolUse", ts=t_sem + 8, tool="bash",
               hook_event="PreToolUse")
    w_sem.emit("session.activity", ts=t_sem + 12, activity_state="waiting_output",
               last_kind="", quiet_s=4, heartbeat_s=5, pid=4321)
    st_sem = SLIVE.fold_records(SLIVE.read_records(led_sem))[k_sem]
    check("[H] waiting_output 心跳保留 tool 状态与工具名",
          st_sem["state"] == "tool" and st_sem["tool"] == "bash"
          and st_sem["detail"] == "调用工具：bash"
          and st_sem["heartbeat_epoch"] == t_sem + 12,
          f"st={st_sem}")
    # 真实输出到达时以字节为准，切换成 streaming。
    w_sem.emit("session.activity", ts=t_sem + 15, activity_state="streaming",
               last_kind="text", quiet_s=0, heartbeat_s=5, pid=4321)
    st_sem = SLIVE.fold_records(SLIVE.read_records(led_sem))[k_sem]
    check("[H] 真实输出 streaming 覆盖 hook 语义状态",
          st_sem["state"] == "streaming" and st_sem["detail"] == "输出中"
          and st_sem["event"] == "session.activity", f"st={st_sem}")

    # H2: 账本尾部截断丢掉 session.start 时，心跳里的 started_epoch 仍能
    # 反推出真实开始时间，elapsed_s 不被重置成最后一条心跳的时间。
    trunc_records = [
        {"key": k_sem, "token": "tok-trunc", "event": "session.activity",
         "ts": t_sem + 100, "role": "executor",
         "activity_state": "waiting", "heartbeat_s": 5,
         "started_epoch": t_sem},
    ]
    st_tr = SLIVE.fold_records(trunc_records)[k_sem]
    check("[H] 截断后的首条心跳用 started_epoch 作为开始时间",
          abs(float(st_tr.get("started_epoch") or 0) - t_sem) < 0.01,
          f"st={st_tr}")
    led_tr = SLIVE.live_path(root, "t-trunc")
    led_tr.parent.mkdir(parents=True, exist_ok=True)
    led_tr.write_text(json.dumps(trunc_records[0], ensure_ascii=False) + "\n",
                      encoding="utf-8")
    st_ts = SLIVE.topic_status(root, "t-trunc", now=t_sem + 120).get(k_sem) or {}
    check("[H] topic_status 的 elapsed_s 从真实开始时刻算起（约 120s）",
          abs(float(st_ts.get("elapsed_s") or 0) - 120.0) < 0.5,
          f"st={st_ts}")
    w_loc = SLIVE.LiveWriter(led_tr, key=k_sem, token="tok-now")
    old_writer = SLIVE.LiveWriter.from_env
    SLIVE.LiveWriter.from_env = staticmethod(
        lambda env=None, _w=w_loc: _w)
    try:
        LOCAL.run_process([sys.executable, "-c", "pass"], Path(_BASE),
                          {}, timeout=10)
    finally:
        SLIVE.LiveWriter.from_env = old_writer
    act_recs = [r for r in SLIVE.read_records(led_tr, limit=1000)
                if r.get("token") == "tok-now"
                and r.get("event") == "session.activity"]
    check("[H] local 心跳记录携带 started_epoch 供截断后反推",
          bool(act_recs) and all(
              isinstance(r.get("started_epoch"), (int, float))
              for r in act_recs), f"recs={act_recs[:1]}")

    # H3: 超时收尸必须连忽略 SIGTERM 的孙进程一起杀（仅杀组长会留孤儿）。
    tree_dir = Path(_BASE) / "tree-kill"
    tree_dir.mkdir(parents=True, exist_ok=True)
    child_pid_file = tree_dir / "grandchild.pid"
    child_code = (
        "import os, signal, sys, time\n"
        "try:\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "except Exception:\n"
        "    pass\n"
        "with open(sys.argv[1], 'w') as fh:\n"
        "    fh.write(str(os.getpid()))\n"
        "time.sleep(60)\n")
    parent_code = (
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]])\n"
        "time.sleep(60)\n")
    t_kill = time.monotonic()
    rc_kill, out_kill = LOCAL.run_process(
        [sys.executable, "-c", parent_code, child_code,
         str(child_pid_file)], tree_dir, {}, timeout=1.5)
    elapsed_kill = time.monotonic() - t_kill
    check("[H] 超时仍返回 124 并保留超时说明",
          rc_kill == 124 and "超时" in out_kill,
          f"rc={rc_kill} out={out_kill!r}")
    gpid = 0
    for _ in range(20):
        if child_pid_file.exists() and child_pid_file.read_text().strip():
            gpid = int(child_pid_file.read_text().strip())
            break
        time.sleep(0.05)
    gone = False
    if gpid > 0 and os.name != "nt":
        for _ in range(30):
            try:
                os.kill(gpid, 0)
                # 僵尸也会应答 signal 0；借 ps 判断是否仍存活
                probe = subprocess.run(
                    ["ps", "-o", "stat=", "-p", str(gpid)],
                    capture_output=True, text=True, timeout=2)
                stat = (probe.stdout or "").strip()
                if probe.returncode != 0 or not stat or "Z" in stat:
                    gone = True
                    break
            except ProcessLookupError:
                gone = True
                break
            except OSError:
                gone = True
                break
            time.sleep(0.1)
    else:
        gone = True  # Windows 由 taskkill /T 覆盖，或脚本未及写 pid 时跳过强断言
    check("[H] 忽略 SIGTERM 的孙进程也被整组补刀清掉",
          gpid > 0 and gone and elapsed_kill < 8.0,
          f"gpid={gpid} gone={gone} elapsed={elapsed_kill:.2f}")
    print("\n[I] 会话级看门狗、重试换 token、沙箱停滞阈值")
    # I1: 看门狗在没有本地写端时补 waiting_output 心跳；有本地写端时不重复写。
    from agent_stack.agents import session as S
    k_wd = "root:root:e0:executor:task:twd"
    led_wd = SLIVE.live_path(root, "t-wd")
    w_wd = SLIVE.LiveWriter(led_wd, key=k_wd, token="tok-wd",
                            role="executor", topic="t-wd")
    w_wd.emit("session.start", session_id="sid-wd", model="m-wd")
    stop_wd = threading.Event()
    th_wd = SLIVE.start_watchdog(w_wd, stop_wd, time.time() - 3,
                                 heartbeat_s=0.2)
    deadline_wd = time.monotonic() + 4.0
    records_wd = []
    while time.monotonic() < deadline_wd:
        records_wd = [r for r in SLIVE.read_records(led_wd)
                      if r.get("source") == "session_watchdog"]
        if records_wd:
            break
        time.sleep(0.05)
    check("[I] 子进程无心跳时看门狗补 waiting_output 心跳",
          th_wd is not None and bool(records_wd)
          and all(r.get("activity_state") == "waiting_output"
                  and r.get("heartbeat_s") == 0.2
                  and isinstance(r.get("started_epoch"), (int, float))
                  for r in records_wd),
          f"recs={records_wd[:2]}")
    stop_wd.set()
    th_wd.join(timeout=1.0)
    st_wd = SLIVE.fold_records(SLIVE.read_records(led_wd))[k_wd]
    check("[I] 看门狗心跳把无输出会话标成等待响应且心跳新鲜",
          st_wd.get("state") == "waiting_output"
          and st_wd.get("label") == "等待响应"
          and st_wd.get("heartbeat_epoch") is not None,
          f"st={st_wd}")

    # I2: 本进程刚写过心跳（本地执行器正常运行时）看门狗不重复追加。
    led_dup = SLIVE.live_path(root, "t-dup")
    w_dup = SLIVE.LiveWriter(led_dup, key="k-dup", token="tok-dup",
                             role="executor", topic="t-dup")
    w_dup.emit("session.start", session_id="sid-dup", model="m-dup")
    before_dup = len(SLIVE.read_records(led_dup))
    stop_dup = threading.Event()
    th_dup = SLIVE.start_watchdog(w_dup, stop_dup, time.time(),
                                  heartbeat_s=0.2)
    # 模拟本地执行器每 0.25s 写一次心跳：看门狗醒着但不该插一条重复心跳。
    for _ in range(5):
        time.sleep(0.25)
        SLIVE.note_emit(led_dup, "k-dup")
    stop_dup.set()
    if th_dup is not None:
        th_dup.join(timeout=1.0)
    after_dup = len(SLIVE.read_records(led_dup))
    check("[I] 正常有写端登记时看门狗不重复写心跳",
          after_dup == before_dup, f"before={before_dup} after={after_dup}")
    SLIVE.forget_emit(led_dup, "k-dup")
    check("[I] forget_emit 清掉写端登记后 emit_age 为 None",
          SLIVE.emit_age(led_dup, "k-dup") is None)

    # I3: 重试/续会话回退前换 token + 重写 session.start：上一轮 hook 的
    # SessionEnd(ended) 终态不能挡住新一轮的 hook/心跳，旧 token 迟到事件失效。
    from types import SimpleNamespace
    k_rt = "root:root:e0:executor:task:trt"
    led_rt = SLIVE.live_path(root, "t-rt")
    w_rt = SLIVE.LiveWriter(led_rt, key=k_rt, token="tok-old",
                            role="executor", topic="t-rt")
    w_rt.emit("session.start", session_id="sid-old", model="m-old")
    w_rt.emit("SessionEnd", hook_event="SessionEnd")
    st_rt0 = SLIVE.fold_records(SLIVE.read_records(led_rt))[k_rt]
    check("[I] 模拟首轮 hook 收口为 ended 终态",
          st_rt0.get("state") == "ended"
          and st_rt0.get("state") in SLIVE.TERMINAL_STATES,
          f"st={st_rt0}")
    fake_env = {"AGENT_STACK_LIVE_LEDGER": str(led_rt),
                "AGENT_STACK_LIVE_TOKEN": "tok-old"}
    fake_renv = {"AGENT_STACK_LIVE_LEDGER": str(led_rt),
                 "AGENT_STACK_LIVE_TOKEN": "tok-old"}
    fake_exec = SimpleNamespace(
        env=fake_env, runner_env=fake_renv,
        build=lambda *a, **k: ["echo"],
        execute=lambda *a, **k: (0, "TRY-2"))
    loop = object.__new__(S._AttemptLoop)
    loop.live_writer = w_rt
    loop.executor = fake_exec
    loop.prep = SimpleNamespace(envelope=SimpleNamespace(
        unwrap=lambda out, rc: out))
    loop.log = lambda m: None
    loop.model = "m-new"
    loop.hp = ""
    loop.timeout = 10
    loop.t_start = time.time()
    loop.out = "resume failed: session not found"
    loop.resume_id = "sid-old"
    loop.rc = 1
    loop.garbage = False
    loop.role = "executor"
    loop.manifest = {"name": "cli"}
    loop.manifest_local = True
    loop._resume_fallback()
    check("[I] 续会话回退换新 token 并同步写回 env/runner_env",
          w_rt.token not in ("", "tok-old")
          and fake_env["AGENT_STACK_LIVE_TOKEN"] == w_rt.token
          and fake_renv["AGENT_STACK_LIVE_TOKEN"] == w_rt.token
          and [r for r in SLIVE.read_records(led_rt)
               if r.get("event") == "session.start"].__len__() == 2,
          f"token={w_rt.token} env={fake_env} renv={fake_renv}")
    # 旧 token 迟到的 hook 不能再影响新轮状态
    SLIVE.append_record(led_rt, {
        "event": "UserPromptSubmit", "key": k_rt, "token": "tok-old",
        "role": "executor", "ts": time.time() + 0.01,
        "at": SLIVE.now_iso()})
    # 新 token 的 waiting 心跳/看门狗等待帧让会话恢复活跃可见
    w_rt.emit("session.activity", activity_state="waiting_output",
              last_kind="", heartbeat_s=5.0, started_epoch=time.time() - 2,
              pid=0, bytes=0, source="session_watchdog")
    st_rt1 = SLIVE.topic_status(root, "t-rt").get(k_rt) or {}
    check("[I] 重试换 token 后旧终态不挡新轮：非终态、alive、无旧会话号",
          st_rt1.get("token") == w_rt.token
          and st_rt1.get("state") == "waiting_output"
          and st_rt1.get("alive") is True
          and st_rt1.get("terminal") is False
          and st_rt1.get("session_id") == "",
          f"st={st_rt1}")
    SLIVE.forget_emit(led_rt, k_rt)

    # I4: 沙箱会话的 runner_env 也必须带 supply_pool 推导出的停滞阈值。
    from agent_stack.agents import supply_pool as SP
    old_stall_fn = SP.stall_s
    old_stall_env = os.environ.pop("AGENT_STACK_SESSION_STALL_S", None)
    try:
        SP.stall_s = lambda: 77.0
        env_sb, renv_sb = S._build_session_env(
            role="executor", topic_k="t-sb", skey="k-sb", session=None,
            manifest_local=True, manifest={"name": "cli"}, sandbox=True,
            log=lambda m: None, live_ledger=str(led_rt), live_token="tok-sb")
    finally:
        SP.stall_s = old_stall_fn
        if old_stall_env is None:
            os.environ.pop("AGENT_STACK_SESSION_STALL_S", None)
        else:
            os.environ["AGENT_STACK_SESSION_STALL_S"] = old_stall_env
    check("[I] 沙箱 runner_env 同样拿到 AGENT_STACK_SESSION_STALL_S",
          env_sb.get("AGENT_STACK_SESSION_STALL_S") == "77.0"
          and renv_sb.get("AGENT_STACK_SESSION_STALL_S") == "77.0",
          f"env={env_sb.get('AGENT_STACK_SESSION_STALL_S')} "
          f"renv={renv_sb.get('AGENT_STACK_SESSION_STALL_S')}")

    # I5: 外部驱动同步调用期间看门狗补心跳；收口后线程停写、终态 done。
    class _SlowRemote:
        name = "slow-remote"
        default_model = ""

        def run(self, req):
            time.sleep(1.2)
            return _FakeRes()

    old_hb = os.environ.get("AGENT_STACK_LIVE_HEARTBEAT_S")
    os.environ["AGENT_STACK_LIVE_HEARTBEAT_S"] = "0.2"
    try:
        k_slow = "root:root:e0:executor:task:tslow"
        r_slow = SD._run_via_driver(
            _SlowRemote(), role="executor", prompt="p", cwd=Path(_BASE),
            timeout=5, difficulty="normal", session=("t-slow", k_slow),
            store=ext_store, model="", log=lambda m: None, fresh=False,
            fresh_note="", resume_id="", topic_k="t-slow", skey=k_slow,
            sandbox=False, toolsets="")
        time.sleep(0.05)
        led_slow = SLIVE.live_path(ext_store.root, "t-slow")
        recs_slow = SLIVE.read_records(led_slow)
        hb_slow = [r for r in recs_slow
                   if r.get("key") == k_slow
                   and r.get("source") == "session_watchdog"]
        st_slow = SLIVE.topic_status(ext_store.root, "t-slow").get(k_slow) or {}
        before_slow = len(SLIVE.read_records(led_slow))
        time.sleep(0.35)
        after_slow = len(SLIVE.read_records(led_slow))
    finally:
        if old_hb is None:
            os.environ.pop("AGENT_STACK_LIVE_HEARTBEAT_S", None)
        else:
            os.environ["AGENT_STACK_LIVE_HEARTBEAT_S"] = old_hb
    check("[I] 外部驱动调用期间看门狗补 waiting_output 心跳",
          r_slow.rc == 0 and bool(hb_slow)
          and all(r.get("activity_state") == "waiting_output"
                  for r in hb_slow),
          f"rc={r_slow.rc} hb={len(hb_slow)} recs={[r.get('event') for r in recs_slow]}")
    check("[I] 外部驱动收口后看门狗停写，终态 done",
          st_slow.get("state") == "done" and st_slow.get("terminal") is True
          and after_slow == before_slow,
          f"st={st_slow} before={before_slow} after={after_slow}")

    # I6: 外部驱动正常收口分支之外的意外异常也必须写 session.end 终态。
    orig_guard = SD._driver_guard

    def _boom_guard(*a, **k):
        raise RuntimeError("guard boom")

    SD._driver_guard = _boom_guard
    k_boom = "root:root:e0:executor:task:tboom"
    raised_boom = False
    try:
        SD._run_via_driver(
            _FakeRemote(), role="executor", prompt="p", cwd=Path(_BASE),
            timeout=5, difficulty="normal", session=("t-boom", k_boom),
            store=ext_store, model="", log=lambda m: None, fresh=False,
            fresh_note="", resume_id="", topic_k="t-boom", skey=k_boom,
            sandbox=False, toolsets="")
    except RuntimeError as exc:
        raised_boom = "guard boom" in str(exc)
    finally:
        SD._driver_guard = orig_guard
    st_boom = SLIVE.topic_status(ext_store.root, "t-boom").get(k_boom) or {}
    check("[I] 外部驱动意外异常也落 session.end 失败终态（不残影）",
          raised_boom and st_boom.get("state") == "failed"
          and st_boom.get("terminal") is True,
          f"raised={raised_boom} st={st_boom}")
finally:
    for _k, _v in _OLD_ENV.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v
    shutil.rmtree(_BASE, ignore_errors=True)

print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
