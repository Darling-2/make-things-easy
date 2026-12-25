#!/usr/bin/env python3
"""账本轮转策略测试（第三十七批，trigger + a2a push 共用）。

钉住的语义：写前按行数/字节阈值归档现役段、保留最近 N 段
（唯一命名不覆盖、超保留删最旧）；轮转/配置失败不丢新行
（新行写回现役段、rotation_error/config_error 明说，append
本身失败仍抛 OSError）；开关 off 回到只追加；读面跨保留段
拼行（total_lines 只覆盖保留段、段数明说，现役段缺失但有
归档段 exists 照常 True）；push 判重跨段（归档后重放仍
duplicate，被清理段事件重放重新落账=保留窗口即判重窗口）；
控制台 push 投影带段数字段。全程临时目录。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_views as SV                     # noqa: E402
from agent_stack.gateways.external import a2a_push as PUSH         # noqa: E402
from agent_stack.gateways.external import ledger_rotation as ROT   # noqa: E402
from agent_stack.gateways.external import trigger_ledger as TL     # noqa: E402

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


TMP = Path(tempfile.mkdtemp(prefix="stack-ledger-rotation-"))
os.environ["AGENT_STACK_HOME"] = str(TMP / "home")
for _e in (ROT.ROTATION_ENV, ROT.MAX_LINES_ENV, ROT.MAX_BYTES_ENV,
           ROT.KEEP_SEGMENTS_ENV):
    os.environ.pop(_e, None)


def env(**kw) -> dict:
    base = {ROT.MAX_LINES_ENV: "3", ROT.MAX_BYTES_ENV: "0",
            ROT.KEEP_SEGMENTS_ENV: "2"}
    base.update(kw)
    return base


def trig(path: Path, n: int, e: dict | None = None) -> dict:
    return TL.record_dispatch(
        trigger="src", kind="webhook", outcome="accepted",
        reason_code="created", request_id=f"evt-{n}",
        path=path, env=e if e is not None else env())


print("[A] 配置解析：默认/关闭/写错不挡落账")
cfg = ROT.rotation_config({})
check("默认开 10000 行/8MiB/留 3 段",
      cfg == {"enabled": True, "max_lines": 10000,
              "max_bytes": 8 * 1024 * 1024, "keep_segments": 3,
              "error": ""}, f"{cfg}")
check("off 关闭、on 显式开",
      ROT.rotation_config({ROT.ROTATION_ENV: "off"})["enabled"]
      is False
      and ROT.rotation_config({ROT.ROTATION_ENV: "on"})["enabled"]
      is True)
bad_cfg = ROT.rotation_config({ROT.MAX_LINES_ENV: "abc",
                               ROT.KEEP_SEGMENTS_ENV: "-1",
                               ROT.ROTATION_ENV: "maybe"})
check("配置写错 error 明说且本轮不轮转",
      bad_cfg["enabled"] is False and "不是整数" in bad_cfg["error"]
      and "负数" in bad_cfg["error"]
      and "不认识" in bad_cfg["error"], f"{bad_cfg}")

print("\n[B] trigger 账本行数轮转 + 保留段清理 + 跨段读")
LEDGER = TMP / "life" / "trigger-dispatch-events.jsonl"
rows = [trig(LEDGER, i) for i in range(3)]
check("未达阈值不轮转",
      all(r["rotation"]["rotated"] is False for r in rows)
      and ROT.archive_segments(LEDGER) == [])
r4 = trig(LEDGER, 3)
check("第 4 行写前轮转：旧 3 行归档、新行进新现役段",
      r4["rotation"]["rotated"] is True
      and len(ROT.archive_segments(LEDGER)) == 1
      and len(LEDGER.read_text(encoding="utf-8").splitlines()) == 1)
summary = TL.ledger_summary(path=LEDGER, env=env())
check("读面跨段：count/total_lines 覆盖归档+现役，段数明说",
      summary["count"] == 4 and summary["total_lines"] == 4
      and summary["segments"] == 2
      and summary["archive_segments"] == 1
      and summary["rotation"]["keep_segments"] == 2
      and [r["request_id"] for r in summary["recent"]]
      == ["evt-0", "evt-1", "evt-2", "evt-3"], f"{summary}")
for i in range(4, 12):
    trig(LEDGER, i)
summary = TL.ledger_summary(path=LEDGER, env=env(), recent=20)
check("保留 2 归档段：最旧段被清理，total_lines 只覆盖保留段",
      summary["archive_segments"] == 2
      and summary["segments"] == 3
      and summary["total_lines"] == 9
      and summary["count"] == 9
      and summary["recent"][0]["request_id"] == "evt-3"
      and summary["recent"][-1]["request_id"] == "evt-11",
      f"{summary['total_lines']} {summary['recent'][:1]}")
check("落账行本身不带 rotation 字段（只进返回值）",
      all("rotation" not in json.loads(ln)
          for ln in ROT.read_ledger_lines(LEDGER)["lines"]))

print("\n[C] 字节阈值 / keep=0 / 关闭 / 两维 0")
BLEDGER = TMP / "bytes.jsonl"
benv = env(**{ROT.MAX_LINES_ENV: "0", ROT.MAX_BYTES_ENV: "200",
              ROT.KEEP_SEGMENTS_ENV: "1"})
for i in range(6):
    trig(BLEDGER, i, benv)
bsum = TL.ledger_summary(path=BLEDGER, env=benv, recent=20)
check("字节阈值触发轮转且保留 1 段",
      bsum["archive_segments"] == 1 and bsum["count"] >= 2
      and bsum["recent"][-1]["request_id"] == "evt-5",
      f"{bsum['count']} {bsum['archive_segments']}")
KLEDGER = TMP / "keep0.jsonl"
kenv = env(**{ROT.KEEP_SEGMENTS_ENV: "0"})
for i in range(4):
    last = trig(KLEDGER, i, kenv)
ksum = TL.ledger_summary(path=KLEDGER, env=kenv)
check("keep=0 旧段直接删、新行不丢",
      last["rotation"]["rotated"] is True
      and last["rotation"]["pruned"] == 1
      and ksum["archive_segments"] == 0 and ksum["count"] == 1
      and ksum["recent"][0]["request_id"] == "evt-3")
OLEDGER = TMP / "off.jsonl"
for i in range(6):
    trig(OLEDGER, i, env(**{ROT.ROTATION_ENV: "off"}))
osum = TL.ledger_summary(path=OLEDGER,
                         env=env(**{ROT.ROTATION_ENV: "off"}))
check("开关 off 只追加不轮转、读面 rotation 明说关闭",
      osum["count"] == 6 and osum["archive_segments"] == 0
      and osum["rotation"]["enabled"] is False)
ZLEDGER = TMP / "zero.jsonl"
zenv = env(**{ROT.MAX_LINES_ENV: "0", ROT.MAX_BYTES_ENV: "0"})
for i in range(5):
    trig(ZLEDGER, i, zenv)
check("两维阈值都 0 永不轮转",
      TL.ledger_summary(path=ZLEDGER, env=zenv)["count"] == 5
      and ROT.archive_segments(ZLEDGER) == [])

print("\n[D] 轮转失败不丢新行 / append 失败仍抛")
FLEDGER = TMP / "fail" / "ledger.jsonl"
for i in range(3):
    trig(FLEDGER, i)
# 归档段占位成目录且同名探测：改名目标唯一命名不会撞，
# 改用只读目录模拟改名失败（root 下权限可能不生效，跳过判定）
FLEDGER.parent.chmod(0o500)
try:
    r = trig(FLEDGER, 3)
    wrote = TL.ledger_summary(path=FLEDGER, env=env())["count"]
finally:
    FLEDGER.parent.chmod(0o700)
if os.name != "posix" or os.geteuid() == 0:
    check("只读目录模拟（root/Windows 权限不生效，改验符号链接不轮转）",
          True)
else:
    check("改名失败新行写回现役段不丢、rotation_error 明说",
          wrote == 4 and r["rotation"]["rotated"] is False
          and "失败" in r["rotation"]["rotation_error"],
          f"{r['rotation']} count={wrote}")
RLEDGER = TMP / "rename-fail.jsonl"
for i in range(3):
    trig(RLEDGER, i)
_real_replace = ROT.os.replace


def _boom_replace(src, dst):
    raise OSError("模拟改名失败")


ROT.os.replace = _boom_replace
try:
    r = trig(RLEDGER, 3)
finally:
    ROT.os.replace = _real_replace
check("改名失败新行写回现役段不丢、rotation_error 明说",
      r["rotation"]["rotated"] is False
      and "归档改名失败" in r["rotation"]["rotation_error"]
      and TL.ledger_summary(path=RLEDGER, env=env())["count"] == 4)
r = trig(RLEDGER, 4)
check("改名恢复后下次写正常轮转（4 行段归档）",
      r["rotation"]["rotated"] is True
      and TL.ledger_summary(path=RLEDGER, env=env())["count"] == 5)
SLEDGER = TMP / "real-ledger.jsonl"
for i in range(3):
    trig(SLEDGER, i)
LINK = TMP / "link-ledger.jsonl"
try:
    LINK.symlink_to(SLEDGER)
except OSError:
    print("  – 无建链权限，跳过符号链接不轮转判定")
else:
    r = trig(LINK, 3)
    check("现役段是符号链接不轮转、新行照常落账",
          r["rotation"]["rotated"] is False
          and "符号链接" in r["rotation"]["rotation_error"]
          and TL.ledger_summary(path=SLEDGER, env=env())["count"] == 4)
CLEDGER = TMP / "badcfg.jsonl"
for i in range(4):
    r = trig(CLEDGER, i, {ROT.MAX_LINES_ENV: "abc"})
check("配置写错不挡落账、config_error 明说、不轮转",
      r["rotation"]["config_error"] != ""
      and TL.ledger_summary(path=CLEDGER)["count"] == 4
      and ROT.archive_segments(CLEDGER) == [])
DIRLEDGER = TMP / "dir-ledger.jsonl"
DIRLEDGER.mkdir(parents=True)
check("append 本身失败仍抛 OSError（既有口径）",
      isinstance(_raises(lambda: trig(DIRLEDGER, 0)), OSError))

print("\n[E] 现役段缺失只有归档段")
MLEDGER = TMP / "missing-active.jsonl"
for i in range(4):
    trig(MLEDGER, i)
MLEDGER.unlink()
msum = TL.ledger_summary(path=MLEDGER, env=env())
check("exists 照常 True、行从归档段读、不冒充从未落账",
      msum["exists"] is True and msum["count"] == 3
      and msum["segments"] == 1
      and msum["archive_segments"] == 1, f"{msum['count']}")

print("\n[F] a2a push 跨段判重/读面/投影")
PUSH_LEDGER = TMP / "life" / "a2a-push-events.jsonl"
os.environ[PUSH.LEDGER_ENV] = str(PUSH_LEDGER)
os.environ[ROT.MAX_LINES_ENV] = "2"
os.environ[ROT.MAX_BYTES_ENV] = "0"
os.environ[ROT.KEEP_SEGMENTS_ENV] = "1"


def push(task: str, state: str = "working") -> dict:
    return PUSH.record_push_event(
        {"kind": "status-update", "taskId": task,
         "contextId": "ctx", "status": {"state": state},
         "final": state == "completed"})


p1 = push("task-1")
push("task-2")
p3 = push("task-3")
check("push 第 3 条写前轮转",
      p3["rotation"]["rotated"] is True
      and len(ROT.archive_segments(PUSH_LEDGER)) == 1)
dup = push("task-1")
check("事件在归档段重放仍判 duplicate 不重复落账",
      dup["duplicate"] is True
      and len(PUSH.read_push_events(limit=100)) == 3)
push("task-4")
push("task-5")  # 再轮转，task-1/2 段超保留被清理
scan = PUSH.scan_push_ledger()
check("push 扫描跨段：total_lines 只覆盖保留段、段数明说",
      scan["total_lines"] == 3 and scan["segments"] == 2
      and scan["archive_segments"] == 1
      and [r["task_id"] for r in scan["rows"]]
      == ["task-3", "task-4", "task-5"], f"{scan['total_lines']}")
again = push("task-1")
check("被清理段事件重放重新落账（保留窗口即判重窗口）",
      again["duplicate"] is False)
view = SV.a2a_push_events(path=PUSH_LEDGER)
check("控制台 push 投影带段数/轮转配置",
      view["segments"] == 2 and view["archive_segments"] == 1
      and view["rotation"]["keep_segments"] == 1
      and view["total_lines"] == 4, f"{view['total_lines']}")
hints = PUSH.poll_exclusion_hints()
check("轮询互斥提示跨段读不砖（无 final 无提示）", hints == [])

print("\n[G] 旧形状兼容：无归档段时字段齐全")
NLEDGER = TMP / "plain.jsonl"
trig(NLEDGER, 0)
nsum = TL.ledger_summary(path=NLEDGER, env=env())
check("单段 segments=1/archive=0/rotation 配置齐全",
      nsum["segments"] == 1 and nsum["archive_segments"] == 0
      and nsum["rotation"]["enabled"] is True
      and nsum["count"] == 1)
check("账本不存在 segments=0 不写 null 冒充未知",
      TL.ledger_summary(path=TMP / "absent.jsonl",
                        env=env())["segments"] == 0)
check("账本关闭 segments/计数 null、rotation 明说配置",
      TL.ledger_summary(env={TL.LEDGER_ENV: "off"})["segments"]
      is None)

shutil.rmtree(TMP, ignore_errors=True)
print(f"\n{_ok} 通过 / {len(_bad)} 失败")
if _bad:
    print("失败：", _bad)
    sys.exit(1)
print("全部通过")
