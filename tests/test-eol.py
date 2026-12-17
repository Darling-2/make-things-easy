#!/usr/bin/env python3
"""行尾闸门：仓库里的文本文件必须是 LF。

`.gitattributes` 写着 `eol=lf`，但它只在 **git 写出文件**时转换。日常部署
走 tar/scp、新文件由编辑器直接写，两条路都不经过 git——于是声明归声明，
2026-11-04 实测设备上有 6 个文件是 CRLF。CRLF 的后果不是"不好看"：
shebang 里的 `\r` 让整个 CLI 变成 `env: $'bash\r': No such file or directory`，
而错误信息一个字都不提换行符。

`tools/normalize-eol.py --check` 早就存在，但没有任何地方调用它——一个没人
执行的检查器等于没有检查器。这里把它接进测试，并且**先证明它真的能抓到
CRLF**（负向用例）：只跑"当前全绿"这一条，永远无法区分"文件干净"和
"扫描没匹配到任何文件"。
"""
from __future__ import annotations

import importlib.util
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location(
    "normalize_eol", str(ROOT / "tools" / "normalize-eol.py"))
NE = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["normalize_eol"] = NE
_spec.loader.exec_module(NE)

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  {'✓' if cond else '✗'} {name}" + (f"  [{detail}]" if detail else ""))
    if not cond:
        FAILS.append(name)


def main() -> int:
    print("[1] 判定本身有效（负向用例）")
    with tempfile.TemporaryDirectory(prefix="eol-gate-") as td:
        t = Path(td)
        (t / "dirty.py").write_bytes(b"a = 1\r\nb = 2\r\n")
        check("CRLF 的 .py 会被认出来", NE.crlf_files(t) == ["dirty.py"],
              str(NE.crlf_files(t)))
        (t / "dirty.py").write_bytes(b"a = 1\nb = 2\n")
        check("修成 LF 之后不再报", NE.crlf_files(t) == [], str(NE.crlf_files(t)))
        (t / "dirty.sh").write_bytes(b"echo hi\r\n")
        (t / "notes.md").write_bytes(b"# t\r\n")
        check("sh 与 md 也在扫描范围内",
              sorted(NE.crlf_files(t)) == ["dirty.sh", "notes.md"],
              str(sorted(NE.crlf_files(t))))
        (t / "model-catalog.json.bak").write_bytes(b"{}\r\n")
        (t / "stack.env").write_bytes(b"A=1\r\n")
        check("备份与 .env 不参与（不在 SUFFIXES 里，避免误改线上文件）",
              sorted(NE.crlf_files(t)) == ["dirty.sh", "notes.md"],
              str(sorted(NE.crlf_files(t))))
        skip = sorted(NE.SKIP_DIRS)[0]
        (t / skip).mkdir(parents=True, exist_ok=True)
        (t / skip / "c.py").write_bytes(b"x\r\n")
        check(f"{skip}/ 目录仍然跳过",
              sorted(NE.crlf_files(t)) == ["dirty.sh", "notes.md"],
              str(sorted(NE.crlf_files(t))))
        b = t / "bin"
        b.mkdir(parents=True, exist_ok=True)
        (b / "agent-stack").write_bytes(b"#!/usr/bin/env bash\r\n")
        check("无后缀的 bin/agent-stack 也被盯着（shebang 正是它坏的地方）",
              "bin/agent-stack" in sorted(NE.crlf_files(t)),
              str(sorted(NE.crlf_files(t))))

    print("\n[2] 真仓库：一个 CRLF 都不许有")
    scanned = len(NE.targets())
    check("扫描范围非空（空清单会让上面的绿灯变成假的）", scanned > 200,
          f"{scanned} 个文件")
    bad = NE.crlf_files()
    check("全仓库 LF", not bad, "、".join(bad[:8]) + ("…" if len(bad) > 8 else ""))

    print("\n[3] 声明与执行同一件事")
    ga = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    check(".gitattributes 仍然声明 eol=lf", "eol=lf" in ga)
    check("工具与闸门用同一份判定（没有第二套实现）",
          hasattr(NE, "crlf_files") and hasattr(NE, "targets"))

    print(f"\n行尾闸门：{'全部通过' if not FAILS else str(len(FAILS)) + ' 项失败'}")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
