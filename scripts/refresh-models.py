#!/usr/bin/env python3
"""refresh-models.py — 定期重排模型优先链

为什么要定期重排
----------------
免费模型的可用性是会变的：今天 qwen 快、下周可能 429 到没法用；某个模型下线、
某个上游开始要 key。写死的顺序过两周就是错的。

两种刷新方式，用途不同
----------------------
    --probe      实测重排（默认）。对链上每个模型发一个最小请求，按
                 「成功优先、延迟升序」重排。只调顺序，不增删成员。
                 便宜、可自动化、可每周跑。

    --research   上网调研后重排。起一个带 web_search 的 agent 去查当前
                 免费模型口碑/额度，让它给出新链。**写完必须过校验**：
                 链里每个模型都必须在网关 /v1/models 里真实存在，
                 否则整份丢弃（模型名编造的代价太大，实测过）。

安全
----
- 改之前备份成 models.json.bak-<时间戳>
- --research 的结果先写临时文件，校验通过才替换
- 任何异常都不改文件，原样退出

用法
----
    refresh-models.py --probe
    refresh-models.py --research --dry-run
    refresh-models.py --show
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.ports import exec as PEXEC  # 唯一执行实现
from agent_stack import config as STACKCONF  # noqa: E402  密钥/敏感分区唯一入口
from agent_stack.core import token_budget as _TB

from agent_stack.runtime.paths import home as _paths_home

HOME = _paths_home()
STACK = Path(os.environ.get("AGENT_STACK_ROOT") or Path(__file__).resolve().parent.parent)
CONFIG = STACK / "config" / "models.json"
HERMES = HOME / ".local" / "bin" / "hermes"


def gateway() -> tuple[str, str]:
    return STACKCONF.gateway_endpoint()


def cfg() -> dict:
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def real_models() -> set[str]:
    """网关真实存在的模型名——校验的地基。"""
    url, key = gateway()
    try:
        req = urllib.request.Request(f"{url}/models",
                                     headers={"Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=15) as r:
            d = json.loads(r.read().decode())
        return {m.get("id", "") for m in d.get("data", []) if m.get("id")}
    except Exception as exc:  # noqa: BLE001
        print(f"✗ 取不到网关模型列表：{exc}", file=sys.stderr)
        return set()


def probe(model: str, timeout: int) -> tuple[bool, float]:
    """发一个最小请求，返回 (是否成功, 秒)。"""
    url, key = gateway()
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "只回复两个字：正常"}],
        "max_tokens": _TB.PROBE_TOKENS,
    }).encode()
    req = urllib.request.Request(
        f"{url}/chat/completions", data=body,
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}"},
        method="POST")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode())
        ok = bool((d.get("choices") or [{}])[0].get("message"))
        return ok, round(time.time() - t0, 2)
    except Exception:  # noqa: BLE001
        return False, round(time.time() - t0, 2)


def _model_exists(name: str, real: set[str]) -> bool:
    """模型名是否真实存在。

    坑：网关 `/v1/models` 返回的是**不带 provider 前缀**的名字
    （`qwen3.8-27b`），而路由记录和配置里用的是带前缀的（`qwen/qwen3.8-27b`）。
    直接比字符串会把所有合法模型判成"不存在"——实测整条链被清空。
    所以按最后一段做归一化比较。
    """
    if not name:
        return False
    if name.startswith("auto:"):      # 网关档位别名，不在普通模型列表里
        return True
    if name in real:
        return True
    base = name.split("/")[-1]
    return any(r == base or r.split("/")[-1] == base for r in real)


def family(m: str) -> str:
    """模型家族。用于强制「审计和实现必须不同家族」。"""
    if not m:
        return ""
    if m.startswith("auto:"):
        return "auto"
    base = m.split("/")[0] if "/" in m else m
    return re.split(r"[-.\d]", base)[0].lower()


def enforce_cross_family(c: dict) -> list[str]:
    """review 链的头必须和 code 链的头不同家族。

    重排只看延迟会把两条链都排成 qwen——那样审计就成了自己给自己打分。
    这条约束必须由代码保证，不能靠人记得。
    """
    notes = []
    tts = c.get("task_types") or {}
    code = ((tts.get("code") or {}).get("chain") or [])
    rev = ((tts.get("review") or {}).get("chain") or [])
    if not code or not rev:
        return notes
    if family(code[0]) != family(rev[0]):
        return notes
    # 找 review 链里第一个不同家族的，提到最前
    for i, m in enumerate(rev):
        if family(m) != family(code[0]):
            tts["review"]["chain"] = [m] + [x for j, x in enumerate(rev) if j != i]
            notes.append(f"  review    强制换家族：{rev[0]} → {m}（和 code 头同家族）")
            return notes
    notes.append("  ! review 链里没有和 code 不同家族的模型，盲审会失真")
    return notes


def reorder_by_probe(c: dict, timeout: int) -> tuple[dict, list[str]]:
    notes = []
    real = real_models()
    for tt, spec in (c.get("task_types") or {}).items():
        chain = list(spec.get("chain") or [])
        kept, dropped = [], []
        for m in chain:
            if real and not _model_exists(m, real):
                dropped.append(m)
                continue
            kept.append(m)
        measured = []
        for m in kept:
            ok, dt = probe(m, timeout)
            measured.append((m, ok, dt))
            notes.append(f"  {tt:<10}{m:<26}{'✓' if ok else '✗'}  {dt}s")
        # 成功优先 → **具体模型优先于档位别名** → 延迟升序。
        # 为什么档位靠后：auto:executor 底下是 qwen/gpt-oss 的轮换，
        # 两个 agent 一个用 qwen3.8-27b、一个用 auto:executor，很可能落在
        # 同一个底层模型上，错峰就失效了。具体名字才保证真的错开。
        measured.sort(key=lambda x: (
            0 if x[1] else 1,
            1 if x[0].startswith("auto:") else 0,
            x[2],
        ))
        spec["chain"] = [m for m, _ok, _dt in measured]
        for m in dropped:
            notes.append(f"  {tt:<10}{m:<26}— 网关里不存在，已移除")
    notes += enforce_cross_family(c)
    c.setdefault("refresh", {})["last_probed_at"] = datetime.now().isoformat(timespec="seconds")
    return c, notes


def research(c: dict, dry_run: bool) -> dict | None:
    """起一个带 web 工具的 agent 去调研，产出新链。"""
    real = sorted(real_models())
    prompt = f"""调研当前免费大模型的可用性与口碑，重排下面的模型优先链。

当前配置（这是要改的文件，路径 {CONFIG}）：
```json
{json.dumps(c, ensure_ascii=False, indent=2)[:3000]}
```

网关里**真实存在**的模型名（只能从这里面选，写别的名字整份作废）：
{chr(10).join('  ' + m for m in real[:120])}

要求：
1. 先用 web_search 查最近的免费模型排名/限速情况（Groq、Cerebras、免费 API 等）
2. 按任务类型重排 chain：code / research / review / ops / chat
3. review 链必须和 code 链用**不同家族**的模型
4. 每个 chain 保持 3 个成员左右，不要塞满
5. 把结果写到 {STACK}/config/models.json.research 这个文件（JSON，结构和现在一样）
6. 不要改 config/models.json 本身

做完只回一句：写了几个链。"""
    try:
        r = PEXEC.run([str(HERMES), "--profile", "life", "-z", prompt],
                           capture_output=True, text=True, timeout=600)
        out = (r.stdout or "").strip() or (r.stderr or "").strip()
    except Exception as exc:  # noqa: BLE001
        print(f"✗ 调研会话失败：{exc}", file=sys.stderr)
        return None
    print(f"  调研会话：{out[:200]}")

    cand = CONFIG.with_suffix(".json.research")
    if not cand.exists():
        print("✗ agent 没有产出 models.json.research", file=sys.stderr)
        return None
    try:
        new = json.loads(cand.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        print(f"✗ 产出不是合法 JSON：{exc}", file=sys.stderr)
        return None

    # 硬校验：链里每个模型必须真实存在（归一化比较，见 _model_exists）
    bad = []
    for tt, spec in (new.get("task_types") or {}).items():
        for m in spec.get("chain") or []:
            if real and not _model_exists(m, real):
                bad.append(f"{tt}:{m}")
    if bad:
        print(f"✗ 编造了不存在的模型，整份丢弃：{', '.join(bad[:5])}", file=sys.stderr)
        return None
    enforce_cross_family(new)
    if dry_run:
        print("  [dry-run] 校验通过，未替换")
        return None
    return new


def show_config(c: dict) -> None:
    """打印当前各任务类型的模型链与上次探活时间。"""
    for tt, spec in (c.get("task_types") or {}).items():
        print(f"{tt:<10}{spec.get('desc', '')}")
        print(f"          {' → '.join(spec.get('chain') or [])}")
    print(f"\n上次实测：{(c.get('refresh') or {}).get('last_probed_at') or '从未'}")


def probe_mode(c: dict, timeout: int) -> int | None:
    """实测探活并重排。

    全部探活失败时不写盘并返回 1（网关/key 问题，不是模型不可用）；
    其余情况返回 None，由调用方继续 dry-run/落盘流程。
    """
    c, notes = reorder_by_probe(
        c, int((c.get("refresh") or {}).get("probe_timeout_s", timeout)))
    print("\n".join(notes))

    # 一个都没探通就不要写盘。
    #
    # 排序键是「成功优先 → 具体模型优先 → 延迟升序」。网关整个不通时
    # 每个模型都是 ok=False，排序退化成"谁超时得快谁排前面"——等于把
    # 人工调好的链打乱成随机顺序，然后覆盖 models.json。备份带时间戳、
    # 没人会去回滚，坏链就一直用下去。
    # 全失败只说明**探测本身失败**（网关挂了/key 过期），不说明模型不可用。
    probed = [ln for ln in notes if "✓" in ln or "✗" in ln]
    if probed and not any("✓" in ln for ln in probed):
        print(f"\n✗ {len(probed)} 个模型全部探活失败——这多半是网关或 GATEWAY_KEY 的问题，"
              f"不是模型不可用。\n  已放弃写盘，models.json 保持不变。"
              f"\n  先查：curl -s -H \"Authorization: Bearer $GATEWAY_KEY\" "
              f"http://127.0.0.1:3001/v1/models | head -c 200")
        return 1
    if probed:
        ok_n = sum(1 for ln in probed if "✓" in ln)
        print(f"\n探活结果：{ok_n}/{len(probed)} 可用")
    return None


def write_config(c: dict) -> None:
    """带时间戳备份后写回 models.json。"""
    bak = CONFIG.with_suffix(
        f".json.bak-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(CONFIG, bak)
    CONFIG.write_text(json.dumps(c, ensure_ascii=False, indent=2),
                      encoding="utf-8")
    print(f"\n✓ 已更新 {CONFIG.name}（备份 {bak.name}）")


def main() -> int:
    ap = argparse.ArgumentParser(description="重排模型优先链")
    ap.add_argument("--probe", action="store_true", help="实测重排（默认）")
    ap.add_argument("--research", action="store_true", help="上网调研后重排")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--show", action="store_true")
    args = ap.parse_args()

    c = cfg()

    if args.show:
        show_config(c)
        return 0

    if args.research:
        print("调研模式：起 agent 上网查（可能要几分钟）…")
        new = research(c, args.dry_run)
        if new is None:
            return 1
        c = new
    else:
        print("实测模式：逐个探活…")
        rc = probe_mode(c, 45)
        if rc is not None:
            return rc

    if args.dry_run:
        print("\n[dry-run] 结果：")
        print(json.dumps(c.get("task_types"), ensure_ascii=False, indent=2)[:1200])
        return 0

    write_config(c)
    return 0


if __name__ == "__main__":
    sys.exit(main())
