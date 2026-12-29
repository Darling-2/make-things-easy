#!/usr/bin/env python3
"""prompt-eval 回放器 —— 两种模式，一种口径。

离线（默认）
    conda run -n make-things-easy python docs/research/prompt-eval-20261229/eval/replay.py
    读 cases.json，用当前仓库的解析/归一/降级逻辑重放已存的模型返回，
    出指标表。**不调模型、不花钱、不碰运行态。** 这是"改了提示词/解析器
    之后，闸门行为变没变"的回归手段：同一批 response，换一版代码再跑一次，
    指标变了就是行为变了。

在线（显式 opt-in）
    conda run -n make-things-easy python docs/research/prompt-eval-20261229/eval/replay.py \
        --live --model <模型> [--out live.jsonl]
    把每条案例的**材料**按生产口径（ops.checker.gate_prompt 作 user prompt、
    GATE_SYS 作 system）组装成真实调用，发给指定模型，把返回落盘成 JSONL。
    它**不改路由、不改 frozen、不改生产配置**：只是拿同一份提示词去测一个
    模型，测完用 scorer 打分。要花钱、要凭据，所以默认不开。
    说明：`LLM.complete_json` 返回的是解析后的 dict（坏 JSON 会重试），
    因此落盘的 `response` 是规范化 JSON 文本，不是模型逐字原文。

落盘的 live JSONL 每行：
    {"id": ..., "role": ..., "gate": ..., "model": ..., "material": ...,
     "expected": {...}, "system": "<GATE_SYS>", "response": "<JSON 文本>",
     "prompt": "<system + user prompt 的可读全文>"}
之后不依赖模型也能重算指标：
    conda run -n make-things-easy python docs/research/prompt-eval-20261229/eval/replay.py \
        --input live.jsonl
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _repo_root() -> Path:
    """向上找仓库根（有 pyproject.toml 的那一层）。

    写死 parents[N] 的话，同一份脚本换个目录（eval/prompt_eval/ 与
    docs/research/<方向>/eval/）就跑不起来——评测装置要能被复制到任何位置。
    """
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file():
            return parent
    return here.parents[2]


ROOT = _repo_root()
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

HERE = Path(__file__).resolve().parent
DEFAULT_CASES = HERE / "cases.json"


def _load_cases(path: Path) -> list[dict]:
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    return list(doc.get("cases") or [])


def _filter_cases(cases: list[dict], only: str) -> list[dict]:
    if not only:
        return cases
    return [c for c in cases if only in str(c.get("id") or "")]


def _import_scorer():
    sys.path.insert(0, str(HERE))
    import scorer  # noqa: PLC0415  # 本地模块，放在路径就绪之后再导入
    return scorer


def _print_summary(summary: dict) -> None:
    print("\n== 汇总 ==")
    for key in sorted(summary):
        print("%-28s %s" % (key, summary[key]))


def _write_json(path: str, payload: dict) -> None:
    if not path:
        return
    Path(path).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")


def run_offline(cases_path: Path, only: str, degraded: bool,
                out: str) -> int:
    scorer = _import_scorer()
    cases = _filter_cases(_load_cases(cases_path), only)
    rows = [scorer.score_case(c, degraded=degraded) for c in cases]
    summary = scorer.aggregate(rows)
    for row in rows:
        status = " ".join(scorer.case_flags(row)) or "ok"
        print("%-32s %-9s %-8s %s" % (
            row["id"], row["role"], row["gate"],
            "ok" if status == "ok" else "see-scorer"))
    _print_summary(summary)
    _write_json(out, {"summary": summary, "rows": rows})
    return 0


def _live_prompt(GATE, case: dict) -> tuple[str, str]:
    gate = str(case.get("gate") or "execute")
    material = str(case.get("material") or "")
    body = GATE.gate_prompt(material, gate=gate)
    return body, GATE.GATE_SYS + "\n\n" + body


def run_live(cases_path: Path, only: str, model: str, out: str,
             timeout: int, max_tokens: int) -> int:
    from agent_stack.ops import checker as GATE
    from agent_stack import llm as LLM

    cases = _filter_cases(_load_cases(cases_path), only)
    records = []
    for case in cases:
        body, full = _live_prompt(GATE, case)
        raw = LLM.complete_json(body, kind="review", agent="checker",
                                 model=model, system=GATE.GATE_SYS,
                                 max_tokens=max_tokens, timeout=timeout)
        text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
        record = {
            "id": case.get("id"), "role": case.get("role"),
            "gate": case.get("gate") or "execute", "model": model,
            "material": case.get("material") or "",
            "expected": case.get("expected") or {},
            "system": GATE.GATE_SYS, "response": text,
            "prompt": full,
        }
        records.append(record)
        print("· %s → %d 字" % (case.get("id"), len(text)))
    target = Path(out)
    with target.open("w", encoding="utf-8") as fh:
        for row in records:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    print("\n已写 %s（%d 条）。打分：conda run -n make-things-easy python "
          "docs/research/prompt-eval-20261229/eval/replay.py --input %s"
          % (target, len(records), target))
    return 0


def _rescore_case(rec: dict) -> dict:
    return {
        "id": rec.get("id"), "role": rec.get("role") or "-",
        "gate": rec.get("gate"), "kind": "live",
        "material": rec.get("material") or rec.get("prompt") or "",
        "response": rec.get("response") or "",
        "expected": rec.get("expected") or {},
    }


def rescore(input_path: Path, degraded: bool, out: str) -> int:
    scorer = _import_scorer()
    rows = []
    for line in Path(input_path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(scorer.score_case(
                _rescore_case(json.loads(line)), degraded=degraded))
    summary = scorer.aggregate(rows)
    _print_summary(summary)
    _write_json(out, {"summary": summary, "rows": rows})
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="prompt-eval 回放器")
    ap.add_argument("--cases", default=str(DEFAULT_CASES))
    ap.add_argument("--input", default="", help="重算 live JSONL 的指标")
    ap.add_argument("--live", action="store_true", help="真调模型（要凭据、烧钱）")
    ap.add_argument("--model", default="", help="--live 时要测的模型")
    ap.add_argument("--out", default="", help="输出 JSON（LIVE 时是 JSONL）")
    ap.add_argument("--only", default="", help="只跑 id 含该子串的案例")
    ap.add_argument("--degraded", action="store_true",
                    help="按单家族降级口径（阈值 0.75）计算")
    ap.add_argument("--timeout", type=int, default=150)
    ap.add_argument("--max-tokens", type=int, default=8192)
    args = ap.parse_args(argv)

    if args.input:
        return rescore(Path(args.input), args.degraded, args.out)
    if args.live:
        if not args.model:
            sys.stderr.write("--live 必须给 --model（显式指定测哪个模型）。\n")
            return 2
        return run_live(Path(args.cases), args.only, args.model,
                        args.out or "live.jsonl", args.timeout, args.max_tokens)
    return run_offline(Path(args.cases), args.only, args.degraded, args.out)


if __name__ == "__main__":
    raise SystemExit(main())
