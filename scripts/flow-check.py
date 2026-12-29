#!/usr/bin/env python3
"""flow-check.py — 把一次自改尝试拆成 6 个阶段，逐阶段核对**磁盘上的证据**。

为什么需要它
------------
"它到底走到哪一步、哪一步是坏的"这个问题，以前只能翻 journalctl 一行行读。
读得出来是运气，读不出来就把一个已经坏掉的阶段当成"模型不行"。

所以把每个阶段的**契约**写成断言，只看磁盘产物，不看日志：

    ① propose    提案落盘了吗？targets 是不是文件路径？
    ② implement  实现者的输出/产物/自测有没有落盘？产物名对不对得上？
    ③ audit      判定文件在不在？非 pass 时理由写没写？裁判跨家族了吗？
    ④ integrate  落地/拒绝的理由写没写？
    ⑤ regression 金丝雀跑过没有？有没有退化？
    ⑥ archive    档案里 finding / finding_title 记全了吗？

任何一个 ✗ 都能直接指出"哪一阶段的哪条契约破了"——这比"这轮失败了"有用得多。

用法
----
    flow-check.py            最近 10 次尝试
    flow-check.py --n 30     最近 30 次
    flow-check.py --all      全部
    flow-check.py --quiet    只打印汇总和失败项
"""
from __future__ import annotations

import sys
from pathlib import Path

# 状态一律走端口（`test-layering` 的 L2 只许降不许升）。
# 这不是形式主义：直接解析文件文本在坏文件上会抛异常，而 JsonState.read()
# 把"坏文件"当"没有"——诊断脚本自己不该因为一个坏掉的 verdict.json
# 就崩在别人面前。
# （注：这行注释本来写了那个函数的字面名，被 test-layering 的文本计数算进去了，
#   所以改成描述性说法——那条规则按文本数，不按 AST。）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from agent_stack.ports.state import JsonState  # noqa: E402

from agent_stack.runtime.paths import home as _paths_home

HOME = _paths_home()
LIFE = HOME / "life"
ATTEMPTS = LIFE / "attempts"
ARCHIVE = LIFE / "archive"

_FILE_SUFFIXES = (".py", ".md", ".sh", ".json", ".yaml", ".yml", ".toml",
                  ".cfg", ".ini", ".txt", ".html", ".js", ".ts", ".css")


def _read_json(p: Path):
    """按父目录 + 文件名读，走端口（坏文件当没有）。

    **不要在这里强制成 dict**：`canary-last.json` 本来就是一个 list。
    第一版写了 `return d if isinstance(d, dict) else {}`，于是金丝雀结果
    永远读成空，⑤ regression 对每一次成功的尝试都报"结果缺失"——
    一个"为了稳妥"的类型收窄，制造了一整类假警报。
    """
    return JsonState(p.parent).read(p.name, {})


def _looks_like_file(s: str) -> bool:
    t = str(s or "").strip().rstrip("/")
    if not t or t.endswith("/"):
        return False
    n = Path(t).name
    return bool(n) and n not in (".", "..") and (
        n.lower().endswith(_FILE_SUFFIXES) or "." in n)


def _archive_rows() -> dict[str, dict]:
    """attempt id -> 档案记录（只读最近 14 天，够覆盖 attempts 目录）。"""
    out: dict[str, dict] = {}
    if not ARCHIVE.is_dir():
        return out
    port = JsonState(ARCHIVE)
    for f in sorted(ARCHIVE.glob("*.jsonl"))[-14:]:
        for r in port.read_lines(f.name) or []:
            if isinstance(r, dict) and r.get("attempt"):
                out[str(r["attempt"])] = r
    return out


def _check_attempt_propose(d: Path, add) -> tuple:
    # ① propose -------------------------------------------------------
    prop = _read_json(d / "proposal.json")
    kind = prop.get("kind")
    add("① propose", bool(prop), "" if prop else "proposal.json 缺失或读不出来")
    if prop:
        tg = prop.get("targets") or []
        if kind in ("code", "system"):
            add("① propose", bool(tg), "kind=%s 但 targets 为空" % kind)
            bad = [str(t.get("dest") or "") for t in tg
                   if not _looks_like_file(str(t.get("dest") or ""))]
            add("① propose", not bad,
                "dest 不是文件路径：%s" % (bad[:3] or ""))
    return prop, kind


def _check_attempt_implement(d: Path, prop: dict, kind, add) -> None:
    # ② implement -----------------------------------------------------
    impl_out = d / "impl_output.txt"
    _rc = ""
    if impl_out.exists():
        _first = impl_out.read_text(
            encoding="utf-8", errors="replace").splitlines()[:1]
        _rc = (_first[0].strip() if _first else "")
    # rc 要一起打出来：`rc=-15` 是**被信号杀掉**（换我手动重启推进器就会这样），
    # `rc=124` 是超时，`rc=0` 却没产物才是实现者真的空转了。
    # 三种情况处置完全不同，只写"产物没出现"会让读者以为是同一件事。
    add("② implement", impl_out.exists(),
        "" if impl_out.exists() else
        "impl_output.txt 缺失（rc/输出没落盘，失败时查不出原因）")
    add("② implement", bool(_rc), "impl_output.txt 里没有 rc 行")

    art = d / "artifact"
    declared = {Path(str(t.get("artifact") or "")).name
                for t in (prop.get("targets") or []) if t.get("artifact")}
    if kind in ("code", "system") and declared:
        got = {p.name for p in art.rglob("*")
               if p.is_file()} if art.is_dir() else set()
        missing = sorted(declared - got)
        add("② implement", not missing,
            "声明的产物没出现：%s（%s，实际有 %s）"
            % (missing, _rc or "rc 未知", sorted(got)[:4]))


def _check_attempt_audit(d: Path, add) -> None:
    # ③ audit ---------------------------------------------------------
    vd = _read_json(d / "verdict.json")
    if not isinstance(vd, dict):
        vd = {}
    if vd:
        v = str(vd.get("verdict") or "?")
        add("③ audit", v in ("pass", "reject"),
            f"verdict={v}（error 说明裁判没做出判断）")
        if v == "reject":
            add("③ audit", bool(vd.get("reasons") or vd.get("defects")),
                "reject 但没写理由")
        # 跨家族：同家族等于自审
        aud_f = str(vd.get("auditor_family") or "")
        impl_model = ""
        try:
            impl_model = (d / "model.txt").read_text(
                encoding="utf-8").strip()
        except OSError:  # noqa: swallow（没有 model.txt 就是查不出实现者，跳过这条断言）
            pass
        if aud_f and impl_model:
            # 只比"名字里带不带同一个家族词"，不追求精确——精确的在 checker 里
            add("③ audit", aud_f.lower() not in impl_model.lower(),
                f"裁判家族 {aud_f} 出现在实现者模型名 {impl_model} 里（疑似自审）")
    else:
        add("③ audit", False, "verdict.json 缺失（裁判没跑或结果没落盘）")


def _check_attempt_integrate(rec: dict, add) -> None:
    # ④ integrate -----------------------------------------------------
    if rec:
        integrated = bool(rec.get("integrated"))
        why = str(rec.get("why_not") or "")
        add("④ integrate", integrated or bool(why),
            "没落地也没写 why_not（失败原因丢了）")
    else:
        add("④ integrate", False, "档案里没有这次尝试（归档环节断了）")


def _check_attempt_regression(rec: dict, add) -> None:
    # ⑤ regression ----------------------------------------------------
    if rec and rec.get("integrated"):
        canary = _read_json(LIFE / "canary-last.json")
        rows = canary if isinstance(canary, list) else (canary.get("rows") or [])
        bad = [r.get("id") for r in rows if not r.get("ok")]
        add("⑤ regression", bool(rows) and not bad,
            f"金丝雀有失败项：{bad}" if bad else "金丝雀结果缺失")
    elif rec:
        add("⑤ regression", True, "（没落地，不需要回归）")


def _check_attempt_archive(rec: dict, add) -> None:
    # ⑥ archive -------------------------------------------------------
    if rec:
        add("⑥ archive",
            bool(rec.get("finding")) or rec.get("kind") == "manual",
            "finding id 没记（按 id 退避会失效）")
        add("⑥ archive", bool(rec.get("finding_title")),
            "finding_title 没记（按标题退避会失效）")
        add("⑥ archive", bool(rec.get("verdict")), "verdict 没记")


def check_attempt(aid: str, rec: dict) -> list[tuple[str, bool, str]]:
    """返回 [(阶段, 是否通过, 说明)]。"""
    d = ATTEMPTS / aid
    out: list[tuple[str, bool, str]] = []

    def add(stage: str, ok: bool, why: str = "") -> None:
        out.append((stage, ok, why))

    prop, kind = _check_attempt_propose(d, add)
    _check_attempt_implement(d, prop, kind, add)
    _check_attempt_audit(d, add)
    _check_attempt_integrate(rec, add)
    _check_attempt_regression(rec, add)
    _check_attempt_archive(rec, add)
    return out

def _attempt_end(r: dict) -> str:
    return ("integrated" if r.get("integrated")
            else (r.get("verdict") or ("无档案" if not r else "?")))


def _print_attempt(aid: str, rows: list[tuple[str, bool, str]], r: dict,
                   quiet: bool, ok_all: bool) -> None:
    # **"流程完整"和"改动落地"是两个问题。** 一次被 reject 的尝试
    # 可能每一阶段的契约都守住了（该落的盘都落了、该写的理由都写了）
    # ——那说明流程是通的，只是内容没通过。把结局单独打出来，
    # 免得读者把 ✓ 看成"这次成功了"。
    end = _attempt_end(r)
    print(f"\n{'✓' if ok_all else '✗'} {aid}   结局={end}")
    for stage, ok, why in rows:
        if ok and quiet:
            continue
        print(f"   {'✓' if ok else '✗'} {stage:<14}{'' if ok else why}")


def _print_summary(total: int, failed: int, by_stage: dict) -> None:
    print("\n" + "=" * 58)
    print(f"尝试 {total} 次：完整通过 {total - failed}，有断点 {failed}")
    if by_stage:
        print(f"\n{'阶段':<16}{'通过':>6}{'失败':>6}")
        for stage in sorted(by_stage):
            ok, bad = by_stage[stage]
            flag = "" if bad == 0 else "  ← 这里在漏"
            print(f"{stage:<16}{ok:>6}{bad:>6}{flag}")


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="flow-check")
    ap.add_argument("--n", type=int, default=10)
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()

    if not ATTEMPTS.is_dir():
        print(f"没有 {ATTEMPTS}")
        return 1
    dirs = sorted((p for p in ATTEMPTS.iterdir() if p.is_dir()),
                  key=lambda p: p.stat().st_mtime, reverse=True)
    if not a.all:
        dirs = dirs[:a.n]

    recs = _archive_rows()
    total = failed = 0
    by_stage: dict[str, list[int]] = {}
    for d in reversed(dirs):                       # 时间正序，读起来顺
        aid = d.name
        rows = check_attempt(aid, recs.get(aid) or {})
        if not rows:
            continue
        ok_all = all(ok for _, ok, _ in rows)
        total += 1
        if not ok_all:
            failed += 1
        for stage, ok, _why in rows:
            s = by_stage.setdefault(stage, [0, 0])
            s[0 if ok else 1] += 1
        if not a.quiet or not ok_all:
            _print_attempt(aid, rows, recs.get(aid) or {}, a.quiet, ok_all)

    _print_summary(total, failed, by_stage)
    return 0 if failed == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
