#!/usr/bin/env python3
"""swarm doctor triggers 面（apps/swarm_doctor.trigger_states）测试。

钉住：无配置空表不报错、逐源 signature_scheme/签名头/payload
形状/secret 存在性（只报设置与否不回显值）、slack_events 受理
口径、平台形状一致性警告（secret 缺失/未验签 HTTP 源/非 HTTP
源声明 secret/schedule 无时隙进 warnings，slack message 受理/
github 通用签名/interval+cron/投递目录缺失只记 info 不误报）、
坏配置报 error 不重复造警告、disabled 源不列、snapshot/render
集成、只读不落文件。全程临时目录 + 注入 env，不联网不碰真配置。
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_doctor as SD              # noqa: E402
from agent_stack.store.topic import TopicStore               # noqa: E402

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


def _write_triggers(cfg_dir: Path, rows: list[dict]) -> None:
    (cfg_dir / "triggers.json").write_text(
        json.dumps({"triggers": rows}), encoding="utf-8")


def _codes(snap: dict) -> set:
    return {w["code"] for w in snap["warnings"]}


def _row(state: dict, name: str) -> dict:
    return next(r for r in state["sources"] if r["name"] == name)


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg_dir = tmp / "config"
        cfg_dir.mkdir()
        store = TopicStore(tmp / "topics")

        # ── 无配置：空表不报错 ──
        state = SD.trigger_states({}, cfg_dir)
        check("无 triggers 配置空表不报错",
              state["config_exists"] is False
              and state["sources"] == [] and state["error"] is None)
        snap = SD.snapshot(store=store, env={}, config_dir=cfg_dir)
        check("无配置 snapshot 含 triggers 面且无 trigger 警告",
              snap["triggers"]["sources"] == []
              and not any(c.startswith("trigger_")
                          for c in _codes(snap)))

        # ── 平台源齐备：scheme/头/形状/secret 存在性，值不回显 ──
        _write_triggers(cfg_dir, [
            {"name": "slack-hook", "kind": "webhook",
             "signature_scheme": "slack",
             "secret_env": "MY_SLACK_SECRET",
             "slack_events": ["app_mention"]},
            {"name": "linear-hook", "kind": "webhook",
             "signature_scheme": "linear",
             "secret_env": "MY_LINEAR_SECRET"},
            {"name": "repo-issues", "kind": "github_issue",
             "signature_scheme": "github",
             "secret_env": "MY_GH_SECRET",
             "labels": ["agent-stack"]},
            {"name": "ci-webhook", "kind": "webhook",
             "secret_env": "MY_CI_SECRET"},
            {"name": "off-hook", "kind": "webhook", "enabled": False},
        ])
        secret_value = "s3cr3t-" + "value-must-not-echo"
        env = {"MY_SLACK_SECRET": secret_value,
               "MY_LINEAR_SECRET": secret_value,
               "MY_GH_SECRET": secret_value,
               "MY_CI_SECRET": secret_value}
        state = SD.trigger_states(env, cfg_dir)
        slack = _row(state, "slack-hook")
        check("slack 源 scheme/头/形状/slack_events 口径",
              slack["signature_scheme"] == "slack"
              and slack["signature_headers"] == ["X-Slack-Signature"]
              and slack["payload_shape"] == "slack_events_api"
              and slack["slack_events"] == ["app_mention"]
              and slack["slack_events_disabled"] == ["message"]
              and slack["issues"] == [])
        check("linear/github/generic 形状与头",
              _row(state, "linear-hook")["payload_shape"]
              == "linear_issue"
              and _row(state, "linear-hook")["signature_headers"]
              == ["Linear-Signature"]
              and _row(state, "repo-issues")["payload_shape"]
              == "github_issue"
              and _row(state, "repo-issues")["labels"]
              == ["agent-stack"]
              and _row(state, "ci-webhook")["signature_scheme_label"]
              == "generic"
              and _row(state, "ci-webhook")["payload_shape"]
              == "generic"
              and _row(state, "ci-webhook")["slack_events"] is None)
        check("secret 只报存在性不回显值",
              slack["secret"] == {"env": "MY_SLACK_SECRET",
                                  "set": True,
                                  "named_in_config": True}
              and secret_value not in json.dumps(state))
        check("disabled 源不列（load_triggers 口径）",
              all(r["name"] != "off-hook" for r in state["sources"])
              and len(state["sources"]) == 4)
        snap = SD.snapshot(store=store, env=env, config_dir=cfg_dir)
        check("齐备配置无 trigger 警告且 secret 不进 snapshot",
              not any(c.startswith("trigger_") for c in _codes(snap))
              and secret_value not in json.dumps(snap))

        # ── secret 缺失：warn 进 warnings ──
        state = SD.trigger_states({}, cfg_dir)
        check("secret 缺失行内 warn 且只报 env 名",
              _row(state, "slack-hook")["secret"]["set"] is False
              and _row(state, "slack-hook")["issues"][0]["code"]
              == "secret_env_missing")
        snap = SD.snapshot(store=store, env={}, config_dir=cfg_dir)
        check("secret 缺失汇总进 warnings",
              "trigger_secret_env_missing:slack-hook" in _codes(snap)
              and "trigger_secret_env_missing:ci-webhook"
              in _codes(snap))

        # ── 未验签 HTTP 源 + 非 HTTP 声明 secret + schedule 无时隙 ──
        _write_triggers(cfg_dir, [
            {"name": "open-hook", "kind": "webhook", "allow_unsigned": True},
            {"name": "nightly", "kind": "schedule",
             "goal_template": "夜间审计跑全量回归",
             "secret_env": "MY_UNUSED_SECRET"},
            {"name": "both-slot", "kind": "schedule",
             "goal_template": "双时隙口径检查任务",
             "interval_minutes": 60, "cron": "0 3 * * *"},
            {"name": "inbox", "kind": "file_drop",
             "directory": str(tmp / "no-such-inbox")},
        ])
        state = SD.trigger_states({"MY_UNUSED_SECRET": "x"}, cfg_dir)
        check("未验签 webhook warn",
              _row(state, "open-hook")["signature_required"] is False
              and _row(state, "open-hook")["secret"] is None
              and _row(state, "open-hook")["issues"][0]["code"]
              == "unsigned_http_trigger")
        check("schedule 声明 secret 无效 + 无时隙双 warn",
              {i["code"] for i in _row(state, "nightly")["issues"]}
              == {"secret_env_ignored", "schedule_no_slot"})
        check("interval+cron 只记 info",
              _row(state, "both-slot")["issues"][0]["code"]
              == "schedule_interval_and_cron"
              and _row(state, "both-slot")["issues"][0]["level"]
              == "info")
        check("投递目录缺失只记 info 且如实报不存在",
              _row(state, "inbox")["directory_exists"] is False
              and _row(state, "inbox")["issues"][0]["level"] == "info")
        snap = SD.snapshot(store=store,
                           env={"MY_UNUSED_SECRET": "x"},
                           config_dir=cfg_dir)
        check("warn 进 warnings、info 不误报",
              "trigger_unsigned_http_trigger:open-hook" in _codes(snap)
              and "trigger_schedule_no_slot:nightly" in _codes(snap)
              and not any("both-slot" in c or "inbox" in c
                          for c in _codes(snap)))

        # ── slack message 受理 / github 通用签名只记 info ──
        _write_triggers(cfg_dir, [
            {"name": "slack-all", "kind": "webhook",
             "signature_scheme": "slack",
             "secret_env": "MY_SLACK_SECRET"},
            {"name": "gh-generic", "kind": "github_issue",
             "secret_env": "MY_GH_SECRET"},
        ])
        env = {"MY_SLACK_SECRET": "x", "MY_GH_SECRET": "x"}
        state = SD.trigger_states(env, cfg_dir)
        check("slack 默认两类受理且 message 记 info",
              _row(state, "slack-all")["slack_events"]
              == ["app_mention", "message"]
              and _row(state, "slack-all")["slack_events_disabled"]
              == []
              and _row(state, "slack-all")["issues"][0]["code"]
              == "slack_message_enabled"
              and _row(state, "slack-all")["issues"][0]["level"]
              == "info")
        check("github_issue 通用签名记 info",
              _row(state, "gh-generic")["issues"][0]["code"]
              == "github_issue_generic_signature")
        snap = SD.snapshot(store=store, env=env, config_dir=cfg_dir)
        check("info 不进 warnings",
              not any(c.startswith("trigger_") for c in _codes(snap)))

        # ── 坏配置：error 如实报，warnings 不与 config 面重复 ──
        _write_triggers(cfg_dir, [
            {"name": "bad-slack", "kind": "webhook",
             "signature_scheme": "slack", "secret_env": "S",
             "slack_events": ["bogus"]}])
        state = SD.trigger_states({}, cfg_dir)
        check("坏配置 sources 写 null 不冒充空表",
              state["sources"] is None and state["error"])
        snap = SD.snapshot(store=store, env={}, config_dir=cfg_dir)
        check("坏配置只由 config 面报 error 一次",
              "config_error:triggers" in _codes(snap)
              and not any(c.startswith("trigger_")
                          for c in _codes(snap))
              and snap["level"] == "error")

        # ── env 指定配置路径 + render 集成 + 只读 ──
        alt = tmp / "alt-triggers.json"
        alt.write_text(json.dumps({"triggers": [
            {"name": "alt-hook", "kind": "webhook",
             "secret_env": "MY_ALT_SECRET"}]}), encoding="utf-8")
        state = SD.trigger_states(
            {"AGENT_STACK_TRIGGERS_CONFIG": str(alt),
             "MY_ALT_SECRET": "x"}, cfg_dir)
        check("AGENT_STACK_TRIGGERS_CONFIG 路径优先",
              state["config_path"] == str(alt)
              and _row(state, "alt-hook")["secret"]["set"] is True)
        _write_triggers(cfg_dir, [
            {"name": "slack-all", "kind": "webhook",
             "signature_scheme": "slack",
             "secret_env": "MY_SLACK_SECRET"}])
        before = sorted(p.name for p in cfg_dir.iterdir())
        snap = SD.snapshot(store=store, env=env, config_dir=cfg_dir)
        text = SD.render_text(snap)
        check("render 含触发源面与 slack 口径",
              "触发源:" in text and "slack-all" in text
              and "slack_events" in text)
        check("snapshot 可 JSON 序列化", bool(json.dumps(snap)))
        check("只读不落文件",
              sorted(p.name for p in cfg_dir.iterdir()) == before)

    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    if _bad:
        print("失败:", _bad)
    return 1 if _bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
