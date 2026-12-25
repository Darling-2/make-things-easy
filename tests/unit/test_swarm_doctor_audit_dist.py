#!/usr/bin/env python3
"""swarm doctor 审计账本 action/result 分布计数（第四十二批）测试。

钉住：尾部窗口内真数（词表补零、分布和 = valid_rows、交叉
分布非零）、词表外 action/result 计 unknown 并列原值（缺失/
非字符串明示、清单封顶截断明说、info issue 不进 warnings）、
坏行不进分布、窗口截断时分布只覆盖窗口、不存在零分布、
路径无从定位/读不出来分布 null 不冒充、真 append_audit_row
与真 gate 动作落账分布、render 分布行、只读不落文件。
全程临时目录 + 注入 env，不联网、不碰真 home。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_doctor as SD              # noqa: E402
from agent_stack.flow import decision_gate as DG             # noqa: E402
from agent_stack.flow import human_actions as HA             # noqa: E402
from agent_stack.gateways.external import ledger_rotation as ROT  # noqa: E402
from agent_stack.store.topic import TopicStore               # noqa: E402

_ok = 0
_bad: list[str] = []
_ROT_ENVS = (ROT.ROTATION_ENV, ROT.MAX_LINES_ENV, ROT.MAX_BYTES_ENV,
             ROT.KEEP_SEGMENTS_ENV)
_ORIG = {k: os.environ.get(k) for k in _ROT_ENVS}


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name} {detail}")
    return bool(cond)


def _row(state: dict) -> dict:
    return next(r for r in state["ledgers"] if r["name"] == "audit")


def _env(tmp: Path, life: Path, **extra) -> dict:
    return {"AGENT_STACK_TRIGGER_LEDGER": str(tmp / "trigger.jsonl"),
            "AGENT_STACK_A2A_PUSH_LEDGER": str(tmp / "push.jsonl"),
            "AGENT_STACK_LIFE_DIR": str(life), **extra}


def _write(life: Path, rows: list) -> None:
    life.mkdir(parents=True, exist_ok=True)
    lines = [r if isinstance(r, str)
             else json.dumps(r, ensure_ascii=False) for r in rows]
    (life / "human-actions.jsonl").write_text(
        "\n".join(lines) + "\n", encoding="utf-8")


def _audit(action, result) -> dict:
    return {"who": "human", "at": "2026-12-23 10:00:00",
            "action": action, "target": "H1-abc123",
            "result": result, "detail": ""}


def main() -> int:
    try:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg_dir = tmp / "config"
            cfg_dir.mkdir()
            store = TopicStore(tmp / "topics")

            # ── 不存在：零分布（词表补零，数过为零）──
            row = _row(SD.ledger_states(env=_env(tmp, tmp / "life-none")))
            check("不存在：action/result 分布词表补零+unknown 零",
                  set(row["action_counts"])
                  == {*SD.AUDIT_ACTIONS, "unknown"}
                  and set(row["result_counts"])
                  == {*SD.AUDIT_RESULTS, "unknown"}
                  and not any(row["action_counts"].values())
                  and not any(row["result_counts"].values())
                  and row["action_result_counts"] == {}
                  and row["unknown_actions"] == {}
                  and row["unknown_results"] == {}
                  and row["unknown_actions_truncated"] is False)

            # ── 窗口内真数 + 交叉分布 + 坏行不进分布 ──
            life = tmp / "life-dist"
            _write(life, [
                _audit("resolve", "ok"), _audit("resolve", "ok"),
                _audit("resolve", "already"),
                _audit("snooze", "error"),
                _audit("gate_create", "ok"),
                _audit("gate_expire_rotation", "expired"),
                _audit("gate_orca_pushback", "pushed"),
                _audit("gate_orca_pushback", "failed"),
                _audit("gate_orca_pushback", "unsupported"),
                "{坏 json", '["非对象"]',
            ])
            row = _row(SD.ledger_states(env=_env(tmp, life)))
            check("分布真数：action/result 逐类",
                  row["action_counts"]["resolve"] == 3
                  and row["action_counts"]["snooze"] == 1
                  and row["action_counts"]["gate_create"] == 1
                  and row["action_counts"]["recover"] == 0
                  and row["result_counts"]["ok"] == 3
                  and row["result_counts"]["already"] == 1
                  and row["result_counts"]["error"] == 1
                  and row["result_counts"]["expired"] == 1
                  and row["result_counts"]["pushed"] == 1
                  and row["result_counts"]["failed"] == 1
                  and row["result_counts"]["unsupported"] == 1)
            check("分布和 = valid_rows，坏行只计 bad 不进分布",
                  row["valid_rows"] == 9 and row["bad_rows"] == 2
                  and sum(row["action_counts"].values()) == 9
                  and sum(row["result_counts"].values()) == 9)
            check("交叉分布非零真数",
                  row["action_result_counts"]["resolve"]
                  == {"ok": 2, "already": 1}
                  and row["action_result_counts"]["gate_orca_pushback"]
                  == {"pushed": 1, "failed": 1, "unsupported": 1}
                  and "recover" not in row["action_result_counts"])
            check("全词表内零 unknown 不造 issue",
                  row["action_counts"]["unknown"] == 0
                  and not any(i["code"].startswith("audit_unknown")
                              for i in row["issues"]))

            # ── 词表外明示：原值/缺失/非字符串 ──
            life = tmp / "life-unknown"
            _write(life, [
                _audit("resolve", "ok"),
                _audit("teleport", "ok"), _audit("teleport", "meh"),
                {"who": "human", "result": "ok"},
                _audit("resolve", None),
                _audit(42, "ok"),
                _audit("snooze", ["weird"]),
            ])
            state = SD.ledger_states(env=_env(tmp, life))
            row = _row(state)
            check("词表外计 unknown 总数真数",
                  row["action_counts"]["unknown"] == 4
                  and row["result_counts"]["unknown"] == 3
                  and sum(row["action_counts"].values())
                  == row["valid_rows"] == 7)
            check("词表外原值列出：字符串/缺失/非字符串形状",
                  row["unknown_actions"] == {"teleport": 2,
                                             "<missing>": 1, "42": 1}
                  and row["unknown_results"]["meh"] == 1
                  and row["unknown_results"]["<missing>"] == 1
                  and row["unknown_results"]['["weird"]'] == 1)
            check("交叉分布 unknown 桶在场",
                  row["action_result_counts"]["unknown"]["ok"] == 3
                  and row["action_result_counts"]["resolve"]
                  == {"ok": 1, "unknown": 1})
            infos = [i for i in row["issues"]
                     if i["code"].startswith("audit_unknown")]
            check("词表外 info issue 两条带原值",
                  len(infos) == 2
                  and all(i["level"] == "info" for i in infos)
                  and any("teleport" in i["message"] for i in infos))
            snap = SD.snapshot(store=store, env=_env(tmp, life),
                               config_dir=cfg_dir)
            check("词表外只记 info 不进 warnings",
                  not any("audit_unknown" in w["code"]
                          for w in snap["warnings"]))
            text = SD.render_text(snap)
            check("render 分布行+词表外原值",
                  "action 分布" in text and "resolve 2" in text
                  and "unknown 4" in text
                  and "词表外 action" in text and "teleport" in text
                  and "（尾部窗口）" in text)

            # ── 词表外清单封顶截断明说，总数仍真 ──
            life = tmp / "life-cap"
            _write(life, [_audit(f"mystery-{i}", "ok")
                          for i in range(25)])
            row = _row(SD.ledger_states(env=_env(tmp, life)))
            check("unknown 清单封顶 20+截断明说+总数 25 真数",
                  len(row["unknown_actions"]) == 20
                  and row["unknown_actions_truncated"] is True
                  and row["unknown_results_truncated"] is False
                  and row["action_counts"]["unknown"] == 25)

            # ── 窗口截断：分布只覆盖尾部窗口 ──
            life = tmp / "life-window"
            rows = [_audit("resolve", "ok")] * 5 + \
                [_audit("snooze", "error")] * SD.LEDGER_SCAN_WINDOW
            _write(life, rows)
            row = _row(SD.ledger_states(env=_env(tmp, life)))
            check("截断：total 全量、分布只覆盖尾部窗口明说",
                  row["truncated"] is True
                  and row["total_lines"] == SD.LEDGER_SCAN_WINDOW + 5
                  and row["action_counts"]["resolve"] == 0
                  and row["action_counts"]["snooze"]
                  == SD.LEDGER_SCAN_WINDOW
                  and sum(row["result_counts"].values())
                  == row["valid_rows"] == SD.LEDGER_SCAN_WINDOW)

            # ── 真落账：human 动作 + gate 动作同账分布 ──
            life = tmp / "life-real"
            life.mkdir()
            for k in _ROT_ENVS:
                os.environ.pop(k, None)
            assert HA.append_audit_row(life, _audit("recover", "ok"))
            out = DG.create_gate(topic="t", question="q?",
                                 options=["a", "b"], life=life)
            assert out["ok"], out
            gid = out["gate"]["gate_id"]
            assert DG.resolve_gate(gid, "a", life=life)["ok"]
            row = _row(SD.ledger_states(env=_env(tmp, life)))
            check("真落账分布：recover/gate_create/gate_resolve",
                  row["action_counts"]["recover"] == 1
                  and row["action_counts"]["gate_create"] == 1
                  and row["action_counts"]["gate_resolve"] == 1
                  and row["result_counts"]["ok"] == 3
                  and row["action_counts"]["unknown"] == 0)

            # ── 路径无从定位/读不出来：分布 null ──
            env = {"AGENT_STACK_TRIGGER_LEDGER": str(tmp / "t.jsonl"),
                   "AGENT_STACK_A2A_PUSH_LEDGER": str(tmp / "p.jsonl")}
            row = _row(SD.ledger_states(env=env))
            check("路径无从定位分布全 null 不冒充零",
                  row["action_counts"] is None
                  and row["result_counts"] is None
                  and row["action_result_counts"] is None
                  and row["unknown_actions"] is None
                  and row["unknown_actions_truncated"] is None)
            life = tmp / "life-dir"
            (life / "human-actions.jsonl").mkdir(parents=True)
            row = _row(SD.ledger_states(env=_env(tmp, life)))
            check("读不出来分布 null+error 明说",
                  row["error"] and row["action_counts"] is None
                  and row["result_counts"] is None)

            # ── 只读不落文件 ──
            life = tmp / "life-dist"
            before = {str(p.relative_to(life)): p.read_bytes()
                      for p in life.rglob("*") if p.is_file()}
            SD.snapshot(store=store, env=_env(tmp, life),
                        config_dir=cfg_dir)
            after = {str(p.relative_to(life)): p.read_bytes()
                     for p in life.rglob("*") if p.is_file()}
            check("只读不落文件不改账本", before == after)
    finally:
        for k, v in _ORIG.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    return 1 if _bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
