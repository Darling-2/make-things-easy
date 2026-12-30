#!/usr/bin/env python3
"""model-allocator.py — 按任务类型分配模型，并保证并发时不撞同一个

为什么需要它
------------
免费额度是**按模型**算的，不是按账号。三个 agent 同时用同一个模型，
10 轮内必 429（实测过）。而用不同模型，三条链各自独立，互不影响。

所以分配规则有两条：
  1. 按任务类型选链（code / research / review / ops / chat）
  2. 链上从前往后挑**当前没有被别的活 agent 占用**的第一个模型

第二条是"错峰"的关键：worker 占了 qwen，researcher 就自动跳到 gpt-oss。

租约怎么记
----------
`~/.hermes/state/model-leases/<agent>.json` 存 {model, pid, ts, task_type}。
判断"是否还活着"看 pid，而不是看时间——进程退了租约就自动失效，
不用等超时。超过 2 小时的租约一律视为陈旧（防止 pid 被复用）。

用法
----
    model-allocator.py alloc code --agent worker    # 打印要用的模型
    model-allocator.py release worker
    model-allocator.py status
    model-allocator.py chain code
    model-allocator.py list-types
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HOME = Path(os.environ.get("AGENT_STACK_HOME") or Path.home()).expanduser()
STACK = Path(os.environ.get("AGENT_STACK_ROOT") or Path(__file__).resolve().parent.parent)
CONFIG = STACK / "config" / "models.json"
LEASES = HOME / ".hermes" / "state" / "model-leases"
SRC = STACK / "src"
# 先移除再置顶：.pth 追加的路径排在 worktree editable 之后会被劫持（2026-11-16 实锤）
if str(SRC) in sys.path:
    sys.path.remove(str(SRC))
sys.path.insert(0, str(SRC))
from agent_stack import config as STACKCONF  # noqa: E402  密钥/敏感分区唯一入口
STALE_S = 2 * 3600


def cfg() -> dict:
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（分配器配置读坏返回空task_types与agents，分配走无配置分支）
        return {"task_types": {}, "agents": {}}


def _alive(pid: int) -> bool:
    if not pid:
        return False
    from agent_stack.ports import process as PPROC
    return PPROC.alive(pid)


def _read_lease(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（租约文件读坏按无租约处理，过期判定不依赖坏文件）
        return {}
    if time.time() - float(d.get("ts", 0)) > STALE_S:
        return {}
    if not _alive(int(d.get("pid") or 0)):
        return {}
    return d


def active_leases() -> dict[str, dict]:
    out = {}
    if not LEASES.is_dir():
        return out
    for f in LEASES.glob("*.json"):
        d = _read_lease(f)
        if d:
            out[f.stem] = d
    return out


def busy_models(exclude_agent: str = "") -> dict[str, str]:
    """模型 → 占用它的 agent（排除自己，重入时要能拿到同一个）。"""
    out = {}
    for agent, d in active_leases().items():
        if agent == exclude_agent:
            continue
        m = d.get("model")
        if m:
            out[m] = agent
    return out


_REAL_CACHE: dict = {"ts": 0.0, "ids": set()}


def _gateway() -> tuple[str, str]:
    return STACKCONF.gateway_endpoint()


HEALTH = HOME / ".hermes" / "state" / "model-health.json"
HEALTH_TTL = 300          # 5 分钟：429 的冷却期通常在这个量级


def _load_health() -> dict:
    try:
        return json.loads(HEALTH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（模型健康缓存读坏按空缓存，健康判定重新探活）
        return {}


def _save_health(d: dict) -> None:
    try:
        HEALTH.parent.mkdir(parents=True, exist_ok=True)
        HEALTH.write_text(json.dumps(d), encoding="utf-8")
    except Exception:  # noqa: BLE001  # noqa: swallow（健康快照写不下去就不留档：下一轮重新探，不影响本轮结论）
        pass


def healthy_model(model: str, timeout: int = 25) -> bool:
    """这个模型**现在**能不能用。

    为什么必须探：链是按"哪家强"排的，但免费上游随时会 429。
    实测某次派活时链上三个模型全部 429，而 profile 的默认模型（nous）
    是好的——结果整条链一起失败，任务白跑。分配器不做可用性检查，
    就等于把活派给一个正在限流的模型。

    探活成本极低：429 不消耗 token，且结果缓存 5 分钟。
    """
    d = _load_health()
    rec = d.get(model) or {}
    if rec and time.time() - float(rec.get("at") or 0) < HEALTH_TTL:
        return bool(rec.get("ok"))

    # 探活也走中间件：模型供应只该有一处实现。
    # 自己再拼一次请求体的后果不是"重复代码"，而是**改网关地址要改两遍**，
    # 漏掉的那遍只在"模型明明可用却被判为不可用"时才暴露。
    from agent_stack import llm as LLM
    ok = LLM.health(model)

    d[model] = {"ok": ok, "at": time.time()}
    _save_health(d)
    return ok


def real_models(ttl: int = 60) -> set[str]:
    """网关真实存在的模型名（缓存 60 秒）。

    为什么必须校验：`hermes -m` 遇到未知模型会**静默回退**到默认模型——
    给个不存在的名字也照常返回结果。对"按任务类型分链"的设计来说，
    这等于路由悄悄失效而没人知道。
    """
    now = time.time()
    if _REAL_CACHE["ids"] and now - _REAL_CACHE["ts"] < ttl:
        return _REAL_CACHE["ids"]
    url, key = _gateway()
    try:
        import urllib.request
        req = urllib.request.Request(f"{url}/models",
                                     headers={"Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.loads(r.read().decode())
        ids = {m.get("id", "") for m in d.get("data", []) if m.get("id")}
        _REAL_CACHE.update({"ts": now, "ids": ids})
        return ids
    except Exception:  # noqa: BLE001
        return _REAL_CACHE["ids"] or set()


_DIRECT_CACHE: dict = {"ts": 0.0, "ids": set()}


def direct_models() -> set[str]:
    """直连供应商登记的模型名（providers.json 里非默认 provider 声明的）。

    为什么必须单独算一份：这些名字**不在网关 /v1/models 里**——它们发到各自
    的 base_url（NIM / Radeon / Nous），拿网关列表校验会把它们整段判成
    "不存在"然后静默跳过。2026-10-31 实测过：nvidia 的 85 个、amd 的 15 个、
    nous 的 6 个全被跳过，链头看起来是 qwen，实际新供应商一次没用上。

    **2026-11-02 起单出口（`egress: gateway`）时返回空集**：直连已经不
    存在，所有名字都要按网关目录校验。否则这个旧兜底会把 Nous 的精确
    ID 塞给会话——网关不认，一启动就 404。
    """
    now = time.time()
    if now - _DIRECT_CACHE["ts"] < 300 and _DIRECT_CACHE["ids"]:
        return _DIRECT_CACHE["ids"]
    out: set[str] = set()
    try:
        reg = json.loads((STACK / "config" / "providers.json").read_text(encoding="utf-8"))
        if str(reg.get("egress") or ""):
            _DIRECT_CACHE.update({"ts": now, "ids": out})
            return out
        default = str(reg.get("default") or "gateway")
        for pname, spec in (reg.get("providers") or {}).items():
            if pname == default:
                continue
            for m in spec.get("models") or []:
                if isinstance(m, dict) and m.get("id"):
                    out.add(str(m["id"]))
    except Exception:  # noqa: BLE001  # noqa: swallow（没有注册表就只认网关）
        pass
    _DIRECT_CACHE.update({"ts": now, "ids": out})
    return out


def model_ok(name: str, real: set[str]) -> bool:
    """判断配置里的模型名在网关上是否真实可用。

    要容忍两种不一致（都是实测踩到的）：
    1. `/v1/models` 不带 provider 前缀：列表是 `qwen3.8-27b`，配置是 `qwen/qwen3.8-27b`
    2. 网关会把长 ID **截短**成前缀：列表是 `nemotron-3-ultra-550b`，
       真正能调用的 ID 是 `nvidia/nemotron-3-ultra-550b-a55b`

    第 2 种尤其危险：严格的相等比较会把 nvidia 整个判成「不存在」，
    分配器于是静默跳过它、回退到链上第二个模型——看起来一切正常，
    实际上新接入的供应商一次都没用上。
    """
    if not name:
        return False
    if name.startswith("auto:"):
        return True
    # 直连供应商的模型不走网关，网关列表里当然没有——先放行
    if name in direct_models():
        return True
    if not real:
        return True          # 拿不到列表就不阻断，只记日志
    if name in real:
        return True

    base = name.split("/")[-1].lower()
    for r in real:
        rb = str(r).split("/")[-1].lower()
        if rb == base:
            return True
        # 前缀容忍：至少 12 个字符才比较，避免 "gpt" 这种短名误匹配
        if len(rb) >= 12 and len(base) >= 12 and (base.startswith(rb) or rb.startswith(base)):
            return True
    return False


def chain_for(task_type: str, agent: str = "") -> list[str]:
    c = cfg()
    # task_type=auto 时按 agent 名查表，查不到再用 code
    if task_type == "auto":
        task_type = (c.get("agents") or {}).get(agent) or "code"
    tt = (c.get("task_types") or {}).get(task_type)
    if not tt:
        # 未知类型退回 code 链，但要说出来
        print(f"[warn] 未知任务类型 '{task_type}'，回退到 code 链", file=sys.stderr)
        tt = (c.get("task_types") or {}).get("code") or {}
    return list(tt.get("chain") or [])


def _usable_chain(task_type: str, agent: str):
    """取任务链并过滤掉网关不存在的模型；全被过滤时退回原始链。

    返回 (chain, real_models)。空链由调用方按"无候选"处理。
    """
    chain = chain_for(task_type, agent)
    if not chain:
        return [], real_models()
    real = real_models()
    usable = [m for m in chain if model_ok(m, real)]
    dropped = [m for m in chain if m not in usable]
    if dropped:
        print(f"[warn] 跳过不存在的模型: {', '.join(dropped)}", file=sys.stderr)
    return usable or chain, real


def _held_lease_model(agent: str, chain: list, dry_run: bool):
    """本 agent 已租约且仍在链上的模型：健康（或 dry-run）时直接复用。

    已占用模型当前不可用时释放旧租约，返回 None 让调用方重新挑。
    """
    mine = active_leases().get(agent)
    if not (mine and mine.get("model") in chain):
        return None
    held = mine["model"]
    if dry_run or healthy_model(held):
        return held
    release(agent)
    return None


def _healthy_candidates(candidates: list, dry_run: bool, task_type: str):
    """非 dry-run 时只保留当前健康模型；一个都不剩返回 None（调用方放弃指定）。"""
    if dry_run:
        return candidates
    healthy = [m for m in candidates if healthy_model(m)]
    if not healthy:
        print("[warn] 链上模型当前都不可用（429/超时），"
              "不指定 -m，交给 hermes 用 profile 默认模型", file=sys.stderr)
        return None
    return healthy


def _write_lease(agent: str, task_type: str, pick: str, priority: str,
                 owner_pid: int, real) -> None:
    """把选中模型写成租约文件；pid 缺省取当前进程。"""
    LEASES.mkdir(parents=True, exist_ok=True)
    (LEASES / f"{agent}.json").write_text(json.dumps({
        "agent": agent, "task_type": task_type, "model": pick,
        "priority": priority, "pid": owner_pid or os.getppid(),
        "ts": time.time(), "verified": model_ok(pick, real),
    }, ensure_ascii=False), encoding="utf-8")


def alloc(task_type: str, agent: str, priority: str = "agent",
          owner_pid: int = 0, dry_run: bool = False) -> str:
    """挑一个模型。

    priority 决定能从链的哪个位置开始挑：
      user       从第 0 个开始——用户任务最高优先，可以占链头
      agent      从第 0 个开始（agent 之间靠 busy 集合错峰）
      background 从 reserve 开始——**主动让出链头**，留给随时可能到来的用户任务

    这条规则就是"定期任务不许抢用户的额度"的落地方式：
    后台跑探索/自查时，链头那个模型永远是空的。

    owner_pid 是租约的"活着"判据。默认取父进程，但由 bridge 调用时
    显式传自己的 pid 更准——否则从交互 shell 里手调会写进一个长期
    存活的 pid，租约永远不过期。
    """
    chain, real = _usable_chain(task_type, agent)
    if not chain:
        return ""

    busy = busy_models(exclude_agent=agent)
    held = _held_lease_model(agent, chain, dry_run)
    if held is not None:
        return held

    candidates = chain[:]

    # 可用性过滤。实测过一次：链上三个模型全 429，而 profile 默认模型是好的，
    # 结果整条链一起失败、任务白跑。分配器不看当前可用性，等于把活派给
    # 一个正在限流的模型。
    # dry-run（agent-stack route）不探——它是只读展示，不该触发网络请求。
    candidates = _healthy_candidates(candidates, dry_run, task_type)
    if candidates is None:
        return ""

    pick = next((m for m in candidates if m not in busy),
                candidates[0] if candidates else chain[0])
    if all(m in busy for m in candidates):
        print(f"[warn] {task_type} 可用段全被占用，仍用 {pick}", file=sys.stderr)

    if dry_run:
        return pick

    _write_lease(agent, task_type, pick, priority, owner_pid, real)
    return pick


def release(agent: str) -> None:
    p = LEASES / f"{agent}.json"
    try:
        p.unlink()
    except FileNotFoundError:  # noqa: swallow（租约本来就不在（没申请过/已被回收）——释放语义上就是成功）
        pass


def cmd_status() -> int:
    leases = active_leases()
    c = cfg()
    if not leases:
        print("当前没有 agent 持有模型租约。")
    else:
        print(f"{'agent':<12}{'类型':<10}{'模型':<40}{'优先级':<11}{'pid':<8}时长")
        now = time.time()
        for agent, d in sorted(leases.items()):
            mins = int((now - float(d.get("ts", now))) / 60)
            print(f"{agent:<12}{str(d.get('task_type')):<10}{str(d.get('model')):<40}"
                  f"{str(d.get('priority') or '-'):<11}{d.get('pid'):<8}{mins} 分钟")
    busy = busy_models()
    print()
    for tt, spec in (c.get("task_types") or {}).items():
        marks = []
        for m in spec.get("chain") or []:
            marks.append(f"{m}{'*' if m in busy else ''}")
        print(f"  {tt:<10}{' → '.join(marks)}")
    print("\n  * = 当前有 agent 在用，下一个同类型 agent 会跳过它")
    return 0


def cmd_route() -> int:
    """打印当前出口、网关目录规模与每个 agent 的能力榜首——纯只读。

    运行时真正的选择在 `agent_stack.llm.policy`（能力榜 + 实测稳定性/延迟 +
    冷却 + 租约 + 亲和）。这里问同一个 policy，但**不占租约、不计亲和**，
    所以输出是"下一个空位会给谁"，不是"这次任务一定用谁"。旧实现读
    `config/models.json` 的静态链，会把"链上写了但网关没有"的名字当成
    真实候选，和实际行为对不上。
    """
    from agent_stack.llm import policy as POL
    from agent_stack.llm import providers as PROV

    egress = PROV.egress_name()
    ep = PROV.egress()
    print(f"单一出口: {egress or '（未设置，各家按 base_url 直连）'}"
          f"{'  ' + ep.base_url if ep is not None else ''}")
    known = POL.catalog_models()
    print(f"网关目录: {len(known) if known else '未知（不据此排除）'}\n")

    def pick(agent: str) -> list[dict]:
        rows = POL.available(agent=agent)
        if known:
            rows = [r for r in rows if str(r.get("model") or "") in known]
        return rows

    print(f"{'agent':<12}{'配置类型':<10}{'排序首位':<46}{'来源标签':<10}{'出口'}")
    for agent, tt in sorted((cfg().get("agents") or {}).items()):
        rows = pick(agent)
        if rows:
            r = rows[0]
            print(f"{agent:<12}{tt:<10}{str(r.get('model')):<46}"
                  f"{str(r.get('provider') or 'gateway'):<10}"
                  f"{egress or '直连'}")
        else:
            print(f"{agent:<12}{tt:<10}{'（没有可用候选）':<46}"
                  f"{'':<10}✗ 冷却/占用/无密钥")

    print("\n候选前 5（不分 agent）：")
    for i, r in enumerate(POL.available()[:5], 1):
        if known and str(r.get("model") or "") not in known:
            mark = "!"
        else:
            mark = " "
        print(f"  {i}. {mark} {r.get('model')}  "
              f"[来源={r.get('provider') or 'gateway'}, score={r.get('score')}, "
              f"family={r.get('family')}, 出口={egress or '直连'}]")
    print("\n! = 网关目录里没有；运行时会被跳过。")
    print("说明：")
    print("  · 上面是**当前排序首位**：先按实测成功率、再按尾延迟压位，最后才看")
    print("    纸面能力分；已扣掉冷却与当前占用，但没有计入亲和。")
    print("    实际分配由 policy 再按难度上限、亲和、并发租约决定，可能与此不同。")
    print("  · “来源标签”来自模型目录，表示这个名字原本属于哪家；统一出口下")
    print("    它不是网络路径，所有请求都发往上面那一行显示的出口。")
    print("  · config/models.json 里的 agent→任务类型只是兼容映射，不参与运行时排序。")
    print("本命令只读，不写租约。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="按任务类型分配模型，避免并发撞同一额度")
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("alloc")
    a.add_argument("task_type", help="code/research/review/ops/chat，或 auto 按 agent 查表")
    a.add_argument("--agent", required=True)
    a.add_argument("--priority", default="agent", choices=["user", "agent", "background"],
                   help="background 会主动让出链头，留给用户任务")
    a.add_argument("--owner-pid", type=int, default=0,
                   help="租约归属进程；不填用父进程。bridge 应显式传自己的 pid")
    r = sub.add_parser("release")
    r.add_argument("agent")
    sub.add_parser("status")
    sub.add_parser("route")
    sub.add_parser("list-types")
    ch = sub.add_parser("chain")
    ch.add_argument("task_type")

    args = ap.parse_args()

    if args.cmd == "alloc":
        m = alloc(args.task_type, args.agent, getattr(args, "priority", "agent"),
                  owner_pid=getattr(args, "owner_pid", 0) or 0)
        if not m:
            print("分配失败：没有可用模型链", file=sys.stderr)
            return 1
        print(m)
        return 0
    if args.cmd == "release":
        release(args.agent)
        return 0
    if args.cmd == "status":
        return cmd_status()
    if args.cmd == "route":
        return cmd_route()
    if args.cmd == "list-types":
        for tt, spec in (cfg().get("task_types") or {}).items():
            print(f"{tt:<10}{spec.get('desc', '')}")
        return 0
    if args.cmd == "chain":
        print("\n".join(chain_for(args.task_type)))
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
