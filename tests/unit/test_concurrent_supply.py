#!/usr/bin/env python3
"""多路并发稳定供应（判活 + 软惩罚 + 并发加权池 + 当轮改派）的行为测试。

全程离线（本地 HTTP 服务 + 注入时钟），不连外网、不花 token：
  [A] 事件级判活：推理/心跳/正文分类，思考 ≠ 挂死，TTFT 与首活动分离；
  [B] 执行器空闲看门狗：静默早停、思考放宽、心跳续命、正常不受影响；
  [C] ConcurrentPool：所有供应同时有份额、429 软降权自愈、硬失败才暂停、
      全暂停 panic 兜底、亲和是偏好不是锁；
  [D] agents.supply_pool + shell.resolve：多 agent 并发池与结果回写；
  [E] policy 快速 429 模式：临时限流 3~8s 而非 15~45s 硬冻；
  [F] SSE 流式：思考/心跳/静默/TTFT/tool_calls 聚合与 api_agent/gateway 接线；
  [G] 池状态持久化：原子落盘与重启温启动；
  [H] 会话当轮自动改派：第一路 429 时同轮换路成功并留证据；
  [I] 单一失败→动作矩阵与退避（纯函数）；
  [J] 能力探活冷却：失败不摆动、suppressed 如实标注；
  [K] Retry-After 透传与 API 端点池：429 端点软降权、备端点首字节前接手；
  [L] 自适应并发与节奏：AIMD 升降、供应商分组上限、RPM/最小间隔/错峰、
      设备上限、批量规划上限、池满会话暂缓（不超发并发）；
  [M] 硬规则当参考、真实状态当事实：rateplan/model-limits 参考先验、
      model-supply 学到节奏覆盖参考、成功放宽/429 收紧、事实持久化。
"""
from __future__ import annotations

import http.server
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from agent_stack.agents import drivers as DRIVERS  # noqa: E402
from agent_stack.agents import shell as SHELL  # noqa: E402
from agent_stack.agents.drivers import api_agent as AA  # noqa: E402
from agent_stack.agents.drivers.base import RunRequest  # noqa: E402
from agent_stack.agents import supply_pool as SP  # noqa: E402
from agent_stack.gateways.model import failure as F  # noqa: E402
from agent_stack.gateways.model import policy as P  # noqa: E402
from agent_stack.gateways.model import resilience as R  # noqa: E402
from agent_stack.ports import exec as EX  # noqa: E402
from agent_stack.ports import liveness as LIVE  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name, cond, detail=""):  # noqa: dup（独立直跑测试自包含断言计数器）
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}：{detail}")


print("\n[A] 事件级判活：思考 ≠ 挂死")
check("推理块（reasoning_content）判 thinking 而非 text",
      LIVE.classify_chunk('data: {"delta":{"reasoning_content":"嗯"}}')
      == LIVE.REASONING)
check("thinking_delta / <think> 判推理",
      LIVE.classify_chunk('{"type":"thinking_delta"}') == LIVE.REASONING
      and LIVE.classify_chunk("<think>let me think") == LIVE.REASONING)
check("SSE ping / 注释帧判心跳",
      LIVE.classify_chunk("event: ping\ndata: {}") == LIVE.HEARTBEAT
      and LIVE.classify_chunk(": keep-alive\n\n") == LIVE.HEARTBEAT)
check("可见正文 / 工具调用判输出",
      LIVE.classify_chunk('data: {"delta":{"content":"hi"}}') == LIVE.TEXT
      and LIVE.classify_chunk('{"tool_calls":[{}]}') == LIVE.TOOL)
check("推理模型空闲下限按模型分档",
      LIVE.reasoning_floor_for("deepseek-v4-flash") == 600.0
      and LIVE.reasoning_floor_for("qwen3-32b") == 180.0
      and LIVE.reasoning_floor_for("unknown") == 240.0)

clock = {"t": 1000.0}
m = LIVE.ActivityMonitor(clock=lambda: clock["t"])
m.feed("event: ping\ndata: {}", now=1001.0)
check("心跳只重置空闲，不算 TTFT 首输出",
      m.activity.first_event_at == 1001.0
      and m.activity.first_output_at is None, m.activity)
clock["t"] = 1005.0
check("ping 之后仍无可见输出 → 只算等待输出，不算已产出",
      m.state(idle_grace_s=10)["state"] == "waiting_output",
      m.state(idle_grace_s=10))
m.feed('data: {"delta":{"reasoning_content":"step"}}', now=1006.0)
clock["t"] = 1015.0
st = m.state(idle_grace_s=10, reasoning_floor_s=30)
check("推理信号把空闲容忍放宽到 reasoning floor，状态=thinking",
      st["state"] == "thinking" and st["grace_s"] == 30,
      st)
check("ping+隐藏推理时 TTFT 超时仍可独立触发（LiteLLM 口径）",
      m.state(idle_grace_s=10, reasoning_floor_s=30,
              ttft_timeout_s=10)["state"] == "ttft_timeout")
clock["t"] = 1030.0
check("超过 reasoning floor 仍无字节 → stalled",
      m.state(idle_grace_s=10, reasoning_floor_s=20)["state"] == "stalled")
m2 = LIVE.ActivityMonitor(clock=lambda: clock["t"])
m2.feed('data: {"delta":{"content":"hi"}}', now=clock["t"])
clock["t"] += 5.0
check("总墙钟上限不因事件重置",
      m2.state(max_lifetime_s=4)["state"] == "lifetime_exceeded")

print("\n[B] 执行器事件级空闲看门狗")
ex = EX.SubprocessExec()
silent = [sys.executable, "-c", "import time; time.sleep(6)"]
t0 = time.monotonic()
r = ex.run(silent, timeout=8, stall_s=0.3)
dt = time.monotonic() - t0
# Windows 杀进程树走 taskkill（慢于 POSIX killpg），4 路并行 CI 上
# 实测可达 ~2.5s；上限 4.5s 仍远早于 6s 静默进程自然结束与 8s 总超时。
check("全程静默 → 早停而非干等总超时",
      r.rc == 124 and r.timed_out and r.stall_reason.startswith("no_activity_")
      and dt < 4.5, (r.rc, r.stall_reason, round(dt, 2)))
thinking = [sys.executable, "-u", "-c",
            "import time;print('data: {\"delta\":{\"reasoning_content\":\"hmm\"}}',"
            "flush=True);time.sleep(1.0);"
            "print('data: {\"delta\":{\"content\":\"done\"}}',flush=True)"]
r2 = ex.run(thinking, timeout=6, stall_s=0.3, reasoning_floor_s=2.0)
check("推理中静默 1s 但已见推理块 → 不被误杀，最终成功",
      r2.rc == 0 and "done" in r2.out and not r2.stall_reason,
      (r2.rc, r2.out, r2.stall_reason))
heartbeat = [sys.executable, "-u", "-c",
             "import time\n"
             "for _ in range(4):\n"
             "    print('event: ping', flush=True); time.sleep(0.25)\n"
             "print('FINAL', flush=True)"]
r3 = ex.run(heartbeat, timeout=6, stall_s=0.8)
check("心跳帧持续到达 → 不被误杀",
      r3.rc == 0 and "FINAL" in r3.out, (r3.rc, r3.out))
r4 = ex.run([sys.executable, "-c", "print('OK')"], timeout=5, stall_s=0.8)
check("正常快速命令不受影响，且带活跃度证据",
      r4.rc == 0 and "OK" in r4.out and r4.activity_chunks >= 1
      and r4.activity_bytes > 0, r4)

print("\n[C] ConcurrentPool：全部供应同时活跃 + 软惩罚")
clock = {"t": 1000.0}
rng = __import__("random").Random(7)
pool = R.ConcurrentPool(
    [R.Supply(n, kind="api", weight=1.0) for n in ("nim", "magpie", "doubao")],
    clock=lambda: clock["t"], rng=rng)
picks = [pool.allocate(key=f"s{i}").supply.name for i in range(120)]
check("三路都有实质份额（没有谁被饿死）",
      all(picks.count(n) > 15 for n in ("nim", "magpie", "doubao")),
      {n: picks.count(n) for n in ("nim", "magpie", "doubao")})
ev429 = F.classify("HTTP 429 rate limited")
rec = pool.on_result("nim", False, kind=ev429.kind,
                     retry_after_s=ev429.retry_after_s)
check("临时 429 只软降权 + 2~8s 短暂停顿（不踢出 45s）",
      rec["action"] == "soft_429" and 2 <= rec["cooldown_s"] <= 8
      and rec["weight"] < 1.0, rec)
clock["t"] += 9
pool.on_result("nim", True, kind="")
check("成功一次即恢复权重/软停顿",
      pool.states["nim"].soft_until == 0
      and pool.states["nim"].weight > 0.5, pool.snapshot()["supplies"]["nim"])
for _ in range(4):
    pool.on_result("doubao", False, kind=F.RATE_LIMITED, retry_after_s=0)
check("持续 429（≥4 连）才短暂 breaker，且 ≤60s",
      0 < pool.states["doubao"].hard_until - clock["t"] <= 60,
      pool.states["doubao"])
pool.on_result("magpie", False, kind=F.AUTH)
check("硬失败（鉴权）才 hard_pause",
      pool.states["magpie"].hard_until > clock["t"], pool.snapshot())
check("亲和是偏好不是锁：排除首选仍能用别的",
      pool.allocate(key="sess", exclude=("nim",)).supply.name in
      ("magpie", "doubao"))
many = pool.allocate_many(2)
check("并发波次可一次取多路不同供应",
      len(many) == 2 and many[0].supply.name != many[1].supply.name, many)
for n in pool.supplies:
    pool.states[n].hard_until = 1e9
a = pool.allocate()
check("全员暂停 → panic 兜底，不整体断供",
      a.supply is not None and a.panic is True, a)

print("\n[D] agents.supply_pool + shell.resolve 并发池")
tmp = tempfile.mkdtemp(prefix="concurrent-supply-")
cfg_file = Path(tmp) / "agents.json"
cfg = {
    "schema_version": 1, "default": "cli",
    "supply_pool": {"enabled": True, "stall_s": 120,
                    "concurrency": {"device_aware": False, "stagger_s": 0}},
    "drivers": {
        "api-a": {"type": "api", "endpoint": "http://127.0.0.1:1/v1/chat/completions",
                  "model": "m", "supply_weight": 1.0},
        "api-b": {"type": "api", "endpoint": "http://127.0.0.1:2/v1/chat/completions",
                  "model": "m", "supply_weight": 1.0},
        "api-c": {"type": "api", "endpoint": "http://127.0.0.1:3/v1/chat/completions",
                  "model": "m", "supply_weight": 1.0},
    },
}
cfg_file.write_text(json.dumps(cfg), encoding="utf-8")
os.environ["AGENT_STACK_SUPPLY_POOL"] = "1"
os.environ["AGENT_STACK_SESSION_STALL_S"] = "120"
os.environ["AGENT_STACK_SUPPLY_POOL_STATE"] = str(Path(tmp) / "pool-state.json")
SP.clear_cache()
DRIVERS._CACHE = cfg
pool2 = SP.build_pool(cfg=cfg)
check("三路 driver 全部进池（本机发现的 CLI 也一并并发纳入）",
      {"api-a", "api-b", "api-c"} <= set(pool2.supplies),
      list(pool2.supplies))
check("enabled/stall_s 从 supply_pool 配置读取",
      SP.enabled(cfg) is True and SP.stall_s(cfg) == 120.0)
seen = set()
for i in range(200):
    d = SHELL.resolve("executor")
    seen.add((d.meta.get("supply_pool") or {}).get("chosen"))
check("shell.resolve 在并发池里轮询到所有已配置供应且写明证据",
      {"api-a", "api-b", "api-c"} <= seen, seen)
d = SHELL.resolve("executor")
chosen = (d.meta.get("supply_pool") or {}).get("chosen")
SP.report(chosen, False, kind=F.RATE_LIMITED)
check("会话结果回写池，软降权生效",
      pool2.states[chosen].rate_fails == 1
      and pool2.states[chosen].weight < 1.0, pool2.snapshot())
d_pin = SHELL.resolve("executor", agent="api-a")
check("Unit 显式点名 agent 时仍尊重点名（不池化）",
      (d_pin.meta or {}).get("agent") == "api-a"
      and not (d_pin.meta or {}).get("supply_pool"), d_pin.meta)
DRIVERS._CACHE = None
os.environ.pop("AGENT_STACK_SUPPLY_POOL", None)
os.environ.pop("AGENT_STACK_SESSION_STALL_S", None)
os.environ.pop("AGENT_STACK_SUPPLY_POOL_STATE", None)

print("\n[E] policy 快速 429（高频 agent 场景）")
from _fixtures import offline_model_config  # noqa: E402
offline_model_config()
os.environ["AGENT_STACK_SUPPLY_JITTER"] = "0"
os.environ["AGENT_STACK_FAST_429"] = "1"
with tempfile.TemporaryDirectory() as td:
    P._state_path = lambda: Path(td) / "policy.json"
    P._lock_path = lambda: Path(td) / "policy.lock"
    w = P.fail("fast429", "nvidia", "HTTP 429: too many requests")
    check("并发池模式：无精确等待的 429 只冻结 3~8s",
          3 <= w <= 8, w)
    w_exact = P.fail("fast429x", "nvidia", "HTTP 429 cool=17: too many requests")
    check("上游精确 cool=17 仍优先", w_exact == 17, w_exact)
    for _ in range(5):
        P.fail("fast429", "nvidia", "HTTP 429: too many requests")
    w6 = P.fail("fast429", "nvidia", "HTTP 429: too many requests")
    check("连续撞墙后才缓慢升级（≤45s）", 8 < w6 <= 45, w6)
os.environ.pop("AGENT_STACK_FAST_429", None)

print("\n[F] SSE 流式：思考/心跳/挂死/工具调用聚合")
from agent_stack.agents.drivers import transport as TR  # noqa: E402
from agent_stack.gateways.model import gateway as GW  # noqa: E402


class _SSE(http.server.BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        _body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        mode = self.path.strip("/").split("/")[0]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.end_headers()

        def send(text):
            try:
                self.wfile.write(text.encode("utf-8"))
                self.wfile.flush()
            except (BrokenPipeError, OSError):
                pass

        if mode == "ok":
            send('data: {"model":"m","choices":[{"delta":{"role":"assistant"},'
                 '"finish_reason":null}]}\n\n')
            send('data: {"choices":[{"delta":{"content":"hel"}}]}\n\n')
            send('data: {"choices":[{"delta":{"content":"lo"}}]}\n\n')
            send('data: {"choices":[],"usage":{"prompt_tokens":3,'
                 '"completion_tokens":2}}\n\n')
            send("data: [DONE]\n\n")
        elif mode == "reasoning":
            send(": keep-alive\n\n")
            for i in range(4):
                time.sleep(0.28)
                send('data: {"choices":[{"delta":'
                     f'{{"reasoning_content":"step{i}"}}}}]}}\n\n')
            time.sleep(0.15)
            send('data: {"choices":[{"delta":{"content":"思考完了"}}]}\n\n')
            send("data: [DONE]\n\n")
        elif mode == "stall":
            send(": keep-alive\n\n")
            time.sleep(4.0)
        elif mode == "ping":
            for _ in range(8):
                time.sleep(0.18)
                send(": keep-alive\n\n")
        elif mode == "tools":
            send('data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
                 '"id":"call_1","type":"function","function":'
                 '{"name":"read_file","arguments":"{\\"path\\":"}}]}}]}\n\n')
            send('data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
                 '"function":{"arguments":"\\"a.txt\\"}"}}]}}]}\n\n')
            send("data: [DONE]\n\n")

    def log_message(self, *a):
        return


sse = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SSE)
threading.Thread(target=sse.serve_forever, daemon=True).start()
sbase = f"http://127.0.0.1:{sse.server_address[1]}"

st, data, err = TR.post_json(sbase + "/ok", {"stream": True}, timeout=10,
                             stall_s=2.0)
check("SSE 聚合回非流式同形（正文/usage/model）",
      st == 200 and not err and data
      and data["choices"][0]["message"]["content"] == "hello"
      and data["usage"]["prompt_tokens"] == 3, (st, data, err))

t0 = time.monotonic()
st, data, err = TR.post_json(sbase + "/stall", {"stream": True}, timeout=10,
                             stall_s=0.5)
dt = time.monotonic() - t0
check("SSE 静默挂死 → 事件级早断（远早于总超时）并报 no response",
      data is None and "no response" in err and dt < 2.5, (err, round(dt, 2)))

# 中止路径不得被阻塞式 close() 拖住：Windows 上 shutdown 未必唤醒阻塞读，
# 读线程还活着时 resp.close() 会等 BufferedReader 锁直到对端断开（实测 4s）。
from agent_stack.ports import sse as SSE  # noqa: E402


class _SlowCloseResp:
    def __init__(self):
        self.release = threading.Event()

    def __iter__(self):
        self.release.wait(5.0)
        return iter(())

    def close(self):
        self.release.wait(5.0)


_slow = _SlowCloseResp()
_t0 = time.monotonic()
_res, _rerr, _rmeta = SSE.read_sse(_slow, stall_s=0.1)
_dt = time.monotonic() - _t0
_slow.release.set()
check("SSE 中止不等阻塞式 resp.close()（早断窗口生效）",
      _res is None and "stalled" in _rerr and _dt < 2.0,
      (_rerr, round(_dt, 2)))

st, data, err = TR.post_json(sbase + "/reasoning", {"stream": True},
                             timeout=10, stall_s=0.6)
check("思考增量/心跳持续到达 → 不被误杀，最终拿到正文",
      not err and data
      and data["choices"][0]["message"]["content"] == "思考完了", (data, err))

st, data, err = TR.post_json(sbase + "/ping", {"stream": True}, timeout=10,
                             stall_s=5.0, ttft_timeout_s=0.5)
check("只有 ping 没有可见输出 → TTFT 超时如实失败",
      data is None and ("no first token" in err or "EMPTY" in err), err)

st, data, err = TR.post_json(sbase + "/tools", {"stream": True}, timeout=10,
                             stall_s=2.0)
tc = ((data or {}).get("choices") or [{}])[0].get("message", {}).get(
    "tool_calls") if data else None
check("流式 tool_calls 分片正确拼接",
      tc and tc[0]["function"]["name"] == "read_file"
      and tc[0]["function"]["arguments"] == '{"path":"a.txt"}', tc)

status, data, err = TR.post_json(sbase + "/ok", {"stream": True}, timeout=10,
                                 stall_s=2.0)
check("transport 流式入口可用（status/data 契约不变）",
      status == 200 and data and not err, (status, err))

ag = AA.ApiAgent("sse-agent", {
    "endpoint": sbase + "/ok", "model": "m", "tools": "none",
    "timeout_s": 15})
ares = ag.run(RunRequest(role="executor", prompt="hi", cwd=ROOT,
                         model="m", timeout=15))
check("api_agent 默认流式：OpenAI 兼容 SSE 聚合为正常回答",
      ares.rc == 0 and ares.out == "hello", (ares.rc, ares.out, ares.error))

cli = GW._Client(sbase + "/ok", "k", "stream-test")
gmeta: dict = {}
text, tin, tout = cli._post("m", [{"role": "user", "content": "hi"}], 16, 10,
                            0.2, False, meta=gmeta)
check("gateway 模型层流式：正文/usage/证据齐全",
      text == "hello" and tin == 3 and tout == 2
      and gmeta.get("stream") is True and gmeta.get("chunks", 0) >= 2,
      (text, tin, tout, gmeta))

print("\n[G] 池状态持久化（重启温启动，不靠进程内内存）")
tmp2 = Path(tempfile.mkdtemp(prefix="pool-state-"))
p1 = R.ConcurrentPool([R.Supply("nim", weight=1.0),
                       R.Supply("magpie", weight=1.5)],
                      clock=lambda: 1000.0)
p1.on_result("nim", False, kind=F.RATE_LIMITED)
p1.on_result("magpie", False, kind=F.AUTH)
p1.on_result("magpie", False, kind=F.AUTH)
p1.on_result("magpie", True)
st_path = tmp2 / "supply-pool.json"
check("save_state 原子落盘", SP.save_state(p1, st_path) and st_path.exists())
p2 = R.ConcurrentPool([R.Supply("nim", weight=1.0),
                       R.Supply("magpie", weight=1.5)],
                      clock=lambda: 2000.0)
n_loaded = SP.load_state(p2, st_path)
check("load_state 恢复权重/软停顿/统计（重启不归零）",
      n_loaded == 2
      and abs(p2.states["nim"].weight - p1.states["nim"].weight) < 1e-3
      and abs(p2.states["magpie"].weight - p1.states["magpie"].weight) < 1e-3
      and p2.states["nim"].rate_fails == 1
      and p2.states["magpie"].ok == 1
      and p2.states["nim"].soft_until > 2000.0,
      p2.snapshot())

print("\n[H] 会话当轮自动改派（NIM 忙/429 → 同轮换路完成）")
from agent_stack.agents import session as S  # noqa: E402
os.environ["AGENT_STACK_SUPPLY_POOL"] = "1"
os.environ["AGENT_STACK_SUPPLY_POOL_STATE"] = str(tmp2 / "sess-pool.json")
cfg2 = {
    "schema_version": 1, "default": "agent-a",
    "supply_pool": {"enabled": True, "stall_s": 30,
                    "include_discovered": False, "persist": False,
                    "concurrency": {"device_aware": False, "stagger_s": 0,
                                    "cli_max_inflight": 1}},
    "drivers": {
        "agent-a": {"type": "cli", "argv_template": ["echo", "AGENT-A", "{prompt}"]},
        "agent-b": {"type": "cli", "argv_template": ["echo", "AGENT-B", "{prompt}"]},
    },
}
DRIVERS._CACHE = cfg2
SP.clear_cache()
_p2 = SP.build_pool()
# 让第一路确定性地先选 agent-a（再由失败改派 agent-b）
_p2.supplies["agent-a"].weight = _p2.states["agent-a"].weight = 1000.0
_p2.supplies["agent-b"].weight = _p2.states["agent-b"].weight = 0.01
runs = []


def _fake_runner(argv, cwd, env, timeout=0, since=None, session_id=""):
    runs.append(list(argv))
    if any("AGENT-A" in str(a) for a in argv):
        return (2, "429 rate-limited: all accounts resting")
    return (0, "DONE from B")


S.set_runner(_fake_runner)
try:
    sres = S.run("executor", "做一件事", ROOT, timeout=120,
                 difficulty="normal", session=None)
finally:
    S.set_runner(None)
    DRIVERS._CACHE = None
    SP.clear_cache()
    os.environ.pop("AGENT_STACK_SUPPLY_POOL", None)
    os.environ.pop("AGENT_STACK_SUPPLY_POOL_STATE", None)
check("第一路 429 不再把失败交回上层：同轮改派另一路并成功",
      sres.ok and sres.out == "DONE from B" and len(sres.supply_tried) == 2
      and "agent-b" in sres.supply_tried, (sres.rc, sres.out,
                                           sres.supply_tried))
check("改派链与真实调用顺序一致（每路只打一次）",
      len(runs) == 2, len(runs))
check("结果带最终承接供应与尝试链", sres.supply == "agent-b",
      (sres.supply, sres.supply_tried))

print("\n[I] 单一决策矩阵与退避（纯函数）")
act = R.decide(F.classify("普通任务报错"))
check("UNKNOWN → ignore（不记到供应头上）", act.kind == R.IGNORE, act)
act = R.decide(F.classify("context_length_exceeded"))
check("上下文超长 → ignore（应压缩输入）", act.kind == R.IGNORE, act)
for text, kind in (("HTTP 402 insufficient_quota", F.QUOTA),
                   ("HTTP 401 invalid api key", F.AUTH),
                   ("HTTP 404 model not found", F.GONE)):
    ev = F.classify(text)
    check(f"{kind} → fallback",
          ev.kind == kind and R.decide(ev).kind == R.FALLBACK, ev)
check("垃圾回答 → fallback",
      R.decide(F.classify("<audio controls>", garbage=True)).kind
      == R.FALLBACK)
ev429 = F.classify("HTTP 429 rate limited, retry-after: 9")
act = R.decide(ev429, has_alternatives=True)
check("同池有健康候选 → rotate_target 且等待 0",
      act.kind == R.ROTATE_TARGET and act.wait_s == 0.0, act)
act = R.decide(ev429, has_alternatives=False)
check("无候选 → wait_retry 尊重 Retry-After",
      act.kind == R.WAIT_RETRY and act.wait_s == 9.0, act)
check("预算不够等待 → surface",
      R.decide(ev429, has_alternatives=False, budget_s=3.0).kind
      == R.SURFACE)
check("Magpie 在线瞬态 → surface（不叠加等待）",
      R.decide(ev429, mode=R.MODE_MAGPIE).kind == R.SURFACE)
check("Magpie 在线真下线 → fallback",
      R.decide(F.classify("HTTP 404 model not found"),
               mode=R.MODE_MAGPIE).kind == R.FALLBACK)
check("确定性指数退避 1→2→4→8",
      [R.backoff_s(i, base_s=1.0, cap_s=8.0, jitter=False)
       for i in range(4)] == [1.0, 2.0, 4.0, 8.0])
check("Retry-After 优先且封顶 60s",
      R.backoff_s(3, retry_after_s=9, cap_s=60, jitter=False) == 9.0
      and R.backoff_s(3, retry_after_s=9999, cap_s=60, jitter=False) == 60.0)

print("\n[J] 能力探活冷却（失败不来回摆动）")
from agent_stack.runtime import capability_host as CH  # noqa: E402
_phits = {"n": 0, "code": 200}


class _Probe(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        _phits["n"] += 1
        self.send_response(_phits["code"])
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        return


probe_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Probe)
threading.Thread(target=probe_srv.serve_forever, daemon=True).start()
purl = f"http://127.0.0.1:{probe_srv.server_address[1]}/v1/models"
pbinding = {"mode": "prefer_external", "external": "magpie",
            "builtin": "direct",
            "probe": {"kind": "http", "url": purl, "timeout_s": 1.0}}
pbindings = {"model.supply": pbinding}
CH.clear_cache()
_phits.update(n=0, code=503)
r = CH.resolve("model.supply", bindings=pbindings)
check("首次探活失败 → 立即如实降级",
      r["kind"] == "builtin" and r["fallback"], r)
n1 = _phits["n"]
r2 = CH.probe_binding("model.supply", pbinding, force=True)
check("冷却期内不反复打探活面；force 可穿透",
      _phits["n"] == n1 + 1 and r2["consecutive_fails"] == 2,
      (n1, _phits["n"], r2))
CH._CACHE.clear()
r3 = CH.probe_binding("model.supply", pbinding)
check("冷却期内 suppressed=True 且保留失败证据",
      r3.get("suppressed") is True and r3.get("status") == 503
      and _phits["n"] == n1 + 1, r3)
_phits.update(code=200)
CH.clear_cache()
r = CH.resolve("model.supply", bindings=pbindings)
check("恢复后回到外部（冷却可显式重置）",
      r["kind"] == "external" and r["provider"] == "magpie", r)

print("\n[K] Retry-After 透传与 API 端点池")
status, _data, err = TR.post_json(sbase + "/ok", {"ping": 1}, timeout=5,
                                  stall_s=2.0)
check("普通 JSON/SSE 入口契约不变", status == 200 and not err, (status, err))
# 构造一个带 Retry-After 的 429 响应（复用上方 SSE 服务外的独立小服务）
import http.server as _hs  # noqa: E402


class _Rate(_hs.BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        if self.path == "/primary":
            payload = json.dumps({"error": "rate limited"}).encode()
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("Retry-After", "3")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        payload = json.dumps({
            "model": body.get("model"),
            "choices": [{"message": {"content": "ok-from-backup"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 2},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):
        return


rate = _hs.ThreadingHTTPServer(("127.0.0.1", 0), _Rate)
threading.Thread(target=rate.serve_forever, daemon=True).start()
rbase = f"http://127.0.0.1:{rate.server_address[1]}"
primary, backup = rbase + "/primary", rbase + "/backup"
status, _data, err = TR.post_json(primary, {"ping": 1}, timeout=5)
check("HTTPError 的 Retry-After 转成 cool=3",
      status == 429 and "cool=3" in err, (status, err))
os.environ["AGENT_STACK_API_SUPPLY_JITTER"] = "0"
os.environ["AGENT_STACK_API_STREAM"] = "0"
agent = AA.ApiAgent("pool-endpoints", {
    "endpoint": primary, "fallback_endpoints": [backup],
    "model": "m-test", "tools": "none", "timeout_s": 30})
# 让第一轮确定先打 primary，再验证 429 后被降权并切到 backup
agent._supply_pool.supplies[primary].weight = 1000.0
agent._supply_pool.states[primary].weight = 1000.0
agent._supply_pool.supplies[backup].weight = 0.01
agent._supply_pool.states[backup].weight = 0.01
res = agent.run(RunRequest(role="executor", prompt="你好", cwd=ROOT,
                           model="m-test", timeout=30))
chain = (res.meta or {}).get("supply_chain") or []
check("主端点 429 → 池内另一端点首字节前接手成功",
      res.rc == 0 and res.out == "ok-from-backup"
      and chain and chain[-1].get("ok") is True, (res.rc, res.out, chain))
check("429 的端点被软降权（权重低于原值 1000）",
      any(c.get("status") == 429 and (c.get("weight_after") or 0) < 1000
          for c in chain), chain)
os.environ.pop("AGENT_STACK_API_SUPPLY_JITTER", None)
os.environ.pop("AGENT_STACK_API_STREAM", None)

print("\n[L] 自适应并发与供应商/设备节奏（不超发、吃满可用产能）")
clock = {"t": 1000.0}
lk = lambda: clock["t"]  # noqa: E731
pl = {"nvidia": R.ProviderLimit(max_inflight=4, initial_inflight=1,
                                increase_after=2, min_gap_s=0.0)}
cap_pool = R.ConcurrentPool(
    [R.Supply("nim", kind="api", provider="nvidia", max_inflight=4)],
    clock=lk, rng=__import__("random").Random(1), adaptive=True,
    provider_limits=pl, stagger_s=0)
a1 = cap_pool.reserve(key="s1")
check("初始并发 1：第一次占位成功", a1.supply is not None and a1.reserved, a1)
a2 = cap_pool.reserve(key="s2")
check("并发已满 → 饱和、不超发（reason=saturated）",
      a2.supply is None and a2.reason == "saturated", a2)
cap_pool.release("nim")
cap_pool.on_result("nim", True, kind="")
cap_pool.on_result("nim", True, kind="")
check("连续成功 2 次 → 自适应并发 +1（limit=2）",
      cap_pool.states["nim"].limit == 2, cap_pool.snapshot()["supplies"]["nim"])
a3 = cap_pool.reserve(key="s1")
a4 = cap_pool.reserve(key="s2")
a5 = cap_pool.reserve(key="s3")
check("并发 2 时可同时占两位、第三位拒绝",
      a3.supply is not None and a4.supply is not None and a5.supply is None,
      (a3, a4, a5))
cap_pool.release("nim")
cap_pool.release("nim")
clock["t"] += 1
cap_pool.on_result("nim", False, kind=F.RATE_LIMITED)
check("429 → 自适应并发减半（不低于 1）且软降权",
      cap_pool.states["nim"].limit == 1
      and cap_pool.states["nim"].weight < 1.0,
      cap_pool.snapshot()["supplies"]["nim"])
clock["t"] += 10
cap_pool.release("nim")

# 同一供应商多路共用并发上限
pl2 = {"nvidia": R.ProviderLimit(max_inflight=2, initial_inflight=2,
                                 min_gap_s=0.0)}
gp = R.ConcurrentPool([
    R.Supply("a-key", provider="nvidia", max_inflight=2),
    R.Supply("b-key", provider="nvidia", max_inflight=2)],
    clock=lk, rng=__import__("random").Random(2),
    provider_limits=pl2, stagger_s=0)
g1 = gp.reserve(key="x")
g2 = gp.reserve(key="y")
g3 = gp.reserve(key="z")
check("同供应商两路共用 max_inflight=2：第三位被供应商上限拒绝",
      g1.supply is not None and g2.supply is not None and g3.supply is None,
      (g1.supply.name if g1.supply else None,
       g2.supply.name if g2.supply else None, g3.reason))

# 启动节奏：min_gap_s / rpm / 全局 stagger
pl3 = {"nim": R.ProviderLimit(max_inflight=4, initial_inflight=2,
                              min_gap_s=5.0)}
pace = R.ConcurrentPool([R.Supply("nim", provider="nim", max_inflight=4)],
                        clock=lk, rng=__import__("random").Random(3),
                        provider_limits=pl3, stagger_s=0)
clock["t"] = 2000.0
p_ok = pace.reserve(key="p")
pace.release("nim")
clock["t"] = 2002.0
p_wait = pace.reserve(key="p")
check("同一供应商最小间隔 5s：2s 时返回 paced 与等待秒数",
      p_ok.supply is not None and p_wait.supply is None
      and p_wait.reason == "paced" and 2.5 <= p_wait.wait_s <= 3.5,
      p_wait)
clock["t"] = 2005.0
check("间隔满足后恢复放行", pace.reserve(key="p").supply is not None)
pace.release("nim")
pl4 = {"nim": R.ProviderLimit(max_inflight=4, initial_inflight=2,
                              rpm=2, min_gap_s=0.0)}
win = R.ConcurrentPool([R.Supply("nim", provider="nim", max_inflight=4)],
                       clock=lk, rng=__import__("random").Random(4),
                       provider_limits=pl4, stagger_s=0)
clock["t"] = 3000.0
w1 = win.reserve(key="a")
win.release("nim")
w2 = win.reserve(key="a")
win.release("nim")
w3 = win.reserve(key="a")
check("供应商 rpm=2：每分钟第三路被节奏拒绝并给出等待",
      w1.supply is not None and w2.supply is not None
      and w3.supply is None and w3.reason == "paced" and w3.wait_s > 50,
      w3)
st = R.ConcurrentPool([
    R.Supply("one", provider="p1"), R.Supply("two", provider="p2")],
    clock=lk, rng=__import__("random").Random(5), stagger_s=1.0,
    provider_limits={"p1": R.ProviderLimit(max_inflight=2,
                                           initial_inflight=1),
                     "p2": R.ProviderLimit(max_inflight=2,
                                           initial_inflight=1)})
clock["t"] = 4000.0
s1 = st.reserve(key="a", exclude={"two"})
st.release("one")
clock["t"] = 4000.3
s2 = st.reserve(key="b", exclude={"one"})
check("全局错峰 1s：紧邻启动被拒绝（不把多路同时打出去）",
      s1.supply is not None and s2.supply is None
      and s2.reason == "paced" and s2.wait_s > 0.5, s2)
clock["t"] = 4001.0
check("错峰时间到即放行另一路", st.reserve(key="b", exclude={"one"}).supply
      is not None)

# 设备上限
dev = R.ConcurrentPool([
    R.Supply("d1", provider="p1", max_inflight=2),
    R.Supply("d2", provider="p2", max_inflight=2)],
    clock=lk, rng=__import__("random").Random(6), stagger_s=0,
    provider_limits={"p1": R.ProviderLimit(max_inflight=2, initial_inflight=2),
                     "p2": R.ProviderLimit(max_inflight=2, initial_inflight=2)},
    device_limit=lambda: 1)
clock["t"] = 5000.0
d1 = dev.reserve(key="a")
d2 = dev.reserve(key="b")
check("设备只允许 1 路时第二路返回 device_busy",
      d1.supply is not None and d2.supply is None
      and d2.reason == "device_busy", d2)
dev.release(d1.supply.name)
check("释放后恢复设备余量", dev.reserve(key="b").supply is not None)

# 批量规划受供应商/设备余量约束
many_pool = R.ConcurrentPool([
    R.Supply("m1", provider="p1", max_inflight=1),
    R.Supply("m2", provider="p2", max_inflight=1),
    R.Supply("m3", provider="p3", max_inflight=1)],
    clock=lk, rng=__import__("random").Random(7), stagger_s=0,
    provider_limits={p: R.ProviderLimit(max_inflight=1, initial_inflight=1)
                     for p in ("p1", "p2", "p3")})
check("波次规划受设备余量约束（device_cap=2 → 最多 2 路）",
      len(many_pool.allocate_many(3, device_cap=2)) == 2)
check("波次规划默认按各路并发余量给满（3 路）",
      len(many_pool.allocate_many(3)) == 3)

# supply_pool 配置：供应商分组/限额/rateplan 节奏先验/设备开关
cfg3 = {
    "schema_version": 1, "default": "m1",
    "supply_pool": {
        "enabled": True, "persist": False, "include_discovered": False,
        "concurrency": {
            "device_aware": False, "stagger_s": 0.0,
            "cli_max_inflight": 2, "cli_min_gap_s": 1.0,
            "provider_limits": {
                "nvidia": {"max_inflight": 3, "rpm": 30},
                "minimax": {"max_inflight": 1, "min_gap_s": 4.0},
            },
        },
    },
    "drivers": {
        "m1": {"type": "cli", "supply_provider": "minimax",
               "argv_template": ["echo", "M1", "{prompt}"]},
        "m2": {"type": "cli", "supply_provider": "minimax",
               "argv_template": ["echo", "M2", "{prompt}"]},
        "api-nim": {"type": "api",
                    "endpoint": "http://127.0.0.1:1/v1/chat/completions",
                    "supply_provider": "nvidia", "model": "m"},
    },
}
DRIVERS._CACHE = cfg3
SP.clear_cache()
cp = SP.build_pool(cfg=cfg3, include_magpie=False)
snap3 = cp.snapshot()
check("供应按 supply_provider 分组（m1/m2 同属 minimax）",
      cp.supplies["m1"].provider == "minimax"
      and cp.supplies["m2"].provider == "minimax"
      and cp.supplies["api-nim"].provider == "nvidia",
      {k: v.provider for k, v in cp.supplies.items()})
check("显式 provider_limits 生效（minimax 并发 1/间隔 4s）",
      snap3["providers"]["minimax"]["max_inflight"] == 1
      and snap3["providers"]["minimax"]["min_gap_s"] == 4.0,
      snap3["providers"]["minimax"])
check("nvidia rpm=30：并发 3、节奏取 60/30=2s 与 rateplan 先验更保守值",
      snap3["providers"]["nvidia"]["max_inflight"] == 3
      and snap3["providers"]["nvidia"]["rpm"] == 30
      and snap3["providers"]["nvidia"]["min_gap_s"] >= 2.0,
      snap3["providers"]["nvidia"])
check("设备开关关闭时 device_limit 为 None",
      snap3["device_limit"] is None and cp.device_limit is None)
first_pick = cp.reserve(key="minimax-user", exclude={"api-nim"})
second_pick = cp.reserve(key="minimax-user2", exclude={"api-nim"})
check("minimax 组并发 1：两路同组时第二路被并发上限拒绝",
      first_pick.supply is not None and second_pick.supply is None
      and second_pick.reason in ("saturated", "paced"), second_pick)
if first_pick.supply:
    cp.release(first_pick.supply.name)
DRIVERS._CACHE = None
SP.clear_cache()

# 池满时会话暂缓（不占槽、不起进程）
os.environ["AGENT_STACK_SUPPLY_POOL"] = "1"
os.environ["AGENT_STACK_SUPPLY_POOL_STATE"] = str(tmp2 / "defer-pool.json")
cfg4 = {
    "schema_version": 1, "default": "solo",
    "supply_pool": {
        "enabled": True, "persist": False, "include_discovered": False,
        "concurrency": {"device_aware": False, "stagger_s": 0,
                        "cli_max_inflight": 1},
    },
    "drivers": {
        "solo": {"type": "cli", "argv_template": ["echo", "SOLO", "{prompt}"]},
    },
}
DRIVERS._CACHE = cfg4
SP.clear_cache()
held_alloc = SP.reserve(role="other", session="occupier")
runs_defer = []


def _defer_runner(argv, cwd, env, timeout=0, since=None, session_id=""):
    runs_defer.append(list(argv))
    return (0, "DONE")


S.set_runner(_defer_runner)
try:
    sres_defer = S.run("executor", "做一件事", ROOT, timeout=60,
                       difficulty="normal", session=None)
    check("池的唯一并发位被占 → 会话直接暂缓（deferred，不起进程）",
          sres_defer.deferred and sres_defer.rc == 75 and not runs_defer,
          (sres_defer.rc, sres_defer.deferred, runs_defer))
finally:
    if held_alloc.supply is not None:
        SP.release(held_alloc.supply.name)
    # 给足错峰/间隔时间（可注入时钟不方便，cli_min_gap 默认 1s → 直接调小配置）
    cfg4["supply_pool"]["concurrency"]["cli_min_gap_s"] = 0.0
    DRIVERS._CACHE = cfg4
    SP.clear_cache()
    try:
        sres_ok = S.run("executor", "做一件事", ROOT, timeout=60,
                        difficulty="normal", session=None)
    finally:
        S.set_runner(None)
        DRIVERS._CACHE = None
        SP.clear_cache()
        os.environ.pop("AGENT_STACK_SUPPLY_POOL", None)
        os.environ.pop("AGENT_STACK_SUPPLY_POOL_STATE", None)
check("占位释放后同会话正常启动并完成", sres_ok.ok and len(runs_defer) == 1,
      (sres_ok.rc, len(runs_defer)))

print("\n[M] 硬规则当参考、真实状态当事实（先验 → 事实调制 → 持久化）")
from agent_stack.gateways.model import prior as PRIOR  # noqa: E402

ref_nim = PRIOR.get("nvidia")
check("硬规则参考：rateplan nvidia 40 RPM → 间隔 1.5s，来源可追溯",
      ref_nim.rpm == 40 and abs(ref_nim.spacing_s - 1.5) < 1e-6
      and ref_nim.origin == "rateplan" and ref_nim.source,
      ref_nim.as_dict())
ref_groq = PRIOR.get("groq")
check("硬规则参考：groq 30 RPM / 1000 RPD / scope=model",
      ref_groq.rpm == 30 and ref_groq.rpd == 1000
      and ref_groq.scope == "model"
      and abs(ref_groq.effective_spacing_s - 2.0) < 1e-6,
      ref_groq.as_dict())
ref_none = PRIOR.get("no-such-platform")
check("没有硬规则的平台：返回空参考（由类型默认与自适应兜底）",
      ref_none.rpm == 0 and ref_none.effective_spacing_s == 0.0,
      ref_none.as_dict())

# 临时规则/事实文件：逐模型表兜底 + 真实学到的节奏覆盖参考
rules_dir = Path(tempfile.mkdtemp(prefix="prior-rules-"))
(rules_dir / "rateplan.json").write_text(json.dumps({
    "providers": {"acme": {"rpm": None, "notes": "仅占位"}}}),
    encoding="utf-8")
(rules_dir / "model-limits.json").write_text(json.dumps({
    "models": {"acme::m-fact": {"rpm": 12, "rpd": 100,
                               "source": "freeapi.db", "scope": "model"}}}),
    encoding="utf-8")
(rules_dir / "model-supply.json").write_text(json.dumps({
    "models": {"m-fact": {"spacing_s": 4.5}},
    "providers": {"acme": {"burst60_peak": 9, "ok_rate": 0.8}}}),
    encoding="utf-8")
os.environ["AGENT_STACK_RATEPLAN_FILE"] = str(rules_dir / "rateplan.json")
os.environ["AGENT_STACK_MODEL_LIMITS_FILE"] = str(rules_dir / "model-limits.json")
os.environ["AGENT_STACK_SUPPLY_FILE"] = str(rules_dir / "model-supply.json")
PRIOR.clear_cache()

ref_acme = PRIOR.get("acme", ["m-fact"])
check("rateplan 缺 rpm 时用 model-limits 逐模型表兜底（12 RPM → 5s）",
      ref_acme.rpm == 12 and abs(ref_acme.spacing_s - 5.0) < 1e-6
      and ref_acme.origin == "model-limits"
      and ref_acme.rpd == 100,
      ref_acme.as_dict())
check("真实 429 学到的节奏是事实：覆盖硬规则折算的参考间隔（4.5s < 5s）",
      abs(ref_acme.learned_spacing_s - 4.5) < 1e-6
      and abs(ref_acme.effective_spacing_s - 4.5) < 1e-6
      and ref_acme.observed_burst60 == 9,
      ref_acme.as_dict())
ref_acme_bare = PRIOR.get("acme")
check("没有模型名可对应时不乱套学到的节奏，退回硬规则参考（5s）",
      ref_acme_bare.learned_spacing_s == 0.0
      and abs(ref_acme_bare.effective_spacing_s - 5.0) < 1e-6,
      ref_acme_bare.as_dict())

# 供应池接线：参考先验进入 ProviderLimit；显式配置仍优先
def _pool_cfg_for(provider, model):
    return {
        "schema_version": 1, "default": "s1",
        "supply_pool": {
            "enabled": True, "persist": False, "include_discovered": False,
            "concurrency": {"device_aware": False, "stagger_s": 0.0},
        },
        "drivers": {
            "s1": {"type": "api", "supply_provider": provider, "model": model,
                   "endpoint": "http://127.0.0.1:1/v1/chat/completions"},
        },
    }


cfg5a = _pool_cfg_for("acme", "m-fact")
DRIVERS._CACHE = cfg5a
SP.clear_cache()
pl_a = SP.build_pool(cfg=cfg5a, include_magpie=False).provider_limits["acme"]
check("学到的真实节奏覆盖参考间隔：acme 间隔 4.5s / source=learned",
      abs(pl_a.min_gap_s - 4.5) < 1e-6 and pl_a.source == "learned"
      and abs(pl_a.prior_spacing_s - 5.0) < 1e-6
      and abs(pl_a.learned_spacing_s - 4.5) < 1e-6,
      pl_a)
DRIVERS._CACHE = None
SP.clear_cache()
for k in ("AGENT_STACK_RATEPLAN_FILE", "AGENT_STACK_MODEL_LIMITS_FILE",
          "AGENT_STACK_SUPPLY_FILE"):
    os.environ.pop(k, None)
PRIOR.clear_cache()
cfg5b = _pool_cfg_for("groq", "m1")
DRIVERS._CACHE = cfg5b
SP.clear_cache()
pl_g = SP.build_pool(cfg=cfg5b, include_magpie=False).provider_limits["groq"]
check("groq 硬规则成为节奏起点：rpm=30 / 间隔 2s / source=rateplan",
      pl_g.rpm == 30 and abs(pl_g.min_gap_s - 2.0) < 1e-6
      and pl_g.source == "rateplan" and pl_g.prior_rpm == 30
      and abs(pl_g.prior_spacing_s - 2.0) < 1e-6,
      pl_g)
DRIVERS._CACHE = None
SP.clear_cache()

# 运行期事实调制：干净成功放宽参考，429 收紧（双向）
clock = {"t": 6000.0}
lk = lambda: clock["t"]  # noqa: E731
pl_ref = {"nim": R.ProviderLimit(rpm=30, min_gap_s=2.0, source="rateplan",
                                 prior_rpm=40, prior_spacing_s=2.0)}
fp = R.ConcurrentPool([R.Supply("nim", provider="nim", max_inflight=2)],
                      clock=lk, rng=__import__("random").Random(8),
                      provider_limits=pl_ref, stagger_s=0, relax_after=2)
clock["t"] = 6000.0
a = fp.reserve(key="k")
fp.release("nim")
clock["t"] = 6000.5
blocked = fp.reserve(key="k")
check("参考节奏生效：间隔 2s 内再启动被 paced 并给等待秒数",
      a.supply is not None and blocked.supply is None
      and blocked.reason == "paced" and 1.2 <= blocked.wait_s <= 1.8,
      blocked)
for _ in range(2):
    fp.on_result("nim", True)
snap_r = fp.snapshot()["providers"]["nim"]
check("连续干净成功 2 次 → 事实放宽（tight=0.8、间隔 1.6s、有效 RPM 上升）",
      abs(snap_r["tight"] - 0.8) < 1e-6
      and abs(snap_r["eff_min_gap_s"] - 1.6) < 1e-6
      and snap_r["eff_rpm"] > 30,
      snap_r)
for _ in range(30):
    fp.on_result("nim", True)
snap_floor = fp.snapshot()["providers"]["nim"]
check("放宽有下限：tight 停在 0.25（间隔 0.5s、RPM 最多 ×4=120）",
      abs(snap_floor["tight"] - 0.25) < 1e-6
      and abs(snap_floor["eff_min_gap_s"] - 0.5) < 1e-6
      and snap_floor["eff_rpm"] == 120,
      snap_floor)
gap_before = snap_floor["eff_min_gap_s"]
rpm_before = snap_floor["eff_rpm"]
clock["t"] += 1
fp.on_result("nim", False, kind=F.RATE_LIMITED)
snap_429 = fp.snapshot()["providers"]["nim"]
check("真实 429 是事实：立刻收紧参考节奏（间隔变长、RPM 变低、记 429 次数）",
      snap_429["eff_min_gap_s"] > gap_before
      and snap_429["eff_rpm"] < rpm_before
      and snap_429["rate_429"] == 1
      and abs(snap_429["tight"] - 0.375) < 1e-6,
      snap_429)
check("收紧同样有上限（连续 429 不无限膨胀）",
      abs(fp._pace_effective("nim")[2] - 0.375) < 1e-6, snap_429)
for _ in range(10):
    fp.on_result("nim", False, kind=F.RATE_LIMITED)
check("事实收紧封顶 PACE_TIGHT_CEIL=4.0",
      abs(fp.snapshot()["providers"]["nim"]["tight"] - 4.0) < 1e-6,
      fp.snapshot()["providers"]["nim"])

# 显式配置不被事实放宽，但可按事实收紧
pl_exp = {"nim": R.ProviderLimit(rpm=30, min_gap_s=2.0, source="explicit")}
ep = R.ConcurrentPool([R.Supply("nim", provider="nim", max_inflight=2)],
                      clock=lk, rng=__import__("random").Random(9),
                      provider_limits=pl_exp, stagger_s=0, relax_after=2)
for _ in range(20):
    ep.on_result("nim", True)
snap_e = ep.snapshot()["providers"]["nim"]
check("显式配置是明确意图：事实只放宽到 1.0（间隔 2s、RPM 30 不变）",
      abs(snap_e["tight"] - 1.0) < 1e-6
      and abs(snap_e["eff_min_gap_s"] - 2.0) < 1e-6
      and snap_e["eff_rpm"] == 30,
      snap_e)
ep.on_result("nim", False, kind=F.RATE_LIMITED)
snap_e2 = ep.snapshot()["providers"]["nim"]
check("显式配置遇真实 429 仍按事实收紧（间隔 3s、RPM 20）",
      abs(snap_e2["tight"] - 1.5) < 1e-6
      and abs(snap_e2["eff_min_gap_s"] - 3.0) < 1e-6
      and snap_e2["eff_rpm"] == 20,
      snap_e2)

# 事实持久化：重启不把学到的收紧/放宽丢掉
doc = fp.export_state()
check("导出版本升级并带供应商事实", doc.get("version") == 2
      and "nim" in (doc.get("providers") or {}), doc.get("providers"))
fp2 = R.ConcurrentPool([R.Supply("nim", provider="nim", max_inflight=2)],
                       clock=lk, rng=__import__("random").Random(8),
                       provider_limits=pl_ref, stagger_s=0)
n_imp = fp2.import_state(doc)
snap_i = fp2.snapshot()["providers"]["nim"]
check("import_state 恢复供应商节奏事实（tight/429/成功计数）",
      n_imp == 1 and abs(snap_i["tight"] - 4.0) < 1e-6
      and snap_i["rate_429"] == snap_429["rate_429"] + 10,
      (n_imp, snap_i))

print("\n[J] F4 单一策略：等待时长与预算判定都归 decide()（调用方只执行）")
# 会话层（env 覆盖 / Retry-After / 默认 15s）只能把期望等待作为
# retry_wait_s 传进来，由 decide 统一判预算——避免「两处各算一份 429 等待」。
act = R.decide(ev429, retry_wait_s=15.0)
check("retry_wait_s 覆盖退避并原样成为 wait_s",
      act.kind == R.WAIT_RETRY and act.wait_s == 15.0, act)
check("retry_wait_s 同样受预算判定（budget < wait → surface）",
      R.decide(ev429, retry_wait_s=15.0, budget_s=10.0).kind == R.SURFACE)
act = R.decide(ev429, retry_wait_s=0.0, attempt=1)
check("retry_wait_s=0（测试/立即重试）→ wait_retry 且等待 0",
      act.kind == R.WAIT_RETRY and act.wait_s == 0.0, act)
ev429b = F.classify("HTTP 429 too many requests")
check("无 Retry-After 的 429 是 RATE_LIMITED 且 retry_after_s=0",
      ev429b.kind == F.RATE_LIMITED and float(ev429b.retry_after_s or 0) == 0,
      ev429b)
for attempt, expect in ((0, 1.5), (1, 3.0), (2, 6.0), (3, 8.0)):
    got = R.decide(ev429b, attempt=attempt, wait_base_s=1.5, wait_cap_s=8.0,
                   jitter=False)
    check(f"API 短退避口径 attempt={attempt} → {expect}s",
          got.kind == R.WAIT_RETRY and got.wait_s == expect, got)
got = R.decide(ev429b, attempt=0, wait_base_s=1.5, wait_cap_s=8.0)
check("默认抖动退避仍在 [0, base] 内", 0.0 <= got.wait_s <= 1.5, got)

print("\n[K] 审查修复：persist:false 不写盘 + _fast_429 认 AGENT_STACK_SUPPLY_POOL")
os.environ["AGENT_STACK_SUPPLY_POOL"] = "1"
os.environ["AGENT_STACK_SUPPLY_POOL_STATE"] = str(tmp2 / "persist-off.json")
DRIVERS._CACHE = cfg2
SP.clear_cache()
_p3 = SP.build_pool()
_saved = []
_orig_save = SP.save_state
SP.save_state = lambda *a, **k: _saved.append(1)
try:
    SP._LAST_SAVE = 0.0
    _rec = SP.report("agent-a", True)
finally:
    SP.save_state = _orig_save
check("persist:false 时 report() 不落盘（审查 A1：不读也不写）",
      bool(_rec) and not _saved and not (tmp2 / "persist-off.json").exists(),
      (bool(_rec), _saved))
from agent_stack.gateways.model import policy as POL  # noqa: E402
os.environ.pop("AGENT_STACK_FAST_429", None)
os.environ["AGENT_STACK_SUPPLY_POOL"] = "1"
_f1 = POL._fast_429()
os.environ["AGENT_STACK_SUPPLY_POOL"] = "0"
_f0 = POL._fast_429()
os.environ["AGENT_STACK_SUPPLY_POOL"] = "1"
check("_fast_429 认 AGENT_STACK_SUPPLY_POOL：=1 快冷却、=0 不启用（审查 A2）",
      _f1 is True and _f0 is False, (_f1, _f0))

print("\n" + "=" * 50)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
