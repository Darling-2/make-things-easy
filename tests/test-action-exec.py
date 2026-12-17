#!/usr/bin/env python3
"""action-exec 的数值断言（asserts）：纯函数 + 计划校验，不执行任何系统命令。

为什么单独一个文件：`asserts` 是 2026-11-01 新增的能力，它存在的理由是
**`verify_commands` 只能表达"退出码 0"**——`docker inspect` 无论内存上限是
多少都返回 0，于是"内存应等于 512MiB"这类验收项以前根本没法验，
只能靠模型自己说做到了。

覆盖：
  [1] _walk：点号 + [序号] 取 JSON 字段
  [2] _check：数值/字符串比较，类型不匹配时返回 False 而不是抛异常
  [3] 计划校验：asserts 的 cmd 也必须过白名单
  [4] asserts 可以顶替 verify_commands（否则"缺少验证命令"会把它挡掉）
  [5] 不在白名单的断言命令被拒绝

**不执行真命令**：所以没有 sudo、不依赖 docker 是否可用、可以离线跑。
执行阶段的正确性由 `_check`/`_walk` 的单元覆盖 + 一次人工实跑验证。
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
AE = STACK / "scripts" / "action-exec.py"

P = F = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global P, F
    if cond:
        P += 1
        print(f"  ✓ {name}")
    else:
        F += 1
        FAILED.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


spec = importlib.util.spec_from_file_location("action_exec", AE)
ae = importlib.util.module_from_spec(spec)
sys.path.insert(0, str(STACK / "src"))
sys.path.insert(0, str(STACK / "scripts"))
spec.loader.exec_module(ae)

DOC = [{"Id": "abc", "HostConfig": {"Memory": 536870912},
        "State": {"Running": True}}]

print("\n[1] _walk：点号 + [序号]")
check("取 [0].HostConfig.Memory",
      ae._walk(DOC, "[0].HostConfig.Memory") == (True, 536870912),
      str(ae._walk(DOC, "[0].HostConfig.Memory")))
check("取 [0].State.Running",
      ae._walk(DOC, "[0].State.Running") == (True, True))
check("空路径返回整体",
      ae._walk(DOC, "")[0] and isinstance(ae._walk(DOC, "")[1], list))
check("字段不存在返回 (False, None)",
      ae._walk(DOC, "[0].HostConfig.Nope") == (False, None))
check("下标越界返回 (False, None)",
      ae._walk(DOC, "[9].Id") == (False, None))
check("对非 dict 取字段返回 (False, None)",
      ae._walk(DOC, "[0].Id.Sub") == (False, None))
check("stdout 不是 JSON 时不炸",
      ae._walk(ae._loads("not json", None), "[0].Id") == (False, None))
# 回归：实测踩过——`docker inspect` 输出 5KB+，stdout 被截到 4000 字符后
# JSON 解析失败，断言永远返回"实际 None"，看起来像断言写错了。
_BIG = [{"HostConfig": {"Memory": 536870912}, "Pad": "x" * 20000}]
check("10KB JSON 也能取到字段（不被截断影响）",
      ae._walk(ae._loads(json.dumps(_BIG), None), "[0].HostConfig.Memory")
      == (True, 536870912))
_SRC = AE.read_text(encoding="utf-8")
check("断言用的是完整 stdout（keep_raw=True），不是截断后的 stdout",
      "keep_raw=True" in _SRC and 's.pop("_raw"' in _SRC)

print("\n[2] _check：比较语义")
check("字符串与数字按数值比（536870912 == \"536870912\"）",
      ae._check("536870912", "==", 536870912))
check(">= 成立", ae._check(600, ">=", 536))
check(">= 不成立", not ae._check(500, ">=", 536))
check("!= 成立", ae._check(1, "!=", 2))
check("contains 成立", ae._check("hello world", "contains", "world"))
check("类型不匹配返回 False 而不是抛异常",
      ae._check(None, ">", 1) is False)
check("未知操作符返回 False", ae._check(1, "~~", 1) is False)

print("\n[3] 计划校验：断言命令必须过白名单")
tmp = Path(tempfile.mkdtemp(prefix="ae-test-"))


def run_plan(plan: dict) -> tuple[int, dict]:
    p = tmp / "plan.json"
    p.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    r = subprocess.run([sys.executable, str(AE), str(p), "--dry-run"],
                       capture_output=True, text=True, timeout=60)
    try:
        return r.returncode, json.loads(r.stdout or "{}")
    except Exception:
        return r.returncode, {"_raw": (r.stdout or "") + (r.stderr or "")}


rc, d = run_plan({"commands": ["systemctl --user is-active agent-dashboard"],
                  "verify_commands": [],
                  "asserts": [{"cmd": "sudo bash -c id",
                               "path": "", "op": "==", "value": 1}]})
check("不在白名单的断言命令被拒绝", rc != 0 and not d.get("ok"), str(d)[:160])
check("拒绝原因指向白名单", "白名单" in str(d.get("reason")), str(d.get("reason"))[:80])

rc, d = run_plan({"commands": ["systemctl --user is-active agent-dashboard"],
                  "verify_commands": [],
                  "asserts": [{"cmd": "systemctl --user is-enabled agent-dashboard",
                               "path": "", "op": "contains", "value": "enabled"}]})
check("asserts 可以顶替 verify_commands（不再报「缺少验证命令」）",
      d.get("ok") is True, str(d)[:200])
check("dry-run 把断言命令也列进 validated",
      any(v.get("group") == "assert" for v in d.get("validated") or []),
      str(d.get("validated"))[:200])

rc, d = run_plan({"commands": ["systemctl --user is-active agent-dashboard"],
                  "verify_commands": [], "asserts": []})
check("既没有 verify 也没有 asserts 时仍然拒绝",
      rc != 0 and "缺少验证命令" in str(d.get("reason")), str(d)[:160])

import shutil  # noqa: E402

shutil.rmtree(tmp, ignore_errors=True)

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
