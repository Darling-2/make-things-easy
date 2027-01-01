"""gateways.model.service —— 模型中间件实现。**对全系统只暴露包门面这一个门。**

实现住在这里而不是包 ``__init__``：子模块回头 ``from . import …`` 时
包初始化不再与实现互相等待，顶层 import 图无环（见包 ``__init__`` 门面说明）。
既有名字全部由 ``agent_stack.gateways.model`` 再导出，调用方路径不变。

为什么要有它
------------
模型供应原来散在 5 个地方：

| 位置 | 干什么 | 问题 |
|---|---|---|
| `life.chat()` | HTTP 调网关 | 一个自改循环顺手成了公共 HTTP 客户端，pipeline 要盲审就得 import life |
| `pipeline.pick_model()` | 选模型 | **subprocess 调 allocator 再用正则解析文本输出** |
| `scripts/model-allocator.py` | 租约/并发 | 接口是命令行表格，不是数据 |
| `lib/apply-config.py` | 写模型配置 | 与上面三处各读各的配置 |
| `agent-bridge.run_agent` | 拉起 hermes 带 `-m` | 又一处自己决定用哪个模型 |

后果不是"不好看"，是**改一处必然漏一处**，而漏掉的那处通常只在故障时暴露：
比如盲审偶尔用了同家族模型，判分虚高，但没有任何测试会变红。

现在的契约
----------
上层只说"我要一次补全 / 我要一个跨家族的审查者"，不关心 base_url、
密钥、重试、哪条链、哪个模型。全部收敛到本模块。
"""

from __future__ import annotations

import re
import time

import agent_stack.gateways.model.allocator as allocator
import agent_stack.gateways.model.gateway as _gw
import agent_stack.gateways.model.policy as policy
import agent_stack.gateways.model.providers as providers
import agent_stack.gateways.model.router as _rt
import agent_stack.gateways.model.usage as usage
from .gateway import Gateway
from ...core import token_budget as _TB
from .attempts import bounded, current

ERR = _gw.ERR
JSON_RESPONSE_FORMAT = {"type": "json_object"}


def pick(kind: str = "chat", exclude_family: str = "", live: bool = False) -> str:
    return _rt.router().pick(kind, exclude_family, live)


def chain(kind: str = "chat") -> list[str]:
    return _rt.router().chain(kind)


def family(model: str) -> str:
    return _rt.family(model)


def tier(model: str) -> str:
    """strong / fast / ''（未知）。按任务挑强弱时用。"""
    return providers.tier(model)


def chat_capable(model: str) -> bool:
    """这个模型支持 /chat/completions 吗（AMD 有 5 个不支持）。"""
    return providers.chat_capable(model)


def providers_summary() -> list[dict]:
    """供应商摘要（**不含密钥**），给 doctor / status 用。"""
    return providers.describe()


def api_pressure() -> dict:
    """Observed API saturation for runtime admission; never guesses unknown quota."""
    import agent_stack.gateways.model.rateplan as rateplan
    return rateplan.api_pressure(policy.available(
        apply_order=False, hermes_only=True, include_cooling=True, include_held=True))


# 链是"候选列表"，但 `pick()` 只返回**一个**模型；撞到 429/5xx 要沿候选列表换下一个——
# 限速型平台按模型并发上限计数，死盯一个正是最差策略。**参数类错误不换**——换模型
# 也是同样的错，白白多花一次调用。
def _candidates(kind: str = "chat", exclude_family: str = "",
                agent: str = "", limit: int = 8,
                max_score: float | None = None) -> list[tuple[str, str]]:
    """按**能力从高到低**返回 (模型, 供应商)。

    来源是 `config/model-rank.json`（policy 引擎），不是 models.json 的链：
    链是"某类任务偏好"，而这里要的是"谁最强就先调谁"，跨供应商统一排序。
    排序表读不到时才退回链（保底，别让系统彻底没模型可用）。
    """
    rows = policy.available(agent, exclude_family, max_score=max_score,
                            kind=kind)
    if rows:
        # **按模型名去重**：排序表把同一个模型挂在不同上游标签下（custom / ovh / electronhub…），但 `gateway`
        # 发请求时只按模型名解析供应商，这些标签指向的是**同一个请求**。不去重"同模型不同家"的例外：AMD 的 `Qwen3.8-27B`
        # 和网关的`qwen/qwen3.8-27b` 名字不同、base_url 不同，那是真的两家，要留着。
        out: list[tuple[str, str]] = []
        skipped: list[tuple[str, str]] = []
        seen: set[str] = set()
        per_prov: dict[str, int] = {}
        for r in rows:
            if r["model"] in seen:
                continue
            seen.add(r["model"])
            prov = r.get("provider") or "gateway"
            pair = (r["model"], prov)
            # 同一次补全的候选环里，同一家上游最多占 2 个位：头部候选常被
            # 同一家上游包揽，8 个候选等于只在一个额度池里打转，429 一来整轮全挂。
            # 超出的先放 skipped，头部供应商不够时再补回，保证候选数仍然够。
            if per_prov.get(prov, 0) >= 2:
                skipped.append(pair)
                continue
            per_prov[prov] = per_prov.get(prov, 0) + 1
            out.append(pair)
            if len(out) >= limit:
                break
        if len(out) < limit:
            out.extend(skipped[:limit - len(out)])
        return out[:limit]
    ch = [m for m in chain(kind) if chat_capable(m)]
    if exclude_family:
        _ex = {x.strip().casefold()
               for x in str(exclude_family).split(",") if x.strip()}
        # **不许悄悄退回同家族**。返回空让上层判 infra（没判出来）比伪造一次跨家族审查诚实。
        ch = [m for m in ch if family(m).casefold() not in _ex]
    dedup: list[str] = []
    for m in ch:
        if m not in dedup:
            dedup.append(m)
    return [(m, "") for m in dedup[:limit]]


def _is_down(out: str) -> bool:
    """这个错误是"模型暂时不能用"（该换）还是"请求本身有问题"（换了也没用）。"""
    out = out or ""
    # **我们自己拦下的，不算这家模型坏了。** 网关的停止闸门返回
    # `__ERROR__ STOPPED 停止中：…`（见 `gateway.Gateway.chat`）。这一格必须
    # 排在所有判断**之前**：判成 True 的话候选环会给每个候选都写一次冷却，
    # 一次计划内的重启就能把整张排序表打进冷却——而它们一个都没失败过。
    # 判成 False 才是对的语义："换人也没用，因为不是人的问题"，立刻放弃这一轮。
    #
    # 认**前缀**而不是子串：上游正文里出现 "STOPPED"（"instance has been
    # STOPPED"）是真故障，照旧要换人、照旧要设冷却。
    if out.startswith(_gw.STOPPED_MARK) or out.startswith(
            f"{ERR} ATTEMPT_BUDGET") or out.startswith(f"{ERR} ATTEMPT_DEADLINE"):
        return False
    # **本地限速计划闸拦下的，要换人。** `__ERROR__ RATEPLAN cool=N …`（见
    # `gateway.RATEPLAN_MARK`）是本机按声明额度判"这家窗口满了、没发上游"。与 STOPPED 相反：
    # 换一家没打满的**有意义**——所以判 True（设冷却、continue 到下一个候选），而不是当参数错误 break 掉整轮。冷却时长由
    # reason 里的 `cool=N` 给出（rateplan 算的窗口剩余），`policy.fail` 会用它当精确冷却，不走猜测阶梯。
    if out.startswith(_gw.RATEPLAN_MARK):
        return True
    # **付费硬闸拦下的，换人有意义**（换一个免费模型就能发）。与 RATEPLAN
    # 同语义：判 True（设冷却、continue 下一个候选）；若判成 False 会被
    # 当成"参数错误"break 掉整轮——一次都不换候选就放弃。
    if out.startswith(_gw.PAID_MARK):
        return True
    # 这两类必须先判：它们都是 **HTTP 200**，按状态码分支永远抓不到。
    #   BAD_BODY = 上游把 HTML / `<audio controls>` 当正文返回（gateway.py 的
    #              GARBAGE_MARKS 已经识别出来了，但这里原来判成"参数错误"）；
    #   EMPTY    = 上游返回空正文（推理模型烧完 token / `choices: []`）。
    # 两者都是"这个模型现在给不出东西"，与 429/5xx 同类：换一个就好。
    #
    # 而 models.json 的 `_busy_note` 明确记着 deepseek-v4.1-flash 就返回HTML 垃圾、且故意留在链里，
    # 所以这条路是热路径，不是理论边界。
    if "BAD_BODY" in out or "EMPTY" in out or "TRUNCATED" in out:
        return True
    m = re.search(r"HTTP (\d{3})", out)
    if not m:
        # 连不上 / DNS / 超时 → 也可能换个供应商就好了
        return "URLError" in out or "Timeout" in out or "timed out" in out
    code = int(m.group(1))
    # 404 = **这个模型名在上游不存在**。统一出口后这条路是热路径：排序表里
    # 有 nous / AMD 的精确名字，网关目录里未必有；把 404 当"参数错误"就会
    # `break`，第一次撞到就整轮放弃，连下一个候选都不试。它和 429/5xx 一样
    # 是"这条候选坏了"，不是"这次请求本身有问题"——设冷却、换人。
    return code == 404 or code in _gw.DOWN_CODES


def _wait_if_all_cooling(cap: float = 45.0) -> bool:
    """所有候选都在冷却时，短暂等一等最早的解除。返回是否等过。

    为什么要有：免费上游的 429 常常是**几十秒级**的突发。如果一撞就报错，
    调用方会把它当成"任务失败"；等 30 秒往往就恢复了。
    上限 45 秒——超过这个时间就不该让用户干等，宁可报错。
    """
    w = policy.next_ready_in()
    if 0 < w <= cap:
        time.sleep(w + 1)
        return True
    return False


def _chat_with_budget(model: str, prompt: str, system: str,
                      max_tokens: int, timeout: int, *, agent: str,
                      kind: str, provider: str = "",
                      session_id: str = "",
                      response_format: dict | None = None) -> str:
    """一次补全 + 预算自适应重试（有界，至多 3 次 HTTP 尝试）。

    空内容/截断（EMPTY/TRUNCATED）多半是 reasoning 烧完 max_tokens：
    同预算换候选只会把一圈健康模型逐个打进冷却，先对**同一个模型**
    升档重试一次（core.token_budget.escalate，封顶）。反过来上游以
    max_tokens 超过模型输出上限拒收（HTTP 400）时降档重试一次。
    其余错误原样返回，轮转/冷却语义归调用方。尝试总预算（attempts
    .Budget）仍在 gateway 出口处封顶，这里不会突破它。
    """
    cur = max(1, int(max_tokens or _TB.TEXT_TOKENS))
    out = ""
    for _try in range(3):
        gw = _gw.gateway()
        extra: dict = {}
        if session_id:
            extra["session_id"] = session_id
        if (response_format is not None
                and _gw._accepts_kw(gw.chat, "response_format")):
            extra["response_format"] = response_format
        # 不给会话标识时保持旧调用形状（测试/适配层对 chat 的桩不会因
        # 多一个默认参数而 TypeError）。
        if extra:
            out = gw.chat(model, prompt, system, cur, timeout,
                          agent=agent, kind=kind, provider=provider, **extra)
        else:
            out = gw.chat(model, prompt, system, cur, timeout,
                          agent=agent, kind=kind, provider=provider)
        if out.startswith((_gw.EMPTY_MARK, _gw.TRUNCATED_MARK)):
            nxt = _TB.escalate(cur)
            if nxt > cur:
                cur = nxt
                continue
            return out
        if _TB.is_token_limit_error(out):
            nxt = _TB.shrink(cur)
            if nxt < cur:
                cur = nxt
                continue
            return out
        return out
    return out


def _fail_unless_truncated(model: str, provider: str, out: str) -> None:
    """上报失败设冷却——截断除外：那是预算问题，不是模型故障。"""
    if not out.startswith(_gw.TRUNCATED_MARK):
        policy.fail(model, provider, out)


@bounded
def complete(prompt: str, *, kind: str = "chat", model: str = "",
             system: str = "", max_tokens: int = _TB.TEXT_TOKENS,
             timeout: int = 180, agent: str = "",
             session_id: str = "") -> str:
    """一次补全。`model` 为空时按**能力排序**逐条试。

    每条失败都会上报给策略引擎（设冷却），所以下一轮不会又撞同一个；
    截断（预算不足）不设冷却，见 `_fail_unless_truncated`。
    """
    if model:
        return _chat_with_budget(model, prompt, system, max_tokens, timeout,
                                 agent=agent, kind=kind, session_id=session_id)

    for _round in range(2):
        cands = _candidates(kind, "", agent)
        if not cands:
            if _round == 0 and _wait_if_all_cooling():
                continue
            return f"{ERR} 所有候选都在冷却中（最早 {round(policy.next_ready_in())}s 后）"
        last = f"{ERR} 没有可用候选"
        for m, prov in cands:
            if policy.cooling_left(m, prov) > 0:
                continue   # 快照后被并发伙伴打进冷却：跳过，不硬跑
            out = _chat_with_budget(m, prompt, system, max_tokens, timeout,
                                    agent=agent, kind=kind, provider=prov,
                                    session_id=session_id)
            if not out.startswith(ERR):
                policy.ok(m, prov)
                return out
            last = out
            if _is_down(out):
                _fail_unless_truncated(m, prov, out)
                continue
            break                              # 参数类错误，换模型也没用
        return last
    return f"{ERR} 冷却等待后仍无可用候选"


def chat_as(model: str, prompt: str, timeout: int = 180, system: str = "",
            max_tokens: int = _TB.TEXT_TOKENS, agent: str = "",
            session_id: str = "") -> str:
    """指定模型（兼容旧的 life.chat(model, prompt, timeout, system, max_tokens)）。"""
    return _chat_with_budget(model, prompt, system, max_tokens, timeout,
                             agent=agent, kind="chat_as", session_id=session_id)


# 只有一份实现：core.jsonx.extract_json。parse_json 是它的再导出，名字保留给既有调用方。
from agent_stack.core.jsonx import extract_json as parse_json  # noqa: E402


def _looks_truncated_json(text: str) -> bool:
    """输出像被切断的 JSON：有未闭合的 {（上游没报 finish_reason 时）。"""
    t = (text or "").strip()
    start = t.find("{")
    if start < 0:
        return False
    depth = 0
    in_str = False
    escaped = False
    for ch in t[start:]:
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return False
    return depth > 0 or in_str


def _json_chat(model: str, prompt: str, sys_msg: str, max_tokens: int,
               timeout: int, *, agent: str, kind: str, provider: str,
               session_id: str) -> str:
    """带原生 JSON 约束调用补全；旧签名桩不接收新参数时回退旧调用。"""
    if _gw._accepts_kw(_chat_with_budget, "response_format"):
        return _chat_with_budget(
            model, prompt, sys_msg, max_tokens, timeout,
            agent=agent, kind=kind, provider=provider,
            session_id=session_id,
            response_format=dict(JSON_RESPONSE_FORMAT))
    return _chat_with_budget(
        model, prompt, sys_msg, max_tokens, timeout,
        agent=agent, kind=kind, provider=provider, session_id=session_id)


@bounded
def _json_attempt_one(m: str, prov: str, prompt: str, sys_msg: str,
                       max_tokens: int, timeout: int, agent: str,
                       kind: str, session_id: str, budget):
    """单个候选的 JSON 尝试：首调失败按错误类型处理，格式错原地重试一次。

    返回 ``(d, err, admitted, fatal)``：d 为解析成功的 dict；err 为该候选
    终局错误文案；admitted 表示是否产生计费准入；fatal 表示参数类不可
    重试错误，调用方应停止更换候选。
    """
    used_before = int(budget.used) if budget is not None else 0
    raw = _json_chat(m, prompt, sys_msg, max_tokens, timeout,
                     agent=agent, kind=kind, provider=prov,
                     session_id=session_id)
    admitted = budget is not None and budget.used > used_before
    if raw.startswith(ERR):
        if not _is_down(raw):
            return None, raw, admitted, True
        _fail_unless_truncated(m, prov, raw)
        return None, raw, admitted, False
    d = parse_json(raw)
    if d:
        policy.ok(m, prov)
        return d, None, admitted, False
    # 格式不对：同一个模型重试一次（只重试格式，不重试判断）。
    retry_tokens = (_TB.escalate(max_tokens) if _looks_truncated_json(raw)
                    else max_tokens)
    used_before_retry = int(budget.used) if budget is not None else 0
    raw2 = _json_chat(
        m, "上一次的输出不是合法 JSON。现在只输出一个 JSON 对象，"
           "第一个字符必须是 {，最后一个必须是 }。\n\n" + prompt,
        sys_msg, retry_tokens, timeout, agent=agent, kind=kind,
        provider=prov, session_id=session_id)
    if budget is not None and budget.used > used_before_retry:
        admitted = True
    if raw2.startswith(ERR):
        if not _is_down(raw2):
            return None, raw2, admitted, True
        _fail_unless_truncated(m, prov, raw2)
        return None, raw2, admitted, False
    d2 = parse_json(raw2)
    if d2:
        policy.ok(m, prov)
        return d2, None, admitted, False
    # 两次都给不出可解析 JSON：这是能力问题，降级避免死循环。
    policy.fail(m, prov, "json-parse")
    return None, f"模型 {m} 两次都没有返回可解析的 JSON", admitted, False


def complete_json(prompt: str, *, kind: str = "chat", model: str = "",
                  system: str = "", max_tokens: int = _TB.JSON_TOKENS,
                  timeout: int = 180, exclude_family: str = "",
                  agent: str = "", max_score: float | None = None,
                  session_id: str = "") -> dict:
    """要一段 JSON。**上游故障按能力顺序换候选**；格式不对原地重试一次。"""
    sys_msg = system or "只输出 JSON 对象，不要任何其他内容。"
    if model:
        cands: list[tuple[str, str]] = [(model, "")]
    else:
        cands = _candidates(kind, exclude_family, agent, max_score=max_score)
        if not cands and _wait_if_all_cooling():
            cands = _candidates(kind, exclude_family, agent, max_score=max_score)
        if not cands:
            return {"verdict": "error", "attempt_admitted": False,
                    "reasons": [f"{ERR} 所有候选都在冷却中"
                                f"（最早 {round(policy.next_ready_in())}s 后）"]}

    last_err = f"{ERR} 没有可用候选"
    budget = current.get()
    any_admitted = False
    pinned = bool(model)
    for m, prov in cands:
        if not pinned and policy.cooling_left(m, prov) > 0:
            continue   # 快照后被并发伙伴打进冷却：跳过，不硬跑（换环内下一条）
        d, err, admitted, fatal = _json_attempt_one(
            m, prov, prompt, sys_msg, max_tokens, timeout, agent, kind,
            session_id, budget)
        if admitted:
            any_admitted = True
        if d is not None:
            d.setdefault("auditor_model", m)
            return d
        if err:
            last_err = err
        if fatal:
            break          # 参数类错误，换模型也没用

    # 错误响应保留准入事实，供 checker 区分“没发请求”与“发过但失败”。
    return {"verdict": "error", "attempt_admitted": any_admitted,
            "reasons": [last_err]}


def review(payload: str, *, exclude_family: str = "", kind: str = "review",
           max_tokens: int = _TB.JSON_TOKENS, timeout: int = 180,
           model: str = "", agent: str = "reviewer",
           difficulty: str = "", session_id: str = "") -> dict:
    """交给**另一个家族**的模型判。返回 dict（含 auditor_model / audited_at）。

    同模型给自己打分系统性偏高（self-preference bias），所以这里默认按
    `exclude_family` 排除实现者家族。调用方只要给"实现者是谁"，不用自己
    操心怎么挑出不同家族的模型。
    """
    # 不再"先 pick 一个再问它"——那样撞 429 只会重试同一个模型。
    # 交给 complete_json 沿候选链轮转（AMD 是按模型并发限速的，换模型才有效）。
    d = complete_json(payload, kind=kind, model=model,
                      exclude_family=exclude_family, agent=agent,
                      max_score=policy.ceiling_for(difficulty),
                      system="只输出 JSON 对象，不要任何其他内容。",
                      max_tokens=max_tokens, timeout=timeout,
                      session_id=session_id)
    # complete_json 已经在返回值里带了 auditor_model（可能是轮转后的那个），这里不要再补——原来的 `m`
    # 在改成候选链之后已经不存在了，留着它就是一个 NameError。
    d.setdefault("auditor_model", "")
    return d


def health(model: str) -> bool:
    return _gw.gateway().health(model)


token_mark = usage.token_mark
tokens_since_mark = usage.tokens_since_mark
tokens_since = usage.tokens_since


lease = allocator.lease
release_lease = allocator.release
holders = allocator.holders


def acquire(agent: str = "", exclude_family: str = "",
            difficulty: str = "", provider: str = "",
            max_score: float | None = None, affinity: str = "",
            hermes_only: bool = False, max_p95_ms: int = 0,
            kind: str = "", hold: bool = True, stage: str = "",
            topic: str = "", same_error_streak: int = 0) -> dict | None:
    """给某个 agent 分配模型。

    `difficulty`（light/normal/heavy）会设一个**能力上限**：机械活只用
    够用的模型，省额度也更快。上限内全被占/冷却时会自动向上放宽。

    `affinity`（如 "role:executor"）是**模型亲和**：上次这个角色用的是谁，
    就优先还用谁——切换模型要重新 prime 上下文，代价比"换个更强的"大得多。

    `max_p95_ms` 是任务预算（毫秒）。**长回合任务必须传**：单次调用延迟会
    乘上回合数，一个 p95 47s 的模型在 20 回合任务里必然撑爆 900s 预算，
    而它恰恰可能排在能力榜第一。
    """
    if stage:
        return policy.acquire_stage(
            agent, stage=stage, topic=topic,
            same_error_streak=same_error_streak,
            exclude_family=exclude_family, difficulty=difficulty,
            provider=provider, affinity=affinity, hermes_only=hermes_only,
            max_p95_ms=max_p95_ms, kind=kind, hold=hold)
    return policy.acquire(agent, exclude_family, difficulty=difficulty,
                          provider=provider, max_score=max_score,
                          affinity=affinity, hermes_only=hermes_only,
                          max_p95_ms=max_p95_ms, kind=kind, hold=hold)


def release(agent: str = "") -> None:
    """释放该 agent 占的模型（不释放的话别的 agent 用不到它）。"""
    policy.release(agent)


def renew(agent: str = "") -> bool:
    """续租。**干活的会话要周期性调它**，否则 2 分钟没心跳就被释放。

    返回 False 说明租约已经没了（被回收），调用方可以重新 acquire。
    """
    return policy.renew(agent)


def reap() -> int:
    """主动清理过期持有，返回清掉几个。"""
    return policy.reap()


def report_failure(model: str, provider: str = "", reason: str = "") -> int:
    """上报一次失败（设冷却）。给"自己起进程"的调用方用——
    `run_role` 和 `bridge._alloc_model` 拉起的是 hermes 子进程，
    llm 这一层看不到它失败，必须由调用方回报。返回冷却秒数。

    **收工期间一个字都不写。** 这条链上有多处 `if rc != 0: report_failure(...)`
    （`scripts/pipeline.py:1005` 等旧入口、
    `ops/checker.py:638`），而"收工时被我们叫停的会话"同样是 `rc != 0`
    （实测 `rc=-15`）。v3 的 `agents/session.py:run` 用 `killed_by_us` 自己挡了
    这一层，v2 没有等价守卫；装在写状态的地方，四处调用点一起生效。
    代价是极小的一类漏记：正好在收工瞬间真的 503 的模型不会被冷却——
    下一班进程自己会再撞一次并记上。反过来（把健康模型冷却掉）是
    "开局就没额度"，实测 2026-11-04 05:23:48 的 agent-conductor 就是这么死的。

    **上报载荷先脱敏。** `reason` 多半是上游原始输出的截断（调用方
    `out[:200]` 之类），可能带 api key / token / bearer 形状；它会经
    `policy.fail` 落进状态文件的 `last_fail` 并被 status/doctor 面
    读出。入口处统一过 `ports.obslog.redact`（与护栏/转录同一口径），
    密钥原文不进账本。`cool=N` / `429` / `resets in` 等冷却解析信号
    不命中脱敏模式，解析口径不变；model/provider 是标识不是载荷，
    原样传（脱敏会破坏冷却的兄弟键匹配）。
    """
    try:
        from agent_stack.runtime import shutdown as SHUTDOWN
        if SHUTDOWN.requested() is True:
            return 0
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到旗就按原来的行为写）
        pass
    from agent_stack.ports.obslog import redact
    return policy.fail(model, provider, redact(str(reason or "")))


def report_ok(model: str, provider: str = "") -> None:
    policy.ok(model, provider)


def policy_snapshot() -> dict:
    """给 doctor / status 看的策略状态（冷却、占用、排序）。"""
    return policy.snapshot()


# 上层只说"我要什么样的模型"，不需要懂排序表、难度档位、冷却状态、
# 哪家供应商在限速。实现在 catalog.py / probe.py，这里只做转出——
# 保持"对全系统只暴露这一个门"的契约。
#
#   select(tier="light", exclude_families=["qwen"])  要一个够用的、不要 qwen
#   select(best=True)                                要最强的
#   status()                                         谁在用 / 哪些可用 / 哪些过热
#   usage_report()                                   用了多少次、成功率、谁在用
#   refresh_health()                                 立刻探一轮存活
#
# **延迟导入**：catalog / probe 里带 `python -m` 的 CLI 入口，如果在
# service 顶层就把它们导进来，`python -m agent_stack.gateways.model.catalog` 会触发
# runpy 的 "found in sys.modules ... may result in unpredictable behaviour"。
# 每次调用多一次 sys.modules 查找，相对于一次模型调用可以忽略。
def select(spec: dict | None = None, **kw):
    import agent_stack.gateways.model.catalog as catalog
    return catalog.select(spec, **kw)


def release_agent(agent: str) -> None:
    import agent_stack.gateways.model.catalog as catalog
    catalog.release(agent)


def status(window_s: float | None = None, *, refresh: bool = False) -> dict:
    import agent_stack.gateways.model.catalog as catalog
    return catalog.status(window_s, refresh=refresh)


def catalog_rows(**kw) -> list[dict]:
    import agent_stack.gateways.model.catalog as catalog
    return catalog.rows(**kw)


def discover_models(**kw) -> dict:
    import agent_stack.gateways.model.catalog as catalog
    return catalog.discover(**kw)


def register_models(models: list[str], **kw) -> dict:
    import agent_stack.gateways.model.catalog as catalog
    return catalog.register(models, **kw)


def usage_report(window_s: float | None = None) -> dict:
    import agent_stack.gateways.model.catalog as catalog
    return catalog.usage_report(window_s)


def model_inventory(**kw) -> dict:
    """全部供应商 + 全部模型的总表（跨 gateway/nous/amd/nvidia/g4f/magpie）。"""
    import agent_stack.gateways.model.catalog as catalog
    return catalog.inventory(**kw)


def save_inventory(path: str = "", markdown: bool = False, **kw) -> dict:
    """生成并保存清单（JSON 或 Markdown）。"""
    import agent_stack.gateways.model.catalog as catalog
    return catalog.save_inventory(path, markdown, **kw)


def refresh_health(max_age_s: float = 1800, **kw) -> dict:
    import agent_stack.gateways.model.probe as probe
    return probe.refresh(max_age_s, **kw)


def health_of(model: str, provider: str = "") -> dict:
    import agent_stack.gateways.model.probe as probe
    return probe.info(model, provider)


def health_apply(results: dict | None = None) -> dict:
    import agent_stack.gateways.model.probe as probe
    return probe.apply_to_rank(results)


from agent_stack.runtime import capacity as _capacity
_capacity.set_api_pressure_reader(api_pressure)

__all__ = [
    "ERR", "Gateway", "providers", "pick", "chain", "family", "complete",
    "chat_as", "parse_json", "complete_json", "review", "health", "tier",
    "chat_capable", "providers_summary", "api_pressure",
    "token_mark", "tokens_since_mark", "tokens_since",
    "lease", "release_lease", "holders",
    "acquire", "release", "renew", "reap", "policy", "policy_snapshot",
    "report_failure", "report_ok",
    "select", "release_agent", "status", "catalog_rows", "discover_models",
    "register_models", "usage_report", "model_inventory", "save_inventory",
    "refresh_health", "health_of", "health_apply",
]
