"""模型供应商注册表。

为什么要这一层
--------------
2026-10-30 之前，"模型从哪来"是**隐式**的：代码里写死一个 gateway_url，
模型名形如 `vendor/model`。加第二家供应商（AMD Radeon）时你会发现：
没有地方能表达"这个名字属于另一家、要发到另一个 base_url、用另一个密钥"。

现在每家是一个 provider，`gateway` 按模型名解析出 provider 再发请求。

两家供应商的差异（都是 openai 兼容协议，但细节不同）
--------------------------------------------------
| | gateway（FreeLLMAPI） | amd（Radeon） |
|---|---|---|
| 模型名 | `vendor/model` | `Qwen3.8-27B`（无斜杠） |
| 限速 | 全链共享额度 | **按模型的并发上限**，超了 429 |
| 特殊 | — | 5 个模型不是 chat（systemone/audio/解析） |

"按模型并发上限"这条决定了路由策略：撞 429 时**换模型**比等同一个模型有效。

密钥不在这里
------------
`config/providers.json` 只有 base_url 和 `key_env`（环境变量名）；
真密钥在 `config/private/secrets.env`（或旧版 `config/stack.env`，均已 gitignore）。
doctor 有一条"配置文件无明文密钥"，
就是为了防止有人图省事把 key 写进 json。
"""

from __future__ import annotations

import json
from pathlib import Path

from ... import config
from ...core import filecache


def _registry_path() -> Path:
    return config.CONFIG / "providers.json"


#: `resolve()` 的记忆：(model, provider) → Provider。签名一变整表丢弃。
_resolve_cache: dict[tuple[str, str], Provider] = {}
_resolve_sig: tuple | None = None
#: 注册表签名 → 联合签名（避免每次 resolve 都重算 key_file 的 stat）。
_sig_pair: tuple | None = None


def _config_sig() -> tuple:
    """决定 `resolve()` 结论的联合签名：注册表 + stack.env + 各 key_file。

    key_file 必须在里面：nous 的 OAuth token 每小时刷新一次，文件一变
    "端点是否可用"就变，缓存不能跨过它。
    """
    global _sig_pair
    reg_sig = filecache.signature(_registry_path())
    if _sig_pair is not None and _sig_pair[0] == reg_sig:
        return _sig_pair[1]
    parts = [reg_sig, *(filecache.signature(p) for p in config.secret_files())]
    for spec in (load().get("providers") or {}).values():
        kf = (spec or {}).get("key_file") or {}
        if kf.get("path"):
            parts.append(filecache.signature(Path(str(kf["path"])).expanduser()))
    sig = tuple(parts)
    _sig_pair = (reg_sig, sig)
    return sig


def load() -> dict:
    """供应商注册表。**按文件签名缓存**（见 `core/filecache` 的 docstring）：
    候选链一长，这里每个候选都会被读到一两次，实测占掉选路耗时的一半。
    返回的是**共享只读**对象——只许读，不许就地改（要改自己 copy）。
    """
    reg = filecache.json_view(_registry_path(), None)
    if isinstance(reg, dict) and reg:
        return reg
    return {"default": "gateway",
            "providers": {"gateway": {"kind": "openai",
                                      "base_url": config.gateway_url(),
                                      "key_env": "GATEWAY_KEY",
                                      "models": []}}}


def _secret(env_name: str) -> str:
    """经 config.secret 读密钥（环境变量 → private/secrets.env → stack.env）。**不打印、不写日志。**"""
    name = str(env_name or "").strip()
    return config.secret(name) if name else ""


class Provider:
    def __init__(self, name: str, spec: dict) -> None:
        self.name = name
        self.spec = spec or {}

    @property
    def base_url(self) -> str:
        return str(self.spec.get("base_url") or "").rstrip("/")

    @property
    def key(self) -> str:
        """密钥。两种来源：环境变量（key_env）或 json 文件（key_file）。

        `key_file` 是给 nous 用的：它的凭证是 OAuth token，存在
        `~/.hermes/shared/nous_auth.json` 里，而且**每小时过期、由 hermes 刷新**。
        所以每次调用都现读，不能在进程里缓存——缓存了就会在过期后一直失败。
        """
        kf = self.spec.get("key_file") or {}
        if kf.get("path"):
            try:
                p = Path(str(kf["path"])).expanduser()
                d = json.loads(p.read_text(encoding="utf-8"))
                return str(d.get(str(kf.get("field") or "access_token")) or "")
            except Exception:  # noqa: BLE001  # noqa: swallow（key_file读不到返回空串，上层按无密钥走其它provider）
                return ""
        return _secret(str(self.spec.get("key_env") or ""))

    @property
    def hermes_provider(self) -> str:
        """`hermes --provider` 要用的名字。空 = hermes 用不了这家。

        这条很关键：`hermes -m X` 只会把 X 发给**它自己配置的 provider**。
        AMD 是直连，没有 hermes provider，所以给它传模型名一定失败。
        """
        return str(self.spec.get("hermes_provider") or "")

    @property
    def is_default(self) -> bool:
        """是不是注册表声明的**默认供应商**（名字解析不到时发给谁）。

        原来写成"没有静态模型表就是默认"，于是 g4f/magpie 这类动态来源
        也被标成"兜底"，doctor 里看起来像有三四个默认入口——事实上只有
        `default` 字段那一个。动态与否看 `dynamic`，别混。
        """
        return self.name == default_name()

    @property
    def dynamic(self) -> bool:
        """模型表是**动态**的：要问它的 `/v1/models`，不写死在 providers.json。

        为什么需要这个标记：反代类来源（g4f :8080、magpie :3425）的模型
        跟着上游变，写死一份就等于每天都过期。但它们没有静态表，
        `resolve()` 按名字永远匹配不到——只能靠调用方显式指定 provider。
        见 `resolve()` 的说明。
        """
        return bool(self.spec.get("dynamic"))

    @property
    def role(self) -> str:
        """这家在这套系统里是什么角色。

        `provider`（默认）—— 真的提供模型，是选型的候选来源。
        `manager`  —— **模型管理软件**（magpie），不是模型源。它可能也开一个
                      OpenAI 兼容口，但里面是 `auto:planner` 这类选择器。
                      把它当供应商会让"一共接了几家"这个数字失真，
                      也会让 discover 把选择器当模型收编。
        `router`   —— 同上，只是历史叫法（保留兼容）。

        判据不是猜的：magpie 和 freellmapi/g4f/omniroute 一起出现在
        `scripts/priv-exec` 的 ALLOWED 白名单里——那是**管理动作**的目标。
        """
        r = str(self.spec.get("role") or "")
        if r:
            return r
        return "router" if self.spec.get("router") else "provider"

    @property
    def router(self) -> bool:
        """这家不提供模型，只替你选一个（`role` 的兼容读法）。"""
        return self.role in ("router", "manager")

    @property
    def is_source(self) -> bool:
        """是不是"模型来源"——只有来源才进模型清单、才参与 discover。"""
        return self.role == "provider"

    @property
    def keyless(self) -> bool:
        """这家**不需要密钥**（本地反代常见）。显式声明，不要靠"key 为空"推断：
        密钥缺失是故障，免密钥是设计。两者在 doctor 里应该看起来不一样。
        """
        return bool(self.spec.get("keyless"))

    @property
    def needs_key(self) -> bool:
        """这家在协议上要求密钥。免密钥声明覆盖它。"""
        if self.keyless:
            return False
        return bool(self.spec.get("key_env") or self.spec.get("key_file"))

    @property
    def allow_paid(self) -> bool:
        """这家**显式允许**用付费模型（缺省 False）。

        用户口径（2026-11-06）："完全杜绝使用付费模型的可能，默认不用，
        除非特别开启对应供应商的。" `free_only`（默认开）拦所有非
        `free: true` 的条目；这里是**供应商粒度**的开洞——哪天接了家按量
        付费的供应商、想让它的付费模型可用，就在它的条目里写
        `"allow_paid": true`。选型（policy._eligible）与出口硬闸
        （gateway 的 PAID_BLOCKED）都认它，两处口径一致。
        """
        return bool(self.spec.get("allow_paid"))

    @property
    def metered(self) -> bool:
        """这家是否**按量计费**——付费硬闸只拦按量计费的直连供应商。

        自动判定：`direct`（不经过免费聚合出口，请求带着这家的凭据直接
        出网）+ `needs_key`（有自己的凭据）。llmhub 这类聚合器的统一 key
        没有按次计费，它的"挂牌收费"条目实际走免费上游，拦它只会误伤
        （2026-11-06 实测 graceful-stop 的 fixture 模型就被误拦）。
        可用 spec 里 `"metered": true/false` 显式覆盖——想把 llmhub 的
        挂牌收费条目也拦掉，就给 gateway 条目写 `metered: true`。
        """
        if "metered" in self.spec:
            return bool(self.spec.get("metered"))
        return bool(self.direct and self.needs_key)

    @property
    def direct(self) -> bool:
        """这家**直连**：即使注册表声明了全局出口（egress），请求也从自己
        的 base_url 出。

        为什么需要：egress=gateway 的前提是"网关认识这家"——llmhub 有对应
        上游才会路由。magpie（:3425）2026-11-06 起按用户决定升级为**主要
        模型供应商**（role=provider），它的伪模型名只存在于 magpie 自己的
        /v1/models 里，导向网关只会 404。直连破坏的只是"物理上都从 :3001
        走"这一条：密钥仍是 stack.env 的 key_env、限速仍走 rateplan（闸在
        `_Client.post`，对一切出口生效）、记账仍按自己的名字——单一口径
        没有被破坏，例外是**显式声明**的，doctor/文档可见。
        """
        return bool(self.spec.get("direct"))

    @property
    def endpoint(self) -> "Provider":
        """真正发请求用的接入点。

        两层规则，按顺序：

        1. **全局单一出口**：注册表写了 `egress: gateway` 时，除路由器
           （magpie 这类）与显式 `direct: true` 的供应商外，所有 provider
           的请求都改发到网关。这不是"缺密钥才兜底"，是**设计**——用户
           要求所有模型只走一个入口，密钥、限速、探活、记账只有一套口径。
           直连的 base_url/key 仍然保留在注册表里，只用于目录发现和回退。
        2. **单家 fallback**：没有全局出口时，自己需要密钥却没有、又声明了
           `fallback`，就沿 fallback 走（nvidia → gateway）。

        **模型元数据仍留在原 provider**：family/tier/score 描述的是模型，
        不是 HTTP 端点。所以这里只换连接参数，不换 `name`，
        调用方拿到的仍是 `nvidia`，记账、冷却、家族判断都不变。
        """
        p = self
        target = str(load().get("egress") or "")
        if target and target != p.name and not p.router and not p.direct:
            q = all_providers().get(target)
            if q is not None:
                p = q
        seen = {p.name}
        while p.needs_key and not p.key:
            nxt = str(p.spec.get("fallback") or "")
            q = all_providers().get(nxt) if nxt else None
            if q is None or q.name in seen:
                break          # 没声明 / 名字写错 / 环：保持原样，由调用方报错
            seen.add(q.name)
            p = q
        return p

    @property
    def priority(self) -> int:
        """名字冲突时的优先级。大的优先。

        为什么要优先级：`gpt-4o` 这类名字在网关和 g4f 里都有，但它们是
        完全不同的东西（一个是正经 API，一个是抓取路由）。谁也别想靠
        "先声明"这种隐式顺序决定路由——显式写下来。
        """
        try:
            return int(self.spec.get("priority") or 50)
        except (TypeError, ValueError):
            return 50

    def models(self, chat_only: bool = True) -> list[str]:
        out = []
        for m in (self.spec.get("models") or []):
            if not isinstance(m, dict):
                continue
            if chat_only and not m.get("chat", True):
                continue
            out.append(str(m.get("id") or ""))
        return [m for m in out if m]

    def meta(self, model: str) -> dict:
        for m in (self.spec.get("models") or []):
            if isinstance(m, dict) and str(m.get("id") or "") == model:
                return m
        return {}

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<Provider {self.name} {self.base_url}>"


_cache: dict | None = None


#: 注册表签名 → Provider 对象表。**必须随 providers.json 失效**：
#: 原来只判 `_cache is None`，改完注册表（新增一家供应商）当前进程永远
#: 看不到新条目，必须重启才生效——与"改配置立即生效"的规矩直接冲突。
_cache: dict | None = None
_cache_sig: tuple | None = None
#: 模型名 → 声明它的 Provider（按 priority 从高到低）。`resolve()` 原来
#: 每个候选都把 46 家供应商的模型表重扫一遍（一次选路 2.4 万次），
#: 候选链到 1000+ 条时这就是 300ms 起的固定开销。
_index: dict | None = None
_index_sig: tuple | None = None


def all_providers() -> dict[str, Provider]:
    global _cache, _cache_sig
    sig = filecache.signature(_registry_path())
    if _cache is None or _cache_sig != sig:
        reg = load()
        _cache = {name: Provider(name, spec)
                  for name, spec in (reg.get("providers") or {}).items()}
        _cache_sig = sig
    return _cache


def _model_index() -> dict:
    """模型名 → [Provider]，同一模型多家声明时按 priority 降序。"""
    global _index, _index_sig
    sig = filecache.signature(_registry_path())
    if _index is None or _index_sig != sig:
        idx: dict[str, list[Provider]] = {}
        for p in sorted(all_providers().values(), key=lambda x: -x.priority):
            for m in p.models(chat_only=False):
                idx.setdefault(m, []).append(p)
        _index, _index_sig = idx, sig
    return _index


def default_name() -> str:
    return str(load().get("default") or "gateway")


def egress_name() -> str:
    """全局单一出口的供应商名。空 = 各家按自己的 base_url 直连。

    2026-11-02 起注册表写 `egress: gateway`：用户要求"所有模型都走网关"，
    nvidia 不再直连。保留这个函数而不是把 gateway 写死在 `endpoint` 里，
    是因为"统一出口"和"默认供应商"是两件事：默认供应商决定**名字解析不到
    时发给谁**，出口决定**所有请求从哪里出网**。以后要换出口（比如换个
    聚合器）只改注册表一行。
    """
    return str(load().get("egress") or "")


def egress() -> "Provider | None":
    """单一出口对应的供应商对象。没配置返回 None。"""
    name = egress_name()
    return all_providers().get(name) if name else None


def get(name: str) -> Provider | None:
    """按名字取一个**真实注册**的供应商。没注册返回 None。

    注意与 `resolve()` 的区别：`resolve()` 会兜底到默认供应商，
    这个不会。排序表里的 provider 标签有两类——真实供应商（gateway/nous/
    amd/nvidia/g4f/magpie）和聚合器背后的上游标签（custom/ovh/kilo…），
    后者不是供应商，`get()` 对它们返回 None，调用方据此决定怎么兜底。
    """
    return all_providers().get(str(name or ""))


def resolve(model: str, provider: str = "") -> Provider:
    """模型名 → 供应商（按 `_config_sig()` 记忆，改配置立刻失效）。

    为什么在**这一层**记忆：`_dead()` 每个候选都问一次"这条有没有凭据"，
    一次选路（1000+ 候选）会把同一个模型解析上千遍。解析本身要判
    priority、判端点可用性（读 stack.env / OAuth token），实测占掉
    `choose_auditor` 的大半耗时——而它只取决于注册表与凭据文件，
    这两样都有签名可判。`key` 属性仍然每次现读，token 过期照旧生效。

    **`provider` 给了就先信它**，前提是它真的注册过。这是唯一能让"没有静态
    模型表"的供应商可达的方式：`g4f`（:8080 反代，272 个模型）和
    `magpie`（:3425）的模型名是动态发现的，不写进 providers.json，
    所以按名字永远匹配不到它们——只能靠调用方显式指定。

    没给 `provider`（或给的标签不是真供应商，比如 `custom`/`ovh`）时，
    退回原来的口径：先按各家声明过的模型名精确匹配，都不中则落到默认
    供应商（本地网关聚合了多家上游，任何 `vendor/model` 都发过去）。

    这条兜底很重要：排序表里 209 条记录挂着 `custom`/`ovh`/`kilo` 这类
    **上游标签**，它们不是供应商，必须继续走默认网关，行为不能变。
    """
    global _resolve_cache, _resolve_sig
    sig = _config_sig()
    if _resolve_sig != sig:
        _resolve_cache, _resolve_sig = {}, sig
    ck = (model, provider or "")
    hit = _resolve_cache.get(ck)
    if hit is not None:
        return hit
    p = _resolve(model, provider)
    _resolve_cache[ck] = p
    return p


def _resolve(model: str, provider: str = "") -> Provider:
    if provider:
        p = all_providers().get(provider)
        if p is not None:
            return p
    # 按 priority 从高到低找：名字同时被多家声明时，优先级高的赢。
    # 没有优先级的话就只能靠 providers.json 的书写顺序，那是隐式契约——
    # 以后有人把 g4f 挪到前面，`gpt-4o` 就会静默换一个实现。
    #
    # **可用性优先于声明**（2026-11-06）：配 key 即活的供应商（groq/mistral/…）
    # 声明了与网关目录同名的模型后，单遍会**劫持名字**——resolve 返回 groq，
    # `_dead` 判"没 key=死"，网关那份同名免费模型被整个挤出候选（实测
    # `gpt-oss-120b` 就这么丢的）。所以：
    #   第一遍只认**端点可用**的声明者（keyless、或凭据已配、或经出口/回退
    #   拿到了凭据）；这一遍走完还没人中，**默认供应商先出手**——它的
    #   `models: []` 是兜底目录（什么名字都接），端点可用时优先于"声明了
    #   但死了"的竞争者；最后才退回老口径（声明了哪怕死了也返回，让上层
    #   按 401/403 报错），key 一配，声明者立刻按优先级接管。
    declared = _model_index().get(model) or []
    _default = all_providers().get(default_name())
    for usable_only in (True, False):
        for p in declared:
            if usable_only:
                ep = p.endpoint
                if ep.needs_key and not ep.key:
                    continue              # 声明了但端点不可用：兜底/第二遍再说
            return p
        if usable_only and _default is not None:
            ep = _default.endpoint
            if not (ep.needs_key and not ep.key):
                return _default           # 兜底目录可用：别让死声明劫持名字
    name = default_name()
    return all_providers().get(name) or Provider(name, {})


def family(model: str, provider: str = "") -> str:
    """模型家族。跨家族盲审靠它——**同一个模型必须始终同族**。

    实测意义：AMD 的 `Qwen3.8-27B` 和网关的 `qwen/qwen3.8-27b` 是同一个
    底座模型。如果把它们当两个家族，盲审就会用"同一个模型"给自己打分，
    self-preference bias 就回来了。

    **顺序：rank 表 → 注册表 meta → 名字兜底。**

    为什么 rank 表必须排第一：`providers.json` 只声明了 AMD/NVIDIA 等少数
    静态模型，网关（`models: []`）什么都不声明。于是 `gpt-oss-120b` 会被
    兜底成它自己、`openai/gpt-oss-120b` 被切成 `openai`——同一个底座裂成
    三个家族，`exclude_family` 一个都排不掉。2026-11-02 实测就是这个形状。
    rank 表逐条带 family（717/717），且 `policy.entries()` 已在读表时把
    组内别名归一（`GPT OSS 120B` 与 `openai/gpt-oss-120b` 都是 `gpt-oss`）。

    `provider` 只用于"rank 表和注册表都没有"的动态来源（g4f/magpie）：
    传它是为了让 `resolve` 走对那一家再查 meta。
    """
    m = str(model or "").strip()
    if not m:
        return ""
    # 直接读低层排序表模块：不经过 policy，避免 providers ↔ policy 导入环。
    try:
        import agent_stack.gateways.model.rank_table as _rank_table
        rows = _rank_table.entries()
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到表就往下走）
        rows = []
    for e in rows:
        if e.get("model") == m and e.get("family"):
            return str(e["family"])
    low = m.casefold()
    for e in rows:
        if str(e.get("model") or "").casefold() == low and e.get("family"):
            return str(e["family"])
    try:
        meta = resolve(m, provider).meta(m)
    except Exception:  # noqa: BLE001  # noqa: swallow（注册表坏了用名字兜底）
        meta = {}
    if meta.get("family"):
        return str(meta["family"])
    # **名字兜底也要按底座归一到同一个短名**：rank 表里没有的别名
    # （`qwen-3.8-27b` vs `qwen/qwen3.8-27b`）如果直接返回整段名字，
    # 跨家族盲审会把同一个底座拆成两个家族，self-preference 就回来了。
    low = m.lower().replace("_", "-").replace(".", "-")
    for fam in ("claude", "gpt-oss", "gpt-5", "gpt-4", "o3", "o4",
                "gemini", "deepseek", "kimi", "qwen", "glm", "nemotron",
                "llama", "mistral", "mixtral", "gemma", "phi", "granite",
                "yi", "grok", "minimax", "step", "poolside", "dots", "ling",
                "mimo", "solar", "command", "codestral", "starcoder",
                "jamba", "dbrx", "zamba", "palmyra", "sea-lion"):
        if fam in low:
            return fam
    return m.split("/")[0] if "/" in m else m


def tier(model: str) -> str:
    """strong / fast / ''（未知）。用于按任务挑强弱。"""
    return str(resolve(model).meta(model).get("tier") or "")


def hermes_env() -> dict[str, str]:
    """spawn hermes 时要注入的环境变量（供应商密钥）。

    hermes 的自定义 provider 用 `key_env: GATEWAY_KEY` 声明"密钥从这个环境
    变量读"，所以起子进程时必须把它带上。不带的话 provider 在、密钥空，
    hermes 会**静默回退到别家**——看起来成功了，其实没走这家。

    **单一出口时只注入出口的密钥。** 2026-11-02 起所有会话都走 `llmhub`；
    如果仍然把 AMD_API_KEY / 直连密钥也塞进环境，某个地方残留
    `--provider amd` 就会静默绕过网关，重新长出一条直连路径。少给一个
    变量，分叉就没法发生。
    """
    eg = egress()
    if eg is not None:
        name = str(eg.spec.get("key_env") or "")
        v = _secret(name) if name else ""
        return {name: v} if name and v else {}
    out: dict[str, str] = {}
    for p in all_providers().values():
        name = str(p.spec.get("key_env") or "")
        if name:
            v = _secret(name)
            if v:
                out[name] = v
    return out


def hermes_provider_of(model: str) -> str:
    """这个模型能不能被 `hermes -m` 用；能就返回 provider 名。

    **必须按 endpoint 取**，不能按原 provider 取。统一出口后，nous/amd/
    nvidia 的会话也必须走 `llmhub`；否则 `hermes --provider nous` 会绕过
    网关直连，出现"API 走网关、agent 会话走直连"两套口径——这正是上一版
    的隐蔽分叉。endpoint 为空时行为不变。
    """
    return resolve(model).endpoint.hermes_provider


def chat_capable(model: str) -> bool:
    m = resolve(model).meta(model)
    return bool(m.get("chat", True))


def describe() -> list[dict]:
    """给 doctor / status 用的摘要（不含密钥）。

    `has_key` 的口径：**没声明 key_env / key_file 的供应商不需要密钥**，
    算 True，不是 False。原来一律 `bool(p.key)`，于是本地反代 g4f
    （`http://127.0.0.1:8080/v1`，keyless）被 doctor 报成
    "有供应商缺密钥（该家的模型会全部失败）"——而它当时是 200 在跑的。
    误报比漏报更糟：它会把真问题淹掉，也会让人去"修"一个没坏的东西。
    """
    out = []
    for p in all_providers().values():
        needs_key = bool(p.spec.get("key_env") or p.spec.get("key_file"))
        ep = p.endpoint
        out.append({
            "name": p.name,
            "base_url": p.base_url,
            "has_key": bool(p.key) or not needs_key,
            # `fallback`：直连缺密钥时改走的接入点（如 nvidia → gateway）。
            # `usable`：**这条链路现在真的能发请求**（自己或 fallback 有凭据）。
            # doctor 用 has_key 报"直连没配"，用 usable 决定是否算故障——
            # 两者混用会让"已自动改走网关"被误报成红的。
            "fallback": str(p.spec.get("fallback") or ""),
            "usable": bool(ep.key) or not ep.needs_key,
            "route": ep.name,
            "chat_models": len(p.models(chat_only=True)),
            "all_models": len(p.models(chat_only=False)),
            "default": p.is_default,
            "dynamic": p.dynamic,
            "role": p.role,
            "router": p.router,
            "keyless": p.keyless,
            "priority": p.priority,
            # 这家自己**声明**的 hermes provider（注册表层，不含出口重定向）。
            "hermes": bool(p.spec.get("hermes_provider")),
            # 这家声明的 hermes provider 名字。doctor 展示用。
            "hermes_name": str(p.spec.get("hermes_provider") or ""),
            # **agent 会话实际会用的** hermes provider：按 endpoint 取。
            # 单出口时所有来源都是网关的 `llmhub`；这和 `hermes` 不同，
            # 正是它防止"API 走网关、会话走直连"的隐蔽分叉。
            "hermes_route": ep.hermes_provider,
            # 全局单一出口（空 = 各家直连）。doctor 用它决定怎么报错：
            # 有出口时只有出口那条链路的凭据是必需的。
            "egress": egress_name(),
        })
    return out
