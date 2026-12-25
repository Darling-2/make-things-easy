#!/usr/bin/env python3
"""控制台 overview diff（第五十六批）回归。

钉住：两份真 overview 相同/仅耗时抖动（meta elapsed/total/
wall/slowest、各面 wait_seconds）判 unchanged、面计数变化
判 changed 且路径定位、新增失败面判 worsened/消失判
improved/持续单列、meta mode/workers 变化照报、敏感键整值
脱敏 + 自由文本密钥打码 + 路径只留末段、legacy 尽力比
（meta 缺席失败面未知、verdict 不升降档）、newer/invalid/
非 dict/坏契约不可比不硬比、未知新面不比、条目封顶省略
明说、render 文本脱敏。全程临时目录 + 注入 env，不碰真账本。
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name} {detail}")
    return bool(cond)


from agent_stack.apps import swarm_views as SV              # noqa: E402
from agent_stack.store.topic import TopicStore              # noqa: E402

FACES = ["gates", "tool_approvals", "panel", "triggers", "a2a",
         "a2a_push", "guardrails", "audit", "session",
         "dependencies", "gateway", "doctor_history",
         "orca", "topology"]


def overview(td: str, **kw) -> dict:
    life = Path(td) / "life"
    life.mkdir(exist_ok=True)
    return SV.swarm_overview(
        TopicStore(Path(td) / "topics"), life=life,
        a2a_push_path=Path(td) / "push.jsonl",
        session_db_path=Path(td) / "no-session.db",
        dependencies_env={"ORCA_CLI_COMMAND": "definitely-not-orca"},
        gateway_config_dir=Path(td) / "config", **kw)


print("[A] 接线：diff 公开面")
check("diff_overviews/render/版本常量导出",
      "diff_overviews" in SV.__all__
      and "render_overview_diff_text" in SV.__all__
      and SV.OVERVIEW_DIFF_SCHEMA_VERSION == 1)

with tempfile.TemporaryDirectory(prefix="swarm-diff-") as td:
    ov = overview(td)
    ov_par = overview(td, parallel=True)

print("[B] 相同与耗时抖动：unchanged")
d = SV.diff_overviews(ov, copy.deepcopy(ov))
check("相同 overview unchanged 且可比",
      d["comparable"] and d["summary"]["verdict"] == "unchanged"
      and d["summary"]["entries_total"] == 0
      and d["diff_schema_version"] == 1, str(d["summary"]))
jitter = copy.deepcopy(ov)
jitter["meta"]["total_elapsed_ms"] += 123.4
jitter["meta"]["wall_elapsed_ms"] += 99.9
jitter["meta"]["slowest_face"] = "gateway"
for face in jitter["meta"]["faces"].values():
    face["elapsed_ms"] += 7.7
jitter["gates"]["items"] = [{"id": "g1", "wait_seconds": 3600}]
base_wait = copy.deepcopy(ov)
base_wait["gates"]["items"] = [{"id": "g1", "wait_seconds": 5}]
d = SV.diff_overviews(base_wait, jitter)
check("耗时/wait_seconds 抖动不进 diff",
      d["summary"]["verdict"] == "unchanged"
      and d["summary"]["entries_total"] == 0, str(d["summary"]))
check("notes 明说耗时噪声排除",
      any("耗时噪声" in n for n in d["notes"]), str(d["notes"]))

print("[C] 面变化：changed + 路径定位")
changed = copy.deepcopy(ov)
changed["gates"]["count"] = ov["gates"]["count"] + 2
changed["audit"]["bad_rows"] = ov["audit"]["bad_rows"] + 1
d = SV.diff_overviews(ov, changed)
paths = {e["path"] for f in d["faces"].values()
         for e in f["entries"]}
check("计数变化判 changed、面清单对齐",
      d["summary"]["verdict"] == "changed"
      and set(d["summary"]["faces_changed"]) == {"gates", "audit"},
      str(d["summary"]))
check("条目路径定位到键",
      "gates.count" in paths and "audit.bad_rows" in paths,
      str(paths))
check("原 overview 未被改动（只读纯函数）",
      ov["gates"]["count"] != changed["gates"]["count"]
      and "wait_seconds" not in json.dumps(ov["gates"]["items"]))

print("[D] 失败面：worsened/improved/持续")
failed = copy.deepcopy(ov)
failed["meta"]["failed_faces"] = ["gateway"]
failed["meta"]["ok_count"] = failed["meta"]["face_count"] - 1
failed["meta"]["faces"]["gateway"]["ok"] = False
failed["meta"]["faces"]["gateway"]["error"] = "RuntimeError: 坏账"
d = SV.diff_overviews(ov, failed)
check("新增失败面判 worsened",
      d["summary"]["verdict"] == "worsened"
      and d["failed_faces"]["added"] == ["gateway"]
      and d["failed_faces"]["resolved"] == []
      and d["failed_faces"]["persisting"] == [],
      str(d["failed_faces"]))
d = SV.diff_overviews(failed, ov)
check("失败面消失判 improved",
      d["summary"]["verdict"] == "improved"
      and d["failed_faces"]["resolved"] == ["gateway"],
      str(d["failed_faces"]))
both = copy.deepcopy(failed)
both["meta"]["failed_faces"] = ["gateway", "orca"]
both["meta"]["ok_count"] = both["meta"]["face_count"] - 2
both["meta"]["faces"]["orca"]["ok"] = False
both["meta"]["faces"]["orca"]["error"] = "TimeoutError: 截断"
both["meta"]["faces"]["orca"]["timed_out"] = True
both["meta"]["timed_out_faces"] = ["orca"]
d = SV.diff_overviews(failed, both)
check("持续 + 新增失败面分开报、仍 worsened",
      d["summary"]["verdict"] == "worsened"
      and d["failed_faces"]["persisting"] == ["gateway"]
      and d["failed_faces"]["added"] == ["orca"],
      str(d["failed_faces"]))

print("[E] meta 状态变化照报（mode/workers）")
d = SV.diff_overviews(ov, ov_par)
meta_paths = {e["path"] for e in d["faces"]["meta"]["entries"]}
check("串行→并行判 changed 且 meta 条目带 mode",
      d["summary"]["verdict"] == "changed"
      and "meta.mode" in meta_paths
      and "meta.workers" in meta_paths, str(meta_paths))
check("meta 耗时键不进条目",
      not any("elapsed" in p or "slowest" in p
              for p in meta_paths), str(meta_paths))

print("[F] 脱敏：敏感键/自由文本/路径")
fake_secret = "sk-" + "A" * 24
sec_b = copy.deepcopy(ov)
sec_a = copy.deepcopy(ov)
sec_b["a2a"]["api_token"] = fake_secret
sec_a["a2a"]["api_token"] = fake_secret + "x"
sec_a["gateway"]["error"] = (
    f"坏了 {fake_secret} 在 /home/user/x/y.json")
d = SV.diff_overviews(sec_b, sec_a)
blob = json.dumps(d, ensure_ascii=False)
token_entries = [e for e in d["faces"]["a2a"]["entries"]
                 if e["path"] == "a2a.api_token"]
check("敏感键整值脱敏",
      token_entries
      and token_entries[0]["before"] == "[已脱敏]"
      and token_entries[0]["after"] == "[已脱敏]",
      str(token_entries))
check("假密钥与完整路径不进 diff",
      fake_secret not in blob and "/home/user" not in blob)
check("路径只留末段",
      "…/y.json" in blob, blob[blob.find("y.json") - 20:
                                 blob.find("y.json") + 10])
rendered = SV.render_overview_diff_text(d)
check("render 文本同样脱敏且带 verdict",
      fake_secret not in rendered and "/home/user" not in rendered
      and rendered.startswith("swarm overview diff: changed"),
      rendered[:120])

print("[G] legacy / newer / invalid / 坏契约")
legacy = {k: copy.deepcopy(ov[k]) for k in
          ("gates", "panel", "triggers", "orca", "topology")}
legacy_changed = copy.deepcopy(legacy)
legacy_changed["gates"]["count"] += 1
d = SV.diff_overviews(legacy, legacy_changed)
check("legacy 尽力比核心面判 changed",
      d["comparable"] and d["summary"]["verdict"] == "changed"
      and d["before"]["compatibility"] == "legacy_unversioned",
      str(d["summary"]))
check("legacy 失败面未知不冒充无失败",
      d["failed_faces"]["before"] is None
      and d["failed_faces"]["added"] is None
      and any("失败面未知" in n for n in d["notes"]),
      str(d["failed_faces"]))
check("legacy 缺席面按新增报",
      d["faces"]["audit"]["absent_both"] is True
      and d["faces"]["meta"]["absent_both"] is True)
newer = copy.deepcopy(ov)
newer["schema_version"] = SV.OVERVIEW_SCHEMA_VERSION + 1
d = SV.diff_overviews(ov, newer)
check("newer 不可比不硬比",
      not d["comparable"]
      and d["summary"]["verdict"] == "incomparable"
      and d["faces"] == {} and d["failed_faces"] is None
      and any("newer" in e for e in d["errors"]), str(d["errors"]))
check("render 不可比明说",
      SV.render_overview_diff_text(d).startswith(
          "swarm overview diff: 不可比"))
for label, bad in [("非 dict", []), ("坏版本", {"schema_version": "x"})]:
    d = SV.diff_overviews(bad, ov)
    check(f"{label} 不可比", not d["comparable"]
          and d["summary"]["verdict"] == "incomparable",
          str(d["errors"]))
broken = copy.deepcopy(ov)
broken.pop("gateway")
d = SV.diff_overviews(ov, broken)
check("current 坏契约（删面）不可比",
      not d["comparable"]
      and any("gateway 面缺失" in e for e in d["errors"]),
      str(d["errors"]))

print("[H] 未知新面不比 + 条目封顶")
future = copy.deepcopy(ov)
future["future_face"] = {"count": 3}
d = SV.diff_overviews(ov, future)
check("未知新面不进 diff（同版本加法）",
      d["summary"]["verdict"] == "unchanged"
      and "future_face" not in d["faces"], str(d["summary"]))
many_b = copy.deepcopy(ov)
many_a = copy.deepcopy(ov)
many_b["audit"]["action_counts"] = {f"a{i}": 0 for i in range(300)}
many_a["audit"]["action_counts"] = {f"a{i}": 1 for i in range(300)}
d = SV.diff_overviews(many_b, many_a)
check("条目封顶且省略明说",
      d["summary"]["entries_total"] == d["summary"]["entry_cap"]
      and d["summary"]["omitted_total"] > 0
      and d["faces"]["audit"]["omitted"] > 0,
      str(d["summary"]))
check("render 带封顶省略行",
      "条目封顶省略" in SV.render_overview_diff_text(d))

print("[I] render：unchanged / worsened 文案")
check("unchanged render 明说耗时不计",
      "无变化（耗时抖动不计）" in SV.render_overview_diff_text(
          SV.diff_overviews(ov, copy.deepcopy(ov))))
rendered = SV.render_overview_diff_text(
    SV.diff_overviews(ov, failed))
check("worsened render 带新增失败面",
      rendered.startswith("swarm overview diff: worsened")
      and "新增失败面: gateway" in rendered, rendered[:200])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
print("全部通过")
