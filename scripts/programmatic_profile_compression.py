#!/usr/bin/env python3
"""给程序化 profile 关掉"交互式会话才需要"的功能

为什么
------
`life`（自主循环的实现者）、`worker`（消息投递的执行者）和 `manager`
（全局复核者）都是用 `hermes --profile X -z ... -m <model>` 起的一次性会话。

Hermes 对 `-m` 指定的模型解析出的上下文窗口偏小（不是 profile 里
`model.context_length` 那个值），系统提示（54 个 skill 的索引 + 工具定义 +
SOUL）本身就能顶到 `compression.threshold`（默认 0.5），于是触发压缩；
而压缩目标 `auto:executor` 的窗口更小，压缩直接失败：

    This conversation ... has grown too large to send to auto:executor

结果：每一轮实现阶段都失败，自主循环永远落不了地。

一次性会话不需要压缩（单条 prompt、≤40 轮），关掉最干净。

同样要关的还有**回合结束后的复盘 fork**（`auxiliary.background_review`）：
它会在主回合结束后 fork 一个 agent 去写 skill/记忆，用的是
`auxiliary.review`（auto:reviewer）。这个 fork 对一次性任务价值很低，
但它的上下文同样装不下，会把整个会话判成失败：

    This conversation is too long for auto:reviewer ...

交互式 profile（root）保留这两项。

还会把回退链里的 `auto:*` 档位换成具体模型。原因：档位别名解析出的上下文窗口
很小，主模型一失败就回退到它，然后报

    This conversation is too long for auto:executor ...

——看起来像"上下文超限"，实际是"回退到了窗口过小的档位"。换成具体模型后，
要么成功，要么失败得明白（"every provider kept failing"），由 life.py 换模型重试。

还会给这些 profile 设一个**精简的 cli toolset**。原因：不设的话 Hermes 用默认
全套（20 个 toolset，含 browser / computer_use / tts / vision …），系统提示
3 万+ token，kanban worker / verifier 会话会直接被上游拒：

    payload too large (413)
    Max compression ...

实测 swarm 的 verifier 因此在 run 1/2 连续崩溃、被反复重派，白烧额度。

用法
----
    programmatic_profile_compression.py          # 应用
    programmatic_profile_compression.py --check  # 只检查
"""
from __future__ import annotations

import sys
from pathlib import Path
import os

HERMES = (Path(os.environ.get("AGENT_STACK_HOME") or Path.home()).expanduser()
          / ".hermes")
STACK = Path(os.environ.get("AGENT_STACK_ROOT") or Path(__file__).resolve().parent.parent)
TARGETS = ["life", "worker", "manager"]


def concrete_fallbacks() -> list[str]:
    """从 models.json 的 code 链取具体模型（排除 auto:* 档位）。"""
    try:
        import json
        c = json.loads((STACK / "config" / "models.json")
                       .read_text(encoding="utf-8"))
        chain = ((c.get("task_types") or {}).get("code") or {}).get("chain") or []
        out = [m for m in chain if m and not str(m).startswith("auto:")]
        return out
    except Exception:  # noqa: swallow（code链配置读不到返回空链，画像压缩不选模型硬跑）
        return []


def _is_auto_model(f: dict) -> bool:
    """回退条目是否是 auto:* 档位别名。"""
    return str((f or {}).get("model", "")).startswith("auto:")


def _llmhub_credentials(bad: list[dict]) -> tuple[str, str]:
    """从被替换的 llmhub 条目里继承 base_url/api_key（取最后一个非空值）。"""
    base_url = ""
    api_key = ""
    for f in bad:
        if f.get("provider") == "llmhub":
            base_url = f.get("base_url") or base_url
            api_key = f.get("api_key") or api_key
    return base_url, api_key


def _added_concrete(keep: list[dict], concrete: list[str],
                     base_url: str, api_key: str) -> list[dict]:
    """把尚未在保留链里的具体模型构造成 llmhub 回退条目。"""
    added: list[dict] = []
    for m in concrete:
        if any(str((k or {}).get("model")) == m for k in keep):
            continue
        added.append({"provider": "llmhub", "model": m,
                      "base_url": base_url, "api_key": api_key})
    return added


def fix_fallbacks(c: dict) -> tuple[bool, str]:
    """把 auto:* 从回退链里换掉。返回 (是否改动, 说明)。"""
    fbs = c.get("fallback_providers") or []
    if not isinstance(fbs, list) or not fbs:
        return False, "无回退链"
    bad = [f for f in fbs if _is_auto_model(f)]
    if not bad:
        return False, "回退链无 auto:*"

    keep = [f for f in fbs if not _is_auto_model(f)]
    concrete = concrete_fallbacks()
    base_url, api_key = _llmhub_credentials(bad)
    added = _added_concrete(keep, concrete, base_url, api_key)
    if not added and not keep:
        return False, "没有可替换的具体模型（保留原样）"
    # 具体模型排前面，g4f 之类的兜底留在最后
    c["fallback_providers"] = added + keep
    return True, f"auto:* {len(bad)} 个 → 具体模型 {len(added)} 个"


# 精简 toolset：够干活，但不含 browser/computer_use/tts/vision 这些大 schema
LEAN_TOOLSETS = ["terminal", "file", "skills", "memory", "todo",
                 "web", "kanban", "agent_stack"]


def fix_toolsets(c: dict) -> tuple[bool, str]:
    """把 cli 平台的 toolset 收窄。返回 (是否改动, 说明)。"""
    pt = c.get("platform_toolsets")
    if not isinstance(pt, dict):
        pt = {}
        c["platform_toolsets"] = pt
    cur = pt.get("cli")
    if isinstance(cur, list) and sorted(str(x) for x in cur) == sorted(LEAN_TOOLSETS):
        return False, "toolset 已是精简集"
    pt["cli"] = list(LEAN_TOOLSETS)
    return True, f"cli toolset → {len(LEAN_TOOLSETS)} 个"


def _check_profile(c: dict, name: str, pending: dict) -> int:
    # --check 是这套系统唯一的体检入口，必须先算完再决定说什么。
    # 原来把"没有 pending 就 continue"放在这里之前，而 check 模式下
    # fb_changed/ts_changed 恒为 False —— 于是只要辅助调用都已关闭，
    # 就直接打印"回退链正常"走人，`has_auto` 永远检查不到。
    # 而回退链里含 auto:* 正是会话被判 error 的直接原因。
    fbs = c.get("fallback_providers") or []
    has_auto = any(str((f or {}).get("model", "")).startswith("auto:") for f in fbs)
    pt = (c.get("platform_toolsets") or {}).get("cli")
    lean = isinstance(pt, list) and len(pt) <= len(LEAN_TOOLSETS) + 2
    if pending or has_auto or not lean:
        print(f"  ! {name}: 开着 {', '.join(pending) or '—'}"
              f"{'，回退链含 auto:*' if has_auto else ''}"
              f"{'，cli toolset 未收窄' if not lean else ''}")
        return 1
    print(f"  · {name}: 辅助调用已关闭，回退链无 auto:*，cli toolset 已收窄")
    return 0


def _apply_profile_fixes(p, c: dict, name: str, pending: dict,
                         fb_changed: bool, fb_note: str,
                         ts_changed: bool, ts_note: str, yaml_mod) -> int:
    if not pending and not fb_changed and not ts_changed:
        print(f"  · {name}: 交互式辅助调用都已关闭，{fb_note or '回退链正常'}")
        return 0
    for v in pending.values():
        v["enabled"] = False
    p.write_text(yaml_mod.safe_dump(c, allow_unicode=True, sort_keys=False), encoding="utf-8")
    bits = []
    if pending:
        bits.append(f"关闭 {', '.join(pending)}")
    if fb_changed:
        bits.append(fb_note)
    if ts_changed:
        bits.append(ts_note)
    print(f"  ✓ {name}: {'；'.join(bits)}")
    return 1


def _process_profile(name: str, p, check: bool, yaml_mod) -> tuple[int, int]:
    """处理单个 profile。返回 (修改数增量, 问题数增量)；读不到/不存在返回 (0,0)。"""
    if not p.exists():
        return 0, 0
    try:
        c = yaml_mod.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        print(f"  ✗ {name}: 读不出来（{exc}）")
        return 0, 0
    comp = c.setdefault("compression", {})
    aux = c.setdefault("auxiliary", {})
    # 这几个辅助角色都要**吃整段对话**：review（回合终检）、
    # approval（工具审批分类）、title_generation（会话标题）、
    # triage_specifier（一句话扩写）。它们的模型窗口一旦小于系统提示，
    # 每个调用都会失败，而失败会顺着 fallback_providers 一路回退，
    # 最后把整个会话判成 error：
    #   "This conversation is too long for auto:reviewer ..."
    # 一次性会话不需要它们，全部关掉。
    todo = {"compression": comp}
    for k in ("review", "approval", "title_generation",
              "triage_specifier", "background_review"):
        todo[k] = aux.setdefault(k, {})
    fb_changed, fb_note = (False, "")
    ts_changed, ts_note = (False, "")
    if not check:
        fb_changed, fb_note = fix_fallbacks(c)
        ts_changed, ts_note = fix_toolsets(c)
    pending = {k: v for k, v in todo.items() if v.get("enabled") is not False}

    if check:
        return 0, _check_profile(c, name, pending)

    changed = _apply_profile_fixes(
        p, c, name, pending, fb_changed, fb_note, ts_changed, ts_note, yaml_mod)
    return changed, 0


def main() -> int:
    check = "--check" in sys.argv
    try:
        import yaml as yaml_mod
    except Exception as exc:  # noqa: BLE001
        print(f"跳过（没有 yaml 模块：{exc}）")
        return 0

    changed = 0
    issues = 0
    for name in TARGETS:
        p = HERMES / "profiles" / name / "config.yaml"
        delta_changed, delta_issues = _process_profile(name, p, check, yaml_mod)
        changed += delta_changed
        issues += delta_issues

    if not check:
        print(f"  共修改 {changed} 个 profile")
        return 0
    # --check 要有可判断的退出码，否则它只能靠人眼看输出。
    # 这是本项目唯一的 profile 体检入口，也是 functest 的回归项。
    if issues:
        print(f"  发现 {issues} 个 profile 不符合一次性会话形态")
        return 1
    print("  全部 profile 符合一次性会话形态")
    return 0


if __name__ == "__main__":
    sys.exit(main())
