#!/usr/bin/env python3
"""控制台 triggers 投影事件开关/slash 白名单面测试（第三十四批）。

钉住：slack/linear/github 事件开启集/未开启集/默认关集合三列、
默认关没开明示、开启默认关类型可辨、slash 空白名单明示未开启
（默认关）、不适用平台的源该面 null 不冒充默认、secret 只报
是否配置不回显环境变量名、坏配置清单 null、只读不落文件、
dashboard 渲染含默认关/slash 明示文案。
全程临时目录 + 真文件 IO，不启 HTTP、不调模型。
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_views as SV              # noqa: E402
from agent_stack.store.topic import TopicStore              # noqa: E402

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


tmp = tempfile.mkdtemp(prefix="swarm-console-triggers-")
store = TopicStore(Path(tmp) / "topics")
state = Path(tmp) / "pump-state.json"

cfg = Path(tmp) / "triggers.json"
cfg.write_text(json.dumps({"triggers": [
    {"name": "slack-hook", "kind": "webhook",
     "signature_scheme": "slack", "secret_env": "SLACK_SECRET_ENV",
     "slack_events": ["app_mention"]},
    {"name": "slack-slash", "kind": "webhook",
     "signature_scheme": "slack", "secret_env": "SLACK_SECRET_ENV",
     "slack_slash_commands": ["/agent", "/triage"]},
    {"name": "linear-hook", "kind": "webhook",
     "signature_scheme": "linear", "secret_env": "LINEAR_SECRET_ENV",
     "linear_events": {"comment": True}},
    {"name": "gh-hook", "kind": "webhook",
     "signature_scheme": "github", "secret_env": "GH_SECRET_ENV"},
    {"name": "repo-issues", "kind": "github_issue",
     "signature_scheme": "github", "secret_env": "GH_SECRET_ENV"},
    {"name": "plain-hook", "kind": "webhook", "allow_unsigned": True},
    {"name": "nightly", "kind": "schedule", "goal_template": "巡检",
     "interval_minutes": 60},
]}), encoding="utf-8")

before = sorted(str(p.relative_to(tmp)) for p in Path(tmp).rglob("*"))
trig = SV.triggers_view(store, config_path=cfg, state_path=state)
after = sorted(str(p.relative_to(tmp)) for p in Path(tmp).rglob("*"))
rows = {s["name"]: s for s in trig["sources"] or []}

print("[A] slack 面：事件开关 + slash 默认关明示")
sl = rows.get("slack-hook") or {}
check("slack_events 开启/未开启三列",
      (sl.get("slack_events") or {}).get("enabled") == ["app_mention"]
      and (sl.get("slack_events") or {}).get("disabled") == ["message"]
      and (sl.get("slack_events") or {}).get("default_off") == [],
      str(sl))
check("slash 空白名单明示未开启（默认关不靠缺席）",
      sl.get("slack_slash_enabled") is False
      and sl.get("slack_slash_commands") == [], str(sl))
ss = rows.get("slack-slash") or {}
check("slash 白名单开启明示 + 命令清单",
      ss.get("slack_slash_enabled") is True
      and ss.get("slack_slash_commands") == ["/agent", "/triage"]
      and (ss.get("slack_events") or {}).get("enabled")
      == ["app_mention", "message"], str(ss))
check("slack 源 linear/github 面 null 不冒充默认",
      sl.get("linear_events") is None
      and sl.get("github_events") is None, str(sl))

print("[B] linear/github 面：默认关集合明示")
ln = rows.get("linear-hook") or {}
lev = ln.get("linear_events") or {}
check("linear 开启集含默认 issue + 有意开启 comment",
      lev.get("enabled") == ["issue", "comment"], str(ln))
check("linear 默认关集合全列、未开启集可算交集",
      lev.get("default_off")
      == ["comment", "project", "cycle", "document"]
      and lev.get("disabled") == ["project", "cycle", "document"],
      str(ln))
check("linear 源 slack/github 面 null",
      ln.get("slack_events") is None
      and ln.get("slack_slash_enabled") is None
      and ln.get("github_events") is None, str(ln))
gh = rows.get("gh-hook") or {}
gev = gh.get("github_events") or {}
check("github 默认前三类开启、后三类默认关未开启明示",
      gev.get("enabled") == ["issues", "pull_request", "push"]
      and gev.get("default_off")
      == ["workflow_run", "release", "discussion"]
      and gev.get("disabled")
      == ["workflow_run", "release", "discussion"], str(gh))
ri = rows.get("repo-issues") or {}
check("github_issue kind github 面 null（只认 issues 形状）",
      ri.get("github_events") is None
      and ri.get("signature_scheme") == "github", str(ri))

print("[C] 通用/schedule 源与 secret 纪律")
pl = rows.get("plain-hook") or {}
check("通用 webhook scheme label generic、三面 null、未配 secret",
      pl.get("signature_scheme") == ""
      and pl.get("signature_scheme_label") == "generic"
      and pl.get("slack_events") is None
      and pl.get("linear_events") is None
      and pl.get("github_events") is None
      and pl.get("secret_configured") is False, str(pl))
check("平台源 secret 只报已配置、环境变量名不进投影",
      sl.get("secret_configured") is True
      and "SLACK_SECRET_ENV" not in json.dumps(trig)
      and "LINEAR_SECRET_ENV" not in json.dumps(trig)
      and "GH_SECRET_ENV" not in json.dumps(trig))
nt = rows.get("nightly") or {}
check("schedule 源基础字段不变、三面 null",
      nt.get("interval_minutes") == 60
      and nt.get("slack_slash_enabled") is None
      and nt.get("linear_events") is None, str(nt))
check("只读不落新文件", before == after,
      str(set(after) - set(before)))

print("[D] 坏配置与 dashboard 渲染锚点")
bad_cfg = Path(tmp) / "bad.json"
bad_cfg.write_text(json.dumps({"triggers": [
    {"name": "x", "kind": "webhook", "signature_scheme": "slack",
     "secret_env": "S", "linear_events": ["issue", "comment"]}]}),
    encoding="utf-8")
bad = SV.triggers_view(store, config_path=bad_cfg, state_path=state)
check("非 linear 源声明 linear_events 配置期拒绝、清单 null",
      bad["sources"] is None and bad["error"], str(bad))
html = "".join((ROOT / "dashboard" / name).read_text(
    encoding="utf-8")  # console 拆分三件套
    for name in ("console.html", "console.css", "console.js"))
check("dashboard 渲染默认关/slash 明示文案",
      "默认关未开启" in html and "slash 未开启（默认关）" in html
      and "swTriggerSwitch" in html
      and "slack_slash_enabled" in html)

print(f"\n{_ok} 通过 / {len(_bad)} 失败")
sys.exit(1 if _bad else 0)
