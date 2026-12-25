#!/usr/bin/env python3
"""swarm doctor snapshot diff（第五十四批）测试。

钉住：同 snapshot 无变化（墙钟抖动不计）、level 方向与
verdict、warnings 新增/消失/持续/等级变化/同 code 计数、
九面深 diff（行按 name 匹配、added/removed/changed、bool
与 int 不混、条目封顶省略明说）、performance 耗时键排除
而 slow_faces 照报、脱敏（假密钥/敏感键/绝对路径不进
diff 与 render）、legacy 尽力比、newer/invalid 不可比、
CLI --diff 文本/JSON 与退出码（变差 1、未变差 0、用法与
读文件错 2）。全程临时目录 + 注入 env，不碰真账本。
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_doctor as SD              # noqa: E402
from agent_stack.store.topic import TopicStore               # noqa: E402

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


def _env(tmp: Path) -> dict:
    return {"AGENT_STACK_TRIGGER_LEDGER": str(tmp / "trigger.jsonl"),
            "AGENT_STACK_A2A_PUSH_LEDGER": str(tmp / "push.jsonl"),
            "AGENT_STACK_LIFE_DIR": str(tmp / "life"),
            "HOME": str(tmp / "home"),
            "PATH": str(tmp / "empty-bin")}


def _paths(diff: dict, face: str) -> list:
    return [e["path"] for e in diff["faces"][face]["entries"]]


def main() -> int:
    fake_secret = "sk-" + "d" * 24
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg_dir = tmp / "config"
        cfg_dir.mkdir()
        store = TopicStore(tmp / "topics")
        base = SD.snapshot(store=store, env=_env(tmp),
                           config_dir=cfg_dir)
        check("真 snapshot 过契约校验",
              SD.validate_snapshot(base) == [])

        # 同一份 + 墙钟抖动：无变化
        same = copy.deepcopy(base)
        same["performance"]["total_ms"] += 5000
        same["performance"]["faces"][0]["elapsed_ms"] += 5000
        d = SD.diff_snapshots(base, same)
        check("相同状态 verdict=unchanged（耗时抖动不计）",
              d["comparable"] and d["summary"]["verdict"]
              == "unchanged" and d["summary"]["entries_total"] == 0,
              str(d["summary"]))
        check("render 无变化明说",
              "无变化" in SD.render_diff_text(d))

        # level 升档 + warnings 新增/消失/持续升级
        worse = copy.deepcopy(base)
        worse["level"] = "error"
        worse["warnings"] = list(base["warnings"]) + [{
            "code": "new_error_code", "level": "error",
            "message": f"坏了 {fake_secret} 在 /home/user/x/y.json",
            "remedy": "修"}]
        if base["warnings"]:
            worse["warnings"] = worse["warnings"][1:]
        d = SD.diff_snapshots(base, worse)
        check("level 升档 verdict=worsened",
              d["summary"]["verdict"] == "worsened"
              and d["level"]["direction"] == "worsened")
        check("warnings 新增按 code 报",
              [w["code"] for w in d["warnings"]["added"]]
              == ["new_error_code"], str(d["warnings"]))
        if base["warnings"]:
            check("warnings 消失按 code 报",
                  len(d["warnings"]["resolved"]) == 1)
        blob = json.dumps(d, ensure_ascii=False) \
            + SD.render_diff_text(d)
        check("假密钥与家目录路径不进 diff/render",
              fake_secret not in blob and "/home/user" not in blob
              and "…/y.json" in blob, blob[:300])

        better = copy.deepcopy(worse)
        better["level"] = "ok"
        better["warnings"] = []
        d = SD.diff_snapshots(worse, better)
        check("level 降档 verdict=improved",
              d["summary"]["verdict"] == "improved")

        # 同 code 计数与等级变化
        dup_b = copy.deepcopy(base)
        dup_a = copy.deepcopy(base)
        w = {"code": "dup_code", "level": "warn",
             "message": "m", "remedy": "r"}
        dup_b["warnings"] = [w]
        dup_a["warnings"] = [w, {**w, "level": "error"}]
        dup_a["level"] = "error"
        d = SD.diff_snapshots(dup_b, dup_a)
        p = d["warnings"]["persisting"]
        check("同 code 计数/等级变化进 persisting",
              len(p) == 1 and p[0]["count_before"] == 1
              and p[0]["count_after"] == 2 and p[0]["level_changed"]
              and d["summary"]["verdict"] == "worsened", str(p))

        # 面深 diff：开关行按 name、敏感键、bool/int、行增删
        face_a = copy.deepcopy(base)
        for row in face_a["switches"]:
            if row["name"] == "guardrails":
                row["effective"] = "off"
        face_a["configs"] = face_a["configs"] + [{
            "name": "extra_cfg", "exists": True, "level": "ok",
            "count": 1, "path": "/home/user/cfg/extra.json",
            "api_token": fake_secret}]
        face_a["ledger"]["corrupt_topics"] = True
        d = SD.diff_snapshots(base, face_a)
        check("开关变化路径按 name 定位",
              "switches[guardrails].effective"
              in _paths(d, "switches"), str(_paths(d, "switches")))
        check("新增配置行报 added 且容器只报形状",
              any(e["path"] == "configs[extra_cfg]"
                  and e["kind"] == "added"
                  and e["after"]["type"] == "dict"
                  for e in d["faces"]["configs"]["entries"]))
        check("bool 与 int 变化不混（0→True 报 changed）",
              "ledger.corrupt_topics" in _paths(d, "ledger"))
        blob = json.dumps(d, ensure_ascii=False)
        check("敏感键值与路径不进面 diff",
              fake_secret not in blob and "/home/user" not in blob)
        check("面变化但 level 未变差 verdict=changed",
              d["summary"]["verdict"] == "changed"
              and "switches" in d["summary"]["faces_changed"])

        # 敏感键字符串整值脱敏（叶子变化时）
        sec_b = copy.deepcopy(base)
        sec_a = copy.deepcopy(base)
        sec_b["a2a"]["api_token"] = fake_secret
        sec_a["a2a"]["api_token"] = fake_secret + "x"
        d = SD.diff_snapshots(sec_b, sec_a)
        entry = [e for e in d["faces"]["a2a"]["entries"]
                 if e["path"] == "a2a.api_token"]
        check("敏感键叶子整值脱敏",
              entry and entry[0]["before"] == "[已脱敏]"
              and fake_secret not in json.dumps(d))

        # performance 口径变化照报
        perf_a = copy.deepcopy(base)
        perf_a["performance"]["slow_faces"] = ["ledgers"]
        d = SD.diff_snapshots(base, perf_a)
        check("slow_faces 变化进 performance 面",
              "performance.slow_faces" in _paths(d, "performance"))

        # 条目封顶
        cap_a = copy.deepcopy(base)
        cap_a["a2a"]["bulk"] = {f"k{i}": i for i in range(300)}
        cap_b = copy.deepcopy(base)
        cap_b["a2a"]["bulk"] = {f"k{i}": -i for i in range(300)}
        d = SD.diff_snapshots(cap_b, cap_a)
        check("条目封顶且省略数明说",
              d["summary"]["entries_total"] <= 200
              and d["summary"]["omitted_total"] > 0
              and "省略" in SD.render_diff_text(d),
              str(d["summary"]))

        # legacy 尽力比 / newer 与 invalid 不可比
        legacy = copy.deepcopy(base)
        for k in ("schema_version", "performance", "model_gateway",
                  "session_items", "ledgers"):
            legacy.pop(k, None)
        d = SD.diff_snapshots(legacy, base)
        check("legacy 尽力比、缺席面按 added 明说",
              d["comparable"]
              and d["faces"]["model_gateway"]["entries"][0]["kind"]
              == "added"
              and any("遗留" in n for n in d["notes"]), str(d["notes"]))
        newer = copy.deepcopy(base)
        newer["schema_version"] = SD.SNAPSHOT_SCHEMA_VERSION + 1
        d = SD.diff_snapshots(base, newer)
        check("newer 不可比明说不硬比",
              not d["comparable"]
              and d["summary"]["verdict"] == "incomparable"
              and "不可比" in SD.render_diff_text(d))
        broken = copy.deepcopy(base)
        broken["level"] = "bogus"
        d = SD.diff_snapshots(base, broken)
        check("current 契约坏不可比",
              not d["comparable"] and d["errors"])
        d = SD.diff_snapshots("nope", base)
        check("非 dict 不可比", not d["comparable"])

        # CLI 子进程：文本/JSON/退出码
        script = ROOT / "scripts" / "swarm-doctor.py"
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp)}
        before_p = tmp / "before.json"
        after_p = tmp / "after.json"
        before_p.write_text(json.dumps(base), encoding="utf-8")
        after_p.write_text(json.dumps(worse), encoding="utf-8")

        def run(args):
            return subprocess.run(
                [sys.executable, str(script), *args],
                capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env, timeout=60)

        r = run(["--diff", str(before_p), str(after_p)])
        check("CLI 变差退出 1 且文本含新增警告",
              r.returncode == 1 and "new_error_code" in r.stdout
              and fake_secret not in r.stdout,
              f"rc={r.returncode} {r.stdout[:200]} {r.stderr[:200]}")
        r = run(["--diff", str(before_p), str(before_p), "--json"])
        try:
            parsed = json.loads(r.stdout)
        except ValueError:
            parsed = {}
        check("CLI 相同 --json 退出 0 且可解析",
              r.returncode == 0
              and parsed.get("summary", {}).get("verdict")
              == "unchanged", f"rc={r.returncode}")
        r = run(["--diff", str(tmp / "missing.json"), str(after_p)])
        check("CLI 读不到文件退出 2 明说",
              r.returncode == 2 and "读不到" in r.stderr)
        bad_p = tmp / "bad.json"
        bad_p.write_text("{nope", encoding="utf-8")
        r = run(["--diff", str(bad_p), str(after_p)])
        check("CLI 坏 JSON 退出 2", r.returncode == 2)
        r = run(["--diff", str(before_p)])
        check("CLI --diff 参数不全退出 2", r.returncode == 2)
        r = run(["--bogus"])
        check("CLI 未知参数仍退出 2", r.returncode == 2)
        r = run(["--help"])
        check("CLI --help 含 --diff 口径",
              r.returncode == 0 and "--diff" in r.stdout)

    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    return 1 if _bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
