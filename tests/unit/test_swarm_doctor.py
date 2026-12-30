#!/usr/bin/env python3
"""swarm doctor 自检（apps/swarm/doctor.py，B7 起）只读汇总测试。

钉住：开关生效值按接线点语义（写错词按关、guardrails 写错词
按默认开、AST 双键缺一不开）、配置不存在=行为不变/存在真校验
计数/坏配置 error 不冒充空表、依赖探活不 import、账本隔离
计数与读不到写 null、错配 warnings、只读不落文件。
全程临时目录 + 注入 env，不碰真配置与真账本。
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


def _by(rows: list[dict]) -> dict:
    return {r["name"]: r for r in rows}


def main() -> int:
    # ── 开关默认值与解析语义 ──
    sw = _by(SD.switch_states({}))
    check("guardrails 默认 output,input",
          sw["guardrails"]["effective"] == "output,input")
    check("面板默认 off", sw["checker_panel"]["effective"] == "off"
          and sw["f1_panel"]["effective"] == "off")
    check("decision_gate 默认开、其余 truthy 类默认关",
          sw["decision_gate"]["effective"] is True
          and sw["tool_approval"]["effective"] is False
          and sw["a2a_delegate"]["effective"] is False)
    check("comm_flows 未声明不启用",
          sw["comm_flows"]["effective"] is False)
    check("a2a_client 默认可用", sw["a2a_client"]["effective"] is True)
    check("tokenizer 默认 chars",
          sw["tokenizer"]["effective"] == "chars")

    sw = _by(SD.switch_states({
        "AGENT_STACK_GUARDRAILS": "banana",
        "AGENT_STACK_CHECKER_PANEL": "banana",
        "AGENT_STACK_F1_PANEL": "mixture",
        "AGENT_STACK_DECISION_GATE": "on",
        "AGENT_STACK_TOOL_APPROVAL": "banana",
        "AGENT_STACK_COMM_FLOWS": "a>b;b>a",
        "AGENT_STACK_AST_FALLBACK": "1",
        "AGENT_STACK_A2A_CLIENT": "off",
        "AGENT_STACK_CARD_URL": "https://example.invalid",
    }))
    check("guardrails 写错词按默认开",
          sw["guardrails"]["effective"] == "output,input")
    check("面板写错词按 off", sw["checker_panel"]["effective"] == "off")
    check("F1 面板 mixture 生效",
          sw["f1_panel"]["effective"] == "mixture")
    check("decision_gate on 生效",
          sw["decision_gate"]["effective"] is True)
    check("tool_approval 写错词按关",
          sw["tool_approval"]["effective"] is False)
    check("comm_flows 边数", sw["comm_flows"]["effective"] == 2)
    check("AST 单键不开", sw["ast_fallback"]["effective"] is False
          and "双键" in sw["ast_fallback"]["note"])
    sw2 = _by(SD.switch_states({
        "AGENT_STACK_AST_FALLBACK": "1",
        "AGENT_STACK_AST_FALLBACK_ACK": "not-a-sandbox"}))
    check("AST 双键到位开", sw2["ast_fallback"]["effective"] is True)
    check("a2a_client off 硬拉闸",
          sw["a2a_client"]["effective"] is False)
    check("agent_card 半配", sw["agent_card"]["raw"] == "partial"
          and sw["agent_card"]["effective"] is False)
    check("otel endpoint 不回显值",
          _by(SD.switch_states(
              {"AGENT_STACK_OTEL_ENDPOINT": "https://secret.invalid/x"}
          ))["otel_endpoint"]["raw"] == "set")

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg_dir = tmp / "config"
        cfg_dir.mkdir()
        # ── 配置不存在 ──
        cfg = _by(SD.config_states({}, cfg_dir))
        check("配置不存在 ok 且 count null",
              all(c["exists"] is False and c["count"] is None
                  and c["level"] == "ok" for c in cfg.values()))
        # ── 配置存在真校验计数 ──
        (cfg_dir / "triggers.json").write_text(json.dumps(
            {"triggers": [{"name": "ci", "kind": "webhook", "allow_unsigned": True}]}),
            encoding="utf-8")
        (cfg_dir / "a2a-delegates.json").write_text(json.dumps(
            {"delegates": [{"name": "r",
                            "card_url": "https://example.invalid/a",
                            "skill": "research",
                            "goal_contains": ["调研"]}]}),
            encoding="utf-8")
        (cfg_dir / "tool-approval.json").write_text(json.dumps(
            {"rules": [{"pattern": "get_*", "action": "allow"}],
             "roles": {"explorer": [
                 {"pattern": "*", "action": "deny"}]}}),
            encoding="utf-8")
        cfg = _by(SD.config_states({}, cfg_dir))
        check("triggers 计数", cfg["triggers"]["count"] == 1)
        check("a2a-delegates 计数", cfg["a2a_delegates"]["count"] == 1)
        check("tool-approval 规则计数（全局+角色）",
              cfg["tool_approval"]["count"] == 2)
        # ── 坏配置 error 不冒充空表 ──
        (cfg_dir / "triggers.json").write_text("{bad json",
                                               encoding="utf-8")
        cfg = _by(SD.config_states({}, cfg_dir))
        check("坏配置 error 带原话",
              cfg["triggers"]["level"] == "error"
              and cfg["triggers"]["count"] is None
              and bool(cfg["triggers"]["error"]))

        # ── 依赖探活 ──
        deps = _by(SD.dependency_states(
            {"ORCA_CLI_COMMAND": "definitely-not-a-real-orca-cli"}))
        check("依赖五项齐", set(deps) == {"otel_sdk", "tiktoken",
                                          "agents_sdk", "orca_cli",
                                          "hermes_cli"})
        check("orca CLI 不存在如实报",
              deps["orca_cli"]["available"] is False
              and deps["orca_cli"]["origin"] is None)
        check("探活不 import agents",
              "agents" not in sys.modules
              or deps["agents_sdk"]["available"])

        # ── 账本隔离计数 ──
        store = TopicStore(tmp / "topics")
        led = SD.ledger_isolation(store)
        check("topics 根不存在计数 null",
              led["corrupt_topics"] is None
              and led["corrupt_units"] is None)
        (tmp / "topics").mkdir()
        bad = tmp / "topics" / "bad-topic"
        bad.mkdir()
        (bad / "meta.json").write_text("{broken", encoding="utf-8")
        led = SD.ledger_isolation(store)
        check("坏 topic 隔离计数", led["corrupt_topics"] == 1
              and led["corrupt_units"] == 0
              and led["partial"] is False, str(led))

        # ── snapshot 错配 warnings + 只读 ──
        # 只读断言忽略 store 的坏账隔离副本 `*.corrupt-<秒级时间戳>-<hash>`：
        # 它是 TopicStore 读坏 meta.json 时的 fail-closed 留证（见
        # store/topic.py::_quarantine_copy），文件名带秒级时间戳——同一秒内
        # 重复读命中已存在副本不新增，跨秒再读会多一份。ledger_isolation 与
        # snapshot 相隔是否跨秒是随机的（曾致本断言间歇红），过滤它才只测
        # doctor 自己是否落新文件。
        def _tree():
            return sorted(p.relative_to(tmp).as_posix()
                          for p in tmp.rglob("*")
                          if not p.name.startswith("meta.json.corrupt-"))
        before = _tree()
        snap = SD.snapshot(
            store=store, config_dir=cfg_dir,
            env={"AGENT_STACK_A2A_DELEGATE": "on",
                 "AGENT_STACK_GUARDRAILS": "off",
                 "AGENT_STACK_OTEL_ENDPOINT": "https://x.invalid",
                 "AGENT_STACK_AST_FALLBACK": "1"})
        codes = {w["code"] for w in snap["warnings"]}
        check("坏配置进 warnings 且 level error",
              "config_error:triggers" in codes
              and snap["level"] == "error", str(codes))
        check("guardrails off 警告", "guardrails_off" in codes)
        check("AST 半键警告", "ast_fallback_half_key" in codes)
        check("隔离清单非空警告",
              "ledger_isolation_nonempty" in codes)
        after = _tree()
        check("只读不落新文件", before == after)
        text = SD.render_text(snap)
        check("文本渲染含四面", all(k in text for k in
              ("开关", "配置", "可选依赖", "账本隔离", "警告")))
        json.dumps(snap)  # 可序列化（--json 面）
        check("snapshot 可 JSON 序列化", True)

    print(f"\n通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项:", ", ".join(_bad))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
