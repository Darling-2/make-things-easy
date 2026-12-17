#!/usr/bin/env python3
"""复用优先（不重复造轮子）制度化单测 —— 零模型调用。

钉住的行为（2026-11-21 用户口径："从规划阶段就应该清晰，明确去找现成
项目/工具/skill/环境，不要重复造轮子"）：
  [A] few-shot 形状示范带 reuse 字段（弱模型照抄形状的唯一样例）——
      auth-svc 例给出 library/authlib 的具体写法；workstream 例的
      acceptance 是行为验收（pytest）不是 test -f。
  [B] _reuse_directive：计划单元 reuse → 执行信封指令；形状不对/缺
      name/use/uid 不匹配/非列表 → None（不编造——reuse 是可选字段）。
  [C] _compose_digest：四节合同（结论/备选/被否方案/现成方案）——
      全节齐 → 原样+引用节；缺节 → 逐节如实占位（含现成方案），
      占位会被检查者按细则拒（拒→重探梯子接手）。
  [D] _review_prompt 复用优先审细则在提示词里（缺节/占位/无名候选→fail）。
  [E] 角色系统提示词：执行者"不重复造轮子"铁律；探索者"查证优先于设计"
      （既有，防回归）。

fresh tempfile；全程零真模型调用。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
_HOME = tempfile.mkdtemp(prefix="ru-home-")
os.environ["AGENT_STACK_HOME"] = _HOME
os.environ["AGENT_STACK_TOPICS"] = str(Path(_HOME) / "topics")

from agent_stack.agents.executor import EXECUTOR_SYS  # noqa: E402
from agent_stack.agents.explorer import EXPLORER_SYS  # noqa: E402
from agent_stack.flow import turnaround as TA  # noqa: E402
from agent_stack.flow.unit_runner import (  # noqa: E402
    _compose_digest, _PLAN_FEWSHOT, _reuse_directive)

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


# ── [A] few-shot 形状示范 ────────────────────────────────────
def sect_a() -> None:
    print("\n[A] few-shot reuse 示范")
    shot = json.loads(_PLAN_FEWSHOT)
    units = {u.get("name"): u for u in shot.get("units") or []}
    auth = units.get("auth-svc")
    check("auth-svc 例带 reuse 字段", isinstance(auth, dict)
          and isinstance(auth.get("reuse"), dict), str(auth)[:160])
    r = (auth or {}).get("reuse") or {}
    check("reuse 三键齐（source/name/use）且具体（authlib）",
          str(r.get("source")) == "library" and str(r.get("name")) == "authlib"
          and "授权码" in str(r.get("use")), str(r))
    panel = units.get("panel-ui") or {}
    acc = " ".join(str(x) for x in (panel.get("acceptance") or []))
    check("行为验收示范（pytest，非 test -f）",
          "pytest" in acc and "test -f" not in acc, acc)


# ── [B] _reuse_directive ────────────────────────────────────
def sect_b() -> None:
    print("\n[B] _reuse_directive 提取")
    units = [{"unit_id": "u1", "name": "svc",
              "reuse": {"source": "project", "name": "cal.com",
                        "use": "fork 仓库，改 env 配置接入自有 OIDC"}}]
    d = _reuse_directive(units, "u1")
    check("命中 → 指令 dict", isinstance(d, dict)
          and d.get("kind") == "reuse_directive", str(d))
    check("指令文本含现成名与集成方式",
          "cal.com" in str(d.get("text")) and "fork" in str(d.get("text")),
          str(d))
    check("uid 不匹配 → None", _reuse_directive(units, "u2") is None, "")
    check("无 reuse 字段 → None（不编造）",
          _reuse_directive([{"unit_id": "u3", "name": "x"}], "u3") is None, "")
    check("reuse 缺 name → None",
          _reuse_directive([{"unit_id": "u4",
                             "reuse": {"source": "library", "use": "x"}}],
                           "u4") is None, "")
    check("reuse 缺 use → None",
          _reuse_directive([{"unit_id": "u5",
                             "reuse": {"source": "library", "name": "y"}}],
                           "u5") is None, "")
    check("非列表 → None", _reuse_directive("bad", "u1") is None, "")


# ── [C] _compose_digest 四节合同 ────────────────────────────
def sect_c() -> None:
    print("\n[C] _compose_digest 四节")
    uid = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    full = ("## 结论\n用 authlib。\n\n## 备选\n- 自研 JWT\n\n"
            "## 被否方案\n- 自研：测试面扩大十倍\n\n"
            "## 现成方案\n- authlib（PyPI，MIT）——集成方式 pip install\n")
    d1 = _compose_digest(full, uid)
    check("四节齐 → 原样保留现成方案节",
          "## 现成方案" in d1 and "authlib（PyPI" in d1, d1[:160])
    check("引用节追加（sha256: 冒号格式）",
          f"research/{uid}/research.md" in d1 and "sha256:" in d1, d1[-140:])
    legacy = "## 结论\n只有结论的旧式调研。\n"
    d2 = _compose_digest(legacy, uid)
    check("缺节 → 逐节如实占位（含现成方案）",
          all(m in d2 for m in ("## 备选", "## 被否方案", "## 现成方案"))
          and "（见 research 原文）" in d2, d2[:220])
    check("正文进结论节", "只有结论的旧式调研" in d2, d2[:120])


# ── [D] checker 细则 ────────────────────────────────────────
def sect_d() -> None:
    print("\n[D] _review_prompt 复用优先审细则")
    p = TA._review_prompt("## 结论\nx", [])
    check("细则在提示词里（现成方案/转述占位拒/候选出处）",
          "现成方案" in p and "未展开的转述占位" in p
          and "fail" in p, p[:260])
    check("digest 全文随提示词", "# digest" in p, p[:80])


# ── [E] 角色系统提示词 ──────────────────────────────────────
def sect_e() -> None:
    print("\n[E] 角色铁律")
    check("执行者：不重复造轮子铁律在",
          "不重复造轮子" in EXECUTOR_SYS
          and "成熟库" in EXECUTOR_SYS
          and "reuse 指令" in EXECUTOR_SYS, EXECUTOR_SYS[:120])
    check("执行者：自研需给理由", "为什么不用现成的" in EXECUTOR_SYS, "")
    check("探索者：查证优先于设计（既有，防回归）",
          "查证优先于设计" in EXPLORER_SYS
          and "现成方案" in EXPLORER_SYS, EXPLORER_SYS[:160])


def main() -> int:
    sect_a()
    sect_b()
    sect_c()
    sect_d()
    sect_e()
    return summary()


if __name__ == "__main__":
    sys.exit(main())
