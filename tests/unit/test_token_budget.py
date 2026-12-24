#!/usr/bin/env python3
"""token 预算全链 + 重试/守卫一致性。

钉住推理模型口径（reasoning 计入 max_tokens）下的一致性：
  · 预算数值只在 core.token_budget 一处，各角色引用同一档
    （discuss 不许降档覆盖 judge、planner 与 quad 规划同档）；
  · 空内容 EMPTY 与截断 TRUNCATED 可区分，半截正文不放行；
  · 空/截断先对同一模型有界升档重试，升无可升才换候选，
    且截断不给模型设冷却（预算问题不是模型故障）；
  · max_tokens 超小模型上限（HTTP 400）有界降档重试；
  · complete_json 格式重试带完整 prompt（不截尾巴判半份材料），
    未闭合 JSON 升档；
  · api_agent / http openai 驱动空串/None/截断不伪装 rc=0，
    瞬态失败有界重试，总时长不超预算。
"""
from __future__ import annotations

import inspect
import json
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.core import token_budget as TB  # noqa: E402


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{name} {detail}".strip() or name)


# ── [A] 预算常量单一事实源 + 各角色同档 ─────────────────────
check("规划档 16384", TB.PLAN_TOKENS == 16384)
check("裁判档 8192", TB.JUDGE_TOKENS == 8192)
check("升档至少到 JSON 档", TB.escalate(360) == TB.JSON_TOKENS)
check("升档翻倍", TB.escalate(8192) == 16384)
check("升档封顶", TB.escalate(TB.ESCALATION_CAP) == TB.ESCALATION_CAP)
check("降档减半", TB.shrink(16384) == 8192)
check("降档地板", TB.shrink(TB.SHRINK_FLOOR) == TB.SHRINK_FLOOR)
check("400 token 上限识别",
      TB.is_token_limit_error("HTTP 400: max_tokens too large"))
check("普通 400 不误判", not TB.is_token_limit_error("HTTP 400: bad model"))
check("429 不误判降档",
      not TB.is_token_limit_error("HTTP 429: max_tokens rate"))

from agent_stack.flow import quad_decomposition as QD  # noqa: E402
from agent_stack.agents import planner as PL  # noqa: E402
from agent_stack.ops import checker as CK  # noqa: E402

check("quad 规划/树同档", QD.PLAN_MAX_TOKENS == QD.TREE_MAX_TOKENS
      == TB.PLAN_TOKENS)
check("planner 与 quad 规划同档（旧 7200 已退役）",
      PL.PLAN_MAX_TOKENS == TB.PLAN_TOKENS)
check("judge 默认裁判档",
      inspect.signature(CK.judge).parameters["max_tokens"].default
      == TB.JUDGE_TOKENS)
check("discuss 不降档覆盖 judge（旧 1200 已退役）",
      inspect.signature(CK.discuss).parameters["max_tokens"].default
      == TB.JUDGE_TOKENS)

from agent_stack.gateways import model as M  # noqa: E402
from agent_stack.gateways.model import gateway as GW  # noqa: E402

check("complete_json 默认 JSON 档",
      inspect.signature(M.complete_json).parameters["max_tokens"].default
      == TB.JSON_TOKENS)
check("review 默认 JSON 档",
      inspect.signature(M.review).parameters["max_tokens"].default
      == TB.JSON_TOKENS)
check("complete 默认文本档",
      inspect.signature(M.complete).parameters["max_tokens"].default
      == TB.TEXT_TOKENS)
check("_is_down: TRUNCATED 换候选", M._is_down(GW.TRUNCATED_MARK + " x"))
check("_is_down: EMPTY 换候选", M._is_down(GW.EMPTY_MARK + " x"))

# ── [B] gateway: EMPTY / TRUNCATED 区分，半截不放行 ─────────
from agent_stack.gateways.model import usage as U  # noqa: E402
from agent_stack.ports import JsonState  # noqa: E402

_real_store, _real_cache = U.STORE, U._CACHE
U.STORE = JsonState(Path(tempfile.mkdtemp(prefix="ledger-")))
U._CACHE = None


class _Resp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


_real_urllib = GW.urllib


def _patch(payload):
    GW.urllib = types.SimpleNamespace(
        request=types.SimpleNamespace(
            Request=_real_urllib.request.Request,
            urlopen=lambda req, timeout=None: _Resp(payload)),
        error=_real_urllib.error)


try:
    cli = GW._Client("http://127.0.0.1:1/v1", "k")
    _patch({"choices": [{"message": {"content": '{"verdict": "pass"'},
                         "finish_reason": "length"}]})
    out = cli.post("m", [], 8192, 5, 0.2)
    check("截断半截 JSON 不放行", out.startswith(GW.TRUNCATED_MARK), out)
    _patch({"choices": [{"message": {"content": None,
                                     "reasoning_content": "想了很多"},
                         "finish_reason": "length"}]})
    out = cli.post("m", [], 700, 5, 0.2)
    check("reasoning 烧完判截断而非空", out.startswith(GW.TRUNCATED_MARK), out)
    _patch({"choices": [{"message": {"content": ""},
                         "finish_reason": "stop"}]})
    out = cli.post("m", [], 700, 5, 0.2)
    check("空正文判 EMPTY", out.startswith(GW.EMPTY_MARK), out)
    _patch({"choices": [{"message": {"content": [
        {"type": "text", "text": "正文"}]}, "finish_reason": "stop"}]})
    check("分片 content 拼 text", cli.post("m", [], 700, 5, 0.2) == "正文")
    _patch({"choices": [{"message": {"content": ""},
                         "finish_reason": "length"}]})
    check("探活 allow_empty 放行截断空回复",
          cli.post("m", [], TB.PROBE_TOKENS, 5, 0.2, True) == "")
finally:
    GW.urllib = _real_urllib
    U.STORE, U._CACHE = _real_store, _real_cache

# ── [C] complete_json: 升档/降档/完整 prompt/截断不冷却 ─────
_calls: list[dict] = []
_fails: list[tuple] = []
_script: list[str] = []


class _FakeGateway:
    def chat(self, model, prompt, system="", max_tokens=0, timeout=0,
             agent="", kind="chat", probe=False, provider=""):
        _calls.append({"model": model, "prompt": prompt,
                       "max_tokens": max_tokens})
        return _script.pop(0)


_real_gw, _real_cands = M._gw.gateway, M._candidates
_real_fail, _real_ok = M.policy.fail, M.policy.ok
_real_cooling = M.policy.cooling_left
M._gw.gateway = lambda: _FakeGateway()
M._candidates = lambda *a, **k: [("model-a", "p1"), ("model-b", "p2")]
M.policy.fail = lambda m, p, r: _fails.append((m, p, r))
M.policy.ok = lambda m, p: None
M.policy.cooling_left = lambda m, p: 0
try:
    # 空 → 同模型升档成功，不换候选、不冷却
    _calls.clear(); _fails.clear()
    _script[:] = [GW.EMPTY_MARK + " 空", '{"verdict": "pass"}']
    d = M.complete_json("材料", max_tokens=700, agent="t")
    check("EMPTY 升档后成功", d.get("verdict") == "pass", str(d))
    check("EMPTY 升档同模型且预算升到 JSON 档",
          [c["model"] for c in _calls] == ["model-a", "model-a"]
          and _calls[1]["max_tokens"] == TB.JSON_TOKENS, str(_calls))
    check("EMPTY 升档成功不冷却", _fails == [], str(_fails))

    # 截断升无可升 → 换候选，但不给截断的模型设冷却
    _calls.clear(); _fails.clear()
    _script[:] = [GW.TRUNCATED_MARK + " 截断", '{"verdict": "pass"}']
    d = M.complete_json("材料", max_tokens=TB.ESCALATION_CAP, agent="t")
    check("TRUNCATED 换候选成功", d.get("auditor_model") == "model-b", str(d))
    check("TRUNCATED 不设冷却", _fails == [], str(_fails))

    # max_tokens 超上限 400 → 降档重试成功
    _calls.clear(); _fails.clear()
    _script[:] = ["__ERROR__ HTTP 400: max_tokens exceeds the maximum",
                  '{"verdict": "pass"}']
    d = M.complete_json("材料", max_tokens=16384, agent="t")
    check("400 超限降档成功", d.get("verdict") == "pass"
          and _calls[1]["max_tokens"] == 8192, str(_calls))

    # 未闭合 JSON（无 finish_reason 的截断）→ 完整 prompt + 升档重试
    _calls.clear(); _fails.clear()
    long_prompt = "材料头" + "x" * 6000 + "材料尾"
    _script[:] = ['{"verdict": "pass", "reasons": ["没写完',
                  '{"verdict": "pass"}']
    d = M.complete_json(long_prompt, max_tokens=2000, agent="t")
    check("未闭合 JSON 升档重试成功", d.get("verdict") == "pass", str(d))
    check("格式重试带完整 prompt 不截尾巴",
          long_prompt in _calls[1]["prompt"], _calls[1]["prompt"][:80])
    check("未闭合 JSON 重试升档",
          _calls[1]["max_tokens"] == TB.JSON_TOKENS, str(_calls))
finally:
    M._gw.gateway, M._candidates = _real_gw, _real_cands
    M.policy.fail, M.policy.ok = _real_fail, _real_ok
    M.policy.cooling_left = _real_cooling

# ── [D] 驱动层: 空/截断不伪装，瞬态有界重试 ─────────────────
from agent_stack.agents.drivers import api_agent as AA  # noqa: E402
from agent_stack.agents.drivers import http as HD  # noqa: E402
from agent_stack.agents.drivers.base import RunRequest  # noqa: E402
from agent_stack.agents.drivers.transport import openai_content  # noqa: E402

check("openai_content: None 不是正文",
      openai_content({"choices": [{"message": {"content": None}}]})[1]
      .startswith("EMPTY:"))
check("openai_content: 空串不是成功",
      openai_content({"choices": [{"message": {"content": "  "}}]})[1]
      .startswith("EMPTY:"))
check("openai_content: 截断半截不放行",
      openai_content({"choices": [{"message": {"content": "半截"},
                                   "finish_reason": "length"}]})[1]
      .startswith("TRUNCATED:"))

# api_agent: 空 → 升档重试成功；请求体带升档后的 max_tokens
_bodies: list[dict] = []
_responses: list[tuple] = []
_real_post = AA.post_json
AA.post_json = lambda ep, body, headers=None, timeout=0: (
    _bodies.append(body), _responses.pop(0))[1]
_real_sleep = AA.time.sleep
AA.time.sleep = lambda s: None
try:
    agent = AA.ApiAgent("api", {"endpoint": "http://x/v1", "model": "m",
                                "max_tokens": 700})
    _responses[:] = [
        (200, {"choices": [{"message": {"content": ""},
                            "finish_reason": "stop"}]}, ""),
        (200, {"choices": [{"message": {"content": "完成\nDONE"},
                            "finish_reason": "stop"}]}, "")]
    r = agent.run(RunRequest(role="executor", prompt="干活", cwd="."))
    check("api_agent 空 content 升档重试成功", r.rc == 0, r.error)
    check("api_agent 升档预算进请求体",
          _bodies[0]["max_tokens"] == 700
          and _bodies[1]["max_tokens"] == TB.JSON_TOKENS, str(_bodies))

    # 瞬态 503 有界重试；一直 503 至多 3 次后如实失败
    _bodies.clear()
    _responses[:] = [(503, None, "HTTP 503: busy")] * 5
    r = agent.run(RunRequest(role="executor", prompt="干活", cwd="."))
    check("api_agent 瞬态重试有界且失败不伪装",
          r.rc == 1 and len(_bodies) == 3, f"rc={r.rc} calls={len(_bodies)}")

    # 默认预算统一档（未配置不再吃供应商默认）
    check("api_agent 默认预算统一档",
          AA.ApiAgent("api", {"endpoint": "http://x"}).max_tokens
          == TB.API_AGENT_TOKENS)
finally:
    AA.post_json = _real_post
    AA.time.sleep = _real_sleep

# http openai: content=None 不再 str() 成 "None" 成功；截断升档重试
_hbodies: list[dict] = []
_hresponses: list[tuple] = []
_real_hpost = HD.post_json
HD.post_json = lambda ep, body, headers=None, timeout=0: (
    _hbodies.append(body), _hresponses.pop(0))[1]
_real_hsleep = HD.time.sleep
HD.time.sleep = lambda s: None
try:
    drv = HD.HttpDriver("oai", {"endpoint": "http://x/v1", "mode": "openai",
                                "model": "m", "max_tokens": 700})
    _hresponses[:] = [
        (200, {"choices": [{"message": {"content": None},
                            "finish_reason": "length"}]}, ""),
        (200, {"choices": [{"message": {"content": "答复"},
                            "finish_reason": "stop"}]}, "")]
    r = drv.run(RunRequest(role="executor", prompt="干活", cwd="."))
    check("http openai 截断升档重试成功", r.rc == 0 and r.out == "答复",
          f"rc={r.rc} out={r.out!r} err={r.error}")
    check("http openai 请求体带 max_tokens 且升档",
          _hbodies[0]["max_tokens"] == 700
          and _hbodies[1]["max_tokens"] == TB.JSON_TOKENS, str(_hbodies))
    _hresponses[:] = [(200, {"choices": [{"message": {"content": None}}]},
                       "")] * 3
    r = drv.run(RunRequest(role="executor", prompt="干活", cwd="."))
    check("http openai 一直空如实失败不伪装",
          r.rc == 1 and r.error.startswith("EMPTY:"), f"rc={r.rc} {r.error}")
finally:
    HD.post_json = _real_hpost
    HD.time.sleep = _real_hsleep

print("test_token_budget: all checks passed")
