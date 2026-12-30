#!/usr/bin/env python3
"""多触发源 intake 测试（gateways/external/triggers.py）。

钉住的语义：四类触发归一化形状、幂等键去重（重放落同一 topic）、
webhook 签名 fail-closed、无配置行为不变、受理走现有外部入口
（闸门/配额在 api.submit，不另造管线）。全程临时目录。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack import limits as LIM                              # noqa: E402
from agent_stack.gateways.external import triggers as TR           # noqa: E402
from agent_stack.store.topic import TopicStore                     # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def _raises(fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（要的就是异常本身）
        return exc
    return None


TMP = Path(tempfile.mkdtemp(prefix="stack-trig-"))
_SANDBOX = ("LIMITS_FILE", "AUDIT_LOG", "LIFE_CFG", "HERMES_CFG",
            "HERMES_LIFE", "HERMES_WORKER", "HERMES_MANAGER")
_real = {a: getattr(LIM, a) for a in _SANDBOX}
LIM.LIMITS_FILE = TMP / "limits.json"
LIM.AUDIT_LOG = TMP / "limits-audit.jsonl"
for _a in _SANDBOX[2:]:
    setattr(LIM, _a, TMP / f"{_a}.absent")
LIM.LIMITS_FILE.write_text(json.dumps(
    {"external": {}, "unit": {"intake_cutover": True},
     "__pad": "x" * 64}), encoding="utf-8")
os.environ.pop("AGENT_STACK_EXTERNAL_SUBMIT", None)


def mk_store(tag: str) -> TopicStore:
    root = TMP / f"topics-{tag}"
    root.mkdir(parents=True, exist_ok=True)
    return TopicStore(root=root)


print("[A] 无配置 = 行为不变；坏配置明确报错")
check("配置不存在返回空表", TR.load_triggers(TMP / "nope.json") == [])
bad = TMP / "bad.json"
bad.write_text("{not json", encoding="utf-8")
check("坏 JSON 明确报错", isinstance(_raises(lambda: TR.load_triggers(bad)),
                                     TR.TriggerError))
dup = TMP / "dup.json"
dup.write_text(json.dumps({"triggers": [
    {"name": "a", "kind": "webhook"}, {"name": "a", "kind": "webhook"}]}),
    encoding="utf-8")
check("触发源重名当场炸", isinstance(_raises(lambda: TR.load_triggers(dup)),
                                     TR.TriggerError))
good = TMP / "triggers.json"
good.write_text(json.dumps({"triggers": [
    {"name": "ci", "kind": "webhook", "allow_unsigned": True},
    {"name": "off-one", "kind": "webhook", "enabled": False}]}),
    encoding="utf-8")
loaded = TR.load_triggers(good)
check("只加载 enabled 的触发源", [c.name for c in loaded] == ["ci"])
check("未知 kind 当场炸", isinstance(
    _raises(lambda: TR.TriggerConfig(name="x", kind="slack")),
    TR.TriggerError))
check("定时缺模板当场炸", isinstance(
    _raises(lambda: TR.TriggerConfig(name="x", kind="schedule")),
    TR.TriggerError))

print("\n[B] 四类归一化")
wh = TR.TriggerConfig(name="ci", kind="webhook", allow_unsigned=True)
req = TR.normalize_webhook(wh, {"id": "evt-1", "title": "CI 红了",
                                "body": "修复 test_x 的失败", "sender": "ci-bot"})
check("webhook 归一化字段", req.goal.startswith("CI 红了")
      and req.submitted_by == "trigger:ci"
      and req.request_id == "trigger:ci:evt-1" and req.source == "webhook")
check("webhook 缺事件 id 拒绝（无法幂等）", isinstance(
    _raises(lambda: TR.normalize_webhook(wh, {"title": "没有 id 的事件啊"})),
    TR.TriggerError))

sch = TR.TriggerConfig(name="nightly", kind="schedule",
                       goal_template="夜间审计：汇总回归失败",
                       interval_minutes=1440)
req = TR.normalize_schedule(sch, {"slot": "2026-12-22"})
check("定时归一化 + 时隙幂等键", req.goal.startswith("夜间审计")
      and req.request_id == "trigger:nightly:slot:2026-12-22")
now = datetime(2026, 12, 22, 3, 0)
check("间隔到期判定", TR.is_due(sch, last_run=None, now=now)
      and not TR.is_due(sch, last_run=now - timedelta(hours=1), now=now)
      and TR.is_due(sch, last_run=now - timedelta(days=2), now=now))

gh = TR.TriggerConfig(name="repo-issues", kind="github_issue",
                      labels=("agent-stack",), allow_unsigned=True)
payload = {"action": "opened", "delivery_id": "d-1",
           "issue": {"number": 7, "title": "导出按钮没反应",
                     "body": "点击后无响应，需要修复并补测试",
                     "html_url": "https://example.invalid/issues/7",
                     "labels": [{"name": "agent-stack"}],
                     "user": {"login": "someone"},
                     "updated_at": "2026-12-22T00:00:00Z"},
           "repository": {"full_name": "Darling-2/make-things-easy"}}
req = TR.normalize_github_issue(gh, payload)
check("GitHub issue 归一化", req is not None
      and "导出按钮没反应" in req.goal
      and req.reply_to.endswith("/issues/7")
      and req.request_id == "trigger:repo-issues:d-1")
check("不受理的 action 过滤为 None",
      TR.normalize_github_issue(gh, {**payload, "action": "closed"}) is None)
check("label 不匹配过滤为 None", TR.normalize_github_issue(
    gh, {**payload, "issue": {**payload["issue"], "labels": []}}) is None)
check("issue 形状坏掉明确报错", isinstance(
    _raises(lambda: TR.normalize_github_issue(gh, {"action": "opened"})),
    TR.TriggerError))

inbox = TMP / "inbox"
inbox.mkdir()
(inbox / "fix-login.md").write_text("修复登录超时\n\n复现步骤见附件说明。",
                                    encoding="utf-8")
(inbox / "task.json").write_text(json.dumps(
    {"title": "补导出测试", "body": "给导出按钮补端到端测试"},
    ensure_ascii=False), encoding="utf-8")
(inbox / "ignore.exe").write_bytes(b"MZ")
fd = TR.TriggerConfig(name="inbox", kind="file_drop", directory=str(inbox))
reqs = TR.scan_file_drop(fd)
check("文件投递扫描两类文件、忽略其他后缀", len(reqs) == 2
      and all(r.source == "file_drop" for r in reqs))
check("投递目录不存在返回空表", TR.scan_file_drop(
    TR.TriggerConfig(name="x", kind="file_drop",
                     directory=str(TMP / "no-dir"))) == [])

print("\n[C] webhook 签名 fail-closed")
secret_env = "AGENT_STACK_TRIGGER_TEST_SECRET"
os.environ[secret_env] = "test-secret-value"
signed = TR.TriggerConfig(name="ci", kind="webhook", secret_env=secret_env)
body = b'{"id":"evt-9","title":"signed event title"}'
sig = hmac.new(b"test-secret-value", body, hashlib.sha256).hexdigest()
check("正确签名放行（裸 hex 与 sha256= 前缀）",
      TR.verify_webhook_signature(signed, body, sig)
      and TR.verify_webhook_signature(signed, body, f"sha256={sig}"))
check("错误签名拒绝", not TR.verify_webhook_signature(signed, body, "0" * 64))
check("签名缺失拒绝", not TR.verify_webhook_signature(signed, body, ""))
os.environ.pop(secret_env, None)
check("密钥环境变量缺失拒绝（不降级）",
      not TR.verify_webhook_signature(signed, body, sig))
check("未配 secret_env 显式不验签",
      TR.verify_webhook_signature(wh, body, ""))
os.environ[secret_env] = "test-secret-value"
store = mk_store("sig")
exc = _raises(lambda: TR.dispatch_event(
    signed, {"id": "evt-9", "title": "签名不对的事件标题"},
    body=body, signature="0" * 64, store=store))
check("验签失败 dispatch 拒绝且不建 topic",
      isinstance(exc, TR.TriggerError) and store.list() == [])
os.environ.pop(secret_env, None)

print("\n[D] 受理走现有入口 + 幂等去重")
store = mk_store("dispatch")
req1, res1 = TR.dispatch_event(
    wh, {"id": "evt-1", "title": "CI 红了", "body": "修复 test_x 的失败"},
    store=store)
check("webhook 事件受理建 topic", res1.ok and res1.created and res1.topic)
req2, res2 = TR.dispatch_event(
    wh, {"id": "evt-1", "title": "CI 红了", "body": "修复 test_x 的失败"},
    store=store)
check("同一事件重放幂等落同一 topic",
      res2.ok and not res2.created and res2.topic == res1.topic)
check("来源标注进账本", store.load(res1.topic).tag.submitted_by == "trigger:ci")
exc = _raises(lambda: TR.dispatch_event(
    wh, {"id": "evt-1", "title": "完全不同的目标标题啊"}, store=store))
res3 = None
if exc is None:
    _, res3 = TR.dispatch_event(
        wh, {"id": "evt-1", "title": "完全不同的目标标题啊"}, store=store)
check("同幂等键换目标被拒绝不覆盖",
      exc is not None or (res3 is not None and not res3.ok))

store2 = mk_store("filedrop")
archive = TMP / "inbox-done"
fd2 = TR.TriggerConfig(name="inbox", kind="file_drop",
                       directory=str(inbox), archive_dir=str(archive))
results = TR.dispatch_file_drop(fd2, store=store2)
check("文件投递批量受理", len(results) == 2
      and all(r.ok for _, r in results))
check("受理成功后归档移动", archive.is_dir()
      and len(list(archive.iterdir())) == 2
      and not (inbox / "fix-login.md").exists())
results2 = TR.dispatch_file_drop(fd2, store=store2)
check("归档后重扫无新事件", results2 == [])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
for a, v in _real.items():
    setattr(LIM, a, v)
shutil.rmtree(TMP, ignore_errors=True)
if _bad:
    print("失败项：", "、".join(_bad))
    sys.exit(1)
print("全部通过")
