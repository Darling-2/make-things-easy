#!/usr/bin/env python3
"""triggers 喂事件路径接线测试（gateway webhook 路由 + trigger_pump）。

钉住的语义：webhook 路由鉴权不弱于现有面（token/回环 + HMAC 叠加）、
签名失败 401 / 未知触发源 404 / 过滤 202、重放幂等落同一 topic；
pump 定时时隙与文件投递幂等、无配置行为不变。真 HTTP 随机端口，
全程临时目录。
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
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack import limits as LIM                              # noqa: E402
from agent_stack.gateways.external import trigger_pump as PUMP     # noqa: E402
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


def _load_gateway():
    spec = importlib.util.spec_from_file_location(
        "agent_gateway_trig", ROOT / "scripts" / "agent-gateway.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _call(url, *, token="", payload=None, extra=None):
    data = None
    headers = {"Accept": "application/json", **(extra or {})}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8")), data
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return int(exc.code), json.loads(raw), data
        except ValueError:
            return int(exc.code), {"raw": raw}, data


def _sign(secret: str, payload: dict) -> tuple[bytes, str]:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    sig = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return raw, f"sha256={sig}"


def main() -> int:
    with tempfile.TemporaryDirectory() as raw_tmp:
        tmp = Path(raw_tmp)
        os.environ["AGENT_STACK_HOME"] = str(tmp / "home")
        os.environ["AGENT_STACK_TOPICS"] = str(tmp / "topics")
        os.environ["AGENT_STACK_EXTERNAL_SUBMIT"] = "1"
        os.environ["TRIG_TEST_SECRET"] = "s3cret-test"
        LIM.LIMITS_FILE = tmp / "limits.json"
        LIM.AUDIT_LOG = tmp / "limits-audit.jsonl"
        for attr in ("LIFE_CFG", "HERMES_CFG", "HERMES_LIFE",
                     "HERMES_WORKER", "HERMES_MANAGER"):
            setattr(LIM, attr, tmp / f"{attr}.absent")
        LIM.LIMITS_FILE.write_text(json.dumps(
            {"external": {}, "unit": {"intake_cutover": True},
             "__pad": "x" * 64}), encoding="utf-8")

        drop = tmp / "drop"
        drop.mkdir()
        cfg_path = tmp / "triggers.json"
        cfg_path.write_text(json.dumps({"triggers": [
            {"name": "hook", "kind": "webhook",
             "secret_env": "TRIG_TEST_SECRET"},
            {"name": "gh", "kind": "github_issue",
             "secret_env": "TRIG_TEST_SECRET", "labels": ["agent"]},
            {"name": "nightly", "kind": "schedule", "interval_minutes": 60,
             "goal_template": "跑夜间巡检并汇总异常"},
            {"name": "crononly", "kind": "schedule", "cron": "0 3 * * *",
             "goal_template": "跑 cron 巡检任务"},
            {"name": "inbox", "kind": "file_drop", "directory": str(drop),
             "archive_dir": str(tmp / "archive")},
        ]}), encoding="utf-8")

        gw = _load_gateway()
        server = gw.create_server("127.0.0.1", 0, "tkn", verbose=False,
                                  triggers_config=str(cfg_path))
        port = server.server_address[1]
        url = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            print("[A] webhook 路由：鉴权叠加 + 状态码语义")
            payload = {"id": "evt-1", "title": "处理线上告警",
                       "body": "支付链路延迟升高，先定位再修复"}
            _raw, sig = _sign("s3cret-test", payload)
            code, body, _ = _call(url + "/v1/triggers/hook", payload=payload,
                                  extra={"X-Hub-Signature-256": sig})
            check("无 token 仍 401（鉴权不弱于现有面）", code == 401,
                  f"{code} {body}")
            code, body, _ = _call(url + "/v1/triggers/hook", token="tkn",
                                  payload=payload,
                                  extra={"X-Hub-Signature-256": "sha256=dead"})
            check("签名失败 401", code == 401, f"{code} {body}")
            code, body, _ = _call(url + "/v1/triggers/nope", token="tkn",
                                  payload=payload)
            check("未知触发源 404", code == 404, f"{code} {body}")
            code, body, _ = _call(url + "/v1/triggers/nightly", token="tkn",
                                  payload=payload)
            check("非 HTTP 类触发源 404", code == 404, f"{code} {body}")
            code, body, _ = _call(url + "/v1/triggers/hook", token="tkn",
                                  payload=payload,
                                  extra={"X-Hub-Signature-256": sig})
            check("验签通过受理 200", code == 200 and body.get("ok")
                  and body.get("topic"), f"{code} {body}")
            topic1 = body.get("topic")
            code, body, _ = _call(url + "/v1/triggers/hook", token="tkn",
                                  payload=payload,
                                  extra={"X-Hub-Signature-256": sig})
            check("同事件重放幂等落同一 topic",
                  code == 200 and body.get("topic") == topic1
                  and body.get("created") is False, f"{code} {body}")
            bad = {"title": "缺事件标识的任务"}
            _raw, sig2 = _sign("s3cret-test", bad)
            code, body, _ = _call(url + "/v1/triggers/hook", token="tkn",
                                  payload=bad,
                                  extra={"X-Hub-Signature-256": sig2})
            check("形状非法 400", code == 400, f"{code} {body}")

            print("[B] github_issue：过滤 202 + delivery 幂等")
            issue = {"action": "closed",
                     "repository": {"full_name": "o/r"},
                     "issue": {"number": 7, "title": "修登录页",
                               "body": "按钮无响应",
                               "labels": [{"name": "agent"}],
                               "html_url": "https://example.invalid/7",
                               "user": {"login": "alice"}}}
            _raw, sig3 = _sign("s3cret-test", issue)
            code, body, _ = _call(url + "/v1/triggers/gh", token="tkn",
                                  payload=issue,
                                  extra={"X-Hub-Signature-256": sig3})
            check("不受理 action 过滤 202",
                  code == 202 and body.get("filtered"), f"{code} {body}")
            issue["action"] = "opened"
            _raw, sig4 = _sign("s3cret-test", issue)
            code, body, _ = _call(
                url + "/v1/triggers/gh", token="tkn", payload=issue,
                extra={"X-Hub-Signature-256": sig4,
                       "X-GitHub-Delivery": "delivery-1"})
            check("opened+label 受理 200", code == 200 and body.get("ok"),
                  f"{code} {body}")
            gh_topic = body.get("topic")
            code, body, _ = _call(
                url + "/v1/triggers/gh", token="tkn", payload=issue,
                extra={"X-Hub-Signature-256": sig4,
                       "X-GitHub-Delivery": "delivery-1"})
            check("同 delivery 重投幂等",
                  code == 200 and body.get("topic") == gh_topic
                  and body.get("created") is False, f"{code} {body}")
        finally:
            server.shutdown()
            server.server_close()

        print("[C] 无配置 = 行为不变")
        server2 = gw.create_server(
            "127.0.0.1", 0, "tkn", verbose=False,
            triggers_config=str(tmp / "absent-triggers.json"))
        port2 = server2.server_address[1]
        thread2 = threading.Thread(target=server2.serve_forever, daemon=True)
        thread2.start()
        try:
            code, body, _ = _call(
                f"http://127.0.0.1:{port2}/v1/triggers/hook", token="tkn",
                payload={"id": "x", "title": "某个任务标题"})
            check("无配置时触发路由 404", code == 404, f"{code} {body}")
        finally:
            server2.shutdown()
            server2.server_close()
        state = tmp / "pump-state.json"
        summary = PUMP.pump_once(config_path=tmp / "absent.json",
                                 state_path=state)
        check("无配置 pump 空汇总且不建状态文件",
              summary["dispatched"] == [] and not state.exists(),
              str(summary))

        print("[D] pump：定时时隙 + 文件投递幂等")
        store_root = tmp / "pump-topics"
        store_root.mkdir()
        store = TopicStore(root=store_root)
        (drop / "task1.md").write_text("整理本周周报\n汇总进展与风险",
                                       encoding="utf-8")
        now = datetime(2026, 12, 22, 10, 5, tzinfo=timezone.utc)
        s1 = PUMP.pump_once(now=now, config_path=cfg_path,
                            state_path=state, store=store)
        oks = [r for r in s1["dispatched"] if r["ok"]]
        check("首轮派发定时+文件两件", len(oks) >= 2, str(s1))
        # cron 已真派发（第七批）：本地时间在 03:00 后 2h 窗口内会派发，
        # 窗口外明说跳过——两种都合法，只断言不进 errors（时区无关）。
        check("cron 型派发或明说跳过、不报错",
              not any(r["trigger"] == "crononly" for r in s1["errors"]),
              str(s1))
        check("webhook 类泵不处理明说跳过",
              any(r["trigger"] == "hook" for r in s1["skipped"]),
              str(s1["skipped"]))
        check("文件已归档", (tmp / "archive" / "task1.md").exists()
              and not (drop / "task1.md").exists())
        s2 = PUMP.pump_once(now=now + timedelta(minutes=10),
                            config_path=cfg_path, state_path=state,
                            store=store)
        check("同槽重泵不重复派发", s2["dispatched"] == [], str(s2))
        s3 = PUMP.pump_once(now=now + timedelta(minutes=61),
                            config_path=cfg_path, state_path=state,
                            store=store)
        sched = [r for r in s3["dispatched"] if r["trigger"] == "nightly"]
        check("下一时隙再派发新 topic",
              len(sched) == 1 and sched[0]["ok"] and sched[0]["created"],
              str(s3))
        (drop / "task1.md").write_text("整理本周周报\n汇总进展与风险",
                                       encoding="utf-8")
        s4 = PUMP.pump_once(now=now + timedelta(minutes=62),
                            config_path=cfg_path, state_path=state,
                            store=store)
        files = [r for r in s4["dispatched"] if r["trigger"] == "inbox"]
        check("同内容文件重投幂等（不新建）",
              len(files) == 1 and files[0]["ok"]
              and files[0]["created"] is False, str(s4))

        print("[E] CLI 入口")
        rc = PUMP.main(["--once", "--config", str(tmp / "absent.json"),
                        "--state", str(tmp / "cli-state.json")])
        check("CLI 无配置退出 0", rc == 0, str(rc))

    print(f"\n通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败：", "、".join(_bad))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
