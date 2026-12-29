#!/usr/bin/env python3
"""apply-config.py — 把 agent-stack 的配置段幂等地写入 Hermes config.yaml

设计原则
--------
1. **只碰自己拥有的段**。model / agent / web / browser / providers /
   fallback_providers / auxiliary / kanban / compression / hooks /
   hooks_auto_accept / model_overrides 这十一段由本项目全权管理，整段替换。
   其余内容（注释、用户自己的设置）一律不动。
   `model` 段必须由本项目管理：它的 provider 决定"不带 -m 的调用"发去哪，
   留在 Hermes 默认的 `provider: nous` 就等于留了一条直连绕过网关。
2. **幂等**。跑多少次结果一样。
3. **升级安全**。Hermes 升级后重跑本脚本即可恢复全部配置。

用法
----
    python3 apply-config.py                      # 应用到主 profile
    python3 apply-config.py --profile worker     # 应用到 worker profile
    python3 apply-config.py --target /path/x.yaml
    python3 apply-config.py --check              # 只检查不写入
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import json
import sys
from pathlib import Path

STACK = Path(os.environ.get("AGENT_STACK_ROOT")
             or Path(__file__).resolve().parent.parent).expanduser()
SECTIONS_DIR = STACK / "config" / "sections"
ENV_FILE = STACK / "config" / "stack.env"
PRIVATE_ENV_FILE = STACK / "config" / "private" / "secrets.env"

# 本项目全权管理的段（整段替换）
OWNED = [
    "model",
    "agent",
    "web",
    "browser",
    "providers",
    "fallback_providers",
    "auxiliary",
    "kanban",
    "compression",
    "hooks",
    "hooks_auto_accept",
    "model_overrides",
]


def load_env() -> dict[str, str]:
    """读取 stack.env，缺项给默认值。"""
    env = {
        "GATEWAY_URL": "http://127.0.0.1:3001/v1",
        "GATEWAY_KEY": "",
        # hook 的 command 走 shlex.split，不做变量展开，只能写绝对路径。
        # 用 ${HOME} 占位，安装时按当前用户渲染，换用户也不会写死。
        "HOME": str(Path.home()),
    }
    # 旧版 stack.env 先读，私有分区 secrets.env 覆盖它（与 agent_stack.config.secret 同序）
    for env_file in (ENV_FILE, PRIVATE_ENV_FILE):
        if not env_file.exists():
            continue
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            val = v.strip().strip('"').strip("'")
            if val or k.strip() not in env:
                env[k.strip()] = val
    # 环境变量优先
    for k in list(env):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


def render(text: str, env: dict[str, str]) -> str:
    """替换 ${VAR} 占位符；未定义的变量保留原样并报警。"""
    missing = []

    def sub(m: re.Match) -> str:
        name = m.group(1)
        if name in env:
            return env[name]
        missing.append(name)
        return m.group(0)

    out = re.sub(r"\$\{(\w+)\}", sub, text)
    if missing:
        print(f"  ! 未定义的占位符: {', '.join(sorted(set(missing)))}", file=sys.stderr)
    return out


def strip_section(text: str, key: str) -> str:
    """删除某个顶层段（从 `key:` 到下一个顶层键之前）。

    顶层键的正则要覆盖带数字和连字符的键名（如 mcp_servers2、my-key），
    否则遇到这种键会一路删过头。
    """
    return re.sub(
        rf"^{re.escape(key)}:.*?(?=^[A-Za-z_][\w-]*:|\Z)",
        "",
        text,
        flags=re.M | re.S,
    )


def has_section(text: str, key: str) -> bool:
    return re.search(rf"^{re.escape(key)}:", text, re.M) is not None


def ensure_enabled_plugins(text: str, names: list[str]) -> str:
    """把插件名加入 plugins.enabled 允许列表。

    用户插件是 opt-in 的：`plugins.enabled` 缺失时视为"一个都不启用"，
    插件装到 ~/.hermes/plugins/ 也不会加载。
    这里做**合并**而不是整段替换，保留 plugins 段里的其它设置。
    """
    m = re.search(r"^plugins:\s*$", text, re.M)
    if m is None:
        block = "plugins:\n  enabled:\n" + "".join(f"    - {n}\n" for n in names)
        return text.rstrip() + "\n\n" + block

    # 找到 plugins 段的结束位置
    seg_start = m.end()
    nxt = re.search(r"^[a-zA-Z_]+:", text[seg_start:], re.M)
    seg_end = seg_start + (nxt.start() if nxt else len(text) - seg_start)
    segment = text[seg_start:seg_end]

    em = re.search(r"^  enabled:\s*$", segment, re.M)
    if em is None:
        # 段里没有 enabled，插在段首
        new_seg = "\n  enabled:\n" + "".join(f"    - {n}\n" for n in names) + segment.lstrip("\n")
        return text[:seg_start] + new_seg + text[seg_end:]

    # 已有 enabled 列表：解析现有项，补齐缺的
    list_start = seg_start + em.end()
    # 列表项缩进可能是 2 空格也可能是 4 空格（取决于这份配置是谁生成的）。
    # 原来的正则只认 4 空格：profile 里是 2 空格 → 匹配失败 → 插入位置错乱
    # （在 2 空格列表前面插了一条 4 空格的）→ 生成的 YAML 非法 →
    # apply-config --profile 静默失败 → profile 配置永远停在旧值。
    # 这是个真 bug：worker/life 的配置一直没被更新过。
    list_m = re.match(r"\n((?:[ ]{2,6}- .*\n)+)", text[list_start:])
    missing = [n for n in names if n not in
               ([ln.strip()[2:].strip() for ln in (list_m.group(1) if list_m else "").splitlines()
                 if ln.strip().startswith("-")])]
    if not missing:
        return text

    if list_m:
        first = list_m.group(1).splitlines()[0]
        indent = len(first) - len(first.lstrip(" "))
        insert_at = list_start + list_m.end()
    else:
        indent = 4
        insert_at = list_start + 1
    add = "".join(" " * indent + f"- {n}\n" for n in missing)
    return text[:insert_at] + add + text[insert_at:]


def concrete_chain() -> list[str]:
    """从 models.json 取 code 链的具体模型名，用来替换 profile 里的 auto:* 档位。

    为什么 profile 不能用 auto:*：
    `auto:*` 是网关的档位别名，底层是 qwen/gpt-oss 的轮换，模型目录里查不到
    它的上下文窗口 → 落到兜底默认值 → 一次性会话的辅助调用（压缩/终检）
    误判"对话太大"直接失败，而失败会顺着 fallback 一路回退，最后把整个会话
    判成 error：
        "This conversation is too long for auto:reviewer ..."
    主 profile 因为声明了 model_overrides 还能撑住，profile 的配置更薄，
    所以必须换成具体模型。
    """
    try:
        d = json.loads((STACK / "config" / "models.json").read_text(encoding="utf-8"))
        chain = list(((d.get("task_types") or {}).get("code") or {}).get("chain") or [])
        return [m for m in chain if m and not m.startswith("auto:")]
    except Exception as exc:  # noqa: BLE001
        # 不要静默返回空列表：那样 fallback 里的 auto:* 会原样留在 profile 里，
        # 而这正是要消除的东西。说清楚，让人能看见。
        print(f"  ! 读不出 models.json（{type(exc).__name__}: {exc}），"
              f"profile 的回退链仍会含 auto:*", file=sys.stderr)
        return []


def _adjust_model_section(text: str, yaml) -> str:
    # profile 的默认模型用**具体名字**，不用 auto:* 档位。
    # auto:* 是网关内部的 fallback 链，Hermes 的模型目录里查不到窗口，
    # 一次性会话在"策略没拿到模型、退回默认"时会按兜底窗口判断，
    # 容易误判"对话太大"再触发一次注定失败的压缩。
    # provider 仍然固定 llmhub——默认值只是兜底，不是出口。
    d = yaml.safe_load(text) or {}
    m = dict(d.get("model") or {})
    m["default"] = "qwen/qwen3.8-27b"
    m["provider"] = "llmhub"
    d["model"] = m
    return yaml.safe_dump(d, allow_unicode=True, sort_keys=False)


def _adjust_agent_section(text: str, profile: str, yaml) -> str:
    # 一次性会话的轮数上限 = **思考深度**，由限额面板统一给。
    #
    # 原来这里硬写 20。后果不是"少几轮"，是**面板上的滑块是假的**：
    # 网页把 life/worker 的 max_turns 调到 80，limits.apply_turns() 写进
    # profile；下一次 install/apply-config 又把它压回 20——同一字段两个写入方。
    # 现在两个写入方读同一个真值，谁后跑都是同一个数。
    #
    # 40 轮主会话是给人交互用的；面板不可用时才退回旧的 20。
    d = yaml.safe_load(text) or {}
    knob = {"life": "turns.life_profile_max_turns",
            "worker": "turns.worker_profile_max_turns",
            "manager": "turns.manager_profile_max_turns"}.get(profile)
    turns = 20
    if knob:
        try:
            from agent_stack import limits as _L
            turns = int(_L.get(knob) or 20)
        except Exception:  # noqa: BLE001  # noqa: swallow（面板读不到用旧值）
            turns = 20
    d.setdefault("agent", {})["max_turns"] = turns
    return yaml.safe_dump(d, allow_unicode=True, sort_keys=False)


def _adjust_compression_section(text: str, yaml) -> str:
    # 一次性会话不做上下文压缩。
    # 理由：压缩本身是一次模型调用，profile 里配的是 auto:executor 档位
    # （模型目录查不到窗口 → 兜底值 → 误判"对话太大"），压不动还占一次调用。
    # profile 的会话由 agent.max_turns 和消息长度天然有界；真的撑爆时
    # bridge 会重试、life 的 implement 有 `default` profile 兜底路径。
    d = yaml.safe_load(text) or {}
    d["compression"] = {**(d.get("compression") or {}), "enabled": False}
    return yaml.safe_dump(d, allow_unicode=True, sort_keys=False)


def _adjust_auxiliary_section(text: str, yaml) -> str:
    d = yaml.safe_load(text) or {}
    for spec in (d.get("auxiliary") or {}).values():
        if isinstance(spec, dict):
            spec["enabled"] = False
    return yaml.safe_dump(d, allow_unicode=True, sort_keys=False)


def _adjust_fallback_providers_section(text: str, yaml) -> str:
    d = yaml.safe_load(text) or {}
    lst = list(d.get("fallback_providers") or [])
    chain = concrete_chain()
    out = []
    for i, e in enumerate(lst):
        if not isinstance(e, dict):
            continue
        m = str(e.get("model") or "")
        if m.startswith("auto:") and i < len(chain):
            e = {**e, "model": chain[i]}
        out.append(e)
    d["fallback_providers"] = out
    return yaml.safe_dump(d, allow_unicode=True, sort_keys=False)


_PROFILE_ADJUSTERS = {
    "model": _adjust_model_section,
    "agent": _adjust_agent_section,
    "compression": _adjust_compression_section,
    "auxiliary": _adjust_auxiliary_section,
    "fallback_providers": _adjust_fallback_providers_section,
}


def profile_adjust(key: str, text: str, profile: str = "") -> str:
    """把主 profile 的配置段改造成适合**一次性会话**的形态。

    worker / life 这两个 profile 只跑 `hermes -z`（bridge 派活、kanban worker、
    life 实现者），它们：
      · 不需要交互式的辅助调用（review / approval / 标题 / 分类）——
        每开一个都是额外的模型调用，而且都可能因为窗口太小而失败
      · 回退链里不能有 auto:*（见 concrete_chain 的说明）

    上一版 apply-config 是把主 profile 的段**原样**写进 profile，等于把
    programmatic_profile_compression.py 辛苦关掉的东西全部重新打开，
    连回退链也换回 auto:*。这是自己和自己打架。
    """
    import yaml

    handler = _PROFILE_ADJUSTERS.get(key)
    if handler is None:
        return text
    return handler(text, profile, yaml)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", help="目标 profile 名（如 worker）")
    ap.add_argument("--target", help="直接指定 config.yaml 路径")
    ap.add_argument("--check", action="store_true", help="只检查，不写入")
    args = ap.parse_args()

    if args.target:
        target = Path(args.target)
    elif args.profile:
        target = Path.home() / ".hermes" / "profiles" / args.profile / "config.yaml"
    else:
        target = Path.home() / ".hermes" / "config.yaml"

    if not target.exists():
        print(f"✗ 目标不存在: {target}", file=sys.stderr)
        return 1

    env = load_env()
    text = target.read_text(encoding="utf-8")

    print(f"目标: {target}")
    if not env["GATEWAY_KEY"]:
        print("  ! GATEWAY_KEY 为空，providers 段会缺少 api_key", file=sys.stderr)

    # profile 的配置要按"一次性会话"改造，不能原样照抄主 profile
    is_profile = bool(args.profile)

    changed = []
    rendered: dict[str, str] = {}
    for key in OWNED:
        src = SECTIONS_DIR / f"{key}.yaml"
        if not src.exists():
            print(f"  跳过 {key}（无模板）")
            continue
        body = render(src.read_text(encoding="utf-8"), env)  # 提前暴露占位符问题
        if is_profile:
            body = profile_adjust(key, body, args.profile)
        text = strip_section(text, key)
        changed.append(key)
        rendered[key] = body

    # 截掉上一次安装留下的管理块（从标记行前面的分隔线开始），保证幂等
    marker = "# 以下段由 agent-stack 管理"
    if marker in text:
        idx = text.index(marker)
        head = text[:idx]
        # 往回退到那行 `# ====` 分隔线
        lines = head.splitlines()
        while lines and lines[-1].lstrip().startswith("#"):
            lines.pop()
        text = "\n".join(lines)

    # 统一追加在末尾，顺序固定，便于 diff
    text = text.rstrip() + "\n\n# " + "=" * 74 + "\n"
    text += "# 以下段由 agent-stack 管理（~/agent-stack/config/sections/）\n"
    text += "# Hermes 升级后重跑 `agent-stack install` 即可恢复，不要手工改\n"
    text += "# " + "=" * 74 + "\n"
    for key in changed:
        text += "\n" + rendered[key].strip() + "\n"

    # 用户插件是 opt-in 的，必须登记到 plugins.enabled 才会加载。
    # 注意：local-http 抓取器装在 bundled 目录（plugins/web/local_http），
    # bundled backend 插件自动加载，不需要登记。这里只登记用户插件。
    text = ensure_enabled_plugins(text, ["agent-stack-tools"])

    # 校验 YAML
    import yaml

    try:
        cfg = yaml.safe_load(text)
    except Exception as exc:  # noqa: BLE001
        print(f"✗ 生成结果不是合法 YAML: {exc}", file=sys.stderr)
        return 1

    for key in changed:
        if key not in cfg:
            print(f"✗ 校验失败：{key} 段缺失", file=sys.stderr)
            return 1

    if args.check:
        print(f"✓ 检查通过，将写入 {len(changed)} 段: {', '.join(changed)}")
        return 0

    shutil.copy(target, target.with_suffix(".yaml.bak-agent-stack"))
    target.write_text(text, encoding="utf-8")
    print(f"✓ 已写入 {len(changed)} 段: {', '.join(changed)}")
    print(f"  备份: {target.name}.bak-agent-stack")
    return 0


if __name__ == "__main__":
    sys.exit(main())
