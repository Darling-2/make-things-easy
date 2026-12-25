#!/usr/bin/env python3
"""triggers GitHub release/discussion 事件测试（第三十三批）。

钉住的语义：github_events 合法域扩 release/discussion，
默认过滤、配置开启才受理（列表/布尔对象两种写法同构）；
release 只受理 published（created/prereleased/released/
edited/deleted 过滤），discussion 只受理 created（edited/
deleted/answered 过滤）；未开启/非受理 action 过滤返回
None 且 filter_reason 明说、坏形状不报错；开启后关键字段
缺失/类型不对/draft 与 published 矛盾抛 TriggerError；
形状推断认 release/discussion 对象。真 GitHub 未联调，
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
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack import limits as LIM                              # noqa: E402
from agent_stack.gateways.external import triggers as TR           # noqa: E402

_ok = 0
_bad: list[str] = []

SECRET_ENV = "TRIG_GH_EVENTS2_TEST_SECRET"
SECRET = "-".join(["gh-events2", "test", "value"])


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


def _github_cfg(**kw) -> TR.TriggerConfig:
    return TR.TriggerConfig(name="gh", kind="webhook",
                            secret_env=SECRET_ENV,
                            signature_scheme="github", **kw)


def _release(action="published", **rel_over) -> dict:
    rel = {"id": 55501, "tag_name": "v6.81.0",
           "name": "v6.81 正式版", "body": "修复导出崩溃，见变更日志",
           "html_url": "https://example.invalid/releases/v6.81.0",
           "draft": False, "prerelease": False,
           "target_commitish": "main",
           "published_at": "2026-12-22T05:00:00Z",
           "author": {"login": "dev"}}
    rel.update(rel_over)
    return {"action": action, "release": rel,
            "repository": {"full_name": "o/r"}}


def _discussion(action="created", **disc_over) -> dict:
    disc = {"id": 77701, "number": 12, "title": "导出格式要不要兼容旧版",
            "body": "旧版字段缺失时是否降级，征求意见",
            "html_url": "https://example.invalid/discussions/12",
            "category": {"name": "Ideas", "slug": "ideas"},
            "user": {"login": "dev"},
            "created_at": "2026-12-22T05:30:00Z"}
    disc.update(disc_over)
    return {"action": action, "discussion": disc,
            "repository": {"full_name": "o/r"}}


def _load(rows: list) -> list:
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "triggers.json"
        p.write_text(json.dumps({"triggers": rows}), encoding="utf-8")
        return TR.load_triggers(p)


def unit_checks() -> None:
    print("[A] 开关扩域与配置解析")
    check("合法域含 release/discussion、默认仍前三类",
          TR.GITHUB_EVENT_TYPES == ("issues", "pull_request", "push",
                                    "workflow_run", "release",
                                    "discussion")
          and _github_cfg().github_events
          == ("issues", "pull_request", "push"))
    loaded = _load([{"name": "gh", "kind": "webhook",
                     "secret_env": SECRET_ENV,
                     "signature_scheme": "github",
                     "github_events": ["release", "discussion"]}])
    check("列表只开 release/discussion",
          loaded[0].github_events == ("release", "discussion"))
    loaded = _load([{"name": "gh", "kind": "webhook",
                     "secret_env": SECRET_ENV,
                     "signature_scheme": "github",
                     "github_events": {"release": True}}])
    check("布尔对象开启 release、默认三类保持、discussion 仍关",
          loaded[0].github_events
          == ("issues", "pull_request", "push", "release"))
    check("未知类型配置期拒绝",
          _raises(lambda: _github_cfg(
              github_events=("release", "star")))
          and _raises(lambda: _load([{
              "name": "gh", "kind": "webhook", "secret_env": SECRET_ENV,
              "signature_scheme": "github",
              "github_events": {"discussion": "yes"}}])))
    check("非 github webhook 源声明新类型拒绝假装生效",
          _raises(lambda: TR.TriggerConfig(
              name="x", kind="github_issue", secret_env=SECRET_ENV,
              signature_scheme="github",
              github_events=("release",)))
          and _raises(lambda: TR.TriggerConfig(
              name="ln", kind="webhook", secret_env=SECRET_ENV,
              signature_scheme="linear",
              github_events=("discussion",))))

    print("[B] release")
    gh = _github_cfg()
    payload = {**_release(), "github_event": "release"}
    check("release 默认过滤（未开启）且明说",
          TR.normalize(gh, payload) is None
          and "github_events" in TR.filter_reason(gh, payload))
    check("未开启时坏形状也只过滤不报错",
          TR.normalize(gh, {"github_event": "release",
                            "action": "published"}) is None)
    gh_rel = _github_cfg(github_events=("release", "discussion"))
    req = TR.normalize(gh_rel, payload)
    check("开启后 published 受理：名称/tag/正文/url 映射",
          req is not None and "发布：v6.81 正式版" in req.goal
          and "v6.81.0" in req.goal and "导出崩溃" in req.goal
          and req.reply_to
          == "https://example.invalid/releases/v6.81.0"
          and req.meta["tag"] == "v6.81.0"
          and req.meta["prerelease"] is False, f"{req}")
    check("release 幂等键 = repo:release:id:published_at",
          req.request_id
          == "trigger:gh:o/r:release:55501:2026-12-22T05:00:00Z")
    check("形状推断认 release（无事件头）",
          TR.normalize(gh_rel, _release()) is not None)
    req = TR.normalize(gh_rel, _release(name="", body=None,
                                        prerelease=True))
    check("无 name 用 tag 作标题、预发布明说、无正文不编造",
          req is not None and "发布：v6.81.0" in req.goal
          and "预发布" in req.goal
          and req.meta["prerelease"] is True)
    for action in ("created", "prereleased", "released", "edited",
                   "deleted", "unpublished"):
        p = {**_release(action=action), "github_event": "release"}
        check(f"release {action} 过滤且明说（只受理 published）",
              TR.normalize(gh_rel, p) is None
              and action in TR.filter_reason(gh_rel, p)
              and "published" in TR.filter_reason(gh_rel, p))
    check("非 published 时坏形状也只过滤不报错",
          TR.normalize(gh_rel, {"github_event": "release",
                                "action": "deleted"}) is None)
    check("开启后 published 缺 release 对象拒绝",
          _raises(lambda: TR.normalize(
              gh_rel, {"github_event": "release",
                       "action": "published",
                       "repository": {"full_name": "o/r"}})))
    bad = _release()
    del bad["repository"]
    check("开启后 published 缺 repository 拒绝",
          _raises(lambda: TR.normalize(gh_rel, bad)))
    for over, label in (({"id": None}, "缺 id"),
                        ({"tag_name": ""}, "tag_name 为空"),
                        ({"tag_name": 681}, "tag_name 非字符串"),
                        ({"body": ["x"]}, "body 非字符串"),
                        ({"draft": "no"}, "draft 非布尔"),
                        ({"draft": True}, "draft 与 published 矛盾"),
                        ({"author": "dev"}, "author 非对象")):
        check(f"release 形状从严：{label}拒绝",
              _raises(lambda over=over: TR.normalize(
                  gh_rel, _release(**over))))

    print("[C] discussion")
    payload = {**_discussion(), "github_event": "discussion"}
    check("discussion 默认过滤（未开启）且明说",
          TR.normalize(gh, payload) is None
          and "github_events" in TR.filter_reason(gh, payload))
    req = TR.normalize(gh_rel, payload)
    check("开启后 created 受理：标题/分类/正文/url 映射",
          req is not None and "讨论：导出格式要不要兼容旧版" in req.goal
          and "Ideas" in req.goal and "降级" in req.goal
          and req.reply_to
          == "https://example.invalid/discussions/12"
          and req.meta["category_slug"] == "ideas"
          and req.meta["number"] == 12, f"{req}")
    check("discussion 幂等键 = repo:discussion:number:created",
          req.request_id == "trigger:gh:o/r:discussion:12:created")
    check("形状推断认 discussion（无事件头）",
          TR.normalize(gh_rel, _discussion()) is not None)
    req = TR.normalize(gh_rel, _discussion(number=None, category=None,
                                           body=None))
    check("无 number 用 id 幂等、无分类/正文不编造",
          req is not None
          and req.request_id
          == "trigger:gh:o/r:discussion:77701:created"
          and req.meta["category"] == "")
    for action in ("edited", "deleted", "answered", "pinned",
                   "category_changed"):
        p = {**_discussion(action=action),
             "github_event": "discussion"}
        check(f"discussion {action} 过滤且明说（只受理 created）",
              TR.normalize(gh_rel, p) is None
              and action in TR.filter_reason(gh_rel, p)
              and "created" in TR.filter_reason(gh_rel, p))
    check("开启后 created 缺 discussion 对象拒绝",
          _raises(lambda: TR.normalize(
              gh_rel, {"github_event": "discussion",
                       "action": "created",
                       "repository": {"full_name": "o/r"}})))
    for over, label in (({"title": "  "}, "title 为空"),
                        ({"title": 12}, "title 非字符串"),
                        ({"number": None, "id": None},
                         "number 与 id 都缺"),
                        ({"category": "Ideas"}, "category 非对象"),
                        ({"body": {"x": 1}}, "body 非字符串")):
        check(f"discussion 形状从严：{label}拒绝",
              _raises(lambda over=over: TR.normalize(
                  gh_rel, _discussion(**over))))
    issue_payload = {
        "github_event": "issues", "action": "opened",
        "issue": {"number": 7, "title": "修复导出崩溃", "body": "复现见内",
                  "labels": [], "user": {"login": "dev"},
                  "html_url": "https://example.invalid/i/7",
                  "updated_at": "2026-12-22T00:00:00Z"},
        "repository": {"full_name": "o/r"}}
    check("只开 release/discussion 时 issues 过滤（开关统一管辖）",
          TR.normalize(gh_rel, issue_payload) is None)
    check("默认开关 issues 旧行为不变",
          TR.normalize(gh, issue_payload) is not None)


def _load_gateway():
    spec = importlib.util.spec_from_file_location(
        "agent_gateway_gh_events2", ROOT / "scripts" / "agent-gateway.py")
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
    print("[D] gateway release/discussion（真 HTTP，验签后归一化）")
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
            {"name": "gh-default", "kind": "webhook",
             "secret_env": SECRET_ENV, "signature_scheme": "github"},
            {"name": "gh-events", "kind": "webhook",
             "secret_env": SECRET_ENV, "signature_scheme": "github",
             "github_events": ["release", "discussion"]},
        ]}), encoding="utf-8")
        gw = _load_gateway()
        server = gw.create_server("127.0.0.1", 0, "tkn", verbose=False,
                                  triggers_config=str(cfg_path))
        url = f"http://127.0.0.1:{server.server_address[1]}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            payload = _release()
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, body = _call(
                url + "/v1/triggers/gh-default", payload=payload,
                extra={"X-Hub-Signature-256": f"sha256={_digest(raw)}",
                       "X-GitHub-Event": "release"})
            check("release 未开启过滤 202 且 note 明说",
                  code == 202 and body.get("filtered")
                  and "github_events" in str(body.get("note")),
                  f"{code} {body}")
            code, body = _call(
                url + "/v1/triggers/gh-events", payload=payload,
                extra={"X-Hub-Signature-256": f"sha256={_digest(raw)}",
                       "X-GitHub-Event": "release",
                       "X-GitHub-Delivery": "gh-del-rel"})
            check("release published 开启后受理 200，幂等键=投递 id",
                  code == 200 and body.get("ok")
                  and body.get("request_id")
                  == "trigger:gh-events:gh-del-rel",
                  f"{code} {body}")
            payload = _release(action="created", draft=True)
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, body = _call(
                url + "/v1/triggers/gh-events", payload=payload,
                extra={"X-Hub-Signature-256": f"sha256={_digest(raw)}",
                       "X-GitHub-Event": "release"})
            check("release created（草稿）过滤 202 且 note 明说",
                  code == 202 and body.get("filtered")
                  and "published" in str(body.get("note")),
                  f"{code} {body}")
            payload = _discussion()
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, body = _call(
                url + "/v1/triggers/gh-events", payload=payload,
                extra={"X-Hub-Signature-256": f"sha256={_digest(raw)}",
                       "X-GitHub-Event": "discussion",
                       "X-GitHub-Delivery": "gh-del-disc"})
            check("discussion created 开启后受理 200 带幂等键",
                  code == 200 and body.get("ok")
                  and body.get("request_id")
                  == "trigger:gh-events:gh-del-disc",
                  f"{code} {body}")
            payload = _discussion(action="edited")
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, body = _call(
                url + "/v1/triggers/gh-events", payload=payload,
                extra={"X-Hub-Signature-256": f"sha256={_digest(raw)}",
                       "X-GitHub-Event": "discussion"})
            check("discussion edited 过滤 202 且 note 明说",
                  code == 202 and body.get("filtered")
                  and "created" in str(body.get("note")),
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
