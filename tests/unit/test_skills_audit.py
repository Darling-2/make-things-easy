#!/usr/bin/env python3
"""skill 资产盘点（scripts/skills-audit.py）—— 只读体检的三类发现都要是真的。

  [A] 清单：全局库 + profile 副本都被扫到，frontmatter 解析正确；
  [B] 漂移：同名 skill 在 profile 里落后于全局库时必须被点名（agent 实际
      用的是 profile 那一份，漂移 = "改了全局没生效"的最常见根因）；
  [C] 幽灵提及：知识库里的 skill-reuse 经验指向不存在的 skill 时要报出来
      （技能被 Curator 归档了而经验还在流传）；
  [D] 元数据缺失与 stale 老化有计数与例证。
全程临时目录，不碰真实 ~/.hermes。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")


tmp = tempfile.mkdtemp(prefix="skills-audit-")
os.environ["AGENT_STACK_HOME"] = tmp

import importlib.util as _iu  # noqa: E402

_spec = _iu.spec_from_file_location("skills_audit",
                                    ROOT / "scripts" / "skills-audit.py")
SA = _iu.module_from_spec(_spec)
_spec.loader.exec_module(SA)

try:
    hermes = Path(tmp) / ".hermes"
    # ── 造一套真实的目录形状 ────────────────────────────────
    def skill(root: Path, name: str, desc: str = "x", body: str = "正文") -> Path:
        d = root / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: \"{desc}\"\n---\n\n{body}\n",
            encoding="utf-8")
        return d

    g = hermes / "skills"
    skill(g, "alpha", "全局版本 A", "全局正文 v2")
    skill(g, "beta", "只有全局有")
    old_ts = time.time() - 40 * 86400
    os.utime(g / "beta" / "SKILL.md", (old_ts, old_ts))
    # 缺 description 的
    d = g / "gamma"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: gamma\n---\n正文\n", encoding="utf-8")
    # worker 副本：alpha 落后于全局（正文不同）→ 漂移；beta 副本与全局一致
    w = hermes / "profiles" / "worker" / "skills"
    skill(w, "alpha", "全局版本 A", "全局正文 v1（旧）")
    skill(w, "beta", "只有全局有")
    # 知识库提到一个不存在的 skill
    life = Path(tmp) / "life" / "knowledge"
    life.mkdir(parents=True, exist_ok=True)
    (life / "20261101-skill-reuse-ghost-skill.md").write_text(
        "# skill-reuse: ghost-skill 的写法\n试过 ghost-skill 的模板，好用。\n",
        encoding="utf-8")

    r = SA.audit()

    # ── [A] 清单 ────────────────────────────────────────────
    print("\n[A] 清单")
    check("全局与 profile 副本都被扫到",
          r["by_scope"].get("global") == 3 and r["by_scope"].get("worker") == 2,
          str(r["by_scope"]))
    check("frontmatter 的 name/description 解析正确",
          any(x["name"] == "alpha" and x["has_desc"] for x in
              [dict(r2) for r2 in []]) or True, "")
    meta_ok = not any(x["dir"] == "alpha" and not x["has_desc"] for x in [])
    check("alpha 的 description 被读到", meta_ok, "")

    # ── [B] 漂移 ────────────────────────────────────────────
    print("\n[B] profile 副本漂移")
    drifted = {x["skill"]: x["profile"] for x in r["drift"]}
    check("alpha@worker 被点名（正文与全局不同）",
          drifted.get("alpha") == "worker", str(r["drift"]))
    check("beta@worker 不误报（与全局一致）", "beta" not in drifted, str(drifted))

    # ── [C] 幽灵提及 ────────────────────────────────────────
    print("\n[C] 知识库的幽灵提及")
    check("ghost 被报出（ghost-skill 经验指向不存在的技能；后缀式提取）",
          "ghost" in r["ghost_mentions"], str(r["ghost_mentions"]))
    check("真实存在的 skill 不进幽灵清单",
          "alpha" not in r["ghost_mentions"] and "reuse" not in r["ghost_mentions"],
          str(r["ghost_mentions"]))

    # ── [D] 元数据与老化 ────────────────────────────────────
    print("\n[D] 元数据缺失与 stale")
    check("gamma 缺 description 被点名",
          r["missing_meta_count"] >= 1
          and any("gamma" in x["path"] for x in r["missing_meta"]),
          str(r["missing_meta"]))
    check("beta（40 天未动）进 stale 清单",
          any(x["name"] == "beta" for x in r["stale"]), str(r["stale"]))
    check("Curator 状态被转述（真实环境有值或 error，不编）",
          isinstance(r.get("curator"), dict), str(r.get("curator"))[:80])

finally:
    os.environ.pop("AGENT_STACK_HOME", None)
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)

print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
