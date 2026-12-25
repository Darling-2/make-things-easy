#!/usr/bin/env python3
"""triggers 新增平台事件类型测试（第二十九批）。

钉住的语义：Linear Comment/Project 与 GitHub workflow_run
默认过滤、配置开启才受理（linear_events/github_events 开关
与 slack_events 同构：列表 = 开启集合，布尔对象 = 逐类开关
缺省保持默认）；workflow_run 只受理 completed + 失败结论；
Comment 只受理 create；remove/未开启/未知类型过滤返回 None
且 filter_reason 明说；开启后形状坏掉抛 TriggerError；
未知/空集/重复/非对应平台源声明配置期拒绝。真平台未联调，
形状按公开文档钉住；gateway 部分真 HTTP 随机端口。
"""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack import limits as LIM                              # noqa: E402
from agent_stack.gateways.external import triggers as TR           # noqa: E402

_ok = 0
_bad: list[str] = []

SECRET_ENV = "TRIG_EVENTS2_TEST_SECRET"
SECRET = "-".join(["events2", "test", "value"])


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def _raises(fn) -> bool:
    try:
        fn()
    except TR.TriggerError:
        return True
    return False


def _digest(data: bytes) -> str:
    return hmac.new(SECRET.encode(), data, hashlib.sha256).hexdigest()


def _linear_cfg(**kw) -> TR.TriggerConfig:
    return TR.TriggerConfig(name="ln", kind="webhook",
                            secret_env=SECRET_ENV,
                            signature_scheme="linear", **kw)


def _github_cfg(**kw) -> TR.TriggerConfig:
    return TR.TriggerConfig(name="gh", kind="webhook",
                            secret_env=SECRET_ENV,
                            signature_scheme="github", **kw)


def _comment(**over) -> dict:
    payload = {"action": "create", "type": "Comment",
               "data": {"id": "comment-uuid-1",
                        "body": "根因在连接池，先加超时再补回归测试",
                        "issueId": "issue-uuid-1",
                        "createdAt": "2026-12-22T03:00:00Z",
                        "updatedAt": "2026-12-22T03:00:00Z",
                        "issue": {"id": "issue-uuid-1",
                                  "identifier": "ENG-42",
                                  "title": "修复登录超时",
                                  "url": "https://example.invalid/ENG-42"},
                        "user": {"name": "dev"}},
               "webhookTimestamp": int(time.time() * 1000)}
    payload.update(over)
    return payload


def _project(**over) -> dict:
    payload = {"action": "create", "type": "Project",
               "data": {"id": "project-uuid-1", "name": "导出链路治理",
                        "description": "统一导出重试与告警口径",
                        "state": "started",
                        "url": "https://example.invalid/p/1",
                        "createdAt": "2026-12-22T03:00:00Z",
                        "updatedAt": "2026-12-22T03:00:00Z"},
               "webhookTimestamp": int(time.time() * 1000)}
    payload.update(over)
    return payload


def _workflow_run(**run_over) -> dict:
    run = {"id": 98765, "name": "CI", "head_branch": "main",
           "head_sha": "abc123def", "status": "completed",
           "conclusion": "failure", "event": "push",
           "run_attempt": 2,
           "html_url": "https://example.invalid/runs/98765",
           "updated_at": "2026-12-22T04:00:00Z",
           "actor": {"login": "dev"}}
    run.update(run_over)
    return {"action": "completed", "workflow_run": run,
            "workflow": {"name": "CI", "path": ".github/workflows/ci.yml"},
            "repository": {"full_name": "o/r"}}


def _load(rows: list) -> list:
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "triggers.json"
        p.write_text(json.dumps({"triggers": rows}), encoding="utf-8")
        return TR.load_triggers(p)


def unit_checks() -> None:
    print("[A] 开关默认值与配置解析")
    check("默认 linear_events 只开 issue、github_events 前三类",
          _linear_cfg().linear_events == ("issue",)
          and _github_cfg().github_events
          == ("issues", "pull_request", "push"))
    loaded = _load([{"name": "ln", "kind": "webhook",
                     "secret_env": SECRET_ENV,
                     "signature_scheme": "linear",
                     "linear_events": {"comment": True}}])
    check("布尔对象开启 comment、issue 保持默认开",
          loaded[0].linear_events == ("issue", "comment"))
    loaded = _load([{"name": "gh", "kind": "webhook",
                     "secret_env": SECRET_ENV,
                     "signature_scheme": "github",
                     "github_events": ["workflow_run"]}])
    check("列表只开 workflow_run",
          loaded[0].github_events == ("workflow_run",))
    loaded = _load([{"name": "gh", "kind": "webhook",
                     "secret_env": SECRET_ENV,
                     "signature_scheme": "github",
                     "github_events": {"workflow_run": True,
                                       "push": False}}])
    check("布尔对象逐类开关、缺省类保持默认",
          loaded[0].github_events
          == ("issues", "pull_request", "workflow_run"))
    check("未知类型配置期拒绝",
          _raises(lambda: _linear_cfg(
              linear_events=("issue", "initiative")))
          and _raises(lambda: _github_cfg(
              github_events=("issues", "star"))))
    check("空集配置期拒绝（全关用 enabled=false）",
          _raises(lambda: _linear_cfg(linear_events=()))
          and _raises(lambda: _load([{
              "name": "ln", "kind": "webhook", "secret_env": SECRET_ENV,
              "signature_scheme": "linear",
              "linear_events": {"issue": False}}])))
    check("重复声明配置期拒绝",
          _raises(lambda: _github_cfg(
              github_events=("push", "push"))))
    check("非对应平台源声明非默认值拒绝假装生效",
          _raises(lambda: _github_cfg(linear_events=("issue", "comment")))
          and _raises(lambda: _linear_cfg(
              github_events=("workflow_run",)))
          and _raises(lambda: TR.TriggerConfig(
              name="x", kind="github_issue", secret_env=SECRET_ENV,
              signature_scheme="github",
              github_events=("workflow_run",))))
    check("开关形状不对当场报错（字符串/非布尔）",
          _raises(lambda: _load([{
              "name": "ln", "kind": "webhook", "secret_env": SECRET_ENV,
              "signature_scheme": "linear",
              "linear_events": "comment"}]))
          and _raises(lambda: _load([{
              "name": "gh", "kind": "webhook", "secret_env": SECRET_ENV,
              "signature_scheme": "github",
              "github_events": {"workflow_run": "yes"}}])))

    print("[B] Linear Comment/Project")
    ln = _linear_cfg()
    check("Comment 默认过滤（未开启）",
          TR.normalize(ln, _comment()) is None
          and "linear_events" in TR.filter_reason(ln, _comment()))
    check("Project 默认过滤（未开启）",
          TR.normalize(ln, _project()) is None)
    ln_all = _linear_cfg(linear_events=("issue", "comment", "project"))
    req = TR.normalize(ln_all, _comment())
    check("Comment 开启后 create 受理：正文/identifier/url 映射",
          req is not None and "连接池" in req.goal
          and "ENG-42" in req.goal
          and req.reply_to == "https://example.invalid/ENG-42"
          and req.meta["type"] == "Comment"
          and req.meta["issue_id"] == "issue-uuid-1", f"{req}")
    check("Comment 幂等键 = data.id+action+updatedAt",
          req.request_id
          == "trigger:ln:comment-uuid-1:create:2026-12-22T03:00:00Z")
    check("Comment update 过滤（编辑不是新任务）",
          TR.normalize(ln_all, _comment(action="update")) is None
          and "update" in TR.filter_reason(
              ln_all, _comment(action="update")))
    check("Comment remove 过滤",
          TR.normalize(ln_all, _comment(action="remove")) is None)
    bad = _comment()
    bad["data"] = {"id": "c1"}
    check("Comment 开启后缺 body 拒绝（形状从严）",
          _raises(lambda: TR.normalize(ln_all, bad)))
    bare = _comment()
    del bare["data"]["issue"]
    req = TR.normalize(ln_all, bare)
    check("Comment 无嵌套 issue 仍受理、不编造 identifier/url",
          req is not None and req.meta["identifier"] == ""
          and req.reply_to == "")
    req = TR.normalize(ln_all, _project())
    check("Project 开启后 create 受理：名称/描述/state 映射",
          req is not None and "导出链路治理" in req.goal
          and req.meta["state"] == "started"
          and req.reply_to == "https://example.invalid/p/1", f"{req}")
    check("Project update 受理、remove 过滤",
          TR.normalize(ln_all, _project(action="update")) is not None
          and TR.normalize(ln_all, _project(action="remove")) is None)
    bad = _project()
    bad["data"] = {"id": "p1"}
    check("Project 开启后缺 name 拒绝",
          _raises(lambda: TR.normalize(ln_all, bad)))
    check("未知类型（Initiative）过滤不报错",
          TR.normalize(ln_all, _project(type="Initiative")) is None
          and "Initiative" in TR.filter_reason(
              ln_all, _project(type="Initiative")))

    print("[C] GitHub workflow_run")
    gh = _github_cfg()
    payload = {**_workflow_run(), "github_event": "workflow_run"}
    check("workflow_run 默认过滤（未开启）",
          TR.normalize(gh, payload) is None
          and "github_events" in TR.filter_reason(gh, payload))
    gh_ci = _github_cfg(github_events=("workflow_run",))
    req = TR.normalize(gh_ci, payload)
    check("开启后 completed+failure 受理：标题/分支/sha/url 映射",
          req is not None and "CI 失败：CI（main）" in req.goal
          and "abc123def" in req.goal
          and req.reply_to == "https://example.invalid/runs/98765"
          and req.meta["conclusion"] == "failure", f"{req}")
    check("幂等键带 run id 与 attempt（重跑是新事件）",
          req.request_id == "trigger:gh:o/r:workflow_run:98765:2")
    check("形状推断认 workflow_run（无事件头）",
          TR.normalize(gh_ci, _workflow_run()) is not None)
    for conclusion in ("timed_out", "startup_failure"):
        check(f"失败结论 {conclusion} 受理",
              TR.normalize(gh_ci, {**_workflow_run(
                  conclusion=conclusion),
                  "github_event": "workflow_run"}) is not None)
    for conclusion in ("success", "cancelled", "skipped", "neutral"):
        p = {**_workflow_run(conclusion=conclusion),
             "github_event": "workflow_run"}
        check(f"非失败结论 {conclusion} 过滤且明说",
              TR.normalize(gh_ci, p) is None
              and conclusion in TR.filter_reason(gh_ci, p))
    p = {**_workflow_run(conclusion=None, status="in_progress"),
         "action": "in_progress", "github_event": "workflow_run"}
    check("未完成（in_progress）过滤且明说",
          TR.normalize(gh_ci, p) is None
          and "in_progress" in TR.filter_reason(gh_ci, p))
    check("开启后缺 workflow_run 对象拒绝（形状从严）",
          _raises(lambda: TR.normalize(
              gh_ci, {"github_event": "workflow_run",
                      "action": "completed",
                      "repository": {"full_name": "o/r"}})))
    bad = {**_workflow_run(), "github_event": "workflow_run"}
    del bad["repository"]
    check("开启后缺 repository 拒绝",
          _raises(lambda: TR.normalize(gh_ci, bad)))
    issue_payload = {
        "github_event": "issues", "action": "opened",
        "issue": {"number": 7, "title": "修复导出崩溃", "body": "复现见内",
                  "labels": [], "user": {"login": "dev"},
                  "html_url": "https://example.invalid/i/7",
                  "updated_at": "2026-12-22T00:00:00Z"},
        "repository": {"full_name": "o/r"}}
    check("只开 workflow_run 时 issues 过滤（开关统一管辖）",
          TR.normalize(gh_ci, issue_payload) is None
          and "github_events" in TR.filter_reason(gh_ci, issue_payload))
    check("默认开关 issues 旧行为不变",
          TR.normalize(gh, issue_payload) is not None)


def _load_gateway():
    spec = importlib.util.spec_from_file_location(
        "agent_gateway_events2", ROOT / "scripts" / "agent-gateway.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _call(url, *, payload, extra):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Accept": "application/json",
               "Content-Type": "application/json",
               "Authorization": "Bearer tkn", **extra}
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return int(resp.status), json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return int(exc.code), json.loads(raw)
        except ValueError:
            return int(exc.code), {}


def gateway_checks() -> None:
    print("[D] gateway 新类型（真 HTTP，验签后归一化）")
    with tempfile.TemporaryDirectory() as raw_tmp:
        tmp = Path(raw_tmp)
        os.environ["AGENT_STACK_HOME"] = str(tmp / "home")
        os.environ["AGENT_STACK_TOPICS"] = str(tmp / "topics")
        os.environ["AGENT_STACK_EXTERNAL_SUBMIT"] = "1"
        os.environ[SECRET_ENV] = SECRET
        LIM.LIMITS_FILE = tmp / "limits.json"
        LIM.AUDIT_LOG = tmp / "limits-audit.jsonl"
        for attr in ("LIFE_CFG", "HERMES_CFG", "HERMES_LIFE",
                     "HERMES_WORKER", "HERMES_MANAGER"):
            setattr(LIM, attr, tmp / f"{attr}.absent")
        LIM.LIMITS_FILE.write_text(json.dumps(
            {"external": {}, "unit": {"intake_cutover": True},
             "__pad": "x" * 64}), encoding="utf-8")
        cfg_path = tmp / "triggers.json"
        cfg_path.write_text(json.dumps({"triggers": [
            {"name": "linear-hook", "kind": "webhook",
             "secret_env": SECRET_ENV, "signature_scheme": "linear"},
            {"name": "linear-comments", "kind": "webhook",
             "secret_env": SECRET_ENV, "signature_scheme": "linear",
             "linear_events": {"comment": True}},
            {"name": "gh-ci", "kind": "webhook",
             "secret_env": SECRET_ENV, "signature_scheme": "github",
             "github_events": ["workflow_run"]},
        ]}), encoding="utf-8")
        gw = _load_gateway()
        server = gw.create_server("127.0.0.1", 0, "tkn", verbose=False,
                                  triggers_config=str(cfg_path))
        url = f"http://127.0.0.1:{server.server_address[1]}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            payload = _comment()
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, body = _call(
                url + "/v1/triggers/linear-hook", payload=payload,
                extra={"Linear-Signature": _digest(raw)})
            check("linear Comment 未开启过滤 202 且 note 明说",
                  code == 202 and body.get("filtered")
                  and "linear_events" in str(body.get("note")),
                  f"{code} {body}")
            code, body = _call(
                url + "/v1/triggers/linear-comments", payload=payload,
                extra={"Linear-Signature": _digest(raw),
                       "Linear-Delivery": "ln-del-2"})
            check("linear Comment 开启后受理 200，幂等键=投递 id",
                  code == 200 and body.get("ok")
                  and body.get("request_id")
                  == "trigger:linear-comments:ln-del-2",
                  f"{code} {body}")

            payload = _workflow_run()
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, body = _call(
                url + "/v1/triggers/gh-ci", payload=payload,
                extra={"X-Hub-Signature-256": f"sha256={_digest(raw)}",
                       "X-GitHub-Event": "workflow_run",
                       "X-GitHub-Delivery": "gh-del-2"})
            check("github workflow_run failure 受理 200 带幂等键",
                  code == 200 and body.get("ok")
                  and body.get("request_id") == "trigger:gh-ci:gh-del-2",
                  f"{code} {body}")
            payload = _workflow_run(conclusion="success")
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, body = _call(
                url + "/v1/triggers/gh-ci", payload=payload,
                extra={"X-Hub-Signature-256": f"sha256={_digest(raw)}",
                       "X-GitHub-Event": "workflow_run"})
            check("github workflow_run success 过滤 202 且 note 明说",
                  code == 202 and body.get("filtered")
                  and "success" in str(body.get("note")),
                  f"{code} {body}")
        finally:
            server.shutdown()
            server.server_close()


def main() -> int:
    unit_checks()
    gateway_checks()
    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    if _bad:
        print("失败：", "、".join(_bad))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
