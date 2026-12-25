#!/usr/bin/env python3
"""swarm doctor 依赖面 Hermes CLI 版本/在场状态（第四十九批）。

钉住：命令解析同 session 口径（env HERMES_BIN > runtime.json
bin > ~/.local/bin/hermes）；在场跑带超时 --version 报版本，
解析不出/非零退出报 unknown 不猜；缺失明说且 engine=hermes
进 warnings、engine=command 不警告；probe 关时绝不执行 CLI
（控制台纪律）；render 带引擎/来源/版本/状态。
假 CLI 脚本，不碰真 Hermes。
"""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_doctor as SD              # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name} {detail}")
    return bool(cond)


def _fake_cli(path: Path, body: str) -> Path:
    # body 是 Python 代码。POSIX 写 shebang 脚本；Windows 无
    # shebang/PATHEXT 认 .bat，写 .py + .bat 包装真执行。
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        script = path.with_name(path.name + ".py")
        script.write_text(body + "\n", encoding="utf-8")
        bat = path.with_name(path.name + ".bat")
        bat.write_text(
            "@echo off\r\n"
            f'"{sys.executable}" "%~dp0{script.name}" %*\r\n',
            encoding="utf-8", newline="")
        return bat
    path.write_text(f"#!{sys.executable}\n" + body + "\n",
                    encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def _hermes(env, config_dir=None, **kw):
    deps = {d["name"]: d for d in SD.dependency_states(
        env, config_dir=config_dir, **kw)}
    return deps["hermes_cli"]


def _warnings_for(env, config_dir=None):
    deps = SD.dependency_states(env, config_dir=config_dir)
    return SD._warnings(SD.switch_states(env),
                        SD.config_states(env, config_dir), deps)


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg = tmp / "config"
        cfg.mkdir()
        home = tmp / "home"
        home.mkdir()

        # ── 缺失明说 + engine=hermes 进 warnings ──
        env = {"HOME": str(home), "PATH": str(tmp / "empty-bin")}
        row = _hermes(env, cfg)
        check("缺失 available False 且版本 unavailable",
              row["available"] is False and row["origin"] is None
              and row["version"]["status"] == "unavailable"
              and row["version"]["detected_version"] is None, str(row))
        check("缺省命令 ~/.local/bin/hermes 来源 default",
              row["command"] == str(home / ".local" / "bin" / "hermes")
              and row["command_source"] == "default"
              and row["engine"] == "hermes", str(row))
        codes = {w["code"] for w in _warnings_for(env, cfg)}
        check("engine=hermes 缺失进 warnings",
              "hermes_cli_missing" in codes, str(codes))

        # ── env HERMES_BIN 在场 + 版本探测 ──
        fake = _fake_cli(tmp / "bin" / "hermes",
                         'print("hermes 1.4.2")')
        env2 = {"HOME": str(home), "HERMES_BIN": str(fake)}
        row = _hermes(env2, cfg)
        check("env 命令在场且版本 detected",
              row["available"] is True and row["origin"] == str(fake)
              and row["command_source"] == "env"
              and row["version"]["status"] == "detected"
              and row["version"]["detected_version"] == "1.4.2",
              str(row))
        codes = {w["code"] for w in _warnings_for(env2, cfg)}
        check("在场且版本明不造 hermes 警告",
              not any(c.startswith("hermes_") for c in codes),
              str(codes))

        # ── JSON 版本形状 ──
        fake_json = _fake_cli(tmp / "bin" / "hermes-json",
                              'import json; print(json.dumps({"version": "v2.0.0-beta.1"}))')
        row = _hermes({"HOME": str(home),
                       "HERMES_BIN": str(fake_json)}, cfg)
        check("JSON version 形状解析",
              row["version"]["detected_version"] == "2.0.0-beta.1",
              str(row))

        # ── 版本探不到 unknown + warnings，不猜 ──
        fake_bad = _fake_cli(tmp / "bin" / "hermes-bad",
                             'import sys; print("hello there"); sys.exit(3)')
        env3 = {"HOME": str(home), "HERMES_BIN": str(fake_bad)}
        row = _hermes(env3, cfg)
        check("非零退出版本 unknown 不猜",
              row["available"] is True
              and row["version"]["status"] == "unknown"
              and row["version"]["detected_version"] is None
              and "rc=3" in row["version"]["warning"], str(row))
        codes = {w["code"] for w in _warnings_for(env3, cfg)}
        check("版本 unknown 进 warnings",
              "hermes_version_unknown" in codes, str(codes))

        # ── probe 关绝不执行（控制台纪律）──
        marker = tmp / "ran.txt"
        fake_mark = _fake_cli(
            tmp / "bin" / "hermes-mark",
            f'open(r"{marker}", "w").close(); print("hermes 9.9.9")')
        row = _hermes({"HOME": str(home),
                       "HERMES_BIN": str(fake_mark)}, cfg,
                      probe_orca_version=False)
        check("probe 关 not_probed 且未执行 CLI",
              row["available"] is True
              and row["version"]["status"] == "not_probed"
              and row["version"]["detected_version"] is None
              and not marker.exists(), str(row))
        row = _hermes({"HOME": str(home),
                       "HERMES_BIN": str(fake_mark)}, cfg,
                      probe_orca_version=False,
                      probe_hermes_version=True)
        check("显式 probe_hermes_version 可单独开",
              row["version"]["detected_version"] == "9.9.9"
              and marker.exists(), str(row))

        # ── runtime.json bin / engine=command ──
        (cfg / "runtime.json").write_text(json.dumps(
            {"engine": "hermes", "bin": str(fake)}), encoding="utf-8")
        row = _hermes({"HOME": str(home)}, cfg)
        check("runtime.json bin 来源 config",
              row["command_source"] == "config"
              and row["available"] is True
              and row["version"]["detected_version"] == "1.4.2",
              str(row))
        (cfg / "runtime.json").write_text(json.dumps(
            {"engine": "command",
             "argv_template": ["claude", "-p", "{prompt}"]}),
            encoding="utf-8")
        env4 = {"HOME": str(home), "PATH": str(tmp / "empty-bin")}
        row = _hermes(env4, cfg)
        codes = {w["code"] for w in _warnings_for(env4, cfg)}
        check("engine=command 缺失明说但不警告",
              row["engine"] == "command" and row["available"] is False
              and "非当前引擎" in row["note"]
              and "hermes_cli_missing" not in codes,
              f"{row} {codes}")

        # ── PATH 裸命令名 ──
        bindir = tmp / "pathbin"
        _fake_cli(bindir / "hermes", 'print("hermes 3.1")')
        (cfg / "runtime.json").write_text(
            json.dumps({"engine": "hermes"}), encoding="utf-8")
        row = _hermes({"HOME": str(home), "HERMES_BIN": "hermes",
                       "PATH": str(bindir)}, cfg)
        check("裸命令名走注入 PATH 且 x.y 版本可解析",
              row["available"] is True
              and row["version"]["detected_version"] == "3.1",
              str(row))

        # ── render 带引擎/来源/版本/状态 ──
        snap = {"level": "ok", "switches": [], "configs": [],
                "dependencies": SD.dependency_states(env2,
                                                     config_dir=cfg),
                "ledger": {"corrupt_topics": 0, "corrupt_units": 0},
                "warnings": []}
        text = SD.render_text(snap)
        check("render hermes 行",
              "hermes_cli: 可用" in text and "引擎 hermes" in text
              and "命令来源 env" in text and "版本 1.4.2" in text
              and "状态 detected" in text, text)
        json.dumps(snap["dependencies"])

    print(f"\n通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项:", ", ".join(_bad))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
