#!/usr/bin/env python3
"""lint 左移闸的自证：修复指引统一收尾、借口注释拦截与 src 层裸 time.sleep 棘轮。"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

STACK = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(STACK / "scripts"))

import lint as L  # noqa: E402

_OK = 0
_FAILED: list[str] = []
GUIDE = " | 修复指引: "


def check(name: str, cond: bool, detail: str = "") -> None:
    global _OK
    if cond:
        _OK += 1
        print(f"  ✓ {name}")
    else:
        _FAILED.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


def run_check_file(src: str) -> list[dict]:
    with tempfile.TemporaryDirectory() as td:
        f = Path(td) / "x.py"
        f.write_text(src, encoding="utf-8")
        return L.check_file(f)


print("[1] 正向：外部证据链接注释与诚实的吞异常标记都放行")
POSITIVE_LINK = (
    "# https://github.com/org/repo/issues/1\n"
    "def parse(raw):\n"
    "    try:\n"
    "        return int(raw)\n"
    "    except ValueError:  # noqa: swallow（解析失败时安全回退默认值）\n"
    "        return None\n"
)
check("外链注释 + 合法 noqa swallow → check_file 为空",
      run_check_file(POSITIVE_LINK) == [], str(run_check_file(POSITIVE_LINK)))
check("借口词注释带 https 留证链接 → 免检放行",
      run_check_file("# workaround 详情见 https://github.com/org/repo/issues/1\n"
                     "value = 1\n") == [])

print("\n[2] 负向：借口注释 / 裸 sleep / 裸吞异常都必须拦下，且 msg 带修复指引")
got = run_check_file("# workaround: skip check\nvalue = 1\n")
check("烂补丁借口注释 → patch_excuse 且带指引",
      [p["kind"] for p in got] == ["patch_excuse"]
      and all(GUIDE in p["msg"] for p in got), str(got))

got = run_check_file("def grab(d):\n"
                     "    try:\n"
                     "        return d['k']\n"
                     "    except Exception:\n"
                     "        pass\n")
check("宽异常裸吞 → swallowed 且带指引",
      [p["kind"] for p in got] == ["swallowed"]
      and all(GUIDE in p["msg"] for p in got), str(got))

MULTI = ("# kludge: revisit later\n"
         "def grab(d):\n"
         "    try:\n"
         "        return missing_thing(d)\n"
         "    except Exception:\n"
         "        pass\n")
got = run_check_file(MULTI)
check("混合违规每一条 msg 都带「 | 修复指引: 」",
      {p["kind"] for p in got} == {"patch_excuse", "undefined", "swallowed"}
      and all(GUIDE in p["msg"] for p in got), str(got))

print("\n[3] 裸 time.sleep：仅 src/agent_stack 管辖，白名单外零容忍")
SLEEP_SRC = "import time\n\n\ndef wait(seconds):\n    time.sleep(seconds)\n"
with tempfile.TemporaryDirectory() as td:
    old_stack, old_base = L.STACK, L.SLEEP_BASELINE
    try:
        L.STACK = Path(td)
        in_zone = Path(td) / "src" / "agent_stack" / "demo.py"
        in_zone.parent.mkdir(parents=True)
        in_zone.write_text(SLEEP_SRC, encoding="utf-8")
        got = L.check_file(in_zone)
        check("src/agent_stack 非白名单模块 time.sleep → bare_sleep 且带指引",
              [p["kind"] for p in got] == ["bare_sleep"]
              and all(GUIDE in p["msg"] for p in got), str(got))

        out_zone = Path(td) / "scripts" / "demo.py"
        out_zone.parent.mkdir(parents=True)
        out_zone.write_text(SLEEP_SRC, encoding="utf-8")
        check("src/agent_stack 之外（scripts/）不归 bare_sleep 管辖",
              [p["kind"] for p in L.check_file(out_zone)] == [])

        from_import = ("from time import sleep\n\n\n"
                       "def wait(seconds):\n    sleep(seconds)\n")
        in_zone.write_text(from_import, encoding="utf-8")
        check("from time import sleep 同样判 bare_sleep",
              [p["kind"] for p in L.check_file(in_zone)] == ["bare_sleep"])

        L.SLEEP_BASELINE = {"src/agent_stack/demo.py": 1}
        in_zone.write_text(SLEEP_SRC, encoding="utf-8")
        check("站点数不超基线 → 放行（只降不升棘轮的下沿）",
              L.check_file(in_zone) == [])
        in_zone.write_text(SLEEP_SRC + "\n\n\ndef wait_more(seconds):\n"
                           "    time.sleep(seconds)\n", encoding="utf-8")
        got = L.check_file(in_zone)
        check("超基线的增量站点 → bare_sleep",
              [p["kind"] for p in got] == ["bare_sleep"]
              and all(GUIDE in p["msg"] for p in got), str(got))
    finally:
        L.STACK, L.SLEEP_BASELINE = old_stack, old_base

print("\n" + "=" * 50)
print(f"通过 {_OK} / 失败 {len(_FAILED)}")
if _FAILED:
    print("失败项：" + ", ".join(_FAILED))
    sys.exit(1)
print("全部通过")
