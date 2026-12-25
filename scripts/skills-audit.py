#!/usr/bin/env python3
"""skill 盘点体检 —— 回答"这套系统的技能资产现在什么状态"。

为什么单独一个文件
------------------
Hermes 的 Curator 已经在自管 skill（14 天未用标 stale、30 天归档、7 天一轮），
但它管的是**单个 skill 的新鲜度**；没有人回答这几类问题：
  · 全局库（~/.hermes/skills）与各 profile 副本（profiles/*/skills）之间
    **漂移了没有**——profile 副本是安装时刻的拷贝，全局库更新后副本不会
    自己跟上，而 agent 实际用的是**自己 profile 的那份**；
  · 哪些 skill **缺 frontmatter 字段**（name/description 缺失会让模型的
    skill 索引变哑）；
  · 知识库里提到的 skill（skill-reuse 经验）**有没有对应的实体文件**——
    经验指向不存在的技能，说明技能被 Curator 归档了而经验还在流传；
  · 30 天没人动的 skill 清单（与 Curator 的 stale 名单交叉验证）。

只读。输出人读表格 + `--json`（给 nightly report 与控制台）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

HOME = Path(os.environ.get("AGENT_STACK_HOME") or Path.home())
HERMES = HOME / ".hermes"
STALE_DAYS = 30
NOW = time.time()


def _parse_fm(text: str) -> dict:
    m = re.match(r"---\n(.*?)\n---", text, re.S)
    if not m:
        return {}
    fm = m.group(1)

    def g(key: str) -> str:
        mm = re.search(rf"{key}:\s*[\"\']?([^\n\"\']+)", fm)
        return mm.group(1).strip() if mm else ""

    return {"name": g("name"), "description": g("description"),
            "version": g("version")}


def _scope_of(path: Path) -> str:
    # 用 Path.parts 而不是字符串里找 "/profiles/"：Windows 的 str(Path) 是
    # 反斜杠，后者会把 profile 副本全判成 global（漂移永远报不出来）。
    parts = Path(path).parts
    if "profiles" in parts:
        i = parts.index("profiles")
        if i + 1 < len(parts):
            return parts[i + 1]
    return "global"


def _scan() -> list[dict]:
    out = []
    if not HERMES.is_dir():
        return out
    for p in sorted(HERMES.glob("**/SKILL.md")):
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:  # noqa: swallow（单个文件读不到就跳过：少一条盘点，不是失败）
            continue
        fm = _parse_fm(text)
        skill_dir = p.parent
        out.append({
            "scope": _scope_of(p),
            "dir": skill_dir.name,
            "path": str(p.relative_to(HERMES)),
            "name": fm.get("name") or skill_dir.name,
            "description": fm.get("description", ""),
            "has_desc": bool(fm.get("description")),
            "mtime": int(p.stat().st_mtime),
            "age_days": round((NOW - p.stat().st_mtime) / 86400, 1),
            "bytes": skill_dir.stat().st_size if skill_dir.is_dir() else 0,
        })
    return out


def _drift(rows: list[dict]) -> list[dict]:
    """全局 vs profile 副本的内容漂移（同名 skill，正文不同）。"""
    global_skills: dict[str, Path] = {}
    out = []
    for r in rows:
        if r["scope"] == "global":
            global_skills.setdefault(r["dir"], HERMES / r["path"])
    for r in rows:
        if r["scope"] == "global" or r["dir"] not in global_skills:
            continue
        gp = global_skills[r["dir"]]
        pp = HERMES / r["path"]
        try:
            same = gp.read_bytes() == pp.read_bytes()
        except OSError:  # noqa: swallow（读不到就当漂移，宁报勿漏）
            same = False
        if not same:
            out.append({"skill": r["dir"], "profile": r["scope"],
                        "global_path": str(gp.relative_to(HERMES)),
                        "profile_path": r["path"]})
    return out


def _knowledge_mentions() -> set[str]:
    """知识库里提到过的 skill 名（skill-reuse 经验的指向）。"""
    kdir = HOME / "life" / "knowledge"
    mentions: set[str] = set()
    try:
        for f in kdir.glob("*.md"):
            try:
                t = f.read_text(encoding="utf-8", errors="replace").lower()
            except OSError:  # noqa: swallow（单文件读不到就跳过）
                continue
            # 只认连字符/下划线连接的显式提及：skill-reuse / ghost-skill。
            # 不认空格——"skill 的 description" 这种普通 prose 会把
            # description/name/does 全抓进来（首次实测抓出十来个噪音词）。
            for mm in re.finditer(r"skill[-_]([a-z0-9][a-z0-9_-]{2,})", t):
                if t[mm.end():mm.end() + 1] == ":":
                    continue   # "skill-reuse:" 是知识条目的标签前缀，不是提及
                mentions.add(mm.group(1).rstrip("-_"))
            for mm in re.finditer(r"([a-z0-9][a-z0-9_-]{2,})[-_]skill\b", t):
                mentions.add(mm.group(1).rstrip("-_"))
    except OSError:  # noqa: swallow（知识库不存在：没有经验提及）
        pass
    return mentions


def audit() -> dict:
    rows = _scan()
    by_scope: dict[str, int] = {}
    for r in rows:
        by_scope[r["scope"]] = by_scope.get(r["scope"], 0) + 1
    missing_meta = [r for r in rows if not r["has_desc"] or not r["name"]]
    stale = [r for r in rows if r["age_days"] >= STALE_DAYS]
    mentions = _knowledge_mentions()
    known = {r["dir"] for r in rows} | {r["name"] for r in rows}
    ghost = sorted(m for m in mentions if m not in known)
    return {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "total": len(rows),
        "by_scope": by_scope,
        "missing_meta": [{"path": r["path"]} for r in missing_meta[:10]],
        "missing_meta_count": len(missing_meta),
        "stale": [{"name": r["name"], "scope": r["scope"],
                   "age_days": r["age_days"]} for r in
                  sorted(stale, key=lambda r: -r["age_days"])[:12]],
        "stale_count": len(stale),
        "drift": _drift(rows),
        "knowledge_mentions": len(mentions),
        "ghost_mentions": ghost[:10],
        "curator": _curator_status(),
    }


def _curator_status() -> dict:
    """Curator 的自管状态（它在管新鲜度，我们只转述不代替）。"""
    from agent_stack.ports import exec as PEXEC
    try:
        r = PEXEC.run([str(HOME / ".local" / "bin" / "hermes"),
                       "curator", "status"], timeout=20)
        out = {}
        for ln in (r.out or "").splitlines():
            if ":" in ln:
                k, _, v = ln.partition(":")
                out[k.strip()] = v.strip()
        return out or {"raw": (r.out or "")[:200]}
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（curator 问不到：转述缺一节，盘点其余照常）
        return {"error": f"{type(exc).__name__}: {exc}"[:120]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="skills-audit",
                                 description="skill 资产盘点体检（只读）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    a = ap.parse_args(argv)
    r = audit()
    if a.json:
        print(json.dumps(r, ensure_ascii=False, indent=1))
        return 0
    print(f"skill 盘点（{r['at']}）：共 {r['total']} 个 ｜ 分布 {r['by_scope']}")
    print(f"  缺 name/description：{r['missing_meta_count']}"
          + (f"  例：{[x['path'] for x in r['missing_meta'][:3]]}"
             if r["missing_meta"] else ""))
    print(f"  {STALE_DAYS} 天未动：{r['stale_count']}"
          + (f"  例：{[x['name'] for x in r['stale'][:3]]}" if r["stale"] else ""))
    print(f"  profile 副本与全局库漂移：{len(r['drift'])}"
          + (f"  例：{[x['skill'] + '@' + x['profile'] for x in r['drift'][:3]]}"
             if r["drift"] else ""))
    print(f"  知识库提及 {r['knowledge_mentions']} 个 skill；"
          f"指向不存在的：{r['ghost_mentions'] or '无'}")
    cur = r.get("curator") or {}
    if "error" not in cur:
        print(f"  Curator：runs={cur.get('runs', '?')} last={cur.get('last run', '?')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
