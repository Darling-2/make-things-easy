#!/usr/bin/env python3
"""swarm doctor triggers 事件开关面（第三十三批）测试。

钉住：linear/github 事件开关行内三列（开启集/未开启集/默认关
集合，默认关明示不靠缺席猜）、slack slash 白名单开启标记
（空白名单 = 未开启明示）、开启默认关类型记 info 噪音提示且
不进 warnings、默认配置零 info 不误报、不适用源写 null
（github_issue 的 github_events、非平台源三面）、非对应平台
源声明事件开关/slash 白名单坏配置报 error、render 明示默认
关与白名单、只读不落文件。全程临时目录 + 注入 env，不联网。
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


def _issue_codes(row: dict) -> set:
    return {i["code"] for i in row["issues"]}


_ENV = {"S_SLACK": "x", "S_LINEAR": "x", "S_GH": "x"}


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg_dir = tmp / "config"
        cfg_dir.mkdir()
        store = TopicStore(tmp / "topics")

        # ── 默认配置：默认关明示、零 info 不误报 ──
        _write_triggers(cfg_dir, [
            {"name": "slack-hook", "kind": "webhook",
             "signature_scheme": "slack", "secret_env": "S_SLACK",
             "slack_events": ["app_mention"]},
            {"name": "linear-hook", "kind": "webhook",
             "signature_scheme": "linear", "secret_env": "S_LINEAR"},
            {"name": "gh-hook", "kind": "webhook",
             "signature_scheme": "github", "secret_env": "S_GH"},
            {"name": "repo-issues", "kind": "github_issue",
             "signature_scheme": "github", "secret_env": "S_GH"},
            {"name": "plain-hook", "kind": "webhook",
             "secret_env": "S_GH"},
        ])
        state = SD.trigger_states(_ENV, cfg_dir)
        slack = _row(state, "slack-hook")
        check("slack slash 空白名单明示未开启（默认关）",
              slack["slack_slash_commands"] == []
              and slack["slack_slash_enabled"] is False
              and slack["issues"] == [])
        linear = _row(state, "linear-hook")
        check("linear 默认只 issue、默认关集合明示",
              linear["linear_events"] == ["issue"]
              and linear["linear_events_disabled"]
              == ["comment", "project", "cycle", "document"]
              and linear["linear_default_off_events"]
              == ["comment", "project", "cycle", "document"]
              and linear["issues"] == [])
        gh = _row(state, "gh-hook")
        check("github 默认三类、workflow_run 默认关明示",
              gh["github_events"]
              == ["issues", "pull_request", "push"]
              and "workflow_run" in gh["github_events_disabled"]
              and "workflow_run" in gh["github_default_off_events"]
              and not set(gh["github_events"])
              & set(gh["github_default_off_events"])
              and gh["issues"] == [])
        check("不适用源事件面写 null 不冒充默认",
              _row(state, "repo-issues")["github_events"] is None
              and _row(state, "repo-issues")
              ["github_default_off_events"] is None
              and _row(state, "plain-hook")["linear_events"] is None
              and _row(state, "plain-hook")["github_events"] is None
              and _row(state, "plain-hook")
              ["slack_slash_enabled"] is None
              and linear["github_events"] is None
              and gh["linear_events"] is None
              and slack["linear_events"] is None)
        snap = SD.snapshot(store=store, env=_ENV, config_dir=cfg_dir)
        check("默认配置无 trigger 警告",
              not any(c.startswith("trigger_")
                      for c in _codes(snap)))
        text = SD.render_text(snap)
        check("render 明示 slash 默认关与事件默认关未开启",
              "slack slash 未开启（默认关）" in text
              and "linear_events ['issue']" in text
              and "默认关未开启 ['comment', 'project', 'cycle', "
              "'document']" in text
              and "github_events ['issues', 'pull_request', "
              "'push']" in text
              and "workflow_run" in text
              and "默认关未开启" in text)

        # ── 开启默认关类型：info 噪音提示，不进 warnings ──
        _write_triggers(cfg_dir, [
            {"name": "slack-hook", "kind": "webhook",
             "signature_scheme": "slack", "secret_env": "S_SLACK",
             "slack_events": ["app_mention"],
             "slack_slash_commands": ["/agent"]},
            {"name": "linear-hook", "kind": "webhook",
             "signature_scheme": "linear", "secret_env": "S_LINEAR",
             "linear_events": {"comment": True, "document": True}},
            {"name": "gh-hook", "kind": "webhook",
             "signature_scheme": "github", "secret_env": "S_GH",
             "github_events": {"workflow_run": True,
                               "push": False}},
        ])
        state = SD.trigger_states(_ENV, cfg_dir)
        slack = _row(state, "slack-hook")
        check("slash 白名单开启标记与 info",
              slack["slack_slash_commands"] == ["/agent"]
              and slack["slack_slash_enabled"] is True
              and _issue_codes(slack) == {"slack_slash_enabled"}
              and slack["issues"][0]["level"] == "info"
              and "response_url 不回发"
              in slack["issues"][0]["message"])
        linear = _row(state, "linear-hook")
        check("linear 开 comment/document 记 info 且未开启集更新",
              linear["linear_events"]
              == ["issue", "comment", "document"]
              and linear["linear_events_disabled"]
              == ["project", "cycle"]
              and _issue_codes(linear)
              == {"linear_default_off_events_enabled"}
              and linear["issues"][0]["level"] == "info"
              and "comment" in linear["issues"][0]["message"])
        gh = _row(state, "gh-hook")
        check("github 开 workflow_run 记 info 且关 push 如实列",
              gh["github_events"]
              == ["issues", "pull_request", "workflow_run"]
              and "push" in gh["github_events_disabled"]
              and "workflow_run" not in gh["github_events_disabled"]
              and _issue_codes(gh)
              == {"github_default_off_events_enabled"}
              and gh["issues"][0]["level"] == "info"
              and "completed+"
              in gh["issues"][0]["message"])
        snap = SD.snapshot(store=store, env=_ENV, config_dir=cfg_dir)
        check("噪音 info 不进 warnings",
              not any(c.startswith("trigger_")
                      for c in _codes(snap)))
        text = SD.render_text(snap)
        check("render 开启态列白名单且不再说默认关未开启 workflow",
              "slack_slash_commands ['/agent']" in text
              and "slack slash 未开启" not in text
              and "默认关未开启 ['workflow_run']" not in text
              and "默认关未开启 ['project', 'cycle']" in text)
        check("snapshot 可 JSON 序列化", bool(json.dumps(snap)))

        # ── 全开 linear：未开启集空、info 仍只一条 ──
        _write_triggers(cfg_dir, [
            {"name": "linear-all", "kind": "webhook",
             "signature_scheme": "linear", "secret_env": "S_LINEAR",
             "linear_events": ["issue", "comment", "project",
                               "cycle", "document"]}])
        state = SD.trigger_states(_ENV, cfg_dir)
        row = _row(state, "linear-all")
        check("linear 全开未开启集空且 info 一条",
              row["linear_events_disabled"] == []
              and len(row["issues"]) == 1
              and row["issues"][0]["code"]
              == "linear_default_off_events_enabled")

        # ── 坏配置：非对应平台源声明开关/白名单报 error ──
        for label, rows in (
                ("非 linear 源声明 linear_events",
                 [{"name": "bad", "kind": "webhook",
                   "signature_scheme": "slack",
                   "secret_env": "S_SLACK",
                   "linear_events": ["issue", "comment"]}]),
                ("github_issue 声明 github_events",
                 [{"name": "bad", "kind": "github_issue",
                   "signature_scheme": "github",
                   "secret_env": "S_GH",
                   "github_events": ["issues", "workflow_run"]}]),
                ("非 slack 源声明 slash 白名单",
                 [{"name": "bad", "kind": "webhook",
                   "signature_scheme": "linear",
                   "secret_env": "S_LINEAR",
                   "slack_slash_commands": ["/agent"]}]),
                ("slash 命令名非法",
                 [{"name": "bad", "kind": "webhook",
                   "signature_scheme": "slack",
                   "secret_env": "S_SLACK",
                   "slack_slash_commands": ["agent"]}])):
            _write_triggers(cfg_dir, rows)
            state = SD.trigger_states(_ENV, cfg_dir)
            check(f"坏配置报 error 不冒充空表：{label}",
                  state["sources"] is None and state["error"])

        # ── 只读不落文件 ──
        _write_triggers(cfg_dir, [
            {"name": "linear-hook", "kind": "webhook",
             "signature_scheme": "linear", "secret_env": "S_LINEAR"}])
        before = sorted(p.name for p in cfg_dir.iterdir())
        SD.snapshot(store=store, env=_ENV, config_dir=cfg_dir)
        check("只读不落文件",
              sorted(p.name for p in cfg_dir.iterdir()) == before)

    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    if _bad:
        print("失败:", _bad)
    return 1 if _bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
