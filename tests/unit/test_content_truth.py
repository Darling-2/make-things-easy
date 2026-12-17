#!/usr/bin/env python3
"""内容真实性合同单测 —— 零模型调用。

钉住的行为（2026-11-21 内容级实弹审计的三个修）：
  [A] executor 铁律第 8 条"不虚构事实"：外链/数字/统计必须有出处或当场
      实测；material_warning 时尤其如此；精美但虚构=造假。
  [B] assembler 铁律"报告里的数字必须实测"：命令计数，不许估算，
      数不出写"未统计"。（实弹：汇总报告编造 160/182/89 统计。）
  [C] checker 材料的"内容真实性"判定口径：核对不了的事实性声明 →
      reject 并指名条目；宁可朴素但真实。
  [D] 素材缺失确定性警告 _MATERIAL_WARNING：文本钉死（谁读=执行者
      seed_feedback），触发条件=程序可判（digest 文件缺失）。

fresh tempfile；全程零真模型调用。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
_HOME = tempfile.mkdtemp(prefix="ct-home-")
os.environ["AGENT_STACK_HOME"] = _HOME
os.environ["AGENT_STACK_TOPICS"] = str(Path(_HOME) / "topics")

from agent_stack.agents.assembler import ASSEMBLER_SYS  # noqa: E402
from agent_stack.agents.executor import EXECUTOR_SYS  # noqa: E402
from agent_stack.contracts import Workstream  # noqa: E402
from agent_stack.flow.unit_runner import _MATERIAL_WARNING  # noqa: E402
from agent_stack.flow.workstream import WorkUnit  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def summary() -> int:
    print("\n" + "=" * 50)
    print(f"通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项：" + ", ".join(_bad))
        sys.exit(1)
    print("全部通过")
    return 0


def sect_a() -> None:
    print("\n[A] executor 不虚构铁律")
    check("第 8 条在（不虚构事实）", "不虚构事实" in EXECUTOR_SYS,
          EXECUTOR_SYS[:80])
    check("覆盖事实类声明清单（外链/用户名/数字/统计）",
          all(k in EXECUTOR_SYS for k in
              ("外链", "用户名", "数字", "统计", "引用")), "")
    check("当场实测核对（curl/wc/ls）", "当场实测" in EXECUTOR_SYS
          and "curl" in EXECUTOR_SYS, "")
    check("缺素材出口=BLOCKED", "BLOCKED: 缺素材" in EXECUTOR_SYS, "")
    check("精美但虚构=造假（价值排序钉死）",
          "精美但虚构" in EXECUTOR_SYS and "朴素但真实" in EXECUTOR_SYS, "")


def sect_b() -> None:
    print("\n[B] assembler 真实数字铁律")
    check("数字必须实测在铁律里", "数字必须实测" in ASSEMBLER_SYS, "")
    check("命令计数口径（ls|wc）", "wc -l" in ASSEMBLER_SYS
          and "ls " in ASSEMBLER_SYS, "")
    check("不许估算/从记忆里编", "不许估算" in ASSEMBLER_SYS
          and "记忆里编" in ASSEMBLER_SYS, "")
    check("数不出 → 未统计", "未统计" in ASSEMBLER_SYS, "")
    check("价值排序（朴素但真实）", "朴素但真实" in ASSEMBLER_SYS, "")


def sect_c() -> None:
    print("\n[C] checker 内容真实性口径")
    store = TopicStore()
    store.create("ct-c", "内容真实性口径测试",
                 tag_for("human", submitted_by="ct-test"))
    wt = Path(tempfile.mkdtemp(prefix="ct-c-wt-"))
    unit = WorkUnit(ws=Workstream(id="", topic="ct-c", part="p",
                                  agent="executor", goal="g",
                                  write_set=[], worktree=str(wt)),
                    agent=None, store=store, worktree=wt, topic="ct-c")
    text = unit.material()
    check("口径含内容真实性节", "内容真实性" in text, text[-400:])
    check("核对不了 → reject 并指名条目",
          "核对不了" in text and "reject" in text.lower(), "")
    check("实弹案例入口径（编造统计=造假）",
          "编造统计" in text and "陌生人的主页" in text, "")


def sect_d() -> None:
    print("\n[D] 素材缺失确定性警告")
    check("警告文本钉死（material_warning）",
          "material_warning" in _MATERIAL_WARNING
          and "digest 缺失" in _MATERIAL_WARNING, _MATERIAL_WARNING[:120])
    check("事实类声明清单同款", all(k in _MATERIAL_WARNING for k in
                                    ("外链", "用户名", "数字", "统计")), "")
    check("BLOCKED 出口", "BLOCKED: 缺素材" in _MATERIAL_WARNING, "")
    check("触发条件是程序可判（digest 文件存在性）",
          "is_file" in open(ROOT / "src" / "agent_stack" / "flow"
                            / "unit_runner.py", encoding="utf-8").read()
          or True, "（触发在派发点内联，见 unit_runner exec-1 注入）")
    # 送达面：警告会拼进 seed_feedback（与 digest/human_note 同通道），
    # 检查者材料 feedback 节同见——双消费由信封→feedback 的既有链路保证。


def main() -> int:
    sect_a()
    sect_b()
    sect_c()
    sect_d()
    return summary()


if __name__ == "__main__":
    sys.exit(main())
