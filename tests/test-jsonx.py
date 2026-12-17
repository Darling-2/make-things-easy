#!/usr/bin/env python3
"""`agent_stack.core.jsonx` 的单元测试（纯逻辑，不联网、不调模型）。

为什么这些用例值得写：这个函数是**所有**模型 JSON 解析的唯一入口——
好奇的种子、假设的判定、命令压缩、项目复盘都经过它。它返回 `{}` 时，
上层看到的是"模型没给 JSON"，而不是"解析器坏了"。两者在日志里长得
一模一样，所以只能靠这里把边界钉死。
"""
from __future__ import annotations

import sys
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent  # 本测试所在的仓库根（worktree 也适用）
sys.path.insert(0, str(STACK / "src"))

from agent_stack.core.jsonx import extract_json, find_json_object  # noqa: E402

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


print("\n[B1] 基本解析")
check("裸 JSON", extract_json('{"a": 1}') == {"a": 1})
check("带空白", extract_json('  \n {"a": 1}  \n') == {"a": 1})
check("前后有解释文字",
      extract_json('好的，这是结果：\n{"verdict": "confirm"}\n希望有帮助')
      == {"verdict": "confirm"})
check("```json 围栏",
      extract_json('```json\n{"a": 1}\n```') == {"a": 1})
check("``` 围栏（无 json 标记）",
      extract_json('```\n{"a": 1}\n```') == {"a": 1})

print("\n[B2] 嵌套与截断")
check("嵌套对象不被截断",
      extract_json('{"a": {"b": {"c": 1}}}') == {"a": {"b": {"c": 1}}})
check("嵌套后跟垃圾文本",
      extract_json('{"a": {"b": 1}} 后面还有话') == {"a": {"b": 1}})
check("两个对象只取第一个",
      extract_json('{"a": 1} {"b": 2}') == {"a": 1})
check("数组值保持原样",
      extract_json('{"ids": [1, 2, 3]}') == {"ids": [1, 2, 3]})

print("\n[B3] 字符串里的花括号（原实现会在这里截错）")
# 这是这次重构真正修掉的行为：旧实现只数括号，不看字符串。
# 系统里最常见的场景就是 shell 命令里带 ${VAR} 或 awk '{print $1}'。
check("字符串里含 }",
      extract_json('{"cmd": "echo ${HOME}"}') == {"cmd": "echo ${HOME}"})
check("字符串里含 { 和 }",
      extract_json('{"cmd": "awk \'{print $1}\'"}') == {"cmd": "awk '{print $1}'"})
check("字符串里含转义引号",
      extract_json(r'{"cmd": "echo \"a}b\""}') == {"cmd": 'echo "a}b"'})
check("字符串里的花括号不影响配平",
      find_json_object('{"a": "}"}') == '{"a": "}"}')

print("\n[B4] 坏输入一律返回空字典（不抛异常）")
for name, raw in [
    ("空串", ""),
    ("None", None),
    ("纯文本", "没有花括号"),
    ("只有左括号", '{"a": 1'),
    ("非法 JSON", '{a: 1}'),
    ("单引号 JSON", "{'a': 1}"),
    ("顶层是数组", '[1, 2, 3]'),
    ("括号里是乱码", '{"a": }'),
]:
    try:
        got = extract_json(raw)
        check(f"{name} → {{}}", got == {}, repr(got))
    except Exception as exc:  # noqa: BLE001
        check(f"{name} 不抛异常", False, f"{type(exc).__name__}: {exc}")

print("\n[B5] 与 life 的旧接口保持一致")
# life.extract_json 现在是同一对象的再导出。老调用点（含测试）
# 必须继续可用，否则这次重构就是"改完还得改一圈调用方"。
try:
    sys.path.insert(0, str(STACK / "scripts"))
    import life  # noqa: E402
    same = getattr(life, "extract_json", None) is extract_json
    check("life.extract_json 就是 core 里的同一个对象", same,
          f"life 上是 {getattr(life, 'extract_json', None)}")
except Exception as exc:  # noqa: BLE001
    check("life 可导入", False, f"{type(exc).__name__}: {exc}")

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
