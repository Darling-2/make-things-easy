"""调用策略：能力优先 + 冷却重试 + 并发去重。

用户要的策略（逐条对应实现）
--------------------------
1. **功能最强优先**：按 `config/model-rank.json` 的顺序调。
2. **连续撞墙且一段时间连不上**：给该条目设冷却（45s→120s→240s→420s；
   429 走自适应间距，见 fail）。
3. **同模型的另一供应商优先**：rank 表里同 group 的条目相邻，
   所以自然先试另一家，再降级到更弱的模型。
4. **换下去之后又反复撞墙**：冷却到期后条目重新可用，而它排名更前，
   于是**自动从表头重新开始**（不需要额外的"回到第一"逻辑——排序本身就是它）。
5. **不同 agent 同时运行用不同模型**：`acquire(agent)` 会跳过已被别的
   **活着的** agent 占住的条目。模型+供应商算一个条目，所以同模型的
   两个供应商可以同时给两个 agent 用。

为什么必须落到文件
------------------
bridge 是**非常驻**的（收到消息才起、处理完就退），agent 是独立进程。
进程内的 dict 管不了"两个 agent 同时跑"。所以状态放
`~/.hermes/state/model-policy.json`，读改写用 `fcntl.flock` 串行化。

租约怎么回收
------------
持有者记 pid。`_prune()` 会清掉 pid 已死或超过 TTL（默认 20 分钟）的持有——
否则一个被 SIGKILL 的 agent 会永久占住最强模型。
"""

from __future__ import annotations

import json
import os
import random
import re
import sys
from collections.abc import Callable


def _jitter_on() -> bool:
    """冷却 jitter 的总闸（默认开）。

    离线回归设 AGENT_STACK_SUPPLY_JITTER=0：测试断言的是确定性排序，
    随机宽度会让临界断言间歇翻转（2026-11-10 实测 test-policy 3 败）。
    对齐 AGENT_STACK_ECONOMY_ROUTING=0 的先例。"""
    return os.environ.get("AGENT_STACK_SUPPLY_JITTER", "1") != "0"
import time
from pathlib import Path

from agent_stack.ports import filelock as FILELOCK
from agent_stack.ports import process as PPROC
from agent_stack.ports.obslog import redact as _redact

from ... import config
from ...core import filecache
import agent_stack.gateways.model.failure as _FAILURE
from .rank_table import _norm_group, _rank_path, entries
import agent_stack.gateways.model.usage as usage

from .policy_scoring.tuning import (
    HOLD_TTL,
    HOLD_HEARTBEAT,
    STALE_AFTER,
    AFFINITY_MAX_WAIT,
    AFFINITY_TTL,
    COOLDOWN_STEPS,
    STATE_NAME,
    _affinity_wait,
    _cooldown_steps,
)

from .policy_scoring import (
    EXPECTED_ROUNDS,
    MID_BAND,
    MIN_RELI_SAMPLES,
    RELI_OK_FLOOR,
    RELI_PENALTY_PER_01,
    ROUNDS_BY_DIFFICULTY,
    SUSTAIN_PEN,
    SUSTAIN_TOK_PER_ROUND,
    _by_economy,
    _by_kind_rank,
    _by_latency,
    _by_pool_group,
    _by_reliability,
    _by_tier_preference,
    _daily_calls,
    _group_positions,
    _insufficient,
    _kind_rank_file,
    _platform_scope_penalty,
    _rank_keyed,
    _sustain_penalty,
)
import agent_stack.gateways.model.policy_scoring as _POLICY_SCORING

_POLICY_SCORING._bind_policy_module(sys.modules[__name__])

def _state_path() -> Path:
    d = config.HERMES / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d / STATE_NAME


def _lock_path() -> Path:
    return _state_path().with_suffix(".lock")


class _Locked:
    """读-改-写整段加锁。简单但够用：写的是一个小 json。"""

    def __enter__(self):
        self._f = open(_lock_path(), "w")
        FILELOCK.lock(self._f)
        return self

    def __exit__(self, *exc):
        try:
            FILELOCK.unlock(self._f)
        finally:
            self._f.close()
        return False


def _read() -> dict:
    try:
        return json.loads(_state_path().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（首次运行/坏文件都当空）
        return {}


def _write(d: dict) -> None:
    p = _state_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def key_of(model: str, provider: str) -> str:
    return f"{provider}::{model}"


# 排序表里的 `alive` 是**布尔**，但探测结果有四档（见 model-rank.json 的
# `_state_legend`）：ok / busy / no_key / gone。压成布尔会丢掉最要紧的区分：
#
#   busy    = 429/502/超时。**只是忙**，过一阵会回来。`models.json` 的
#             `_rules` 明确要求"链尾保留 1~2 个当前 busy 的强模型"。
#   no_key  = 这家没配密钥。**永远不会好**，重试多少次都一样。
#   gone    = 平台真下线 / 404 Function Not Found。同上。
#
# 所以"不可用"必须分两档：`busy` 只是排序靠后，`no_key`/`gone` 在**选人时
# 直接跳过**。排序只决定顺序，不排除；可用条目被占满时照样会一路滑到 no_key 上。
DEAD_STATES = ("no_key", "gone")


# 网关的 `paid_input_per_m` / `paid_output_per_m` 在 freellmapi 源码里
# 只被 `routes/analytics.ts` 用到，算 `est_savings`——"这些调用如果按挂牌价
# 买要花多少钱"。它不是计费依据，也拦不住任何请求。
#
# 所以**走网关不会产生费用**。
#
# 因此 `free_only` 默认 **关**：按 free 过滤会把能用的免费路线白白踢掉。
# 它只在"真的配了付费密钥"时才有意义，是个留给将来的开关，不是当前的守卫。
#
# 真正防付费的是 `providers.json` 的**声明范围**：范围之外的名字根本不会被路由。
_policy_cache: tuple[float, dict] | None = None


def _policy_cfg() -> dict:
    global _policy_cache
    p = config.CONFIG / "models.json"
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return _limits_policy({})
    if _policy_cache and _policy_cache[0] == mtime:
        return _limits_policy(_policy_cache[1])
    d = (config.models_cfg().get("policy") or {})
    _policy_cache = (mtime, d)
    return _limits_policy(d)


def _limits_policy(d: dict) -> dict:
    """限额面板覆盖 free_only / paid_allow。

    缓存的键是 models.json 的 mtime，所以**不能**把面板值塞进缓存——
    网页端改了面板、models.json 没动，缓存就会一直返回旧策略。
    """
    try:
        from agent_stack import limits as _L
        o = _L.overlay_models_policy()
        return {**d, "free_only": o["free_only"], "paid_allow": o["paid_allow"]}
    except Exception:  # noqa: BLE001  # noqa: swallow（面板不可用时保持 models.json）
        return dict(d)


def free_only() -> bool:
    """只允许 `free: true` 的条目。默认 **关**（见上面的说明）。"""
    return bool(_policy_cfg().get("free_only") or False)


def paid_allow() -> set[str]:
    """显式放行的模型名（`free_only` 开着时生效）。"""
    v = _policy_cfg().get("paid_allow") or []
    return {str(x) for x in v} if isinstance(v, list) else set()


# 免费模型有硬上限：最紧的是 rpd=20（一天 20 次）、rpm=1（一分钟 1 次）。
# 不看这两个的后果是**一头撞 429**——白烧一次调用，还占着并发额度。
# 更糟的是它看起来像"上游抖动"，于是被冷却，其实是自己打太狠。
#
# 判定用**本进程账本**（`usage`）的调用次数，所以是**下界**：
# 别的进程/别的地方（hermes、curl）打的量这里看不到。宁可保守也不用它
# 去做硬拦截——超过上限的条目只是**挪到候选末尾**，不是剔除：
# 真没别的可用时还得用它（否则返回 None 让调用方直接失败）。
def _recent_counts() -> tuple[dict, dict]:
    """最近 60s / 24h 每个模型的调用次数。

    **包含探活请求**（`include_probe=True`）：探活也是真发一次上游请求，
    一样消耗 rpm/rpd。不把它算进去的话，一轮全量探活就能把某个模型
    打到 429，而额度判定还以为它闲着。
    """
    try:
        r = {x["model"]: int(x.get("calls") or 0)
             for x in usage.by_model(60, include_probe=True)}
        d = {x["model"]: int(x.get("calls") or 0)
             for x in usage.by_model(86400, include_probe=True)}
        return r, d
    except Exception:  # noqa: BLE001  # noqa: swallow（账本坏了不能把选型搞挂）
        return {}, {}


def over_quota(e: dict, recent: dict | None = None,
               daily: dict | None = None) -> bool:
    """这条是不是已经打满自己的免费额度。

    `models.respect_provider_quota = false` 时一律答 False（不做本地额度判定）。
    默认开着：这不是自设额度，是上游 429 的现实——关掉只会让每次调用撞墙
    再退避，更慢、更贵，而且失败会被误记成模型不可靠从而影响后续选型。
    """
    try:
        from agent_stack import limits as _L
        if not _L.get("models.respect_provider_quota"):
            return False
    except Exception:  # noqa: BLE001  # noqa: swallow（面板不可用时保持额度判定）
        pass
    m = str(e.get("model") or "")
    rpm, rpd = e.get("rpm"), e.get("rpd")
    if not rpm and not rpd:
        return False
    if recent is None or daily is None:
        recent, daily = _recent_counts()
    if rpm and recent.get(m, 0) >= int(rpm):
        return True
    if rpd and daily.get(m, 0) >= int(rpd):
        return True
    return False


def _base_name(model: str) -> str:
    """剥掉路由前缀后的基名：ddgw/tinfoil/gpt-oss-120b → gpt-oss-120b。

    同一个权重的权重在不同上游会有不同的路线前缀；「这条路线免费吗」
    的判定要看的是权重，不是路线。"""
    return str(model or "").strip().rsplit("/", 1)[-1]


_base_cache: tuple[float, frozenset] | None = None


def _free_base_names() -> frozenset:
    """rank 表里 free:true 条目的基名集合（缓存跟随 rank 文件 mtime）。

    只读 entries() 的缓存口径，不额外扫盘；rank 文件变了下一个调用自动重算。
    """
    global _base_cache
    try:
        mtime = _rank_path().stat().st_mtime
    except Exception:  # noqa: BLE001  # noqa: swallow（没有 rank 表=没有免费依据）
        return frozenset()
    if _base_cache and _base_cache[0] == mtime:
        return _base_cache[1]
    names = frozenset(_base_name(e.get("model"))
                      for e in entries() if e.get("free") is True)
    _base_cache = (mtime, names)
    return names


def _paid(e: dict) -> bool:
    """这条会不会花钱。**缺字段按收费处理（fail-closed）。**

    原来是 fail-open：`if e.get("free") is not False: return False`——
    也就是"没说收费就当免费"。后果是将来有人往 rank 表里加一条付费模型、
    忘了写 `free: false`，它会被当成免费直接用上，而且**没有任何提示**。

    现在反过来：只有**显式** `free: true` 才算免费；缺字段、写错、写了个
    别的东西，一律按收费处理。`free_default: false` 的供应商还要求逐模型
    注册表明确 `free: true`，不接受 rank 快照背书。要放行个别条目，写进
    `policy.paid_allow`。

    为什么敢这么严：实测 717 条里 614 条本来就写了 `free: true`，
    补完剩下 69 条缺字段的之后，打开 `free_only` 只少了 **1 个还活着的模型**
    （其余 8 个是死的）。严一点几乎不损失能力，但堵住了"悄悄用上付费模型"。
    """
    provider_name = str(e.get("provider") or "")
    model = str(e.get("model") or "")
    if provider_name:
        import agent_stack.gateways.model.providers as _providers
        provider = _providers.all_providers().get(provider_name)
        if (provider is not None
                and isinstance(provider.spec, dict)
                and provider.spec.get("free_default") is False):
            return provider.meta(model).get("free") is not True
    if e.get("free") is True:
        return False
    m = model
    # 免费误伤修复：同一权重在**任何**上游路线已知免费（兄弟条目 free:true），本条目就不再按付费挡——兄弟路线才是真正在被用的那条，
    # 把这条路挡掉只是白白损失一个候选。出口闸（gateway.paid_block_reason）仍按**原名** fail-closed，
    # 真实按量计费路线不会因这里的放宽产生账单。
    if _base_name(m) in _free_base_names():
        return False
    if m.endswith(":free"):
        return False        # 上游目录的命名约定自带免费声明
    return m not in paid_allow()


def _supply_external() -> bool:
    """当前模型供给是否由外部网关（Magpie）负责。

    外部供给模式下：本地 probe 快照、本地冷却/失败计数都是**平行判据**，
    与 Magpie 基于真实响应的 Rest 打架（429 被三层放大）——所以关掉它们，
    只保留我方选模与预算。配置写坏/探活不过 → False（走本地保底）。
    """
    try:
        import agent_stack.gateways.model.magpie as _MAGPIE
        return bool(_MAGPIE.active())
    except Exception:  # noqa: BLE001  # noqa: swallow（能力配置读不到 = 本地保底）
        return False


def _fast_429() -> bool:
    """多路并发池开启时，把临时 429 当"几秒恢复"处理（短软冷却）。

    高频 agent 调用经常一秒撞 429、三秒就恢复；旧口径一次没给精确等待的
    429 就冻 15~45s，等于主动把可用供应踢出并发池。开启 supply_pool 后
    改为 3~8s 短冷却并随连续 429 缓慢升级，精确 `cool=N` / Retry-After
    仍优先。只读配置，不 import agents（分层锁）。
    """
    env = os.environ.get("AGENT_STACK_FAST_429", "").strip().lower()
    if env:
        return env not in ("0", "false", "no", "off")
    # 与 agents/supply_pool.enabled() 同口径：AGENT_STACK_SUPPLY_POOL 是池的
    # 总开关（env 优先于 agents.json）。不读它会出现「会话层按池模式跳过
    # 重试，账本层却还冻 15~120s」的开关分裂（审查 A2）；这里只读 env/配置，
    # 不 import agents（分层锁）。
    pool_env = os.environ.get("AGENT_STACK_SUPPLY_POOL", "").strip().lower()
    if pool_env:
        return pool_env not in ("0", "false", "no", "off")
    try:
        from agent_stack.runtime.paths import config_file
        d = json.loads(config_file("agents.json").read_text(encoding="utf-8"))
        return bool(((d or {}).get("supply_pool") or {}).get("enabled"))
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到配置 = 旧行为）
        return False


def is_role_routed(model: str) -> bool:
    """是不是外部网关的跨模型路由伪模型（`auto:*` / 排序表 `role_routed`）。

    用户口径（2026-12-26）：上层模型选取归我方，请求必须带明确模型 id，
    不把 `auto:*` 交给 Magpie 的 group rules / intent classifier 替我们
    跨模型选——那会破坏难度上限、跨家族盲审与预算可控。
    """
    m = str(model or "")
    if not m:
        return False
    if re.search(r"(?:^|/)auto:[A-Za-z]", m):
        return True
    try:
        return any(e.get("model") == m and e.get("role_routed")
                   for e in entries())
    except Exception:  # noqa: BLE001  # noqa: swallow（排序表读不到 = 按名字模式判）
        return False


def _dead(e: dict, *, external_supply: bool = False) -> bool:
    """这条是不是"重试也不会好"。缺字段时按可用处理（乐观，由冷却兜底）。

    优先看**探活快照**（`probe.state_of`）：那是"现在"的结论，
    而表里的 `alive`/`state` 是上次跑 probe 脚本时的快照，可能已经放了好几天。
    快照没有或过期了才退回表——乐观，由运行时冷却兜底。

    `external_supply=True`（Magpie 供给）：请求走 Magpie 的密钥与账号池，
    原 provider 的凭据和本地 probe 快照都不再是这条候选的死因——跳过它们，
    只保留排序表自己的 alive/state 快照。
    """
    if not external_supply:
        # **先判凭据，再判探活**：探活快照说"上游模型可用"只代表模型存在，不代表我们有 key。直连补全会先撞 401，而 401
        # 不在DOWN_CODES 里，complete() 会 break——一次都不换模型就整轮失败。这个判断必须排在 probe 之前，否则 probe
        # 里一条 state=ok 就会让无凭据的条目重新进入候选。
        #
        # 判的是 `endpoint` 而不是 provider 本身：注册表声明`egress: gateway`，nvidia/nous/amd
        # 的请求都改发本地网关，网关有GATEWAY_KEY，这些模型仍然可用。只有**整条链路都没凭据**才算死。
        import agent_stack.gateways.model.providers as _prov
        p = _prov.resolve(str(e.get("model") or ""),
                          str(e.get("provider") or ""))
        ep = p.endpoint
        if ep.needs_key and not ep.key:
            return True
    import agent_stack.gateways.model.probe_state as probe
    st = ("" if external_supply else
          probe.state_of(str(e.get("model") or ""),
                         str(e.get("provider") or "")))
    if st:
        return st in DEAD_STATES
    if bool(e.get("alive", True)):
        return False
    return str(e.get("state") or "") in DEAD_STATES


def _sibling_keys(model: str) -> list[str]:
    """同一个**模型名**的全部冷却键。

    为什么需要：`key_of` 用排序表里的 provider **标签**做键，而 `gateway`
    真正发请求时只按**模型名**解析供应商（`providers.resolve()` 只查名字）。
    于是 `custom::gpt-oss-120b` 和 `ovh::gpt-oss-120b` 是两个键，却是
    **同一个请求**——同一个 base_url、同一个模型名、同一个密钥。

    实测（2026-11-01，main @ 3f6750c）：`_candidates()` 返回的前 4 条候选
    **全是** `gpt-oss-120b`，只有 provider 标签不同；也就是一轮补全里
    4 次调用打的是同一个死请求。同一天的状态文件里
    `nemotron-3-ultra-550b-a55b` 在 3 个标签上分别记着 fails=33 / 12 / 11，
    冷却却互相不覆盖。

    注意：**只合并同名**。AMD 的 `Qwen3.8-27B` 与网关的 `qwen/qwen3.8-27b`
    名字不同、base_url 不同，是真的两个请求，必须分开记。
    """
    return [key_of(e["model"], e.get("provider") or "gateway")
            for e in entries() if e["model"] == model]


#: `_dead()` 的整表记忆：三个输入文件的签名不变就复用。
_dead_memo: dict[tuple, bool] = {}
_dead_memo_sig: tuple | None = None


def _dead_view():
    """返回本次选路用的 `is_dead(e)`：签名一致时复用上次整表结论。

    为什么需要：`_dead()` 每条候选都要判凭据（读 stack.env）和探活快照
    （读 health.json），排名表 1000+ 条时一次选路就是几千次 stat；而
    `choose_auditor` 还会在多个降级档里重复扫同一张表。结论只取决于
    "排名表 + 凭据/注册表 + 探活快照"这三份文件的签名，签名没变就该复用。
    条目自身的 `alive/state` 来自排名表，已包含在签名里。
    """
    global _dead_memo, _dead_memo_sig
    import agent_stack.gateways.model.probe_state as probe
    import agent_stack.gateways.model.providers as providers
    # 探活结论有 TTL（`state_of` 过期后按"未知"处理，退回排名表），
    # 所以签名必须带时间桶：否则长跑进程会一直拿 30 分钟前的快照当"现在"。
    ttl = float(probe.DEFAULT_TTL or 0)
    bucket = int(time.time() // ttl) if ttl > 0 else 0
    external = _supply_external()
    sig = (filecache.signature(_rank_path()),
           providers._config_sig(),
           filecache.signature(probe.STORE.path(probe.SNAPSHOT)),
           bucket, external)
    if _dead_memo_sig != sig:
        _dead_memo, _dead_memo_sig = {}, sig
    memo = _dead_memo

    def is_dead(e: dict) -> bool:
        ck = (str(e.get("model") or ""), str(e.get("provider") or ""))
        hit = memo.get(ck)
        if hit is None:
            hit = memo[ck] = _dead(e, external_supply=external)
        return hit

    return is_dead


# 任务拆得够细、够简单时，**不该用最强的模型**。持续运行要省额度：
# 写一个文件、跑一条命令、格式转换，用 40 分档的模型足够，用 51 分档是浪费。
#
# 上限的含义是"**能力在他和他之下**"：light 只考虑 score ≤ 40 的，
# 并且在其中挑**最靠上**的那个（够用里最好的），而不是挑最弱的——
# 最弱的那几个（MiniCPM 20~22 分）连格式都不稳。
# normal 从 47 抬到 52：47 会把 48~51 分的强模型（gpt-5.6-luna、gemini-3.8-pro、
# claude 等）全部挡在普通任务之外，而普通任务恰恰是项目的主力。light 仍保留
# 40 的省钱档；heavy 不设限。能力筛选交给 kind 排行和实测稳定性，不再用
# "普通任务不许用最强模型"这条经济假设。
DEFAULT_DIFFICULTY = {"light": 40.0, "normal": 52.0, "heavy": 100.0}




def _raw_cfg() -> dict:
    try:
        return json.loads(_rank_path().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（没有就用默认档位）
        return {}


def ceiling_for(difficulty: str) -> float | None:
    """难度 → 分数上限。空字符串/未知难度返回 None（不设限）。"""
    if not difficulty:
        return None
    d = dict(DEFAULT_DIFFICULTY)
    d.update({k: float(v) for k, v in (_raw_cfg().get("difficulty") or {}).items()})
    v = d.get(str(difficulty))
    return float(v) if v is not None else None








def _alive(pid: int) -> bool:
    if not pid:
        return False
    return PPROC.alive(pid)


def _prune(st: dict) -> dict:
    """清掉死掉/没心跳的持有。**必须做**，否则优质模型会被永久占住。

    两个判据，任一命中就释放：
      1. pid 不在了（进程退出/被杀）—— 立刻释放；
      2. 超过 HOLD_TTL 没续租（进程活着但不干活）—— 2 分钟后释放。

    第 2 条是关键。只看 pid 的话，"进程还在但会话停了"会永远占着模型；
    实测场景：bridge 卡在某个调用上、或者一个长期 shell 替 agent 持有。

    **只删 holds 里的这条记录，不碰任何会话状态**——那个 agent 可能随时
    重启，删了会话它就没法续上了。
    """
    now = time.time()
    holds = st.get("holds") or {}
    for agent in list(holds):
        h = holds[agent] or {}
        last = float(h.get("at") or 0)
        if not _alive(h.get("pid")) or (now - last) > HOLD_TTL:
            holds.pop(agent, None)
    st["holds"] = holds
    return st


def renew(agent: str = "") -> bool:
    """续租。**正在干活的会话要周期性调它**，否则 TTL 到了会被释放。

    返回 True 表示续上了；False 表示这条租约已经不在了（被回收或从未持有），
    调用方可以据此重新 acquire。
    """
    if not agent:
        return False
    with _Locked():
        st = _prune(_read())
        holds = st.get("holds") or {}
        if agent not in holds:
            return False
        holds[agent]["at"] = time.time()
        st["holds"] = holds
        _write(st)
    return True


def reap() -> int:
    """主动清理一次过期持有，返回清掉几个。给定时器/doctor 用。"""
    with _Locked():
        st = _read()
        before = len(st.get("holds") or {})
        st = _prune(st)
        after = len(st.get("holds") or {})
        if after != before:
            _write(st)
    return before - after


def snapshot() -> dict:
    st = _prune(_read())
    now = time.time()
    out = []
    for e in entries():
        k = key_of(e["model"], e.get("provider") or "gateway")
        rec = (st.get("entries") or {}).get(k) or {}
        cd = float(rec.get("cooldown_until") or 0)
        _h = next(((a, h) for a, h in (st.get("holds") or {}).items()
                   if (h or {}).get("key") == k), ("", {}))
        holder = _h[0]
        hb_age = (round(now - float((_h[1] or {}).get("at") or 0))
                  if holder else 0)
        out.append({
            "model": e["model"], "provider": e.get("provider") or "gateway",
            "score": e.get("score"), "src": e.get("score_src"),
            "family": e.get("family") or "",
            "cooling_for": max(0, round(cd - now)) if cd > now else 0,
            "fails": int(rec.get("fails") or 0),
            "held_by": holder,
            "hold_age": hb_age,
            "hold_stale": bool(holder and hb_age > STALE_AFTER),
        })
    return {"entries": out, "holds": st.get("holds") or {}}


def _available_pass(e: dict, *, hermes_only: bool, max_score: float | None,
                    exclude_family: str, provider: str, policy_cfg,
                    is_dead, only_free: bool) -> bool:
    """候选的资格过滤：hermes 会话走 _eligible，直连走本地规则。"""
    if hermes_only:
        return _eligible(e, max_score, exclude_family, provider, True,
                         policy_cfg, is_dead)
    if is_dead(e):
        return False                  # 没密钥/已下线：选了也一定失败
    if only_free and _paid(e):
        return False                  # 付费模型：默认不碰
    fam = str(e.get("family") or "")
    # **支持逗号分隔的多个家族**：双重盲审要求"第二个裁判既不是实现者的
    # 家族、也不是第一个裁判的家族"。原来只能排一个，于是第二次调用要么
    # 排不掉第一个裁判（可能又选中它，等于同一个模型判两遍），
    # 要么得在外面过滤候选——而过滤候选会让"降级顺序"失效。
    if exclude_family and fam.casefold() in _family_set(exclude_family):
        return False
    if provider and (e.get("provider") or "gateway") != provider:
        return False
    if max_score is not None and float(e.get("score") or 0) > max_score:
        return False
    return True


def _available_candidate(e: dict, st: dict, holds: dict, mine: dict,
                         agent: str, now: float, include_cooling: bool,
                         include_held: bool) -> tuple[dict, bool, bool] | None:
    """冷却/占用过滤并构造候选行；返回 (row, cooling, held) 或 None。"""
    k = key_of(e["model"], e.get("provider") or "gateway")
    rec = (st.get("entries") or {}).get(k) or {}
    cooling = float(rec.get("cooldown_until") or 0) > now
    if cooling and not include_cooling:
        return None
    holder = next((a for a, h in holds.items()
                   if (h or {}).get("key") == k and a != agent), "")
    if holder and not include_held:
        return None                   # 别的 agent 正在用，换一个
    row = {**e, "key": k, "mine": mine.get("key") == k}
    return row, cooling, bool(holder)


def available(agent: str = "", exclude_family: str = "",
              include_cooling: bool = False,
              provider: str = "", max_score: float | None = None,
              max_p95_ms: int = 0, kind: str = "",
              apply_order: bool = True,
              hermes_only: bool = False,
              include_held: bool = False) -> list[dict]:
    """按能力排序的可用条目。跳过：家族被排除 / 冷却中 / 被别的活 agent 占住。

    `provider` 限定只从某一家取——**这条很重要**：`hermes -m` 只会把模型名
    发给它自己配置的那个网关，给它传 AMD 的模型名会直接失败。所以凡是
    "拉起一个 hermes 会话"的路径（pipeline.run_role / bridge._alloc_model）
    必须 `provider="gateway"`；只有直连 HTTP 的 `llm.review/complete` 才能用别家。

    `max_p95_ms` 是**任务预算**（毫秒）。给了就按"单次调用不得超过预算的
    EXPECTED_ROUNDS 摊出来的单次上限压位——长回合任务必须这么传，否则会挑到一个
    "单次就要 47 秒、20 回合必然超时"的模型。短任务不传（默认 0 = 不判）。

    `apply_order=False` 只筛选候选不排序并标记 `available_now`；
    `hermes_only=True` 复用会话启动的上下文、网关目录与 Hermes provider 资格判定。
    `include_cooling/include_held` 供压力观测保留暂时不可用候选。
    """
    st = _prune(_read())
    now = time.time()
    holds = st.get("holds") or {}
    mine = holds.get(agent) or {}
    policy_cfg = _policy_cfg() if hermes_only else None
    only_free = (bool(policy_cfg.get("free_only")) if policy_cfg is not None
                 else free_only())
    recent, daily = _recent_counts() if apply_order else ({}, {})
    is_dead = _dead_view()
    out: list[dict] = []
    over: list[dict] = []                 # 打满自己额度的，排到最后而不是剔除
    for e in entries():
        if not _available_pass(e, hermes_only=hermes_only,
                               max_score=max_score,
                               exclude_family=exclude_family,
                               provider=provider, policy_cfg=policy_cfg,
                               is_dead=is_dead, only_free=only_free):
            continue
        picked = _available_candidate(e, st, holds, mine, agent, now,
                                      include_cooling, include_held)
        if picked is None:
            continue
        row, cooling, held = picked
        if apply_order:
            (over if over_quota(e, recent, daily) else out).append(row)
        else:
            row["available_now"] = not cooling and not held
            out.append(row)
    if not apply_order:
        return out
    return _order(out, max_p95_ms, max_score, kind) + over


def _order(rows: list[dict], max_p95_ms: int = 0,
           cap: float | None = None, kind: str = "",
           rounds: int = 0, difficulty: str = "normal") -> list[dict]:
    """候选排序的唯一口径：先按池子重算可用性，再按实测成功率压位，再按尾延迟压位。

    **`available()` 和 `acquire()` 必须都走这里。** 原来只有 `available()`
    走 `_by_reliability()`，而 `acquire()` 直接 `for e in entries()` 遍历
    原始表——于是"按实测成功率压位"这条对真正分配模型的那条路径**完全没生效**
    （实测 2026-11-02：纸面强、实际 27% 成功率的 `Qwen3.5-397B-A17B`
    照样能被租出去）。同一个策略写在两个地方，就一定会分叉。

    `cap` 是这一轮的能力上限。给了它就必须按**上限内的成员**重算组的可用性，
    否则难度档位会整条漏掉"可用性优先"这条契约（见 `_by_pool_group`）。
    调用方两处的 cap 必须和它们各自筛候选用的 cap 是同一个值——
    `available()` 传 `max_score`，`acquire()` 按 capped 两轮分别传。
    """
    rows = _by_pool_group(rows, cap)
    rows = _by_reliability(rows)
    if max_p95_ms > 0:
        rows = _by_latency(rows, max_p95_ms)
    # per-kind 排行主序：健康/延迟筛过之后，按该任务类型的榜单顺序排——code 看硬编码、review 看判断力、research 看长上下文。
    rows = _by_kind_rank(rows, kind)
    # 中档优先：先上够用的中档，高档留作"中档不行"时的升级；带闸门的审查调用（choose_auditor）在带内是稳定重排，裁判顺序不受影响。
    rows = _by_tier_preference(rows, kind, difficulty)
    # 平台偏好：同模型组内，限速型平台（NIM/AMD 式按模型独立计数）前置，共享池平台沉底——共享池 429 后同平台轮转是无效动作，
    # 限速型平台轮转等于新额度。
    if rows:
        try:
            rows = _platform_scope_penalty(rows)
        except Exception:  # noqa: BLE001  # noqa: swallow（平台偏好失败不拦路：硬闸还在）
            pass
    # 供给经验压位：从 calls.jsonl 学来的三股软力——模型间距（免费上游的限速节奏，别刚调完就再调）、供应商分散（同一家上游别短时间连打）、
    # 按任务类型的质量（同一模型做 review 常败做 code 很稳是常态）。只压位不剔除，放在最后：硬闸（冷却/过热/租约/配额）都已在前面生效。
    if rows:
        try:
            import agent_stack.gateways.model.supply as supply
            rows = supply.order_penalty(rows, kind)
        except Exception:  # noqa: BLE001  # noqa: swallow（供给层任何意外都不许影响选型：少压一位，闸还在）
            pass
        try:
            import agent_stack.gateways.model.rateplan as rateplan
            rows = rateplan.order_penalty(rows)
        except Exception:  # noqa: BLE001  # noqa: swallow（限速计划层同理：压位失败不拦路，出口硬闸还在）
            pass
        # 任务持续性（rounds>0 时）：撑不完本任务的条目沉到能撑的之后。
        if rows and rounds > 0:
            try:
                rows = _sustain_penalty(rows, rounds)
            except Exception:  # noqa: BLE001  # noqa: swallow（持续性只压位，不拦路）
                pass
    # 经济路由：默认不上高 rank，只有必要才用。
    rows = _by_economy(rows, kind, difficulty)
    return rows


def _family_set(exclude_family: str) -> set[str]:
    """`"a,b"` → {"a", "b"}。空串 → 空集（= 不排除任何家族）。

    统一 casefold：调用方可能传 `GPT-OSS` 或 `gpt-oss`，而 rank 表里
    family 的写法不保证大小写一致（换一个调用点就漏排一个家族）。
    """
    return {x.strip().casefold()
            for x in str(exclude_family or "").split(",") if x.strip()}


_egress_models_cache: tuple[float, set[str]] | None = None


def _egress_models() -> set[str] | None:
    """单一出口时，网关目录里登记过的模型名。读不到返回 None（不据此排除）。

    为什么 agent 会话需要这一层：`hermes -m X` **不会换模型**。如果 policy
    选了一个网关不认的名字（例如 Nous 的精确 ID），会话一启动就 404，
    整个角色白跑。API 路径有候选轮转可以兜底，会话路径没有——必须在
    选型阶段就把"目录里没有"的名字排除。

    用 `config/model-catalog.json` 的快照而不是每次发 HTTP：选型是热路径，
    不能因为网关短暂抖动就选不出模型。快照由 `build-model-catalog.py`
    每日重建；运行时 404 冷却仍是最终兜底。文件缺失或为空时 fail-open，
    宁可让运行时冷却处理，也不要把全部模型误杀。
    """
    global _egress_models_cache
    p = config.CONFIG / "model-catalog.json"
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return None
    if _egress_models_cache is not None and _egress_models_cache[0] == mtime:
        return _egress_models_cache[1]
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        names = {str(m.get("model")) for m in d.get("models") or []
                 if m.get("model") and str(m.get("src") or "") == "gateway-catalog"}
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到就不据此排除）
        return None
    if not names:
        return None
    _egress_models_cache = (mtime, names)
    return names


def catalog_models() -> set[str] | None:
    """单一出口时网关注册过的模型名；`None` = 不知道（不据此排除）。

    公开包装：调度顾问等**单次调用、不轮转**的路径需要先确认名字在目录里，
    否则选中一个 404 名字既浪费一次调用，又让"模型参与调度"看起来像没发生。
    仍然复用 `_egress_models()` 的 mtime 缓存，不另开一份快照。
    """
    return _egress_models()


def _provider_allows_paid(e: dict) -> bool:
    """这条所属的**供应商**有没有显式开启付费。

    用户口径（2026-11-06）："完全杜绝使用付费模型的可能，默认不用，
    除非特别开启对应供应商的。" free_only 全局拦 + 这里供应商粒度放行：
    只有 providers.json 里写了 `"allow_paid": true` 的那家，它的非 free
    条目才可能进候选。只对 `_paid(e)` 为真的少数条目调用（免费条目在
    调用方短路），不进热路径。
    """
    try:
        import agent_stack.gateways.model.providers as _prov
        return _prov.resolve(str(e.get("model") or ""),
                             str(e.get("provider") or "")).allow_paid
    except Exception:  # noqa: BLE001  # noqa: swallow（解析不出 = 没开洞，宁可拦错也不漏放）
        return False


HERMES_MIN_CONTEXT = 64000


def _hermes_eligible(e: dict) -> bool:
    # Hermes 启动前硬校验 64K；未知上下文按不满足处理，避免会话根本没起。
    try:
        ctx = int(e.get("ctx") or 0)
    except (TypeError, ValueError):
        ctx = 0
    if ctx < HERMES_MIN_CONTEXT:
        return False
    # `hermes -m X` 只发给自己配置的 provider；统一 gateway 出口下必须按
    # endpoint 判断，不能按原 provider 声明误杀。
    import agent_stack.gateways.model.providers as _prov
    if _prov.egress_name():
        _names = _egress_models()
        if _names is not None and str(e.get("model") or "") not in _names:
            return False
    pname = str(e.get("provider") or "")
    real = _prov.get(pname) if pname else None
    hp = real.endpoint.hermes_provider if real is not None else ""
    if not hp:
        hp = _prov.hermes_provider_of(e["model"])
    return bool(hp)


def _eligible(e: dict, cap: float | None, exclude_family: str,
              provider: str, hermes_only: bool = False,
              policy_cfg: dict | None = None,
              dead_check: Callable[[dict], bool] | None = None) -> bool:
    # 没密钥/已下线的条目**不进候选**。放在这里而不是只放在排序里，是因为
    # `acquire()` 是"从表头往下取第一条能用的"——排序只决定顺序、不排除，
    # 前面的都被占/冷却时它会一路滑到 no_key 上，把死模型租给调用方。
    if (dead_check or _dead)(e):
        return False
    if (bool((policy_cfg if policy_cfg is not None else _policy_cfg())
             .get("free_only")) and _paid(e)
            and not _provider_allows_paid(e)):
        return False                      # 付费模型不进候选（见 free_only 的说明）
    # 跨模型路由伪模型（`role_routed`）不再进候选。用户口径是"上层模型选取和调整归我方"，把选模交给外部网关的 auto:* 会绕过难度上限、
    # 跨家族盲审和预算控制。默认路径不选中，出口也拒绝（gateway）。
    if e.get("role_routed"):
        return False
    if cap is not None and float(e.get("score") or 0) > cap:
        return False
    if exclude_family and (str(e.get("family") or "").casefold()
                           in _family_set(exclude_family)):
        return False
    if provider and (e.get("provider") or "gateway") != provider:
        return False
    if hermes_only and not _hermes_eligible(e):
        return False
    return True


def _free_now(st: dict, e: dict, now: float, agent: str) -> tuple[bool, float]:
    """这条现在能不能给这个 agent 用。返回 (可用, 冷却剩余秒数)。"""
    k = key_of(e["model"], e.get("provider") or "gateway")
    rec = (st.get("entries") or {}).get(k) or {}
    left = float(rec.get("cooldown_until") or 0) - now
    if left > 0:
        return False, left
    for a, h in (st.get("holds") or {}).items():
        if a != agent and (h or {}).get("key") == k:
            return False, 0.0
    return True, 0.0


def _should_set_affinity(st: dict, affinity: str, e: dict) -> bool:
    """这次选中的模型要不要写成新的亲和？

    **只有在原来那个"没了"的时候才改**，理由：
      - 别的 agent 临时借用另一个模型（因为首选被占/冷却），不该改掉
        整个角色的偏好——否则偏好会被"顺手"漂走，再也回不去。
      - 首选模型只是冷却时更不该改：等它恢复后要能自己回去。
    实测踩过：第二个 agent 拿了次优，把亲和覆盖了，结果"重启回到原模型"
    这条直接失效。

    真正该改的情况只有两种：从来没记过；或者原来那个已经从排序表里消失/死了。
    """
    rec = (st.get("affinity") or {}).get(affinity) or {}
    m0 = str(rec.get("model") or "")
    if not m0:
        return True
    p0 = str(rec.get("provider") or "gateway")
    if m0 == e["model"] and p0 == (e.get("provider") or "gateway"):
        return True                      # 就是它，刷新时间戳
    old = next((x for x in entries()
                if x["model"] == m0 and (x.get("provider") or "gateway") == p0),
               None)
    # 偏好不能保护一个**反复失败**的模型：旧模型连续失败 ≥3 次后，
    # 新会话实际切到了一个能用的模型，就应该把偏好迁过去；否则下一轮
    # 又先撞旧模型，形成"失败-冷却-再失败"的长期空转（实测 o3-mini 单日
    # 失败 54 次）。只是被别的 agent 临时占用（fails=0）时仍保留偏好。
    _old_rec = (st.get("entries") or {}).get(key_of(m0, p0)) or {}
    if int(_old_rec.get("fails") or 0) >= 3:
        return True
    # 判"还在不在"必须和 `_eligible` 同一个口径：用 `_dead`，不是 `alive`布尔。`alive=false` 里有一档是
    # `busy`（只是现在忙，过一会回来），它不是"死了"。
    if old is not None and not _dead(old):
        return False                     # 原来那个还在（含暂时 busy），保留偏好
    return True                          # 真的消失了 / no_key / gone，改


def _take(st: dict, e: dict, agent: str, hold: bool, capped: bool,
          cap: float | None, affinity: str, now: float) -> dict:
    k = key_of(e["model"], e.get("provider") or "gateway")
    if hold and agent:
        st.setdefault("holds", {})[agent] = {"key": k, "pid": os.getpid(),
                                             "at": now}
    if affinity and _should_set_affinity(st, affinity, e):
        st.setdefault("affinity", {})[affinity] = {
            "model": e["model"], "provider": e.get("provider") or "gateway",
            "at": now}
    _write(st)
    return {**e, "key": k, "within_cap": bool(capped),
            "cap": cap if cap is not None else None}


def _affinity_identity(st: dict, affinity: str):
    """取亲和记录与归一化的模型/供应商标识（缺省值与原内联一致）。"""
    rec = (st.get("affinity") or {}).get(affinity) or {}
    m0 = str(rec.get("model") or "")
    p0 = str(rec.get("provider") or "gateway")
    return rec, m0, p0


def _affinity_resolve(st: dict, affinity: str, cap: float | None,
                      exclude_family: str, provider: str,
                      hermes_only: bool, rounds: int,
                      policy_cfg: dict | None,
                      dead_check: Callable[[dict], bool] | None):
    """亲和候选的前置校验：记录存在、未过期、条目仍在、失败未超阈值、
    通过资格与剩余额度检查。任一不过返回 None，否则返回 (m0,p0,e0)。"""
    rec, m0, p0 = _affinity_identity(st, affinity)
    if not m0:
        return None
    if time.time() - float(rec.get("at") or 0) > AFFINITY_TTL:
        return None
    e0 = next((x for x in entries()
               if x["model"] == m0
               and (x.get("provider") or "gateway") == p0), None)
    if e0 is None:
        return None
    rec0 = (st.get("entries") or {}).get(key_of(m0, p0)) or {}
    if int(rec0.get("fails") or 0) >= 3:
        return None
    if not _eligible(e0, cap, exclude_family, provider, hermes_only,
                     policy_cfg, dead_check):
        return None
    if rounds > 0 and _insufficient(e0, rounds, _daily_calls()):
        return None
    return m0, p0, e0


def _try_affinity(agent: str, affinity: str, cap: float | None,
                  exclude_family: str, provider: str, hold: bool,
                  hermes_only: bool = False, rounds: int = 0,
                  policy_cfg: dict | None = None,
                  dead_check: Callable[[dict], bool] | None = None
                  ) -> tuple[dict | None, float]:
    """先试"上次用的那个"。返回 (条目 | None, 冷却剩余秒数)。

    冷却剩余不为 0 表示"它只是暂时在冷却"——调用方据此决定是等还是切。
    `rounds`（任务持续性）：亲和模型的剩余额度撑不完本任务时**本次割爱**——
    粘住一个半途断粮的模型，比切走重 prime 上下文代价更大（与难度上限
    否决亲和同一逻辑家族）。
    """
    with _Locked():
        st = _prune(_read())
        resolved = _affinity_resolve(
            st, affinity, cap, exclude_family, provider, hermes_only,
            rounds, policy_cfg, dead_check)
        if resolved is None:
            # 无记录/过期/消失/连续失败≥3/不满足资格或额度：正常重选。
            # 偏好记录仍保留，等它恢复并被重新选中时再刷新。
            return None, 0.0
        m0, p0, e0 = resolved
        ok, left = _free_now(st, e0, time.time(), agent)
        if ok:
            # 走到这里说明 _eligible 已经通过，所以 capped=True 成立
            return _take(st, e0, agent, hold, True, cap,
                         affinity, time.time()), 0.0
        return None, left


from .policy_scoring import escalation as _ESC
ESCALATION_MAX_SHARE = _ESC.ESCALATION_MAX_SHARE
ESCALATION_STAGES = _ESC.ESCALATION_STAGES
escalation_stage_ok = _ESC.escalation_stage_ok
escalation_quota_remaining = _ESC.escalation_quota_remaining
escalation_allowed = _ESC.escalation_allowed
dynamic_escalation_decision = _ESC.dynamic_escalation_decision


def claim_escalation(topic: str, stage: str, *,
                     same_error_streak: int = 0,
                     observed_calls: int = 0,
                     dynamic: bool = False,
                     leverage_score: float = 0.0,
                     uncertainty_score: float = 0.0,
                     zero_gain_streak: int = 0,
                     foundation_support: float = 0.0) -> dict:
    """Record one topic call and grant/deny the escalation slot atomically."""
    key = str(topic or "").strip() or "unknown"
    with _Locked():
        st = _prune(_read())
        table = st.get("escalation_topics")
        table = dict(table) if isinstance(table, dict) else {}
        row = table.get(key) if isinstance(table.get(key), dict) else {}
        try:
            calls = int(row.get("calls") or 0)
            escalated = int(row.get("escalated") or 0)
        except (TypeError, ValueError):  # noqa: swallow（坏历史计数从零重计，不放开配额）
            calls, escalated = 0, 0
        try:
            observed = max(0, int(observed_calls or 0))
        except (TypeError, ValueError):  # noqa: swallow（坏观测调用数忽略，不放开配额）
            observed = 0
        calls = max(calls, observed)
        extra = {}
        if dynamic:
            extra = _ESC.dynamic_claim(
                stage, calls, escalated, same_error_streak,
                leverage_score, uncertainty_score, zero_gain_streak,
                foundation_support)
            allowed = bool(extra.get("consume_slot"))
        else:
            allowed = escalation_allowed(calls, escalated, stage=stage,
                                         same_error_streak=same_error_streak)
        calls += 1
        if allowed:
            escalated += 1
        table[key] = {"calls": calls, "escalated": escalated}
        st["escalation_topics"] = table
        _write(st)
    return {"stage": str(stage or "").strip().lower(), "topic": key,
            "allowed": allowed, "slot": "high" if allowed else "economy",
            "topic_calls": calls, "escalated_calls": escalated,
            "share": round(escalated / max(1, calls), 4),
            "quota_share": ESCALATION_MAX_SHARE, **extra}


def acquire_stage(agent: str = "", *, stage: str, topic: str = "",
                  same_error_streak: int = 0, exclude_family: str = "",
                  difficulty: str = "", provider: str = "",
                  affinity: str = "", hermes_only: bool = False,
                  max_p95_ms: int = 0, kind: str = "",
                  hold: bool = True) -> dict | None:
    """Acquire with an escalation slot; denied slots fall back to the normal economy pool."""
    claim = claim_escalation(topic, stage,
                             same_error_streak=same_error_streak)
    chosen_diff = "" if claim["allowed"] else (difficulty or "normal")
    got = acquire(agent, exclude_family, hold=hold, provider=provider,
                  difficulty=chosen_diff, max_score=None, affinity=affinity,
                  hermes_only=hermes_only, max_p95_ms=max_p95_ms, kind=kind)
    if isinstance(got, dict):
        got = {**got, "escalation": claim}
    return got


def acquire(agent: str = "", exclude_family: str = "",
            hold: bool = True, provider: str = "",
            difficulty: str = "", max_score: float | None = None,
            affinity: str = "", hermes_only: bool = False,
            max_p95_ms: int = 0, kind: str = "", stage: str = "",
            topic: str = "", same_error_streak: int = 0) -> dict | None:
    """取一个可用的模型。

    三件事按顺序：
      1. **亲和优先**：`affinity`（比如 "executor"）上次用的模型如果还能用，
         直接用它——切换模型要重新 prime 上下文，代价比"换个更强的"大得多。
      2. 它只是短暂冷却（≤ AFFINITY_MAX_WAIT）→ **等它**，不切走。
      3. 否则按能力排序选，并把选中的记成新的亲和。

    `difficulty` 给能力上限（light/normal/heavy）；上限内没有可用的会向上放宽。
    `hold=True` 会占住这条，**并发 agent 因此拿到不同模型**。
    `max_p95_ms` 见 `available()`：长回合任务要传，否则会挑到单次就超预算的模型。
    **任务持续性**（difficulty 推出轮数预估）：剩余额度撑不完整个任务的候选
    会整体排在能撑完的之后——外部长任务不再被分给半途断粮的模型；亲和模型
    撑不完时本次割爱（保留偏好，额度重置后自动回位）。
    """
    if stage:
        return acquire_stage(agent, stage=stage, topic=topic,
                             same_error_streak=same_error_streak,
                             exclude_family=exclude_family,
                             difficulty=difficulty, provider=provider,
                             affinity=affinity, hermes_only=hermes_only,
                             max_p95_ms=max_p95_ms, kind=kind, hold=hold)
    cap = max_score if max_score is not None else ceiling_for(difficulty)
    rounds = ROUNDS_BY_DIFFICULTY.get(difficulty, 0)
    eligibility_policy = _policy_cfg()
    dead_check = _dead_view()

    # 1) 亲和
    if affinity:
        got, wait = _try_affinity(agent, affinity, cap, exclude_family,
                                  provider, hold, hermes_only, rounds,
                                  eligibility_policy, dead_check)
        if got:
            return got
        # 2) 只是冷却中 → 等它，别切
        _aw = _affinity_wait()
        if _fast_429():
            # 并发池模式：亲和只是偏好，不为了等一路供应空转 45s
            _aw = min(_aw, 8)
        if 0 < wait <= _aw:
            time.sleep(min(wait + 1, _aw + 1))
            got, _ = _try_affinity(agent, affinity, cap, exclude_family,
                                   provider, hold, hermes_only, rounds,
                                   eligibility_policy, dead_check)
            if got:
                return got

    # 3) 按能力排序选
    with _Locked():
        st = _prune(_read())
        now = time.time()
        # **和 `available()` 用同一套排序**。策略写两份就一定会分叉。
        #
        # cap 必须**逐轮**传进去：第一轮在上限内搜，第二轮放宽到全表。
        # 排序口径要用"这一轮会搜到的池子"重算可用性，所以两轮的有序表不同——
        # 共用一份会把第一轮的组键按全表算，busy 的条目就能顶着兄弟组上位。
        recent, daily = _recent_counts()
        for capped in ((True, False) if cap is not None else (False,)):
            _cap = cap if capped else None
            # **先过滤再排序**，与 `available()` 完全同一个池子。
            #
            # 过滤分三类，顺序与 `available()` 一致：
            #   · 静态不合格（死/付费/家族/供应商/难度上限）→ 不进池；
            #   · 冷却中/被别人占住 → 不进池（和 available 一样不参与排序）；
            #   · 本地额度打满 → 单独一档，排在所有正常候选之后（不剔除）。
            # 这样 acquire 取到的就是 available 看到的"第一条"，两条路径
            # 不会再因为下标错位而选出不同模型，也不会先去撞一条已打满
            # 额度的条目、白烧一次 429。
            normal: list[dict] = []
            over_entries: list[dict] = []
            for e in entries():
                if not _eligible(e, _cap, exclude_family, provider,
                                 hermes_only, eligibility_policy, dead_check):
                    continue
                ok, _ = _free_now(st, e, now, agent)
                if not ok:
                    continue
                if over_quota(e, recent, daily):
                    over_entries.append(e)
                else:
                    normal.append(e)
            for bucket in (normal, over_entries):
                if not bucket:
                    continue
                for e in _order(bucket, max_p95_ms, _cap, kind, rounds,
                                difficulty):
                    return _take(st, e, agent, hold, capped, cap, affinity,
                                 now)
        return None


def release(agent: str = "") -> None:
    if not agent:
        return
    with _Locked():
        st = _prune(_read())
        (st.get("holds") or {}).pop(agent, None)
        _write(st)


def forget_affinity(prefix: str = "") -> int:
    """删掉某个前缀的亲和记录。返回删除条数。

    亲和是**偏好**不是**占用**：它只影响同一会话槽下次先试谁，不应该在
    项目结束后继续留在状态文件里。topic 关闭时用它清 `ws:<topic>:` 的记录；
    也用于一次性清理历史上的 `role:*` 全局亲和。
    """
    if not prefix:
        return 0
    with _Locked():
        st = _prune(_read())
        aff = st.get("affinity")
        if not isinstance(aff, dict):
            return 0
        keys = [k for k in aff if str(k).startswith(prefix)]
        for k in keys:
            aff.pop(k, None)
        if keys:
            _write(st)
        return len(keys)


def take(agent: str, e: dict, affinity: str = "") -> dict:
    """把**指定的**一条记成这个 agent 的持有。

    给上层选型接口（`catalog.select`）用：那条路自己做了过滤和排序
    （等级 / 排除厂商 / 过热降权），最后只需要把选中的条目"占住"，
    不需要 `acquire()` 再按排序表挑一遍。
    """
    with _Locked():
        st = _prune(_read())
        return _take(st, e, agent, bool(agent), False, None, affinity, time.time())


def _bad_model_reason(reason: str) -> bool:
    """这条失败是不是"模型输出本身不可用"（不是限流/网络抖动）。

    只认明确信号：音频标签、canned 垃圾、空正文、坏 HTML、两次 JSON 解析
    失败。不能用模糊的 `error in reason`——任务正文里本来就有 error 这个词。
    """
    t = str(reason or "").lower()
    return any(k in t for k in (
        "<audio", "canned", "bad_body", "empty", "json-parse",
        "返回空内容", "音频标签", "不是合法 json", "没有返回可解析",
    ))


def _cooldown_keys(model: str, provider: str, reason: str) -> tuple[str, list[str]]:
    """冷却作用的所有条目键：本键 + 同模型兄弟标签 + 共享池同厂活模型。"""
    k = key_of(model, provider or "gateway")
    keys = [k] + [x for x in _sibling_keys(model) if x != k]
    # 共享池语义：Mistral 组织级这类全厂商共用限额的家，429 意味着**池**被打满——只冷当前模型，下一个候选还在同一池里，立刻又撞。
    # 同平台的全部活模型一起进冷却（NIM/AMD 这类按模型独立计数的平台不受影响：换同平台模型就是新额度，轮转照常）。
    try:
        import agent_stack.gateways.model.rateplan as _RP
        if ("429" in str(reason or "")
                and _RP.scope_of(provider or "gateway") == "shared"):
            _prov = str(provider or "gateway")
            keys += [key_of(e.get("model"), _prov) for e in entries()
                     if e.get("alive", True)
                     and str(e.get("provider") or "gateway") == _prov]
            keys = list(dict.fromkeys(keys))
    except Exception:  # noqa: BLE001  # noqa: swallow（scope 查不到=按单模型冷却）
        pass
    return k, keys


def _explicit_cooldown_s(ev, reason: str) -> int:
    """上游/计划层明确给出的冷却秒数（cool=N / Retry-After / resets in）。"""
    text = str(reason or "")
    m_cool = re.search(r"cool=(\d+)", text)
    if m_cool:
        return min(max(int(m_cool.group(1)), 2), 3600)
    if ev.retry_after_s:
        # 上游自己给的恢复时间：Retry-After / "resets in ~6 min" /
        # "try again in 30 seconds"。有精确值就不走猜测阶梯。
        return min(max(int(ev.retry_after_s), 2), 3600)
    # 兜底兼容旧的 resets-in 解析（_FAILURE 没覆盖到的写法）。
    m_reset = re.search(
        r"resets?\s+in\s+~?\s*(\d+)\s*(min|minute|minutes|s|sec|secs|seconds)",
        text, re.I)
    if not m_reset:
        return 0
    _n = int(m_reset.group(1))
    _unit = m_reset.group(2).lower()
    return min(max(_n * 60 if _unit.startswith("min") else _n, 2), 3600)


def _rate_limit_cooldown(rec: dict, model: str, cool: int, fast: bool) -> int:
    """限流（429）冷却：精确值优先，否则按供给层实际安全间距/退避阶梯。"""
    if cool:
        # 上游/计划层明确给了恢复时间（Retry-After、resets in、cool=N）：
        # 精确优先、不抖，不能被自适应间距覆盖。
        return cool
    rn_now = int(rec.get("rate_fails") or 0) + 1
    if fast:
        # 并发池：短暂 429 只软等 3~8s，连续撞墙才缓慢升级
        try:
            import agent_stack.gateways.model.supply as _SUP
            sp = float(_SUP.spacing_s(model) or 0)
        except Exception:  # noqa: swallow（并发池间距读不到记0，429退避退回3到8秒的软等公式）
            sp = 0.0
        base = max(3.0, min(8.0, (sp or 4.0) * 0.6))
        w = int(min(45, base * (1.6 ** max(0, rn_now - 1))))
        if _jitter_on():
            w = max(2, int(w * (0.8 + random.random() * 0.4)))
        return w
    try:
        import agent_stack.gateways.model.supply as _SUP
        sp = float(_SUP.spacing_s(model) or 0)
    except Exception:  # noqa: swallow（供给层读不到退回出厂 45s：冷却照设，只是少了自适应）
        sp = 0.0
    w = int(max(15, min(120, sp * 1.25))) if sp else 45
    # jitter ±20%（业界标配：指数退避+jitter，Portkey/AI Advances
    # 2026）：多 topic 撞同一上游时若冷却宽度全等，会同一秒一起
    # 到期重试——惊群把刚恢复的上游再打挂。
    if _jitter_on():
        w = int(w * (0.8 + random.random() * 0.4))
    return w


def _rpd_rate_cooldown(model: str, provider: str, rn: int, fast: bool,
                       w: int) -> int:
    """RPD 感知（2026-11-12）：rateplan 声明了 rpd 的家（OpenRouter 免费层
    50/天、Groq 1000/天），分钟级 429 冷却只会反复撞墙直到当日重置——
    冷却拉长到重置点（精确值不抖，封顶 24h）。只在**当日第 3 次起**的 429
    才升级：单次 429 多半是 RPM 抖动（把 groq 冻到午夜是灾难），连续撞墙
    才是额度见底的证据。
    """
    try:
        import agent_stack.gateways.model.rateplan as _RP
        _rc = _RP.rpd_cooldown_seconds(model, provider or "gateway")
        if _rc and rn >= (6 if fast else 3):
            w = max(w, min(_rc, 86400))
    except Exception:  # noqa: BLE001  # noqa: swallow（计划层读不到：按原宽度冷却）
        pass
    return w


def _failure_cooldown(n: int, step: int, steps: list, cool: int,
                      ev, reason: str) -> int:
    """非限流失败的冷却宽度：阶梯 + jitter + 404/无响应/坏回答/长隔离升级。"""
    w = cool if cool else steps[step]
    if not cool and _jitter_on():
        # 同上：阶梯冷却也 jitter ±20%（Retry-After/计划窗的精确
        # cool 不抖——那是上游的明确指示，不是我们猜的）。
        w = int(w * (0.8 + random.random() * 0.4))
    if not cool and "http 404" in str(reason or "").lower():
        # 404 = 模型 id 在这家不存在（id 漂移/下架），是**配置错误**不是抖动：首败即长冻 4h（不抖），等探测重建 rank 表自然复活。
        # 宽度盖过通用 12 连败隔离的启动成本。
        w = max(w, 14400)
    # **真无响应的升级**：连续 3 次失败且最近一次是超时/无首 token，从 5 分钟起翻倍，封顶 1 小时。之前超时混在通用阶梯里要等到第 12
    # 次（约 7 分钟一轮）才长隔离——"真没响应也不会关"由此而来。一次超时仍只按普通短冷却，不误杀偶发慢。
    if ev.kind == _FAILURE.UNRESPONSIVE and n >= 3:
        w = max(w, min(3600, 300 * (n - 2)))
    # **坏回答的持久隔离**：429 是"忙"，等几十秒就好；但一个模型连续 6 次返回音频标签 / 空正文 / 无法解析的 JSON，就不是抖动，
    # 而是这条上游路径真的给不出东西。从第 6 次起逐步拉长到 6 小时；成功一次 n 清零，自动回归。
    if n >= 6 and _bad_model_reason(reason):
        w = max(w, min(6 * 3600, 900 * (n - 5)))
    elif n >= 12:
        # 成功一次 n 清零，自动回归。
        w = max(w, min(6 * 3600, 600 * (n - 11)))
    return w


def fail(model: str, provider: str = "", reason: str = "") -> int:
    """记一次失败并设冷却。返回**这个条目**的冷却秒数。

    冷却会覆盖同一模型名的所有标签（见 `_sibling_keys`）——否则换个标签
    又打同一个死请求，等于没冷却。

    **`cool=N` 精确冷却**（2026-11-06 起）：reason 里带 `cool=N` 时直接
    冷却 N 秒，不走阶梯。两个来源——上游 429 的 `Retry-After` 头
    （gateway 解析后写进错误串）、本地限速计划闸的窗口剩余
    （rateplan.gate）。"这次该等多久"上游说了算 / 计划算了，比任何猜测
    都准：Retry-After=5 却被阶梯冻 180 秒，是白白少用一个可用模型。

    **落账脱敏在这里收口**（第九批）：`reason` 多半是上游原始输出截断，
    可能带 api key / token / bearer 形状。冷却信号（`cool=N`、`429`、
    `resets in`、404、坏回答标记）一律按**原文**解析，解析口径不变；
    只有写进状态文件 `last_fail` 的那份先过 `ports.obslog.redact`
    （与护栏/转录同一口径）再截 200 字——先脱敏后截断，密钥跨
    200 字边界也不会漏半截。收口放在落账处而不是各调用方：
    `report_failure` 入口脱敏只覆盖它一条路，直调本函数的
    complete_json / checker / dispatch 等路径此前原样进账本，
    并被 status/doctor 面读出。model/provider 是标识不是载荷，
    原样做键（脱敏会破坏兄弟键匹配）；`report_failure` 的入口
    脱敏保留作纵深，重复脱敏幂等。

    **外部供给模式（Magpie 在线）不写本地冷却**（2026-12-26）：Magpie 按
    真实响应分类并维护 Rest（为什么休息、何时再试），本地再记一遍冷却等于
    两套判据互相放大（429 被三层放大）。证据看 `/api/providers` 与
    `/v1/magpie/route`；Magpie 探活失败回退直连时这里自动恢复本地保底。
    """
    if _supply_external():
        return 0
    stored_reason = _redact(str(reason or ""))[:200]
    k, keys = _cooldown_keys(model, provider, reason)
    ev = _FAILURE.classify(reason or "")
    if ev.kind == _FAILURE.CONTEXT_OVERFLOW:
        # 上下文/请求体超长是调用方该压缩或裁剪输入，不是模型故障：不冷却。
        return 0
    is_rate = ev.kind == _FAILURE.RATE_LIMITED or "429" in str(reason or "")
    cool = _explicit_cooldown_s(ev, reason)
    fast = _fast_429()
    wait = 0
    with _Locked():
        st = _prune(_read())
        ents = st.setdefault("entries", {})
        now = time.time()
        steps = _cooldown_steps()
        for kk in keys:
            rec = ents.setdefault(kk, {})
            n = int(rec.get("fails") or 0) + 1
            step = min(n - 1, len(steps) - 1)
            # **429 是限流，不是"挂了"。** 免费上游多数只限速：该等多久
            # 用供给层学到的**实际安全间距**（429 前的间隔分位），不再
            # 一刀切"至少 180 秒"——那会把只限 1 次/秒的家冻住 3 分钟，
            # 利用率白白掉一半。有 `cool=N` 就用精确值（Retry-After/计划窗）。
            #
            # 限流**不再累加 `fails`**（连续失败计数只留给真故障）。限流次数单独记在 `rate_fails` 里，只用于 RPD 耗尽升级判断。
            if is_rate:
                rn = int(rec.get("rate_fails") or 0) + 1
                w = _rate_limit_cooldown(rec, model, cool, fast)
                w = _rpd_rate_cooldown(model, provider, rn, fast, w)
                rec.update({"fails": int(rec.get("fails") or 0),
                             "rate_fails": rn, "cooldown_until": now + w,
                             "last_fail": stored_reason, "last_at": now})
                ents[kk] = rec
                if kk == k:
                    wait = w
                continue
            w = _failure_cooldown(n, step, steps, cool, ev, reason)
            rec.update({"fails": n, "rate_fails": 0,
                         "cooldown_until": now + w,
                         "last_fail": stored_reason,
                         "last_at": now})
            ents[kk] = rec
            if kk == k:
                wait = w
        _write(st)
    return wait


def ok(model: str, provider: str = "") -> None:
    """一次成功 → 清掉失败计数（冷却不动，已经过期就自然失效）。

    同样覆盖所有标签：一个标签通了就说明这个请求是通的，别的标签不该还挂着
    上一次的冷却。**没有任何记录时不写盘**——成功是热路径，每次都落盘会把
    SD 卡写满。
    """
    k = key_of(model, provider or "gateway")
    with _Locked():
        st = _prune(_read())
        ents = st.setdefault("entries", {})
        touched = False
        for kk in [k] + [x for x in _sibling_keys(model) if x != k]:
            rec = ents.get(kk) or {}
            if (rec.get("fails") or rec.get("rate_fails")
                    or rec.get("cooldown_until")):
                rec["fails"] = 0
                rec["rate_fails"] = 0
                rec["cooldown_until"] = 0
                ents[kk] = rec
                touched = True
        if touched:
            _write(st)


def cooling_left(model: str, provider: str = "") -> float:
    """这个模型此刻的冷却剩余秒数（0=不在冷却）。

    给候选环用：环是快照（available 取的时候大家都活着），并发伙伴可能在
    快照之后把某条打进冷却——环内每次尝试前复查一次，已知在冷却的就不
    硬跑（2026-11-15 用户口径）。只读状态文件，不落盘不加锁。
    """
    try:
        st = _read()
        rec = (st.get("entries") or {}
               ).get(key_of(model, provider or "gateway")) or {}
        return max(0.0, float(rec.get("cooldown_until") or 0) - time.time())
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到=当作没在冷却，少跳过不误杀）
        return 0.0


def next_ready_in() -> float:
    """最早解除冷却还要多久。全都可用时返回 0。"""
    st = _prune(_read())
    now = time.time()
    waits = []
    for e in entries():
        k = key_of(e["model"], e.get("provider") or "gateway")
        rec = (st.get("entries") or {}).get(k) or {}
        cd = float(rec.get("cooldown_until") or 0)
        if cd > now:
            waits.append(cd - now)
    return min(waits) if waits else 0.0


def __getattr__(name: str):
    if name == "KIND_RANK_FILE":
        return _kind_rank_file()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
