#!/usr/bin/env python3
"""模型供应商注册表的不变量（B1–B9）。不联网、不花 token。

为什么要专门测：加第二家供应商最容易出的错不是"请求发错地方"（那会立刻报错），
而是**家族判定变了**——如果 AMD 的 `Qwen3.8-27B` 和网关的 `qwen/qwen3.8-27b`
被当成两家，盲审就会用同一个底座模型给自己打分，self-preference bias
静默回来，而且不会有任何测试变红。
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
from pathlib import Path

HOME = Path.home()
STACK = HOME / "agent-stack"
# **代码**必须从本文件所在的仓库导入（worktree 也适用），否则
# `wt-run.sh opt/xxx python3 tests/test-providers.py` 实际测的是主工作树
# 的 `~/agent-stack/src` —— 分支上改了什么完全测不到，四个 agent 并行时
# 等于都在自测 main。原来这里写的是 `STACK / "src"`，实测踩到：
# 分支里给 `_Client.post` 加了参数，测试仍按旧签名报 TypeError。
#
# **配置**仍然走 `~/agent-stack`（config 默认），因为 `config/stack.env`
# 不进 git，worktree 里没有密钥，B7/B11 会假失败。
CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE / "src"))

from _fixtures import offline_model_config
offline_model_config()
from agent_stack import config  # noqa: E402
from agent_stack.llm import gateway as GW  # noqa: E402
from agent_stack.llm import providers as P  # noqa: E402

# **注册表读本分支的 providers.json**。`config.CONFIG` 指向部署仓库
# ~/agent-stack，分支上新加的供应商（g4f/magpie）在那边还不存在——
# 不指过来的话，本文件里关于它们的断言全都在测一个不存在的东西。
# 只改注册表路径，不动 config：密钥仍然从部署仓库的 stack.env 读
# （stack.env 不进 git，worktree 里没有）。
P._registry_path = lambda: config.CONFIG / "providers.json"
P._cache = None

PASS = FAIL = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        FAILED.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


print("\n[B1] 注册表本身")
reg = P.load()
provs = reg.get("providers") or {}
check("至少两家供应商", len(provs) >= 2, str(list(provs)))
check("有默认兜底供应商", bool(reg.get("default")), str(reg.get("default")))

print("\n[B2] 密钥不出现在注册表里")
raw = (CODE / "config" / "providers.json").read_text(encoding="utf-8")
# 只允许出现"变量名"，不允许出现真密钥（rc-xxx / sk-xxx / 32+ 位十六进制）
leaks = re.findall(r"\b(rc-[0-9a-f]{16,}|sk-[A-Za-z0-9]{16,})\b", raw)
check("providers.json 里没有明文密钥", not leaks, str(leaks[:2]))
check("providers.json 里用 key_env 引用密钥",
      '"key_env"' in raw and "stack.env" not in raw.split("key_env")[0][-200:])

print("\n[B3] 模型 → 供应商")
amd = P.resolve("Qwen3.8-27B")
gw = P.resolve("openai/gpt-oss-120b")
check("AMD 模型解析到 amd", amd.name == "amd", amd.name)
check("网关模型解析到 gateway", gw.name == "gateway", gw.name)
check("未知模型落到默认供应商",
      P.resolve("someone/unknown-model").name == reg["default"])

print("\n[B4] 家族映射（盲审正确性的关键）")
check("AMD Qwen3.8-27B 与网关 qwen/qwen3.8-27b 同族",
      P.family("Qwen3.8-27B") == P.family("qwen/qwen3.8-27b"),
      f"{P.family('Qwen3.8-27B')} vs {P.family('qwen/qwen3.8-27b')}")
check("DeepSeek 不与 qwen 同族",
      P.family("DeepSeek-V4-Flash") != P.family("Qwen3.8-27B"))
# 别名归一：同一个底座在不同写法下**必须返回同一个字符串**。只断言
# "不相等"曾经漏过一种更糟的形状——两个名字被判成两个家族，
# exclude_family 一个都排不掉（2026-11-02 实测）。
check("gpt-oss 三种写法同族且归一到 gpt-oss",
      {P.family(m) for m in ("gpt-oss-120b", "openai/gpt-oss-120b",
                             "GPT OSS 120B")} == {"gpt-oss"},
      str([P.family(m) for m in ("gpt-oss-120b", "openai/gpt-oss-120b",
                                 "GPT OSS 120B")]))
check("qwen 别名全部归一到 qwen",
      {P.family(m) for m in ("Qwen3.8-27B", "qwen/qwen3.8-27b",
                             "qwen-3.8-27b", "Qwen3.5-397B-A17B")} == {"qwen"},
      str([P.family(m) for m in ("Qwen3.8-27B", "qwen/qwen3.8-27b",
                                 "qwen-3.8-27b", "Qwen3.5-397B-A17B")]))
check("agent-tools / AgentTools 同族",
      P.family("agent-tools") == P.family("AgentTools"),
      f"{P.family('agent-tools')} vs {P.family('AgentTools')}")
check("空模型名返回空（不炸、不伪造家族）", P.family("") == "")

print("\n[B5] 非 chat 模型")
check("Clef 不可 chat", not P.chat_capable("Clef"))
check("OmniVoice 不可 chat", not P.chat_capable("OmniVoice"))
check("Qwen3.8-27B 可 chat", P.chat_capable("Qwen3.8-27B"))
check("amd 的 chat 模型数是 10", len(amd.models(chat_only=True)) == 10,
      str(len(amd.models(chat_only=True))))
check("amd 的全部模型数是 15", len(amd.models(chat_only=False)) == 15,
      str(len(amd.models(chat_only=False))))

print("\n[B6] 路由链里不能出现非 chat 模型")
chains = (config.models_cfg().get("task_types") or {})
bad = []
for kind, e in chains.items():
    for m in (e.get("chain") or []):
        if not P.chat_capable(str(m)):
            bad.append(f"{kind}:{m}")
check("所有链上的模型都支持 chat", not bad, str(bad[:3]))

print("\n[B7] 真正出网的供应商必须有密钥")
# 2026-11-02 起是**单一出口**（egress=gateway）：所有模型请求（含 agent
# 会话）都从网关出网。所以"必需"不等于"注册了 hermes_provider"——nous/amd
# 虽然自己声明过 hermes provider，但 `endpoint` 已重定向到网关，缺它们自己
# 的直连密钥不影响任何请求。只有默认兜底、或自己就是实际出口的供应商，
# 缺密钥才是故障。
for d in P.describe():
    required = bool(d["default"]
                    or (d.get("hermes") and d.get("hermes_route")
                        and d.get("route") == d["name"]))
    if not required:
        continue
    check(f"{d['name']} 有密钥/免密钥/fallback",
          d["has_key"] or d.get("keyless") or d.get("fallback")
          or d.get("usable"),
          "请求会从它出网，缺密钥会让整轮失败")

check("注册表声明了单一出口",
      P.egress_name() == "gateway", P.egress_name() or "(空)")
_eg = P.egress()
check("出口供应商真的注册过", _eg is not None, P.egress_name())
check("出口自己有凭据（否则所有模型请求都会 401）",
      bool(_eg and (bool(_eg.key) or not _eg.needs_key)), _eg.name if _eg else "")

print("\n[B7b] 单一出口：所有来源的请求都改发网关（不是缺密钥才兜底）")
# 用户要求"nvidia 直连不要，所有模型都走网关"。要能复现：
#   注册表仍保留 nvidia 的 base_url/key_env（目录与以后回退用），
#   但 `endpoint` 一律解析到 gateway；模型元数据仍留在 nvidia。
# 这里只验证**路由选择**，真实出字由联网脚本验收
# （离网环境下不把外部服务当单测依赖）。
for name in ("nvidia", "nous", "amd", "g4f"):
    p = P.get(name)
    check(f"{name} 已注册", p is not None, "registry 里没有 " + name)
    if p is None:
        continue
    check(f"{name} 的请求出口是 gateway", p.endpoint.name == "gateway",
          p.endpoint.name)
    check(f"{name} 的模型元数据仍在原 provider",
          p.name == name, p.name)

_nv = P.get("nvidia")
if _nv is not None:
    check("nvidia 的直连 base_url 仍保留（只作目录，不再发请求）",
          "integrate.api.nvidia.com" in _nv.base_url, _nv.base_url)
    check("统一出口不改变模型家族口径",
          P.family("nvidia/nemotron-3-ultra-550b-a55b", "nvidia") == "nemotron",
          P.family("nvidia/nemotron-3-ultra-550b-a55b", "nvidia"))
    check("nvidia 模型名经网关仍能被 agent 会话使用",
          P.hermes_provider_of("nvidia/nemotron-3-ultra-550b-a55b") == "llmhub",
          P.hermes_provider_of("nvidia/nemotron-3-ultra-550b-a55b"))

print("\n[B8] 网关 base_url 与配置一致（不能写死）")
check("gateway provider 的 base_url 来自 life.json",
      gw.base_url.rstrip("/") == config.gateway_url().rstrip("/"),
      f"{gw.base_url} vs {config.gateway_url()}")

print("\n[B9] 思考段清理")
check("去掉 </think> 之前的思考",
      GW._strip_think('思考中{"x":1}\n</think>\n收到') == "收到",
      repr(GW._strip_think('思考中{"x":1}\n</think>\n收到')))
check("没有标签时原样返回",
      GW._strip_think("正常输出") == "正常输出")
check("多个标签取最后一个之后",
      GW._strip_think("a</think>b</think>c") == "c")

print("\n[B11] 所有 agent 会话都走同一个网关出口")
# 用户要求：把一切免费模型资源集成成接口给 agent 用，但**只走网关**。
# `hermes -m X` 只会把 X 发给它自己配置的 provider，所以 `hermes_provider_of`
# 必须按 **endpoint** 取，而不是按原 provider 取。否则 nvidia/nous/amd 的
# 会话会绕过网关直连，出现"API 走网关、agent 会话走直连"两套口径。
for name, model in (
        ("gateway", "gpt-oss-120b"),
        ("amd", "Qwen3.8-27B"),
        ("nous", "reflection/beam-1.0-501b-a23b:free"),
        ("nvidia", "nvidia/nemotron-3-ultra-550b-a55b")):
    prov = P.get(name)
    check(f"{name} 已注册", prov is not None, name)
    if prov is None:
        continue
    check(f"{name} 的 hermes 出口是 llmhub",
          P.hermes_provider_of(model) == "llmhub",
          P.hermes_provider_of(model))
    check(f"{name} 的会话不会直连（endpoint 是网关）",
          prov.endpoint.name == "gateway", prov.endpoint.name)

env = P.hermes_env()
check("单出口时只注入网关密钥", set(env) <= {"GATEWAY_KEY"}, str(sorted(env)))
check("注入的值非空", bool(env.get("GATEWAY_KEY")))
check("不再给直连供应商注入密钥（避免静默绕过网关）",
      "AMD_API_KEY" not in env, str(sorted(env)))

print("\n[B10] 候选轮转（撞 429 换模型，而不是死盯一个）")
# AMD 的限速是**按模型的并发上限**，所以"重试同一个"是最差策略。
# 用桩验证：第一个候选 429 → 换下一个；参数类错误 → 不该换。
#
# **必须隔离策略状态**：complete_json 在失败时会调 policy.fail() 写冷却。
# 不隔离的话，跑一次测试就把生产里的模型打进冷却，接下来真实任务会莫名
# 用不到最强模型。测试有生产副作用是绝对不行的。
import agent_stack.llm as LLM  # noqa: E402
from agent_stack.llm import policy as POL  # noqa: E402

_tmp = Path(tempfile.mkdtemp(prefix="prov-pol-"))
_real_state, _real_lock = POL._state_path, POL._lock_path
POL._state_path = lambda: _tmp / "state.json"
POL._lock_path = lambda: _tmp / "state.lock"


class _Stub:
    """first_code：对**第一次调用**注入错误码（无论选中哪个模型）。

    per-kind 排行（2026-11-12）之后，complete_json(kind) 的首选与
    available(kind)[0] 会被 sustain/健康压位合法地分开——按模型身份
    预设错误码会测到"另一个模型"上去。轮转测试关心的是**行为**
    （第一次调用撞错后换不换人），不是撞的是谁。
    """

    def __init__(self, bad_codes: dict[str, int] | None = None,
                 first_code: int | None = None) -> None:
        self.bad = bad_codes or {}
        self.first_code = first_code
        self.calls: list[str] = []

    def chat(self, model, prompt, system="", max_tokens=2000,
             timeout=None, temperature=0.2, allow_empty=False, **kw):
        self.calls.append(model)
        if self.first_code is not None and len(self.calls) == 1:
            return f"__ERROR__ HTTP {self.first_code}: busy"
        code = self.bad.get(model)
        if code:
            return f"__ERROR__ HTTP {code}: busy"
        return '{"verdict": "pass", "confidence": 1.0}'


real_gw = LLM._gw.gateway
try:
    # 现在选模型走的是**能力排序表**（policy），不是 models.json 的链。
    # 取**第一个可用候选**，不是 entries()[0]：排名表头可能属于没配密钥
    # 的直连供应商（nvidia），它不会进入候选，硬拿它当"第一个"会打空。
    # kind 用 review（与下面 complete_json 的 kind 一致）：per-kind 排行
    # （2026-11-12）之后，不同 kind 的榜首可以不同——拿同 kind 的榜首，
    # 断言「429 换下一个」才测的是同一件事。
    # 1) 首选 429 → 换下一个（对第一次调用动态注入，身份无关——
    #    per-kind 排行 + sustain 压位之后，"首选是谁"是健康状态的函数，
    #    行为断言才测得稳）。
    stub = _Stub(first_code=429)
    LLM._gw.gateway = lambda: stub
    d = LLM.complete_json("x", kind="review", agent="t1")
    check("429 时换到了下一个候选",
          len(stub.calls) >= 2 and stub.calls[1] != stub.calls[0],
          str(stub.calls[:3]))
    check("换到之后拿到结果", d.get("verdict") == "pass", str(d)[:80])
    _cooled = stub.calls[0]
    _avail_models = [e["model"] for e in POL.available("t1b")]
    check("失败的那个被设了冷却",
          bool(_avail_models) and _cooled not in _avail_models,
          f"{_cooled} 冷却后仍在可用列表里")

    # 2) 参数类错误（400）→ 不该换（换了也是同样的错，白花一次调用）
    stub2 = _Stub(first_code=400)
    LLM._gw.gateway = lambda: stub2
    LLM.complete_json("x", kind="review", agent="t2")
    check("400 参数错不轮转（只试一次）", len(stub2.calls) == 1, str(stub2.calls))

    # 2b) 404 → 必须换。统一出口后"网关目录里没有这个名字"是热路径：
    #     排名表有 nous/amd 的精确名字，网关未必认。把它当参数错误 break，
    #     会让一次坏候选直接拖垮整轮。
    stub2b = _Stub(first_code=404)
    LLM._gw.gateway = lambda: stub2b
    d2b = LLM.complete_json("x", kind="review", agent="t2b")
    check("404 时换到了下一个候选",
          len(stub2b.calls) >= 2 and stub2b.calls[1] != stub2b.calls[0],
          str(stub2b.calls[:3]))
    check("404 后仍拿到结果", d2b.get("verdict") == "pass", str(d2b)[:80])

    # 3) 全挂 → 返回 error，不假装成功
    stub3 = _Stub({m: 429 for m in [e["model"] for e in POL.entries()]})
    LLM._gw.gateway = lambda: stub3
    d3 = LLM.complete_json("x", kind="review", agent="t3")
    check("全挂时返回 error 而不是空 dict",
          d3.get("verdict") == "error", str(d3)[:80])
    check("全挂时确实试了多个候选", len(stub3.calls) >= 2, str(stub3.calls))

    # 4) review() 本身必须走通（测了底层不等于测了包装层）
    stub4 = _Stub({})
    LLM._gw.gateway = lambda: stub4
    d4 = LLM.review("x", exclude_family="openai", agent="t4")
    check("review() 走通且带 auditor_model",
          bool(d4.get("auditor_model")) and d4.get("verdict") == "pass",
          str(d4)[:80])
    # 5) 两次都吐不出 JSON → 换下一个候选。
    # 实测（2026-10-31）：榜上第二的 deepseek-v4.1-flash 连续三次给不出
    # 可解析的 JSON，而"格式失败"原来既不冷却也不换人，于是每轮重试都
    # 回到它身上——死循环。格式失败是**这个模型在这类任务上的能力问题**，
    # 必须和"上游挂了"一样被降级。
    class _BadJson:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def chat(self, model, prompt, system="", max_tokens=2000,
                 timeout=None, temperature=0.2, allow_empty=False, **kw):
            self.calls.append(model)
            return "这不是 JSON，只是一段话"

    stub5 = _BadJson()
    LLM._gw.gateway = lambda: stub5
    d5 = LLM.complete_json("x", kind="review", agent="t5")
    check("两次吐不出 JSON 时换下一个候选",
          len(set(stub5.calls)) >= 2, str(stub5.calls[:4]))
    check("全都不行时返回 error", d5.get("verdict") == "error", str(d5)[:80])

    print("\n[B12] 失败分类：HTTP 200 的坏内容也算「该换模型」")
    # gateway.py 用 GARBAGE_MARKS 识别出"上游把 HTML 当正文返回"，但 `_is_down`
    # 只认 `HTTP ddd` 和 URLError/Timeout——BAD_BODY 报文里没有状态码，于是被
    # 判成"参数错误"，`complete()` 走 break：**一次都不换模型**就整轮放弃，
    # 而且不设冷却。空正文同理（原来直接 return ""，被判成功）。
    from agent_stack.llm import _is_down  # noqa: E402
    from agent_stack.llm import gateway as G  # noqa: E402
    _bad_body = f"{G.ERR} BAD_BODY 上游返回了 HTML/垃圾内容：<audio controls src=1>"
    _empty = f"{G.ERR} EMPTY 上游返回空内容"
    check("BAD_BODY 判为该换模型", _is_down(_bad_body) is True)
    check("EMPTY 判为该换模型", _is_down(_empty) is True)
    check("429 仍然判为该换模型", _is_down("__ERROR__ HTTP 429: x") is True)
    # 口径不变：4xx 参数错换模型也没用，白花一次调用
    check("400 仍不换模型", _is_down("__ERROR__ HTTP 400: bad") is False)

    class _Garbage:
        """第一个候选返回 HTML 垃圾，后面的正常。"""

        def __init__(self, bad: set[str]) -> None:
            self.bad = bad
            self.calls: list[str] = []

        def chat(self, model, prompt, system="", max_tokens=2000,
                 timeout=None, temperature=0.2, allow_empty=False, **kw):
            self.calls.append(model)
            if model in self.bad:
                return f"{G.ERR} BAD_BODY 上游返回了 HTML/垃圾内容：<audio controls>"
            return '{"verdict": "pass"}'

    _first_model = LLM._candidates("review", agent="t6")[0][0]
    stub6 = _Garbage({_first_model})
    LLM._gw.gateway = lambda: stub6
    d6 = LLM.complete_json("x", kind="review", agent="t6")
    check("撞到 HTML 垃圾会换下一个候选（而不是整轮放弃）",
          len(stub6.calls) >= 2 and stub6.calls[0] == _first_model,
          str(stub6.calls[:3]))
    check("换到之后拿到结果", d6.get("verdict") == "pass", str(d6)[:80])

    print("\n[B13] 空正文不是成功")
    # 推理模型把 token 全花在思考上 → content 为空。原来 `_looks_like_garbage("")`
    # 为 False、也不以 __ERROR__ 开头，于是 "" 被当成成功一路传下去，
    # 策略还顺手 ok() 把失败计数清了。models.json 的 _nvidia_note 记着
    # NIM 57 个 chat 模型里 13 个"空返回"。
    import json as _json  # noqa: E402
    import types as _types  # noqa: E402
    from agent_stack.llm import usage as U  # noqa: E402
    from agent_stack.ports import JsonState  # noqa: E402

    # 记账会写 `~/.hermes/state/llm/calls.jsonl`。测试**绝不能**有生产副作用，
    # 所以从 B13 起把账本目录换到临时目录，B15 结束时再换回来。
    _real_u_store = U.STORE
    U.STORE = JsonState(Path(tempfile.mkdtemp(prefix="ledger-")))
    U._CACHE = None

    class _Resp:
        def __init__(self, payload) -> None:
            self._b = _json.dumps(payload).encode()

        def read(self) -> bytes:
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    _real_urllib = G.urllib

    def _patch(payload) -> None:
        # 只替换 `urllib.request` 这一层：`post()` 里用的是
        # `urllib.request.Request` / `urllib.request.urlopen`，
        # 把整个 `urllib` 换成 SimpleNamespace(request=真实模块) 是不行的——
        # 那样 `urlopen` 仍然指向真模块里的函数，会真的去连网络。
        G.urllib = _types.SimpleNamespace(
            request=_types.SimpleNamespace(
                Request=_real_urllib.request.Request,
                urlopen=lambda req, timeout=None: _Resp(payload)),
            error=_real_urllib.error)

    try:
        cli = G._Client("http://127.0.0.1:1/v1", "k")
        _patch({"choices": []})
        check("choices 为空 → EMPTY 错误",
              cli.post("m", [], 10, 5, 0.2).startswith(G.ERR + " EMPTY"))
        _patch({"choices": [{"message": {"content": "   \n\t"}}]})
        check("只有空白也算空 → EMPTY 错误",
              cli.post("m", [], 10, 5, 0.2).startswith(G.ERR + " EMPTY"))
        _patch({"choices": []})
        check("allow_empty=True 时放行（health 的 ping 用）",
              cli.post("m", [], 4, 5, 0.2, True) == "")
        _patch({"choices": [{"message": {"content": "正常"}}]})
        check("正常内容原样返回", cli.post("m", [], 10, 5, 0.2) == "正常")
    finally:
        G.urllib = _real_urllib

    print("\n[B14] 候选按真实请求去重")
    # 排序表把同一个模型挂在不同上游标签下（custom / ovh / electronhub…），
    # 但 gateway 发请求时只按模型名解析供应商——这些标签指向**同一个请求**。
    # 不去重的话 4 个候选位会被同一个死请求占满（实测前 4 条全是 gpt-oss-120b）。
    _real_avail = POL.available
    try:
        POL.available = lambda *a, **k: [
            {"model": "dup-x", "provider": "p1", "score": 90.0,
             "family": "f1", "alive": True, "state": "ok"},
            {"model": "dup-x", "provider": "p2", "score": 90.0,
             "family": "f1", "alive": True, "state": "ok"},
            {"model": "dup-y", "provider": "p1", "score": 80.0,
             "family": "f2", "alive": True, "state": "ok"},
        ]
        _c = LLM._candidates("chat")
        check("同一模型名只占一个候选位",
              [m for m, _ in _c] == ["dup-x", "dup-y"], str(_c))
        check("去重后仍保留供应商标签", bool(_c) and _c[0][1] == "p1", str(_c))
    finally:
        POL.available = _real_avail

    print("\n[B15] 调用账本：谁在用、用了多少次、成功没有")
    # 水位那套（token_mark）粒度是"一个 hermes 会话"，答不了"谁用了哪个模型、
    # 用了多少次、失败原因是什么"。账本每次调用追加一行，查询时聚合。
    # 换一个干净的临时账本：B13 那几次 post 已经记进去了，混在一起没法断言。
    U.STORE = JsonState(Path(tempfile.mkdtemp(prefix="ledger2-")))
    U._CACHE = None
    try:
        U.record("m-a", provider="gw", agent="exec", ok=True, ms=100)
        U.record("m-a", provider="gw", agent="exec", ok=True, ms=300)
        U.record("m-a", provider="gw", agent="plan", ok=False, ms=900,
                 err="__ERROR__ HTTP 429: busy")
        U.record("m-b", provider="amd", agent="exec", ok=True, ms=50)
        U.record("m-c", provider="gw", agent="health", ok=True, ms=10, probe=True)
        bm = {e["model"]: e for e in U.by_model(3600)}
        check("按模型统计调用数", bm.get("m-a", {}).get("calls") == 3, str(bm.keys()))
        check("按模型统计成功率",
              abs(float(bm["m-a"]["ok_rate"]) - 0.667) < 0.01, str(bm["m-a"]["ok_rate"]))
        check("失败原因能聚合（不是只存一段自由文本）",
              (bm["m-a"]["errors"] or {}).get("HTTP 429") == 1, str(bm["m-a"]["errors"]))
        check("延迟有均值", bm["m-a"]["avg_ms"] == 433, str(bm["m-a"]["avg_ms"]))
        check("探活请求不计入用量", "m-c" not in bm, str(sorted(bm)))
        ba = {g["agent"]: g for g in U.by_agent(3600)}
        check("按 agent 统计谁在用", ba.get("exec", {}).get("calls") == 3,
              str(sorted(ba)))
        check("能看出某个 agent 用了哪些模型",
              (ba["exec"]["models"] or {}).get("m-a") == 2, str(ba["exec"]["models"]))
        check("hot() 能筛出用得过频的模型",
              [h["model"] for h in U.hot(3600, cap=3)] == ["m-a"],
              str([h["model"] for h in U.hot(3600, cap=3)]))
        check("summary 给出整体成功率",
              abs(float(U.summary(3600)["ok_rate"]) - 0.75) < 0.01,
              str(U.summary(3600)))
        # 轮转：文件超过阈值后只留一代，避免 read_lines 越读越慢
        _p = U.STORE.path(U.LEDGER)
        _real_max = U.MAX_BYTES
        U.MAX_BYTES = 10
        try:
            U.record("m-d", agent="exec", ok=True, ms=5)
            check("账本超过阈值会轮转",
                  U.STORE.path(U.ROTATED).exists(), str(U.STORE.root))
        finally:
            U.MAX_BYTES = _real_max
            if _p.exists():
                _p.unlink()
    finally:
        U.STORE = _real_u_store
        U._CACHE = None

    print("\n[B16] 存活分类与选型接口")
    from agent_stack.llm import catalog as CAT  # noqa: E402
    from agent_stack.llm import probe as PB  # noqa: E402

    # 四档口径必须和 model-rank.json 的 _state_legend 对齐：
    # 只有 no_key / gone 是"重试也不会好"，其余都是"会恢复"。
    check("502 → busy", PB.classify("__ERROR__ HTTP 502: x") == PB.BUSY)
    check("429 → busy", PB.classify("__ERROR__ HTTP 429: x") == PB.BUSY)
    check("401 → no_key", PB.classify("__ERROR__ HTTP 401: x") == PB.NO_KEY)
    check("404 → gone", PB.classify("__ERROR__ HTTP 404: x") == PB.GONE)
    check("空正文/HTML 垃圾 → busy（会恢复，不判死）",
          PB.classify("__ERROR__ EMPTY 上游返回空内容") == PB.BUSY
          and PB.classify("__ERROR__ BAD_BODY 上游返回了 HTML") == PB.BUSY)
    check("没错误 → ok", PB.classify("") == PB.OK)

    # 选型接口：用打桩数据验证"等级 / 排除厂商 / 最高性能 / 过热降权"四件事。
    # 不依赖真实排序表——表每次探测都会变（C10 注释里踩过的坑）。
    _real_avail, _real_state_of, _real_by_model = POL.available, PB.state_of, U.by_model
    _fake = [
        {"model": "strong-m", "provider": "p1", "score": 90.0, "family": "f1",
         "tier": "strong", "alive": True, "state": "ok", "key": "p1::strong-m"},
        {"model": "mid-m", "provider": "p1", "score": 45.0, "family": "f2",
         "tier": "fast", "alive": True, "state": "ok", "key": "p1::mid-m"},
        {"model": "light-m", "provider": "p2", "score": 30.0, "family": "f3",
         "tier": "fast", "alive": True, "state": "ok", "key": "p2::light-m"},
    ]

    def _fake_avail(agent="", exclude_family="", include_cooling=False,
                    provider="", max_score=None):
        return [dict(x) for x in _fake
                if max_score is None or float(x["score"]) <= float(max_score)]

    try:
        POL.available = _fake_avail
        PB.state_of = lambda m, ttl=None: ""
        U.by_model = lambda *a, **k: []

        check("best=True 拿最高分",
              CAT.select({"best": True, "hold": False})["model"] == "strong-m")
        check("tier=light 只在上限内挑",
              CAT.select({"tier": "light", "hold": False})["model"] == "light-m")
        check("tier=normal 在上限内挑中档",
              CAT.select({"tier": "normal", "hold": False})["model"] == "mid-m")
        _ex = CAT.select({"best": True, "exclude_families": ["f1"], "hold": False})
        check("排除厂商/家族生效", _ex["family"] == "f2", str(_ex["family"]))
        _pr = CAT.select({"best": True, "exclude_providers": ["p1"], "hold": False})
        check("排除接入点生效", _pr["provider"] == "p2", str(_pr["provider"]))
        check("返回结果带 why（人和日志能对照）",
              bool(CAT.select({"best": True, "hold": False}).get("why")))

        # 过热降权：调用次数超阈值的模型整体挪到后面，但不排除。
        #
        # 阈值必须在这里**自己钉**：它读的是运行时面板 models.hot_calls_per_window，
        # 而面板现在停在 0（= 不判过热，用户切了「不限量」）。原来这两条检查
        # 依赖 ambient 面板值，2026-11-03 面板一改成 0 它们就"失败"了——
        # 那不是回归，是测试在替面板说话。顺手把 0 那一侧也测了。
        _real_hot_cap = U.hot_cap
        try:
            U.hot_cap = lambda: 20
            U.by_model = lambda *a, **k: [
                {"model": "strong-m", "calls": 99, "ok_rate": 1.0,
                 "avg_ms": 10, "last_at": 0}]
            _hot = CAT.select({"best": True, "hold": False})
            check("过热的模型被挪到后面（不是被排除）",
                  _hot["model"] == "mid-m", str(_hot["model"]))
            check("过热标记出现在结果里", CAT.rows(best=True)[-1]["hot"] is True)
            # 阈值 0 = 不判过热：同一个模型也不能被降级，否则「不限量」是假的
            U.hot_cap = lambda: 0
            _off = CAT.select({"best": True, "hold": False})
            check("阈值 0 时判过热真的关掉（strong-m 仍在最前）",
                  _off["model"] == "strong-m"
                  and all(r["hot"] is not True for r in CAT.rows(best=True)),
                  str(_off["model"]))
        finally:
            U.hot_cap = _real_hot_cap
    finally:
        POL.available, PB.state_of, U.by_model = (
            _real_avail, _real_state_of, _real_by_model)

    # status() 要能回答用户问的三件事：在用 / 可用 / 过热
    _real_entries, _real_snap = POL.entries, POL.snapshot
    try:
        POL.entries = lambda: [dict(x) for x in _fake]
        POL.snapshot = lambda: {"entries": [], "holds": {}}
        PB.state_of = lambda m, ttl=None: ""
        _st = CAT.status()
        check("status 报出条目数与可用数",
              _st["entries"] == 3 and _st["usable"] == 3, str(_st["usable"]))
        check("status 带 in_use / hot / health / usage 四块",
              all(k in _st for k in ("in_use", "hot", "health", "usage")),
              str(sorted(_st)))
    finally:
        POL.entries, POL.snapshot = _real_entries, _real_snap

    print("\n[B17] 多来源整合：显式供应商路由 / 免密钥 / 总清单")
    # 2026-11-01 接入两个本地反代：g4f(:8080, 免密钥, 272 模型)、magpie(:3425)。
    # 它们的模型名大量与网关重叠（g4f 272 个里 201 个同名），所以**绝不能**
    # 靠名字解析选中它们——只能靠调用方显式指定 provider。
    check("g4f 已登记", P.get("g4f") is not None)
    check("magpie 已登记", P.get("magpie") is not None)
    check("上游标签不是供应商（custom 取不到）", P.get("custom") is None)

    check("显式 provider 优先：gpt-4o@g4f 走 g4f",
          P.resolve("gpt-4o", "g4f").name == "g4f",
          P.resolve("gpt-4o", "g4f").name)
    check("上游标签不生效：gpt-4o@custom 仍走默认网关",
          P.resolve("gpt-4o", "custom").name == "gateway",
          P.resolve("gpt-4o", "custom").name)
    check("按名字解析不变：AMD 的模型仍落到 amd",
          P.resolve("Qwen3.8-27B").name == "amd", P.resolve("Qwen3.8-27B").name)
    check("按名字解析不变：未声明名字仍落默认网关",
          P.resolve("some/unknown-model").name == "gateway")
    check("g4f 声明为免密钥", P.get("g4f").keyless is True)
    check("g4f 优先级低于网关（名字冲突时网关赢）",
          P.get("g4f").priority < P.get("gateway").priority,
          f"{P.get('g4f').priority} vs {P.get('gateway').priority}")

    # 显式指定 provider 仍然影响**目录/模型归属**（resolve 返回 g4f），
    # 但 2026-11-02 起统一出口：真正发请求的 client 一律指向网关。
    check("client_for 的出口是网关（显式 g4f 也一样）",
          GW.client_for("gpt-4o", "g4f").base_url == P.get("gateway").base_url,
          GW.client_for("gpt-4o", "g4f").base_url)
    check("显式 provider 仍保留模型归属（g4f）",
          P.resolve("gpt-4o", "g4f").endpoint.name == "gateway"
          and P.resolve("gpt-4o", "g4f").name == "g4f",
          f"{P.resolve('gpt-4o', 'g4f').name} → "
          f"{P.resolve('gpt-4o', 'g4f').endpoint.name}")
    check("client_for 对上游标签退回默认网关",
          GW.client_for("gpt-4o", "custom").base_url == P.get("gateway").base_url,
          GW.client_for("gpt-4o", "custom").base_url)

    # magpie 主供（2026-11-06 起 role=provider + direct）：direct 供应商
    # **不**被 egress 重定向——它的伪模型名只存在于 :3425，导向网关只会 404。
    check("magpie 声明 direct", P.get("magpie").direct is True)
    check("magpie 现在是模型源（role=provider）",
          P.get("magpie").is_source and not P.get("magpie").router)
    check("client_for 对 magpie 直连 :3425（不被 egress 劫走）",
          GW.client_for("freellmapi/auto:planner", "magpie").base_url
          == P.get("magpie").base_url,
          GW.client_for("freellmapi/auto:planner", "magpie").base_url)
    check("resolve 保留 magpie 归属（endpoint 不换名字）",
          P.resolve("freellmapi/auto:planner", "magpie").endpoint.name == "magpie"
          and P.resolve("freellmapi/auto:planner", "magpie").name == "magpie",
          P.resolve("freellmapi/auto:planner", "magpie").endpoint.name)

    print("\n[B18] 全量清单：全部供应商 + 全部模型")
    # 打桩 live 目录，不联网。
    _real_live = CAT._live_models
    try:
        CAT._live_models = lambda name, timeout=20: {
            "gateway": ["gw-a", "gw-b"], "g4f": ["g4f-c"],
            "magpie": [], "nvidia": ["nv-x"]}.get(name, [])
        inv = CAT.inventory(include_state=False)
        names = {p["name"] for p in inv["providers"]}
        # magpie 2026-11-06 起是**模型源**（role=provider，主供入口）：
        # 它该出现在来源清单里，managers 因此为空。
        check("清单的模型来源是 6 家（magpie 主供算一家）",
              {"gateway", "nous", "amd", "nvidia", "g4f", "magpie"} <= names,
              str(sorted(names)))
        # 单出口：只有网关的 /v1/models 被扫；nvidia/g4f/magpie 的 live 目录
        # 不单独查询（magpie 的 declared 伪模型表已覆盖它的目录）。
        pairs = {(m["provider"], m["model"]) for m in inv["models"]}
        check("单出口时只扫网关的 live 目录",
              ("gateway", "gw-a") in pairs
              and ("nvidia", "nv-x") not in pairs
              and ("g4f", "g4f-c") not in pairs, str(sorted(pairs)[:6]))
        check("managers 已空（magpie 升为主供）",
              inv.get("managers") == [], str(inv.get("managers")))
        # 2026-12-26：选模权归我方，magpie 只作供给网关——不再声明
        # auto:* 跨模型路由伪模型，清单里也不该出现它们。
        check("magpie 不再声明跨模型路由伪模型（清单无 auto:*）",
              not any("auto:" in str(m) for _, m in pairs),
              str(sorted(p for p in pairs if p[0] == "magpie")[:4]))
        check("清单按 (供应商, 模型) 记录，不同来源同名不合并",
              ("gateway", "gw-a") in pairs, str(len(pairs)))
        _by = {p["name"]: p for p in inv["providers"]}
        check("清单标出免密钥的来源",
              _by["g4f"]["keyless"] is True and _by["g4f"]["has_key"] is False,
              str(_by.get("g4f")))
        check("清单里的 hermes_provider 是实际出口",
              _by["nvidia"]["hermes_provider"] == "llmhub",
              str(_by.get("nvidia")))
        check("清单统计免费/付费条数",
              "free" in (inv["totals"] or {}) and "paid" in (inv["totals"] or {}),
              str(inv["totals"]))
        md = CAT.render_markdown(inv)
        check("Markdown 有供应商总表", "## 一、供应商" in md and "`g4f`" in md)
        check("Markdown 有各家模型完整列表", "## 二、各家模型完整列表" in md)
    finally:
        CAT._live_models = _real_live

    print("\n[B19] 写回必须落到「policy 正在读的那份表」")
    # AGENT_STACK_RANK 可以把排序表指到别处（worktree 测试、灰度表）。
    # register()/apply_to_rank() 如果写死 config.CONFIG，就会写到一个
    # 没人读的文件里——而且不会报错，看起来像"登记成功了"。
    import os as _os  # noqa: E402
    _tmp_rank = Path(tempfile.mkdtemp(prefix="rank-")) / "model-rank.json"
    _tmp_rank.write_text(_json.dumps({"entries": []}), encoding="utf-8")
    _old_rank_env = _os.environ.get("AGENT_STACK_RANK")
    _os.environ["AGENT_STACK_RANK"] = str(_tmp_rank)
    try:
        POL._rank_cache = None
        _r = CAT.register([{"model": "brand-new-m", "provider": "g4f"}])
        _doc = _json.loads(_tmp_rank.read_text(encoding="utf-8"))
        _got = {e["model"] for e in _doc.get("entries") or []}
        check("登记写进了 AGENT_STACK_RANK 指定的文件",
              "brand-new-m" in _got, str(_r))
        check("登记后 policy 能读到它（读写同一个文件）",
              any(e["model"] == "brand-new-m" for e in POL.entries()),
              str([e["model"] for e in POL.entries()][:3]))
    finally:
        if _old_rank_env is None:
            _os.environ.pop("AGENT_STACK_RANK", None)
        else:
            _os.environ["AGENT_STACK_RANK"] = _old_rank_env
        POL._rank_cache = None

finally:
    LLM._gw.gateway = real_gw
    POL._state_path, POL._lock_path = _real_state, _real_lock
    import shutil
    shutil.rmtree(_tmp, ignore_errors=True)

print("\n" + "=" * 50)
print(f"通过 {PASS} / 失败 {FAIL}")
if FAIL:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
