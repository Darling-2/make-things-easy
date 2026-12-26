#!/usr/bin/env python3
"""技能生命周期 CLI —— 草稿 / 独立审查 / 版本发布 / 回滚 / 归档 / pin / 策展。

设计口径与 `src/agent_stack/flow/skill_curator.py` 一致：
  · 默认读 `<life>/skills`（`AGENT_STACK_SKILLS_DIR` 可覆盖）；内置 `skills/`
    只读兜底，供 `list`/`get` 展示；
  · 失败非零退出并在 stderr 写 `error: <code>: <message>`；
  · `--json` 输出与 Python API 同名字段，供控制台/CI/外部 agent 调用。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_SRC = _HERE.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from agent_stack.flow import skill_curator as SC  # noqa: E402


def _print_json(data) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True))


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--skills-dir", default="",
                   help="技能根目录（默认 AGENT_STACK_SKILLS_DIR 或 <life>/skills）")
    p.add_argument("--json", action="store_true", help="输出 JSON")


def _root(args) -> str | None:
    return args.skills_dir or None


def cmd_list(args) -> int:
    out = SC.scan(skills_dir=_root(args))
    if args.json:
        _print_json(out)
        return 0
    for row in out["skills"]:
        pin = " [pinned]" if row["pinned"] else ""
        stub = " (stub→guide)" if row["stub"] else ""
        print(f"{row['name']:<24} {row['source']:<7} v{row['version']:<10} "
              f"{row['age_days']:>6}d{pin}{stub}")
    if out["errors"]:
        for err in out["errors"]:
            print(f"! {err['path']}: {err['reason']}", file=sys.stderr)
    return 0


def cmd_get(args) -> int:
    out = SC.get(args.name, version=args.version, skills_dir=_root(args))
    if args.json:
        _print_json(out)
    else:
        print(out["content"])
    return 0


def cmd_draft(args) -> int:
    if args.content_file:
        content = Path(args.content_file).read_text(encoding="utf-8")
    elif args.content is not None:
        content = args.content
    else:
        raise SC.CuratorError("content_required",
                              "draft 需要 --content-file 或 --content")
    evidence = list(args.evidence or [])
    provenance = {}
    if evidence:
        provenance["evidence"] = evidence
    if args.topic:
        provenance["topic"] = args.topic
    out = SC.draft(args.name, content, author=args.author,
                   provenance=provenance, topic=args.topic,
                   skills_dir=_root(args))
    if args.json:
        _print_json(out)
    else:
        print(f"已起草 {out['name']} sha256={out['sha256'][:12]} "
              f"（等待独立审查：agent-stack skills review {out['name']} "
              "--checker <人> --verdict pass）")
    return 0


def cmd_review(args) -> int:
    out = SC.review(args.name, checker=args.checker, verdict=args.verdict,
                    note=args.note, skills_dir=_root(args))
    if args.json:
        _print_json(out)
    else:
        print(f"{out['name']} 审查结论：{out['verdict']}（checker={out['checker']}）")
    return 0


def cmd_publish(args) -> int:
    out = SC.publish(args.name, version=args.version, actor=args.actor,
                     skills_dir=_root(args))
    if args.json:
        _print_json(out)
    else:
        print(f"已发布 {out['name']} v{out['version']} sha256={out['sha256'][:12]} "
              f"→ {out['path']}")
        if out.get("archived_previous"):
            print(f"  旧版已归档：{out['archived_previous']['path']}")
    return 0


def cmd_rollback(args) -> int:
    out = SC.rollback(args.name, to_version=args.to_version, actor=args.actor,
                      skills_dir=_root(args))
    if args.json:
        _print_json(out)
    else:
        print(f"已回滚 {out['name']} → v{out['to_version']} "
              f"sha256={out['sha256'][:12]}（逐字节还原）")
    return 0


def cmd_archive(args) -> int:
    out = SC.archive(args.name, actor=args.actor, reason=args.reason,
                     skills_dir=_root(args))
    if args.json:
        _print_json(out)
    else:
        print(f"已归档 {out['name']} v{out['version']} → {out['archive_path']}")
    return 0


def cmd_pin(args) -> int:
    out = SC.pin(args.name, actor=args.actor, reason=args.reason,
                 skills_dir=_root(args))
    if args.json:
        _print_json(out)
    else:
        print(f"已 pin {out['name']}（发布/回滚/归档将被拒绝）")
    return 0


def cmd_unpin(args) -> int:
    out = SC.unpin(args.name, actor=args.actor, skills_dir=_root(args))
    if args.json:
        _print_json(out)
    else:
        print(f"已 unpin {out['name']}")
    return 0


def cmd_status(args) -> int:
    out = SC.status(args.name, skills_dir=_root(args))
    if args.json:
        _print_json(out)
    else:
        print(f"{out['name']}: pinned={out['pinned']} active={out['active']} "
              f"archives={len(out['archives'])} proposals={len(out['proposals'])}")
        if out.get("published"):
            print(f"  published v{out['published'].get('version')}")
        if out.get("draft"):
            print(f"  draft state={out['draft'].get('status')}")
    return 0


def cmd_curate(args) -> int:
    out = SC.curate(skills_dir=_root(args), stale_days=args.stale_days)
    if args.json:
        _print_json(out)
    else:
        if not out:
            print("没有新的归档提案")
        for p in out:
            print(f"{p['id']}  {p['name']}  {p['reason']}（需独立审查后 apply-archive）")
    return 0


def cmd_review_archive(args) -> int:
    out = SC.review_archive(args.proposal_id, checker=args.checker,
                            verdict=args.verdict, note=args.note,
                            skills_dir=_root(args))
    if args.json:
        _print_json(out)
    else:
        print(f"提案 {out['id']} 审查：{out['verdict']}（checker={out['checker']}）")
    return 0


def cmd_apply_archive(args) -> int:
    out = SC.apply_archive(args.proposal_id, actor=args.actor,
                           skills_dir=_root(args))
    if args.json:
        _print_json(out)
    else:
        print(f"已执行归档提案 {out['proposal_id']}：{out['name']} → "
              f"{out['archive_path']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="agent-stack skills",
                                 description="技能生命周期：草稿→审查→发布→回滚→归档")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list", help="列出内置与用户技能（含 pin/存根状态）")
    _common(p)
    p.set_defaults(fn=cmd_list)

    p = sub.add_parser("get", help="取权威技能正文（按版本取归档）")
    p.add_argument("name")
    p.add_argument("--version", default="", help="从归档取指定版本")
    _common(p)
    p.set_defaults(fn=cmd_get)

    p = sub.add_parser("draft", help="写技能草稿（带 provenance）")
    p.add_argument("name")
    p.add_argument("--content-file", default="")
    p.add_argument("--content", default=None)
    p.add_argument("--author", required=True)
    p.add_argument("--topic", default="")
    p.add_argument("--evidence", action="append", default=[])
    _common(p)
    p.set_defaults(fn=cmd_draft)

    p = sub.add_parser("review", help="独立检查草稿（checker 不能是作者）")
    p.add_argument("name")
    p.add_argument("--checker", required=True)
    p.add_argument("--verdict", required=True, choices=list(SC.VERDICTS))
    p.add_argument("--note", default="")
    _common(p)
    p.set_defaults(fn=cmd_review)

    p = sub.add_parser("publish", help="发布已通过审查的草稿（旧版先归档）")
    p.add_argument("name")
    p.add_argument("--version", required=True)
    p.add_argument("--actor", default="")
    _common(p)
    p.set_defaults(fn=cmd_publish)

    p = sub.add_parser("rollback", help="回滚到归档版本（逐字节还原）")
    p.add_argument("name")
    p.add_argument("--to-version", default="")
    p.add_argument("--actor", default="")
    _common(p)
    p.set_defaults(fn=cmd_rollback)

    p = sub.add_parser("archive", help="人工归档（移入 .archive，不删除）")
    p.add_argument("name")
    p.add_argument("--actor", required=True)
    p.add_argument("--reason", default="")
    _common(p)
    p.set_defaults(fn=cmd_archive)

    p = sub.add_parser("pin", help="钉住技能：拒绝发布/回滚/归档")
    p.add_argument("name")
    p.add_argument("--actor", default="")
    p.add_argument("--reason", default="")
    _common(p)
    p.set_defaults(fn=cmd_pin)

    p = sub.add_parser("unpin", help="解除 pin")
    p.add_argument("name")
    p.add_argument("--actor", default="")
    _common(p)
    p.set_defaults(fn=cmd_unpin)

    p = sub.add_parser("status", help="某技能的草稿/审查/发布/归档/提案状态")
    p.add_argument("name")
    _common(p)
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("curate", help="扫出 stale 技能并生成归档提案（不自动删）")
    p.add_argument("--stale-days", type=float, default=30.0)
    _common(p)
    p.set_defaults(fn=cmd_curate)

    p = sub.add_parser("review-archive", help="独立审查归档提案")
    p.add_argument("proposal_id")
    p.add_argument("--checker", required=True)
    p.add_argument("--verdict", required=True, choices=list(SC.VERDICTS))
    p.add_argument("--note", default="")
    _common(p)
    p.set_defaults(fn=cmd_review_archive)

    p = sub.add_parser("apply-archive", help="执行已批准的归档提案")
    p.add_argument("proposal_id")
    p.add_argument("--actor", default="curator")
    _common(p)
    p.set_defaults(fn=cmd_apply_archive)
    return ap


def main(argv=None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        return int(args.fn(args))
    except SC.CuratorError as exc:
        print(f"error: {exc.code}: {exc.message}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"error: invalid_argument: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: io_error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
