#!/usr/bin/env python3
"""bootstrap-check —— 新环境首跑体检（零依赖、零网络、零副作用）。

clone 之后的第一条命令：

    python3 scripts/bootstrap-check.py

它只**读文件系统**回答三件事，每一项都给"怎么修"，而不是给个红字完事：
1. 布局齐不齐——src/bin/config/roles/tests 的承重文件在不在；
2. 配置能不能解析——limits/providers/models/runtime 等 JSON；
3. 执行引擎在不在——hermes bin（或 command 引擎的模板是否给了）。

退出码：0=可以继续（允许 ⚠ 警告，比如还没装 hermes），1=有 ✗ 硬伤必须
先修。`--root` 指定仓库根（默认=脚本位置的上两级）；`--json` 机器可读。
本脚本不 import agent_stack 任何模块（首跑时依赖可能还没就位）、不起
子进程（体检本身不能成为第一个故障点）。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

_SCRIPT_ROOT = Path(__file__).resolve().parents[1]

_LAYOUT = [
    "src/agent_stack/__init__.py",
    "src/agent_stack/apps/console.py",
    "bin/agent-stack",
    "config/limits.json",
    "config/providers.json",
    "roles/",
    "tests/run-local.py",
]
_OPTIONAL_JSON = ["config/models.json", "config/actions.json"]


class _CheckReporter:
    """体检结果收集器：即时打印并累计 error/warning（与原 ok/warn/bad 闭包一致）。"""

    def __init__(self) -> None:
        self.checks: list[dict] = []
        self.errors = 0
        self.warnings = 0

    def ok(self, msg: str) -> None:
        self.checks.append({"level": "ok", "msg": msg})
        print(f"  ✓ {msg}")

    def warn(self, msg: str) -> None:
        self.warnings += 1
        self.checks.append({"level": "warn", "msg": msg})
        print(f"  ⚠ {msg}")

    def bad(self, msg: str) -> None:
        self.errors += 1
        self.checks.append({"level": "error", "msg": msg})
        print(f"  ✗ {msg}")


def _check_python_version(rep: _CheckReporter) -> None:
    # ── 1. Python 版本 ──────────────────────────────────────
    if sys.version_info >= (3, 10):
        rep.ok(f"Python {sys.version_info.major}.{sys.version_info.minor}（需 ≥3.10）")
    else:
        rep.bad(f"Python {sys.version_info.major}.{sys.version_info.minor} 太老，"
            "需要 ≥3.10（树莓派上 `sudo apt install python3` 一般就够）")


def _check_layout(root: Path, rep: _CheckReporter) -> None:
    # ── 2. 布局 ─────────────────────────────────────────────
    missing = [rel for rel in _LAYOUT if not (root / rel).exists()]
    if missing:
        rep.bad("布局缺件：" + "、".join(missing) +
            "——看起来不是完整的 agent-stack 仓库，重新 clone 或解压")
    else:
        rep.ok(f"布局齐整（{len(_LAYOUT)} 个承重文件全在）")


def _check_json_files(root: Path, rep: _CheckReporter) -> None:
    # ── 3. 必备配置解析 ─────────────────────────────────────
    for rel in ("config/limits.json", "config/providers.json"):
        p = root / rel
        if not p.exists():
            rep.bad(f"{rel} 不存在（出厂自带文件，缺了说明解压不完整）")
            continue
        try:
            json.loads(p.read_text(encoding="utf-8"))
            rep.ok(f"{rel} 可解析")
        except (OSError, ValueError) as exc:
            rep.bad(f"{rel} 解析失败：{type(exc).__name__}——修正 JSON 或还原出厂文件")
    for rel in _OPTIONAL_JSON:
        p = root / rel
        if not p.exists():
            continue
        try:
            json.loads(p.read_text(encoding="utf-8"))
            rep.ok(f"{rel} 可解析")
        except (OSError, ValueError) as exc:
            rep.bad(f"{rel} 解析失败：{type(exc).__name__}——修正或删掉（可缺省）")


def _check_secrets(root: Path, rep: _CheckReporter) -> None:
    # ── 4. 密钥模板（敏感文件分区：config/private/，0700/0600） ──
    priv_dir = root / "config" / "private"
    priv_env = priv_dir / "secrets.env"
    legacy_env = root / "config" / "stack.env"
    if priv_env.exists():
        rep.ok("config/private/secrets.env 在位（敏感分区：不进 git，永远不该被提交）")
        if os.name != "nt":
            try:
                for p, want in ((priv_dir, 0o700), (priv_env, 0o600)):
                    mode = p.stat().st_mode & 0o777
                    if mode & 0o077:
                        rep.warn(f"{p.relative_to(root)} 权限 {mode:o} 过宽：chmod {want:o} {p.relative_to(root)}")
            except OSError:  # noqa: swallow（读不到权限位就跳过这项检查）  # noqa: BLE001
                pass
        if legacy_env.exists():
            rep.warn("旧版 config/stack.env 仍在——读取已优先 private/secrets.env，确认后删掉旧文件")
    elif legacy_env.exists():
        rep.ok("config/stack.env 在位（密钥不进 git；建议迁到 config/private/secrets.env 分区）")
    elif (root / "config" / "stack.env.example").exists():
        rep.warn("密钥文件不存在——`mkdir -p config/private && chmod 700 config/private && "
             "cp config/stack.env.example config/private/secrets.env && "
             "chmod 600 config/private/secrets.env` 然后填值"
             "（GATEWAY_URL/GATEWAY_KEY 指向你的 OpenAI 兼容端点，"
             "DASH_TOKEN 是控制台口令）")
    else:
        rep.warn("密钥文件不存在且没有 example 模板——"
             "自己建一个 config/private/secrets.env（0600）：GATEWAY_URL / GATEWAY_KEY / DASH_TOKEN")


def _check_engine(root: Path, rep: _CheckReporter) -> None:
    # ── 5. 执行引擎 ─────────────────────────────────────────
    rt_cfg: dict = {}
    rt = root / "config" / "runtime.json"
    if rt.exists():
        try:
            d = json.loads(rt.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                rt_cfg = d
            rep.ok("config/runtime.json 可解析")
        except (OSError, ValueError) as exc:
            rep.bad(f"config/runtime.json 解析失败：{type(exc).__name__}——"
                "修正或删掉（缺省=hermes 引擎）")
    engine = str(rt_cfg.get("engine") or "hermes")
    if engine == "command":
        tmpl = rt_cfg.get("argv_template")
        if isinstance(tmpl, list) and tmpl:
            rep.ok(f"command 引擎模板在位（{len(tmpl)} 条；契约见 docs/RUNTIME-ADAPTER.md）")
        else:
            rep.bad("engine=command 但 argv_template 不是非空数组——"
                "看 docs/RUNTIME-ADAPTER.md 的模板契约")
    else:
        bin_override = str(rt_cfg.get("bin") or "")
        cand = [(os.environ.get("HERMES_BIN") or "").strip(),
                bin_override,
                shutil.which("hermes") or "",
                str(Path(os.environ.get("AGENT_STACK_HOME") or Path.home()).expanduser()
                / ".local" / "bin" / "hermes")]
        found = next((c for c in cand if c and Path(c).exists()), "")
        if found:
            rep.ok(f"hermes 引擎在位：{found}")
        else:
            rep.warn("没找到 hermes 可执行文件——装它（这是出厂引擎），"
                 "或在 config/runtime.json 里 engine=command 换成任意 "
                 "agent CLI（契约见 docs/RUNTIME-ADAPTER.md）")


def _check_systemd(root: Path, rep: _CheckReporter) -> None:
    # ── 6. systemd 单元（信息性） ───────────────────────────
    sdir = root / "systemd"
    units = list(sdir.glob("*.service")) if sdir.exists() else []
    if units:
        rep.ok(f"systemd 单元 {len(units)} 个（常驻部署用，见 docs/README.md 索引的系统运行手册）")


def _check(root: Path) -> tuple[list[dict], int, int]:
    rep = _CheckReporter()
    _check_python_version(rep)
    _check_layout(root, rep)
    _check_json_files(root, rep)
    _check_secrets(root, rep)
    _check_engine(root, rep)
    _check_systemd(root, rep)
    return rep.checks, rep.errors, rep.warnings


def main() -> int:
    ap = argparse.ArgumentParser(description="agent-stack 首跑体检")
    ap.add_argument("--root", default=str(_SCRIPT_ROOT), help="仓库根目录")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    args = ap.parse_args()
    root = Path(args.root).expanduser().resolve()

    print(f"agent-stack 首跑体检 —— {root}")
    checks, errors, warnings = _check(root)

    if args.json:
        print(json.dumps({"root": str(root), "ok": errors == 0,
                          "errors": errors, "warnings": warnings,
                          "checks": checks}, ensure_ascii=False))
    else:
        print()
        if errors:
            print(f"✗ {errors} 个硬伤——先修再继续（修完重跑本命令）")
            return 1
        print(f"✓ 布局与配置就绪（{warnings} 个警告）")
        print("下一步：")
        print("  1. 密钥：mkdir -p config/private && cp config/stack.env.example config/private/secrets.env && chmod 600 config/private/secrets.env 并填值")
        print("  2. 常驻：bash install.sh（装 hermes 侧插件），详见 docs/README.md 索引的系统运行手册")
        print("  3. 回归：python3 tests/run-local.py（约 15 分钟，零外部依赖）")
        print('  4. 交第一个任务：bin/agent-stack submit "你的目标"')
    return 0 if errors == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
