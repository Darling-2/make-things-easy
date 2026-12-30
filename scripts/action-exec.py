#!/usr/bin/env python3
"""action-exec.py — 系统级动作的受限执行器

为什么要单独一个执行器
----------------------
让模型直接跑 `sudo` 是危险的；但"一律不许"又会让系统永远只能改自己仓库里的代码。
折中办法是把"能做什么"写死成一张白名单表，模型只能从表里挑，不能自由发挥。

四件套 + 断言
--------------
1. **命令白名单**（config/actions.json）：token 级匹配，`{slot}` 的值必须在枚举里
2. **检查点**：执行前由调用方（life.py）建好，失败可整体回滚
3. **验证命令**：执行后必须跑，全过才算成功
4. **回滚命令**：验证失败时执行
5. **数值断言**（`asserts`，2026-11-01 新增）：读一条白名单命令的 JSON 输出，
   按路径取字段比数值。**为什么需要**：`verify_commands` 只能表达"退出码 0"，
   而 `docker inspect` 无论内存上限是多少都返回 0——"内存应等于 512MiB"
   这种验收项以前根本没法验，只能靠模型自己说做到了。

安全边界
--------
- 用 shlex.split 解析后直接 exec，**不过 shell**，所以没有管道/重定向/通配符
- 原始字符串里出现 shell 元字符直接拒绝（防止绕过 token 匹配）
- sudo 一律加 `-n`，没有免密就立刻失败，不会卡在密码提示
- 每条命令有超时
- 计划文件里**四条**命令列表（执行/验证/回滚/断言）全部要过白名单
- 断言命令只能是**只读**动作（白名单里 risk=readonly 的那些），它不改变状态

用法
----
    action-exec.py plan.json --dry-run    只校验，不执行
    action-exec.py plan.json              执行 + 验证 + 断言 + 必要时回滚

plan.json 形如：
    {"commands": ["/usr/local/bin/priv-exec docker-update-memory omniroute 536870912"],
     "verify_commands": ["/usr/local/bin/priv-exec docker-inspect omniroute"],
     "rollback_commands": ["/usr/local/bin/priv-exec docker-update-memory omniroute 1073741824"],
     "asserts": [{"cmd": "/usr/local/bin/priv-exec docker-inspect omniroute",
                  "path": "[0].HostConfig.Memory", "op": "==", "value": 536870912}]}

    有 `asserts` 时 `verify_commands` 可以为空——断言本身就是更硬的验证。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.ports import exec as PEXEC  # 唯一执行实现

STACK = Path(os.environ.get("AGENT_STACK_ROOT") or Path(__file__).resolve().parent.parent)
RULES = STACK / "config" / "actions.json"

# 出现这些字符就拒绝：它们的语义依赖 shell，token 匹配挡不住
SHELL_META = re.compile(r"[;|&$`><\n\r\t\\]")


def _loads(text: str, default=None):
    """把一段文本当 JSON 读；失败返回 default。

    收口点：`load_rules()` / 计划文件 / 断言输出三处都走它。
    每处各写一遍 `json.loads` 会让 `tests/test-layering.py` 的
    "直接 JSON 读写"处数上升，而那个上限是**只降不升**的。
    """
    try:
        return json.loads(text or "")
    except Exception:  # noqa: BLE001
        return default


def load_rules() -> dict:
    try:
        return (_loads(RULES.read_text(encoding="utf-8"), {}) or {}).get("actions") or {}
    except Exception:  # noqa: BLE001  # noqa: swallow（动作规则文件读坏返回空规则集，未声明动作一律不执行）
        return {}


def _match_tokens(argv: list[str], pat: list[str], binds: dict[str, str]) -> bool:
    """逐 token 匹配；占位符（整 token 或内嵌）提取进 binds。"""
    for tok, want in zip(argv, pat):
        if "{" in want and "}" in want:
            # 支持整 token 占位（{unit}）和内嵌占位（--vacuum-size={size}）
            rx = "^" + re.sub(r"\{[a-z_]+\}", "(.+?)", re.escape(want)
                              .replace(r"\{", "{").replace(r"\}", "}")) + "$"
            m = re.match(rx, tok)
            if not m:
                return False
            names = re.findall(r"\{([a-z_]+)\}", want)
            for n, v in zip(names, m.groups()):
                binds[n] = v
        elif tok != want:
            return False
    return True


def _slot_values_ok(binds: dict[str, str], slots: dict, slots_re: dict) -> bool:
    """枚举槽位与正则槽位校验；任一项不通过即 False。

    正则槽位给"数量开放、形状固定"的参数用。为什么需要：apt 包名有几十万
    个，枚举写不下；而"任意字符串"等于没有校验（`foo;rm -rf /` 也是字符串）。
    用户要求"自主 apt 安装"，那就得有一种既不枚举、又不放开的写法——正则正好。
    校验分两层：这里只保证"是个合法的 Debian 包名形状"，真正拦"装了会搞坏
    机器"的包是 priv-exec 里的 denylist（它才是唯一执行入口，形状校验过不了
    这一层就够不着 apt）。
    """
    for name, allowed in slots.items():
        if binds.get(name) not in allowed:
            return False
    for name, pat_re in slots_re.items():
        v = binds.get(name)
        try:
            if v is None or not re.fullmatch(pat_re, v):
                return False
        except re.error:            # 白名单里的正则写坏了：一律拒绝
            return False
    return True


def _has_undeclared_bind(pat: list[str], slots: dict, slots_re: dict,
                         binds: dict[str, str]) -> bool:
    # 没有声明 slots / slots_re 的占位符 = 不允许
    declared = set(slots) | set(slots_re) | {
        w[1:-1] for w in pat if w.startswith("{")}
    return any(b not in slots and b not in slots_re
               for b in binds if b in declared)


def match_rule(argv: list[str], rules: dict) -> tuple[str, dict, dict]:
    """返回 (rule_id, rule, binds)；不匹配返回 ("", {}, {})。"""
    for rid, r in rules.items():
        pat = r.get("cmd") or []
        if not pat:
            continue
        if len(argv) != len(pat):
            continue
        binds: dict[str, str] = {}
        if not _match_tokens(argv, pat, binds):
            continue
        slots = r.get("slots") or {}
        slots_re = r.get("slots_re") or {}
        if not _slot_values_ok(binds, slots, slots_re):
            continue
        if _has_undeclared_bind(pat, slots, slots_re, binds):
            continue
        return rid, r, binds
    return "", {}, {}


def validate(cmd: str, rules: dict) -> tuple[bool, str, dict, list[str]]:
    """校验一条命令。返回 (ok, reason, rule, argv)。"""
    if not cmd or not cmd.strip():
        return False, "空命令", {}, []
    if SHELL_META.search(cmd):
        return False, f"含 shell 元字符，拒绝：{cmd[:60]}", {}, []
    try:
        argv = shlex.split(cmd)
    except ValueError as exc:
        return False, f"命令解析失败：{exc}", {}, []
    rid, rule, _binds = match_rule(argv, rules)
    if not rid:
        return False, f"不在白名单：{' '.join(argv[:4])}", {}, argv
    return True, rid, rule, argv


def _walk(obj, path: str):
    """按 `[0].HostConfig.Memory` 这种路径取值。返回 (找到?, 值)。

    为什么需要它：`docker inspect` 的输出是 JSON 数组，而"内存上限改成 512MiB"
    这种验收项**只能**靠读那个字段来判。没有这一步，`verify_commands` 就只能
    看退出码——`docker inspect` 无论内存是多少都返回 0，等于没验。
    """
    cur = obj
    for tok in [t for t in (path or "").split(".") if t]:
        m = re.match(r"^\[(\d+)\]$", tok)
        if m:
            i = int(m.group(1))
            if not isinstance(cur, list) or i >= len(cur):
                return False, None
            cur = cur[i]
            continue
        if not isinstance(cur, dict) or tok not in cur:
            return False, None
        cur = cur[tok]
    return True, cur


def _check(actual, op: str, want) -> bool:
    """断言比较。数值优先按数字比（`"536870912"` 和 `536870912` 算相等）。"""
    try:
        if op in ("==", "!=", ">", ">=", "<", "<="):
            a, b = float(actual), float(want)
            return {"==": a == b, "!=": a != b, ">": a > b,
                    ">=": a >= b, "<": a < b, "<=": a <= b}[op]
        if op == "contains":
            return str(want) in str(actual)
    except (TypeError, ValueError):
        return False
    return False


def _run(argv: list[str], rule: dict, keep_raw: bool = False) -> dict:
    cmd = (["sudo", "-n"] if rule.get("sudo") else []) + argv
    try:
        r = PEXEC.run(cmd, capture_output=True, text=True,
                           timeout=int(rule.get("timeout") or 120), shell=False)
        d = {"cmd": " ".join(cmd), "rc": r.returncode,
             # stdout 单独留一份：断言要把它当 JSON 读，而 out 里混了 stderr
             "stdout": (r.stdout or "").strip()[:600],
             "out": ((r.stdout or "") + (r.stderr or "")).strip()[:600]}
        if keep_raw:
            # 断言要**完整**的 stdout。实测踩过：`docker inspect` 的输出 5KB+，
            # 截到 4000 字符后 JSON 解析失败，断言永远返回"实际 None"——
            # 表面上每次都"没通过"，看起来像断言写错了，实际是这里截断了。
            d["_raw"] = (r.stdout or "")[:200000]
        return d
    except subprocess.TimeoutExpired:
        return {"cmd": " ".join(cmd), "rc": 124, "out": "超时"}
    except Exception as exc:  # noqa: BLE001
        return {"cmd": " ".join(cmd), "rc": 1, "out": f"{type(exc).__name__}: {exc}"}


def _validate_groups(rules: dict, groups) -> tuple[list[dict], list[dict]]:
    """四条命令列表一起过白名单；返回 (validated, bad)。"""
    validated, bad = [], []
    for group, items in groups:
        for c in items:
            ok, info, rule, argv = validate(c, rules)
            if ok:
                validated.append({"group": group, "cmd": c, "rule": info,
                                  "timeout": rule.get("timeout")})
            else:
                bad.append({"group": group, "cmd": c, "reason": info})
    return validated, bad


def _run_rollback(rollbacks: list[str], rules: dict) -> list[dict]:
    rb = []
    for rc_cmd in rollbacks:
        _o, _r2, rule2, argv2 = validate(rc_cmd, rules)
        s = _run(argv2, rule2)
        s["phase"] = "rollback"
        rb.append(s)
    return rb


def _rollback_ok(rb: list[dict]) -> bool:
    # rolled_back 必须反映**回滚是否成功**，不是"有没有回滚命令"。
    # 原来写 bool(rb)：回滚命令 rc=1/超时也返回 true，调用方
    # （life.py）就以为系统已回到安全状态，实际停在改了一半的配置上。
    # 这是自主执行路径，没有人会去复核，所以这里必须说真话。
    return bool(rb) and all(x.get("rc") == 0 for x in rb)


def _run_commands(cmds: list[str], rules: dict) -> tuple[list[dict], dict | None]:
    steps = []
    for c in cmds:
        _ok, _rid, rule, argv = validate(c, rules)
        step = _run(argv, rule)
        step["phase"] = "do"
        steps.append(step)
        if step["rc"] != 0:
            return steps, step
    return steps, None


def _run_verify(verifies: list[str], rules: dict) -> tuple[list[dict], str]:
    vsteps = []
    failed = ""
    for c in verifies:
        _ok, _rid, rule, argv = validate(c, rules)
        s = _run(argv, rule)
        s["phase"] = "verify"
        vsteps.append(s)
        if s["rc"] != 0:
            failed = s["cmd"]
            break
    return vsteps, failed


def _run_asserts(asserts: list[dict], rules: dict,
                 failed: str) -> tuple[list[dict], str]:
    # ── 数值断言 ──────────────────────────────────────────────
    # 在 verify 之后跑：先确认"命令确实执行成功"，再确认"结果真的是想要的数值"。
    # 断言命令本身也要过白名单（上面已校验），所以它只能是只读动作，改不了状态。
    asteps = []
    for a in asserts:
        if failed:
            break
        c = str(a.get("cmd") or "")
        _ok, _rid, rule, argv = validate(c, rules)
        s = _run(argv, rule, keep_raw=True)
        s["phase"] = "assert"
        s["path"] = str(a.get("path") or "")
        s["op"] = str(a.get("op") or "==")
        s["want"] = a.get("value")
        found, got = _walk(_loads(s.pop("_raw", ""), None), s["path"])
        s["got"] = got
        s["passed"] = bool(s["rc"] == 0 and found
                           and _check(got, s["op"], s["want"]))
        asteps.append(s)
        if not s["passed"]:
            failed = (f"断言未通过：{s['path'] or '（整体）'} {s['op']} {s['want']}"
                      f"（实际 {got!r}，rc={s['rc']}）")
            break
    return asteps, failed


def _fail(reason: str, **extra) -> int:
    print(json.dumps({"ok": False, "reason": reason, **extra},
                     ensure_ascii=False))
    return 1


def _plan_lists(plan: dict):
    cmds = [str(x) for x in (plan.get("commands") or [])]
    verifies = [str(x) for x in (plan.get("verify_commands") or [])]
    rollbacks = [str(x) for x in (plan.get("rollback_commands") or [])]
    asserts = [a for a in (plan.get("asserts") or []) if isinstance(a, dict)]
    return cmds, verifies, rollbacks, asserts


def _rollback_payload(rb: list[dict]) -> dict:
    return {"rollback": rb, "rolled_back": _rollback_ok(rb),
            "rollback_failed": [x.get("cmd") for x in rb
                                if x.get("rc") != 0]}


def main() -> int:
    ap = argparse.ArgumentParser(description="受限系统动作执行器")
    ap.add_argument("plan")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    try:
        plan = _loads(Path(args.plan).read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（计划文件读不出记None，紧接着按非JSON对象报错退出）
        plan = None
    if not isinstance(plan, dict):
        return _fail("计划文件读不出来或不是 JSON 对象")
    cmds, verifies, rollbacks, asserts = _plan_lists(plan)
    if not cmds:
        return _fail("没有要执行的命令")
    if not verifies and not asserts:
        # 既没有验证命令、也没有数值断言 = 无法判断是否成功，按"未验证"拒绝。
        # 断言本身就是一种验证（而且更硬），所以它可以顶替 verify_commands。
        return _fail("缺少验证命令（无法判断是否生效）")

    rules = load_rules()
    # 四条列表都要过白名单——包括回滚和断言，否则它们可能被用来做别的事
    validated, bad = _validate_groups(rules, (
        ("commands", cmds), ("verify", verifies), ("rollback", rollbacks),
        ("assert", [str(a.get("cmd") or "") for a in asserts])))
    if bad:
        return _fail(bad[0]["reason"], rejected=bad, validated=validated)
    if args.dry_run:
        print(json.dumps({"ok": True, "dry_run": True, "validated": validated},
                         ensure_ascii=False))
        return 0

    steps, failed_step = _run_commands(cmds, rules)
    if failed_step is not None:
        # 执行阶段失败：直接回滚，不跑验证
        rb = _run_rollback(rollbacks, rules)
        return _fail(f"执行失败：{failed_step['cmd']} rc={failed_step['rc']}",
                     steps=steps, **_rollback_payload(rb))
    vsteps, failed = _run_verify(verifies, rules)
    asteps, failed = _run_asserts(asserts, rules, failed)
    if failed:
        rb = _run_rollback(rollbacks, rules)
        return _fail(f"验证未通过：{failed}", steps=steps, verify=vsteps,
                     asserts=asteps, **_rollback_payload(rb))
    print(json.dumps({"ok": True, "steps": steps, "verify": vsteps,
                      "asserts": asteps}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
