#!/usr/bin/env python3
"""sync-profile.py — 把主 profile 的关键配置同步到**所有** profile，并补活体检测配置

背景（2026-11-02 实测）
----------------------
`~/.hermes/config.yaml`（主 profile）里 providers 有 180 秒请求/停滞超时，
但 `profiles/worker` 和 `profiles/life` 里**没有**。后果不是"慢一点"：
一次上游不回包，会话会一直挂在等 socket 上；外层又用墙钟猜死活，
于是要么误杀正在等慢模型的会话，要么放过真挂死的。

这个脚本做三件事，全部幂等：
  1. 把主配置的 providers / web / browser 同步到每个 profile
     （各 profile 的 model / max_turns / 身份配置不动）。
     **不同步 fallback_providers / auxiliary**：一次性 profile（worker/life/
     manager）必须由 `programmatic_profile_compression.py` 关掉辅助调用、
     把 auto:* 回退换成具体模型。两边都抄主配置会让后跑的那个把前一个
     改回去——2026-11-02 实测 manager 因此又出现 "conversation too long"。
  2. 在每个 profile（含主配置）的 `agent:` 下写入 `turn_liveness`：
     `timeout_s: 600` / `poll_s: 15`——这是 Hermes 自己的"活动时钟"看门狗，
     不是我们的秒表（我们的 liveness 读 state.db 的 ended/lease）；
  3. 校验 YAML、校验每个 provider 的请求超时真的存在。

用法
----
    sync-profile.py            同步并校验
    sync-profile.py --check    只检查（有漂移 exit 1），给 doctor/门禁用
    sync-profile.py --dry-run  打印将要做的改动，不写文件

`--check` 是**真门禁**：它读的是写完之后会被 Hermes 真正加载的文件，
不是"脚本跑过就算"的状态。
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from pathlib import Path

HOME = Path(os.environ.get("AGENT_STACK_HOME") or Path.home()).expanduser()
HERMES = HOME / ".hermes"
MAIN = HERMES / "config.yaml"
PROFILE_DIR = HERMES / "profiles"

# fallback_providers / auxiliary 由 programmatic_profile_compression.py 管：
# 一次性 profile 需要"具体模型 + 辅助调用全关"，照抄主配置会互相覆盖。
SYNC = ["providers", "web", "browser"]
LIVENESS = {"timeout_s": 600, "poll_s": 15}
# 缺这两个键的 provider 会在"上游不回包"时无限等。180 秒与主配置一致。
PROVIDER_TIMEOUT_KEYS = ("request_timeout_seconds", "stale_timeout_seconds")

# 上一版留下的分隔注释。每次运行先把它清掉再重写，否则跑 N 次就堆 N 行。
SEP_RE = re.compile(r"\n*# ==== 以下由 sync-profile\.py[^\n]*\n", re.M)
TOP_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*:\s*(?:#.*)?$")
AGENT_HEAD = re.compile(r"^agent:\s*(?:#.*)?$")


def targets() -> list[Path]:
    """主配置 + profiles/*/config.yaml（真实存在的才算）。"""
    out = [MAIN] if MAIN.exists() else []
    if PROFILE_DIR.is_dir():
        out += sorted(p / "config.yaml" for p in PROFILE_DIR.iterdir()
                      if p.is_dir() and (p / "config.yaml").exists())
    return out


def extract(text: str, key: str) -> str:
    """取出某个顶层段（从 `key:` 到下一个顶层键之前）。"""
    m = re.search(rf"^{re.escape(key)}:.*?(?=^[A-Za-z_][A-Za-z0-9_-]*:|\Z)",
                  text, re.M | re.S)
    return m.group(0).rstrip() + "\n" if m else ""


def drop(text: str, key: str) -> str:
    """删除某个顶层段。"""
    return re.sub(rf"^{re.escape(key)}:.*?(?=^[A-Za-z_][A-Za-z0-9_-]*:|\Z)",
                  "", text, flags=re.M | re.S)


def _agent_bounds(lines: list[str]) -> tuple[int, int] | None:
    for i, line in enumerate(lines):
        if AGENT_HEAD.match(line):
            end = i + 1
            while end < len(lines):
                if lines[end].strip() and not lines[end].startswith((" ", "\t")):
                    break
                end += 1
            return i, end
    return None


def set_agent_liveness(text: str) -> str:
    """在 `agent:` 下写入 turn_liveness，**只动这一块**。

    为什么不用 yaml.safe_load + dump：那会把整份配置重排——注释、键顺序、
    引号风格全变，diff 看起来像换了个文件，人就不敢审了。
    """
    block = ["  turn_liveness:"]
    block += [f"    {k}: {v}" for k, v in LIVENESS.items()]

    lines = text.splitlines()
    bounds = _agent_bounds(lines)
    if bounds is None:
        # 没有 agent 段：整段追加（不猜别的段在哪）
        if lines and lines[-1].strip():
            lines.append("")
        lines += ["agent:"] + block
        return "\n".join(lines).rstrip() + "\n"

    start, end = bounds
    # 找 agent 块里已有的 turn_liveness（2 空格缩进）
    hit = None
    for i in range(start + 1, end):
        if re.match(r"^  turn_liveness:\s*(?:#.*)?$", lines[i]):
            hit = i
            break
    if hit is not None:
        sub_end = hit + 1
        while sub_end < end:
            ln = lines[sub_end]
            # 空行也要停：否则会把 agent 段与下一段之间的分隔空行吃掉，
            # 第二次运行写出的文件就和第一次不一样（--check 永远报漂移）。
            if not ln.strip() or not ln.startswith("    "):
                break
            sub_end += 1
        lines[hit:sub_end] = block
    else:
        # 插在 agent 块末尾；若末尾是空行，插在空行之前
        at = end
        while at > start + 1 and not lines[at - 1].strip():
            at -= 1
        lines[at:at] = block
    return "\n".join(lines).rstrip() + "\n"


def build(main_text: str, current: str, is_main: bool) -> str:
    """返回目标文件应有的内容。主配置只补 liveness，profile 还同步共享段。"""
    out = current
    if not is_main:
        out = SEP_RE.sub("\n", out).rstrip()
        added: list[str] = []
        for key in SYNC:
            block = extract(main_text, key)
            if not block:
                continue
            out = drop(out, key).rstrip()
            added.append(key)
        out += "\n\n# ==== 以下由 sync-profile.py 从主 profile 同步 ====\n"
        for key in added:
            out += "\n" + extract(main_text, key) + "\n"
    return set_agent_liveness(out)


def same_semantics(main_text: str, current: str, is_main: bool) -> bool:
    """忽略注释/格式，判断 profile 的**有效配置**是否已经对齐。

    `--check` 原来按文本比：`programmatic_profile_compression.py` 用
    yaml.safe_dump 重写 profile（注释会被去掉），文本必然不同，于是两套
    体检互相打架——一个说"已收窄"，另一个说"有漂移"。门禁比的是"加载后
    行为是否一致"，不是注释是否相同。
    """
    import yaml
    try:
        cur = yaml.safe_load(current) or {}
        want = yaml.safe_load(current) or {}
        main = yaml.safe_load(main_text) or {}
    except Exception:  # noqa: BLE001  # noqa: swallow（profile YAML解析不了返回False，本轮同步放弃不写坏配置）
        return False
    if not is_main:
        for key in SYNC:
            if key in main:
                want[key] = main[key]
    agent = want.setdefault("agent", {})
    agent["turn_liveness"] = dict(LIVENESS)
    return cur == want


def _validate_liveness(cfg: dict, errs: list[str]) -> None:
    """turn_liveness 的超时/轮询间隔必须为正数。"""
    tl = ((cfg.get("agent") or {}).get("turn_liveness") or {})
    if int(tl.get("timeout_s") or 0) <= 0:
        errs.append("agent.turn_liveness.timeout_s 未设置")
    if int(tl.get("poll_s") or 0) <= 0:
        errs.append("agent.turn_liveness.poll_s 未设置")


def _validate_provider_timeouts(cfg: dict, errs: list[str]) -> dict:
    """每个 provider 的超时键必须为正数；返回 providers 段（可能为空）。"""
    provs = cfg.get("providers") or {}
    if not provs:
        errs.append("providers 段为空")
        return provs
    for name, p in provs.items():
        if not isinstance(p, dict):
            continue
        for key in PROVIDER_TIMEOUT_KEYS:
            try:
                val = float(p.get(key) or 0)
            except (TypeError, ValueError):
                val = 0.0
            if val <= 0:
                errs.append(f"providers.{name}.{key} 未设置")
    return provs


def _validate_model_provider(cfg: dict, provs: dict, errs: list[str]) -> None:
    """主模型出口必须指向 providers 段里真实存在的 provider。

    这一条防的是最隐蔽的绕过：所有执行路径都带 `-m --provider`，
    但"不带 -m 的调用"（交互式、Hermes 后台任务、漏传参的脚本）走
    model.provider。它曾经是 nous（直连），而 doctor 当时只查 providers
    段，永远发现不了。provider 不在表里同样危险：可能落到 Hermes 内置的
    直连供应商上。
    """
    mdl = cfg.get("model") or {}
    pname = str(mdl.get("provider") or "")
    if not pname:
        errs.append("model.provider 未设置（会落到 Hermes 默认供应商）")
    elif pname not in provs:
        errs.append(f"model.provider={pname} 不在 providers 段")


def validate(path: Path) -> list[str]:
    """读**最终文件**，返回问题列表（空 = 通过）。"""
    import yaml

    errs: list[str] = []
    try:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        return [f"YAML 解析失败：{exc}"]

    _validate_liveness(cfg, errs)
    provs = _validate_provider_timeouts(cfg, errs)
    _validate_model_provider(cfg, provs, errs)
    return errs


def _sync_profile_path(path: Path, main_text: str, a) -> tuple[bool, list[str]]:
    """同步单个 profile：算目标文本、必要时落盘、校验并打印状态。

    返回 (最终是否有漂移, 校验错误列表)。漂移清单与失败计数由调用方汇总。
    """
    current = path.read_text(encoding="utf-8")
    want = build(main_text, current, is_main=(path == MAIN))
    changed = want != current
    if (changed and a.check
            and same_semantics(main_text, current, is_main=(path == MAIN))):
        # 文本不同但加载后的有效配置一致（典型：另一脚本重写过 YAML、
        # 注释丢了）。门禁不该因此报红。
        changed = False
    if changed and not a.check and not a.dry_run:
        shutil.copy(path, path.with_suffix(".yaml.bak-sync"))
        tmp = path.with_suffix(".yaml.sync-tmp")
        tmp.write_text(want, encoding="utf-8")
        os.replace(tmp, path)   # 原子写：写一半被 kill 会留下半截 YAML
    if a.check or a.dry_run:
        # 检查的是"写完之后会不会通过"：用 want 的临时内容做校验，
        # 否则 --check 永远看到旧文件、报同一个问题。
        if changed:
            import tempfile
            with tempfile.NamedTemporaryFile(
                    "w", suffix=".yaml", encoding="utf-8",
                    delete=False) as fh:
                fh.write(want)
                tmp_path = Path(fh.name)
            try:
                errs = validate(tmp_path)
            finally:
                tmp_path.unlink(missing_ok=True)
        else:
            errs = validate(path)
    else:
        errs = validate(path)
    label = "main" if path == MAIN else path.parent.name
    state = "已更新" if (changed and not a.check and not a.dry_run) else (
        "有漂移" if changed else "一致")
    print(f"[{label}] {state}")
    if errs:
        for e in errs:
            print(f"  ✗ {e}")
    elif changed and not a.check:
        print("  ✓ YAML / turn_liveness / provider 超时校验通过")
    return changed, errs


def main() -> int:
    ap = argparse.ArgumentParser(prog="sync-profile")
    ap.add_argument("--check", action="store_true", help="只检查，有漂移返回 1")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不写文件")
    a = ap.parse_args()

    if not MAIN.exists():
        sys.exit(f"主配置不存在: {MAIN}")
    main_text = MAIN.read_text(encoding="utf-8")
    paths = targets()
    if not paths:
        sys.exit("没有找到任何 profile 配置")

    drift: list[Path] = []
    failed = 0
    for path in paths:
        changed, errs = _sync_profile_path(path, main_text, a)
        if changed:
            drift.append(path)
        if errs:
            failed += 1

    if a.check:
        if drift or failed:
            print("\n✗ 配置未对齐：" + ", ".join(
                ("main" if p == MAIN else p.parent.name) for p in drift))
            return 1
        print("\n✓ 所有 profile 配置一致且门禁通过")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
