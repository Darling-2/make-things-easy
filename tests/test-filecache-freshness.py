#!/usr/bin/env python3
"""tests/test-filecache-freshness.py — 钉住"按文件签名缓存"的两条命。

这个仓库有一条硬规矩：**不在进程里缓存配置**，因为网页端改完必须立刻生效。
2026-11-03 解锁额度后可选候选链从 ~50 涨到 ~700，`choose_auditor` 从 4ms
涨到 515ms（冒烟契约是 <800ms），根因是每个候选都重新 parse 一遍
`providers.json` / `limits.json`。加的缓存必须**同时**满足：

  ① 内容没变 → 不重复解析（性能）
  ② 内容一变 → 下一次读就是新值，同进程、无重启、无 TTL（实时生效）

①坏了只是慢，②坏了是**错**：面板上调了额度而系统照旧限流，还看不出来。
所以这里测的全是②，外加一条"写路径不能污染只读视图"——返回共享对象省掉了
deepcopy，代价是所有调用方拿到的是同一份 dict；谁就地改，整个进程跟着遭殃。
零 token、不联网、只碰临时文件。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))
sys.path.insert(0, str(STACK / "scripts"))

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


def write_atomic(p: Path, obj) -> None:
    """和线上写配置一样的姿势：临时文件 + os.replace（原子）。"""
    tmp = p.with_suffix(".tmp")
    # Windows 的 mtime 粒度可达 ~15.6ms：写入前先跨过一个 tick，
    # 否则等长改写可能撞上同一个 (mtime_ns, size) 签名。
    time.sleep(0.05)
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


TMP = STACK / "tests" / ".tmp-filecache"
TMP.mkdir(exist_ok=True)
try:
    from agent_stack.core import filecache as FC  # noqa: E402

    print("\n[1] 内容没变 → 不重复解析（同对象 = 命中缓存）")
    f = TMP / "a.json"
    write_atomic(f, {"x": {"y": 1}})
    FC.forget(f)
    v1 = FC.json_view(f, None)
    v2 = FC.json_view(f, None)
    check("签名一致时返回同一个对象（说明没重读磁盘）", v1 is v2, f"{id(v1)} vs {id(v2)}")

    print("\n[2] 内容一变 → 同进程立刻读到新值（这是这个缓存唯一的正当性）")
    write_atomic(f, {"x": {"y": 2}})
    check("改成 2 后立刻读到 2（不是 TTL 窗口里的旧 1）",
          (FC.json_view(f, None) or {}).get("x", {}).get("y") == 2,
          str(FC.json_view(f, None)))
    # 只改 mtime 不改内容：签名变了就重读，结论仍然正确（宁可多读一次，不可读旧值）
    st = f.stat()
    import os as _os
    _os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    check("mtime 变了但内容没变 → 值照样对",
          (FC.json_view(f, None) or {}).get("x", {}).get("y") == 2,
          str(FC.json_view(f, None)))

    print("\n[3] 同字节数但不同内容也必须失效（签名不能只看长度）")
    write_atomic(f, {"x": {"y": 3}})
    before = FC.json_view(f, None)
    same_len = {"x": {"y": 9}}
    assert len(json.dumps(same_len)) == len(json.dumps({"x": {"y": 3}})), "构造要等长"
    write_atomic(f, same_len)
    after = FC.json_view(f, None)
    check("等长改写后读到新值", after.get("x", {}).get("y") == 9, str(after))
    check("前一次的返回对象没有被新值反向改写（各签名单独一份）",
          before.get("x", {}).get("y") != 9, str(before))

    print("\n[4] 坏文件 / 缺文件：退回默认值，不抛异常，修好后立刻生效")
    bad = TMP / "bad.json"
    bad.write_text("{不是 JSON", encoding="utf-8")
    check("坏文件返回 default", FC.json_view(bad, "D") == "D", str(FC.json_view(bad, "D")))
    write_atomic(bad, {"ok": True})
    check("原地修好后立刻读到新内容",
          FC.json_view(bad, None) == {"ok": True}, str(FC.json_view(bad, None)))
    missing = TMP / "missing.json"
    if missing.exists():
        missing.unlink()
    check("缺文件返回 default（不抛）", FC.json_view(missing, {"fallback": 1}) == {"fallback": 1})

    print("\n[5] text_view：扫描 stack.env 这类文本走同一条签名规则")
    t = TMP / "keys.env"
    write_atomic(t, {"K": "old"})
    t.write_text("K=old\n", encoding="utf-8")
    FC.forget(t)
    check("读到内容", "K=old" in FC.text_view(t), repr(FC.text_view(t)))
    time.sleep(0.05)  # 跨过 Windows 粗粒度 mtime tick（等长改写）
    t.write_text("K=new\n", encoding="utf-8")
    check("改写后立刻读到新值", "K=new" in FC.text_view(t), repr(FC.text_view(t)))
    check("缺文件返回空串（不抛）", FC.text_view(TMP / "nope.env", "") == "")

    print("\n[6] 真面板：limits.get / providers.load 的实时性靠的就是这条路径")
    from agent_stack import limits as LIM  # noqa: E402

    # 把面板指到临时副本，并挡掉两处**线上副作用**（审计日志、同步 config.yaml/life.json）：
    # 这里要验的是"读到的值新不新"，不是"能不能改线上配置"。
    _real_file, _real_audit = LIM.LIMITS_FILE, LIM.AUDIT_LOG
    _real_sync, _real_aud_fn = LIM._sync_downstream, LIM._audit
    panel = TMP / "limits.json"
    orig = json.loads(_real_file.read_text(encoding="utf-8"))
    write_atomic(panel, orig)
    LIM.LIMITS_FILE, LIM.AUDIT_LOG = panel, TMP / "audit.jsonl"
    LIM._sync_downstream = lambda: {}
    LIM._audit = lambda *a, **k: None
    try:
        before = int(LIM.get("turns.agent_max_turns") or 0)
        tuned = json.loads(json.dumps(orig))
        tuned["turns"]["agent_max_turns"] = before + 7
        write_atomic(panel, tuned)
        check("面板改 +7 → 同进程立刻看到（网页端的全部意义）",
              int(LIM.get("turns.agent_max_turns") or 0) == before + 7,
              f"{before} → {LIM.get('turns.agent_max_turns')}")
        check("merge 结果按签名记忆：没变时返回同一个视图（省掉重复 merge）",
              LIM.load() is LIM.load())

        print("\n[7] 写路径不能污染只读视图（load() 现在是共享对象）")
        view = LIM.load()
        probe = "__poison__"
        nested_before = int(view["turns"]["agent_max_turns"])
        view[probe] = 1                      # 模拟"调用方手滑就地改"
        view["turns"]["agent_max_turns"] = nested_before + 999   # 改嵌套也一样
        LIM.set_value("turns.agent_max_turns", before)
        written = json.loads(panel.read_text(encoding="utf-8"))
        check("就地改过视图之后，写盘的内容里不带那个野键（写前自己复制了）",
              probe not in written, str(sorted(written.keys()))[:120])
        check("嵌套字段的手滑也不会被顺手写进盘",
              int(written["turns"]["agent_max_turns"]) == before,
              f"盘上 {written['turns']['agent_max_turns']}｜手滑值 {nested_before + 999}")
        check("set_value 之后读回的是新值，不是被污染的视图",
              int(LIM.get("turns.agent_max_turns") or 0) == before,
              str(LIM.get("turns.agent_max_turns")))
        preset = next(iter(LIM.PRESETS), None)
        check(f"apply_preset({preset!r}) 同样不把只读视图写脏",
              (LIM.apply_preset(preset).get("ok") is True
               and probe not in json.loads(panel.read_text(encoding="utf-8"))),
              str(panel.read_text(encoding="utf-8")[:80]))
    finally:
        LIM.LIMITS_FILE, LIM.AUDIT_LOG = _real_file, _real_audit
        LIM._sync_downstream, LIM._audit = _real_sync, _real_aud_fn
    check("临时面板没有反过来污染真面板",
          int(LIM.get("turns.agent_max_turns") or 0) == before,
          str(LIM.get("turns.agent_max_turns")))

    print("\n[8] 性能契约：候选链长了，选路不能被解析拖死")
    from agent_stack.ops import checker as CK  # noqa: E402
    from agent_stack.llm import providers as PRV  # noqa: E402

    PRV.load()  # 预热（首次读盘不算在这条契约里）
    CK.choose_auditor("openai/gpt-oss-120b", gate="plan")
    t0 = time.perf_counter()
    CK.choose_auditor("openai/gpt-oss-120b", gate="plan")
    ms = (time.perf_counter() - t0) * 1000
    check(f"choose_auditor < 800ms（实测 {ms:.0f}ms）", ms < 800, f"{ms:.0f}ms")
    t0 = time.perf_counter()
    for _ in range(50):
        PRV.load()
        LIM.get("turns.agent_max_turns")
    per = (time.perf_counter() - t0) * 1000 / 50
    check(f"单次 providers.load + limits.get < 1.5ms（实测 {per:.2f}ms）", per < 1.5,
          f"{per:.2f}ms")
finally:
    import shutil  # noqa: E402
    shutil.rmtree(TMP, ignore_errors=True)

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if FAILED:
    print("失败项：" + "；".join(FAILED))
sys.exit(1 if F else 0)
