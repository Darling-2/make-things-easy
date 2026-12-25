#!/usr/bin/env python3
"""swarm doctor snapshot 耗时剖面（第五十二批）测试。

钉住：九面逐面墙钟耗时进 snapshot["performance"]（面名与
snapshot 键同名、总耗时/最慢面/慢面清单自洽）、慢面超阈值
逐面进 warnings 带 remedy、阈值 env 可调且写错回默认明说
（不静默当没配）、render 显示剖面段、面内异常照旧上抛不吞、
计时不落文件。慢面用真睡的假 Hermes CLI 造（--version 子
进程等待计入依赖面），不测替身。全程临时目录 + 注入 env。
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
from agent_stack.store.topic import TopicStore               # noqa: E402

_ok = 0
_bad: list[str] = []

_FACE_NAMES = ["switches", "configs", "dependencies", "ledger",
               "a2a", "triggers", "ledgers", "session_items",
               "model_gateway"]


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name} {detail}")
    return bool(cond)


def _env(tmp: Path, **extra) -> dict:
    return {"AGENT_STACK_TRIGGER_LEDGER": str(tmp / "trigger.jsonl"),
            "AGENT_STACK_A2A_PUSH_LEDGER": str(tmp / "push.jsonl"),
            "AGENT_STACK_LIFE_DIR": str(tmp / "life"),
            "HOME": str(tmp / "home"),
            "PATH": str(tmp / "empty-bin"), **extra}


def _codes(snap: dict) -> set:
    return {w["code"] for w in snap["warnings"]}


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


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg_dir = tmp / "config"
        cfg_dir.mkdir()
        store = TopicStore(tmp / "topics")

        # ── 默认剖面形状与自洽 ──
        snap = SD.snapshot(store=store, env=_env(tmp),
                           config_dir=cfg_dir)
        perf = snap["performance"]
        faces = perf["faces"]
        check("九面齐且面名与 snapshot 键同名同序",
              [f["name"] for f in faces] == _FACE_NAMES
              and all(name in snap for name in _FACE_NAMES),
              str([f["name"] for f in faces]))
        check("逐面耗时非负数 + 中文名 + slow 布尔",
              all(isinstance(f["elapsed_ms"], (int, float))
                  and f["elapsed_ms"] >= 0 and f["label"]
                  and isinstance(f["slow"], bool) for f in faces),
              str(faces))
        check("默认阈值 1000ms 来源 default 无错误",
              perf["warn_threshold_ms"] == SD.PERF_WARN_MS == 1000.0
              and perf["threshold_source"] == "default"
              and perf["threshold_error"] is None, str(perf))
        slowest = max(faces, key=lambda f: f["elapsed_ms"])
        check("最慢面与逐面最大值一致",
              perf["slowest_face"] == slowest["name"]
              and perf["slowest_ms"] == slowest["elapsed_ms"],
              str(perf))
        check("总耗时不小于九面之和（舍入容差内）",
              perf["total_ms"] + 0.01 >= perf["faces_total_ms"]
              and abs(perf["faces_total_ms"]
                      - sum(f["elapsed_ms"] for f in faces)) < 0.01,
              str(perf))
        check("慢面清单与逐面 slow 标记一致",
              perf["slow_faces"] == [f["name"] for f in faces
                                     if f["slow"]], str(perf))
        check("慢面 warnings 与慢面清单一一对应",
              {c for c in _codes(snap)
               if c.startswith("doctor_slow_face:")}
              == {f"doctor_slow_face:{n}"
                  for n in perf["slow_faces"]}, str(_codes(snap)))
        check("剖面可 JSON 序列化（--json 出口）",
              isinstance(json.dumps(snap, ensure_ascii=False), str))
        check("计时只读不落文件（config/home 未建）",
              list(cfg_dir.iterdir()) == []
              and not (tmp / "home").exists())

        # ── 阈值放宽：无慢面 ──
        snap = SD.snapshot(
            store=store, config_dir=cfg_dir,
            env=_env(tmp, AGENT_STACK_DOCTOR_PERF_WARN_MS="3600000"))
        perf = snap["performance"]
        check("env 阈值生效来源 env",
              perf["warn_threshold_ms"] == 3600000.0
              and perf["threshold_source"] == "env"
              and perf["threshold_error"] is None, str(perf))
        check("阈值放宽无慢面无慢面警告",
              perf["slow_faces"] == []
              and not any(c.startswith("doctor_slow_face:")
                          for c in _codes(snap)), str(perf))

        # ── 阈值极小：九面全慢逐面警告 ──
        snap = SD.snapshot(
            store=store, config_dir=cfg_dir,
            env=_env(tmp,
                     AGENT_STACK_DOCTOR_PERF_WARN_MS="0.000001"))
        perf = snap["performance"]
        check("阈值极小九面全慢",
              perf["slow_faces"] == _FACE_NAMES
              and all(f["slow"] for f in perf["faces"]), str(perf))
        slow_warns = [w for w in snap["warnings"]
                      if w["code"].startswith("doctor_slow_face:")]
        check("九面慢警告齐且带耗时/阈值/remedy",
              len(slow_warns) == 9
              and all(w["level"] == "warn" and w["remedy"]
                      and "超慢面阈值" in w["message"]
                      for w in slow_warns), str(slow_warns))
        text = SD.render_text(snap)
        check("render 剖面段：总计/阈值/逐面/慢标记",
              "耗时剖面" in text and "总计" in text
              and "慢面阈值" in text
              and all(name in text for name in _FACE_NAMES)
              and "（慢，超阈值）" in text, text[-800:])

        # ── 阈值写错：回默认明说 ──
        for raw in ("banana", "0", "-5", "99999999", "nan", "inf"):
            snap = SD.snapshot(
                store=store, config_dir=cfg_dir,
                env=_env(tmp, AGENT_STACK_DOCTOR_PERF_WARN_MS=raw))
            perf = snap["performance"]
            check(f"阈值写错 {raw!r} 回默认明说进 warnings",
                  perf["warn_threshold_ms"] == SD.PERF_WARN_MS
                  and perf["threshold_source"]
                  == "default_after_config_error"
                  and perf["threshold_error"]
                  and "doctor_perf_threshold_config_error"
                  in _codes(snap), str(perf))
        text = SD.render_text(snap)
        check("render 阈值配置错误明说",
              "阈值配置错误" in text and "已回默认" in text,
              text[-500:])

        # ── 真慢面：假 Hermes --version 真睡 0.3s ──
        slow_cli = _fake_cli(tmp / "bin" / "hermes",
                             "import time; time.sleep(0.3); print(\"1.2.3\")")
        snap = SD.snapshot(
            store=store, config_dir=cfg_dir,
            env=_env(tmp, HERMES_BIN=str(slow_cli),
                     AGENT_STACK_DOCTOR_PERF_WARN_MS="100"))
        perf = snap["performance"]
        dep_face = {f["name"]: f for f in perf["faces"]}[
            "dependencies"]
        check("子进程等待计入依赖面耗时（真睡 0.3s）",
              dep_face["elapsed_ms"] >= 200, str(dep_face))
        check("真慢面进 slow_faces 与 warnings",
              "dependencies" in perf["slow_faces"]
              and "doctor_slow_face:dependencies" in _codes(snap),
              str(perf))
        dep_warn = [w for w in snap["warnings"]
                    if w["code"] == "doctor_slow_face:dependencies"]
        check("依赖面慢 remedy 指 --version 子进程",
              len(dep_warn) == 1
              and "--version" in dep_warn[0]["remedy"],
              str(dep_warn))

        # ── 阈值解析单元口径 ──
        check("阈值解析：未配默认/env 正数/空白容忍",
              SD._perf_threshold({}) == (SD.PERF_WARN_MS,
                                         "default", None)
              and SD._perf_threshold(
                  {"AGENT_STACK_DOCTOR_PERF_WARN_MS": " 250 "})
              == (250.0, "env", None))

        # ── 面内异常照旧上抛不吞 ──
        raised = False
        try:
            SD.snapshot(store=object(), env=_env(tmp),
                        config_dir=cfg_dir)
        except Exception:  # noqa: swallow（测试断言异常上抛）
            raised = True
        check("面内异常上抛不被计时吞掉", raised)

    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    return 1 if _bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
