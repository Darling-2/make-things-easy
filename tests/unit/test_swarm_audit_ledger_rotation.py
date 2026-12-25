#!/usr/bin/env python3
"""human-actions 审计账本接共用轮转测试（第三十九批）。

钉住的语义（每条对应一种"看起来没事"的失效）：
  * 审计账本只追加无轮转 → 长期无限增长；要求与 trigger/push/
    decision gate 同一套开关/阈值/保留段 env 写前归档。
  * 归档后读面看不见 → recover 幂等 already 判定漏认归档段
    里的 recover 记录；要求 read_audit_rows 跨保留段拼读，
    被清理段不再覆盖（保留窗口即幂等判定窗口，明说）。
  * decision_gate 另写一份 append → 两写入方口径漂移（一边
    轮转一边不轮转）；要求共用 append_audit_row 入口。
  * 接入轮转丢了 fsync → 动作报成功但审计行没落盘；要求
    写后 fsync 沿用接入前 JsonState.append 耐久口径。
  * 轮转/配置失败挡住审计 → 动作被误报失败；要求新行写回
    现役段不丢。append 本身失败仍报失败（做了没留痕不闭环）。
全程临时目录真文件 IO，不碰真 home。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.flow import decision_gate as DG          # noqa: E402
from agent_stack.flow import human_actions as HA          # noqa: E402
from agent_stack.gateways.external import ledger_rotation as ROT  # noqa: E402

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


T0 = datetime(2026, 12, 23, 10, 0, 0)
_ENVS = (ROT.ROTATION_ENV, ROT.MAX_LINES_ENV, ROT.MAX_BYTES_ENV,
         ROT.KEEP_SEGMENTS_ENV)
_ORIG = {k: os.environ.get(k) for k in _ENVS}


def set_rot(**kw) -> None:
    for k in _ENVS:
        os.environ.pop(k, None)
    os.environ[ROT.MAX_BYTES_ENV] = "0"      # 只看行数维，确定性触发
    os.environ.update(kw)


def audit(life: Path, n: int, **kw) -> bool:
    row = {"who": "human", "at": "2026-12-23 10:00:00",
           "action": "resolve", "target": f"H{n}", "result": "ok",
           "detail": f"第{n}行"}
    row.update(kw)
    return HA.append_audit_row(life, row)


def archives(life: Path) -> list[Path]:
    return ROT.archive_segments(life / HA.AUDIT_FILE)


try:
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)

        print("[A] 写前轮转 + 跨段读 + 保留段清理")
        life = base / "a"
        life.mkdir()
        set_rot(**{ROT.MAX_LINES_ENV: "3", ROT.KEEP_SEGMENTS_ENV: "1"})
        check("前 3 行不轮转", all(audit(life, i) for i in range(3))
              and archives(life) == [])
        check("第 4 行写前归档、新行进新现役段", audit(life, 3)
              and len(archives(life)) == 1
              and len((life / HA.AUDIT_FILE).read_text(
                  encoding="utf-8").splitlines()) == 1)
        rows = HA.read_audit_rows(life)
        check("读面跨段拼读顺序不乱",
              [r["target"] for r in rows] == ["H0", "H1", "H2", "H3"],
              f"{[r['target'] for r in rows]}")
        for i in range(4, 10):
            audit(life, i)
        rows = HA.read_audit_rows(life)
        check("保留 1 归档段：最旧段清理、读面只覆盖保留段",
              len(archives(life)) == 1
              and [r["target"] for r in rows]
              == ["H6", "H7", "H8", "H9"],
              f"{[r['target'] for r in rows]}")
        check("落账行形状不变（无 rotation 字段）",
              all(set(r) == {"who", "at", "action", "target",
                             "result", "detail"} for r in rows))

        print("\n[B] recover 幂等判定跨段 / 清理后窗口外")
        life = base / "b"
        life.mkdir()
        set_rot(**{ROT.MAX_LINES_ENV: "2", ROT.KEEP_SEGMENTS_ENV: "1"})
        audit(life, 0, action="recover", target="topic-x")
        audit(life, 1)
        audit(life, 2)   # 写前轮转：recover 记录进归档段
        check("归档段里的 recover 记录照常认得出（already 判定）",
              len(archives(life)) == 1
              and HA._already_recovered(life, "topic-x") is True)
        audit(life, 3)
        audit(life, 4)   # 再轮转：keep=1 清掉含 recover 的最旧段
        check("被清理段记录不再覆盖（保留窗口即判定窗口）",
              HA._already_recovered(life, "topic-x") is False
              and [r["target"] for r in HA.read_audit_rows(life)]
              == ["H2", "H3", "H4"])

        print("\n[C] decision_gate 审计走同一入口同账轮转")
        life = base / "c"
        life.mkdir()
        set_rot(**{ROT.MAX_LINES_ENV: "2", ROT.KEEP_SEGMENTS_ENV: "2"})
        gate = DG.create_gate("问题", options=["a", "b"], topic="t1",
                              unit_id="u1", life=life, now=T0)
        gid = gate["gate"]["gate_id"]
        out = DG.resolve_gate(gid, "a", life=life, now=T0)
        DG.create_gate("问题2", options=["a", "b"], topic="t1",
                       unit_id="u2", life=life, now=T0)  # 第 3 行触发轮转
        rows = HA.read_audit_rows(life)
        check("gate 创建/裁决审计进同一账本且触发轮转",
              out.get("ok") is True and len(archives(life)) >= 1
              and any(r["action"] == "gate_create" for r in rows)
              and any(r["action"] == "gate_resolve" for r in rows),
              f"{[(r['action'], r['result']) for r in rows]}")

        print("\n[D] 开关 off / 配置写错 / 符号链接：不轮转不丢行")
        life = base / "d"
        life.mkdir()
        set_rot(**{ROT.MAX_LINES_ENV: "2", ROT.ROTATION_ENV: "off"})
        check("开关 off 只追加不轮转",
              all(audit(life, i) for i in range(5))
              and archives(life) == []
              and len(HA.read_audit_rows(life)) == 5)
        life = base / "d2"
        life.mkdir()
        set_rot(**{ROT.MAX_LINES_ENV: "abc"})
        check("配置写错不挡审计落账",
              all(audit(life, i) for i in range(4))
              and archives(life) == []
              and len(HA.read_audit_rows(life)) == 4)
        life = base / "d3"
        life.mkdir()
        real = base / "real-audit.jsonl"
        try:
            (life / HA.AUDIT_FILE).symlink_to(real)
        except OSError:
            print("  – 无建链权限，跳过符号链接不轮转判定")
        else:
            set_rot(**{ROT.MAX_LINES_ENV: "2",
                       ROT.KEEP_SEGMENTS_ENV: "1"})
            check("现役段是符号链接不轮转、新行照常落账",
                  all(audit(life, i) for i in range(4))
                  and archives(life) == []
                  and len(HA.read_audit_rows(life)) == 4
                  and (life / HA.AUDIT_FILE).is_symlink())

        print("\n[E] fsync 耐久口径 / append 失败报失败 / 坏行跳过")
        life = base / "e"
        life.mkdir()
        set_rot(**{ROT.MAX_LINES_ENV: "100"})
        calls: list[int] = []
        real_fsync = os.fsync
        os.fsync = lambda fd: calls.append(fd)  # noqa: E731
        try:
            ok = audit(life, 0)
        finally:
            os.fsync = real_fsync
        check("审计 append 写后 fsync（沿用接入前耐久口径）",
              ok is True and len(calls) == 1, f"fsync calls={calls}")
        not_a_dir = base / "not-a-dir"
        not_a_dir.write_text("占位", encoding="utf-8")
        check("append 失败返回 False 不抛",
              HA.append_audit_row(not_a_dir, {"who": "human"}) is False)
        out = HA.resolve("H9-000000", life=not_a_dir, now=T0)
        check("审计写不进去动作报失败（不算闭环）",
              out.get("ok") is False
              and "审计账本" in str(out.get("why") or ""), f"{out}")
        life = base / "e2"
        life.mkdir()
        set_rot(**{ROT.MAX_LINES_ENV: "2", ROT.KEEP_SEGMENTS_ENV: "2"})
        audit(life, 0)
        with open(life / HA.AUDIT_FILE, "a", encoding="utf-8") as f:
            f.write("这不是 JSON\n")
            f.write(json.dumps(["非 dict 行"]) + "\n")
        audit(life, 1)
        audit(life, 2)   # 轮转后坏行在归档段
        rows = HA.read_audit_rows(life)
        check("跨段坏行/非 dict 行跳过、好行不丢",
              [r["target"] for r in rows] == ["H0", "H1", "H2"],
              f"{rows}")
        check("账本不存在读面空表（不冒充有记录）",
              HA.read_audit_rows(base / "nope") == [])
finally:
    for k, v in _ORIG.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v

print(f"\n{_ok} 通过 / {len(_bad)} 失败")
if _bad:
    print("失败：" + "、".join(_bad))
    raise SystemExit(1)
print("全部通过")
