"""闸门候选队列：把可自动检查的教训转成待人工审批的闸门候选（append-only JSONL）。"""

from __future__ import annotations

import hashlib
import json
import keyword
import os
import re
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from agent_stack.ops import learned_gates as _LEARNED_GATES
from agent_stack.ports import filelock as FILELOCK
from agent_stack.runtime.paths import life_dir as _default_life_dir
from agent_stack.runtime.paths import topics_dir as _default_topics_dir

SCHEMA = "gate_candidate_v1"
QUEUE_FILE = "gate-candidates.jsonl"
KINDS = ("test", "lint", "arch", "doc", "verify")
STATUSES = ("pending", "approved", "rejected")
_DECISIONS = ("approved", "rejected")
_LIVE_SAMPLE_ROOTS = ("src/agent_stack", "scripts")
_FAULT_SAMPLE_KEYS = ("fault_samples", "positive_samples", "positive")
_SPEC_SAMPLE_KEYS = ("fault_samples", "positive_samples", "positive",
                    "examples", "live_samples")
_IDENT_RE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$")
_DOTTED_RE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")
_IMPORT_RE = re.compile(
    r"(?:from|import)\s+([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)")
_FILE_SUFFIX_RE = re.compile(
    r"\.(?:py|md|json|ya?ml|txt|sh|toml|cfg|ini|csv)$", re.I)
_FORBID_CUE_RE = re.compile(
    r"禁止|不得|不要|严禁|禁用|不允许|不能用|forbid|ban", re.I)
_REQUIRE_CUE_RE = re.compile(
    r"配对|成对|finally|try/finally|with 上下文|上下文管理|保护", re.I)
_PAIR_RE = re.compile(
    r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?)\s*(?:必须|需要|应当)?\s*"
    r"(?:配对|搭配|关闭|释放)[^\w\n]{0,16}"
    r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?)", re.I)


def _ts() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def queue_path(life_dir=None) -> Path:
    root = Path(life_dir) if life_dir else Path(_default_life_dir())
    return root / QUEUE_FILE


@contextmanager
def _locked(path: Path, *, exclusive: bool):
    lock = path.with_suffix(path.suffix + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a+") as lf:
        FILELOCK.lock(lf, exclusive=exclusive)
        try:
            yield
        finally:
            FILELOCK.unlock(lf)


def _rows(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    out: list[dict] = []
    text = path.read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:  # noqa: swallow（队列坏行跳过，不因一行脏数据丢整条队列）
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _fold(rows: list[dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for row in rows:
        cid = str(row.get("id") or "").strip()
        if cid:
            out[cid] = {**out.get(cid, {}), **row}
    return out


def _append(path: Path, obj: dict) -> None:
    line = json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def _evidence(evidence) -> list[str]:
    if isinstance(evidence, str):
        evidence = [evidence]
    if not isinstance(evidence, (list, tuple)):
        return []
    return [str(e).strip()[:200] for e in evidence if str(e).strip()][:4]


def _as_samples(value, *, item_limit=2000, count=10) -> list[str]:
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, (list, tuple)):
        values = list(value)
    else:
        return []
    out: list[str] = []
    for item in values:
        text = str(item).strip()
        if text:
            out.append(text[:item_limit])
        if len(out) >= count:
            break
    return out


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def collect_source_samples(roots=None, *, root=None) -> list[tuple[str, str]]:
    """扫描现役源码目录，返回 (绝对路径, 源码文本) 列表，跳过 __pycache__。"""
    base = Path(root) if root else _repo_root()
    dirs = tuple(roots) if roots else _LIVE_SAMPLE_ROOTS
    items: list[tuple[str, str]] = []
    for rel in dirs:
        directory = Path(rel)
        if not directory.is_absolute():
            directory = base / directory
        if not directory.is_dir():
            continue
        for path in sorted(directory.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:  # noqa: swallow（单个现役源码读不到就跳过，不阻断存量误报扫描）
                continue
            items.append((str(path), text))
    return items


def make_candidate(*, kind, target, description, principle="", category="",
                   topic="", source="", evidence=None, fingerprint="",
                   rule_spec=None, fault_samples=None) -> dict:
    kind = str(kind or "").strip().lower()
    target = str(target or "").strip()
    description = str(description or "").strip()
    if kind not in KINDS:
        raise ValueError(f"kind 非法：{kind!r}（允许 {'/'.join(KINDS)}）")
    if not target:
        raise ValueError("target 不能为空")
    if not description:
        raise ValueError("description 不能为空")
    topic = str(topic or "").strip()
    fingerprint = str(fingerprint or "").strip()
    key = {"kind": kind, "target": target}
    if fingerprint:
        key["fingerprint"] = fingerprint
    else:
        key.update(description=description, topic=topic)
    cid = "gc-" + hashlib.sha256(
        json.dumps(key, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:12]
    candidate = {
        "schema": SCHEMA,
        "id": cid,
        "kind": kind,
        "target": target,
        "description": description,
        "principle": str(principle or "").strip()[:240],
        "category": str(category or "").strip(),
        "topic": topic,
        "source": str(source or "").strip(),
        "evidence": _evidence(evidence),
        "fingerprint": fingerprint,
        "status": "pending",
        "created_at": _ts(),
    }
    if rule_spec is not None:
        candidate["rule_spec"] = rule_spec
    faults = _as_samples(fault_samples)
    if faults:
        candidate["fault_samples"] = faults
    return candidate


def load_candidates(*, life_dir=None) -> list[dict]:
    path = queue_path(life_dir)
    if not path.is_file():
        return []
    with _locked(path, exclusive=False):
        rows = _rows(path)
    items = list(_fold(rows).values())
    items.sort(key=lambda r: (str(r.get("created_at") or ""),
                              str(r.get("id") or "")))
    return items


def _hard_fail_reason(verified) -> str | None:
    if not isinstance(verified, dict):
        return None
    if verified.get("rule_errors"):
        return "invalid_rule"
    if verified.get("false_positives"):
        return "false_positives"
    if verified.get("missed"):
        return "missed_fault_samples"
    return None


def _collect_fault_samples(candidate, explicit) -> list[str]:
    if explicit is not None:
        return _as_samples(explicit)
    if not isinstance(candidate, dict):
        return []
    for key in _FAULT_SAMPLE_KEYS:
        samples = _as_samples(candidate.get(key))
        if samples:
            return samples
    spec = candidate.get("rule_spec")
    if isinstance(spec, dict):
        for key in ("positive", "examples", "fault_samples"):
            samples = _as_samples(spec.get(key))
            if samples:
                return samples
    return []


def _collect_live_items(candidate, *, live_samples, live_root,
                        live_roots) -> list:
    if live_samples is not None:
        return list(live_samples)
    roots = list(live_roots) if live_roots is not None else None
    if live_root is not None:
        roots = [live_root] + (roots or [])
    if roots is not None:
        return collect_source_samples(roots)
    if isinstance(candidate, dict) and candidate.get("live_samples"):
        return list(candidate["live_samples"])
    return collect_source_samples()


def _evaluate_verification(cand, spec, *, fault_samples, live_samples,
                           detector) -> dict:
    token = str(cand.get("fingerprint") or "").strip() \
        or str(cand.get("target") or "").strip()
    rule_errors: list[str] = []
    rule_hit = None
    if isinstance(spec, dict):
        rule_errors = _LEARNED_GATES.validate_rule(spec)
        if not rule_errors:
            def _rule_hit(text, path=None, _spec=spec):
                return bool(_LEARNED_GATES.check_source(text, path, [_spec]))
            rule_hit = _rule_hit

    def _token_hit(text, path=None):
        return bool(token) and token in str(text)

    if callable(detector):
        def hit(text, path=None):
            return bool(detector(text))
    elif rule_hit is not None:
        hit = rule_hit
    else:
        hit = _token_hit

    faults = _as_samples(fault_samples)
    lives: list[tuple[str | None, str]] = []
    for item in live_samples or []:
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            path, text = str(item[0]), str(item[1])
        else:
            path, text = None, str(item)
        if text.strip():
            lives.append((path, text))

    missed = [text[:80] for text in faults if not hit(text)]
    false_pos = [text[:80] for _path, text in lives if hit(text, _path)]
    verified = {
        "schema": "gate_candidate_verify_v1",
        "ok": bool(faults or lives) and not missed and not false_pos,
        "fault_samples": len(faults), "live_samples": len(lives),
        "missed": missed[:3], "false_positives": false_pos[:3]}
    if isinstance(spec, dict):
        verified["rule_id"] = str(spec.get("id") or "")
        verified["rule_valid"] = not rule_errors
        if rule_errors:
            verified["ok"] = False
            verified["rule_errors"] = rule_errors[:5]
    if not faults and not lives:
        verified["why"] = "无样本可验真（需至少 1 条故障样本或存量样本）"
    elif rule_errors:
        verified["why"] = "rule_spec 非法：" + "；".join(rule_errors[:3])
    return verified


def _reject_record(cid, reason, verified) -> tuple[dict, bool]:
    return ({"id": cid, "rejected": True, "accepted": False,
             "reason": reason, "verified": verified}, False)


def derive_fault_samples(spec) -> list[str]:
    """按已校验规则的算子构造最小故障正例，供双盲验真的正例侧使用。"""
    if not isinstance(spec, dict) or _LEARNED_GATES.validate_rule(spec):
        return []
    op = spec.get("op")
    params = spec.get("params") or {}
    if op == "forbid_ast_call":
        target = str(params.get("target") or "").strip()
        if not target:
            return []
        head = f"import {target.split('.')[0]}\n" if "." in target else ""
        return [f"{head}{target}('x')\n"]
    if op == "forbid_import_prefix":
        prefix = str(params.get("prefix") or "").strip()
        return [f"import {prefix}\n"] if prefix else []
    if op == "require_ast_call_with":
        call = str(params.get("call") or "").strip()
        return [f"{call}('x')\n"] if call else []
    return []


def _auto_verify_on_record(candidate, *, fault_samples, live_samples,
                           live_root, live_roots, auto_verify):
    if not auto_verify or not isinstance(candidate, dict):
        return None
    spec = candidate.get("rule_spec")
    if not isinstance(spec, dict):
        return None
    existing = candidate.get("verified")
    if isinstance(existing, dict):
        if existing.get("ok"):
            return None
        reason = _hard_fail_reason(existing)
        if reason:
            return _reject_record(candidate.get("id"), reason, existing)
        return None
    faults = _collect_fault_samples(candidate, fault_samples)
    derived = False
    if not faults:
        faults = derive_fault_samples(spec)
        derived = bool(faults)
    lives = _collect_live_items(
        candidate, live_samples=live_samples, live_root=live_root,
        live_roots=live_roots)
    verified = _evaluate_verification(
        candidate, spec, fault_samples=faults, live_samples=lives,
        detector=None)
    if derived:
        verified["fault_samples_derived"] = True
    if not faults and not verified.get("rule_errors"):
        verified["ok"] = False
        verified["why"] = "缺少故障正例样本，双盲验真正例侧未命中"
    reason = _hard_fail_reason(verified)
    if reason:
        return _reject_record(candidate.get("id"), reason, verified)
    candidate["verified"] = verified
    return None


def record_candidate(candidate, *, life_dir=None, fault_samples=None,
                     live_samples=None, live_root=None, live_roots=None,
                     auto_verify=True) -> tuple[dict, bool]:
    cid = str(candidate.get("id") or "").strip() \
        if isinstance(candidate, dict) else ""
    if isinstance(candidate, dict):
        rejection = _auto_verify_on_record(
            candidate, fault_samples=fault_samples,
            live_samples=live_samples, live_root=live_root,
            live_roots=live_roots, auto_verify=auto_verify)
        if rejection is not None:
            return rejection
    path = queue_path(life_dir)
    with _locked(path, exclusive=True):
        folded = _fold(_rows(path))
        if cid and cid in folded:
            return folded[cid], False
        _append(path, candidate)
    return candidate, True


def decide(candidate_id, decision, *, by="", note="", life_dir=None,
           config_path=None, mount_learned=True) -> dict | None:
    if decision not in _DECISIONS:
        raise ValueError(f"decision 非法：{decision!r}（只允许 approved/rejected）")
    path = queue_path(life_dir)
    if not path.is_file():
        return None
    with _locked(path, exclusive=True):
        cur = _fold(_rows(path)).get(str(candidate_id or "").strip())
        if not cur or cur.get("status") != "pending":
            return None
        updated = {
            **cur,
            "status": decision,
            "decided_at": _ts(),
            "decided_by": str(by or "").strip() or "cli",
            "decision_note": str(note or "").strip()[:300],
        }
        _append(path, updated)
    if decision == "approved" and mount_learned:
        try:
            mounted_on_approve(updated, config_path=config_path)
        except Exception:  # noqa: swallow（规则挂载是批准后的附加动作，失败不得影响队列状态）
            pass
    return updated


def verify_candidate(candidate, *, fault_samples=None, live_samples=None,
                     detector=None, life_dir=None, rule_spec=None) -> dict:
    """静态规则候选验真：正例必拦 + 存量 0 误报，结果以 verified 字段入队。"""
    cand = candidate if isinstance(candidate, dict) else {}
    spec = rule_spec if isinstance(rule_spec, dict) else cand.get("rule_spec")
    verified = _evaluate_verification(
        cand, spec, fault_samples=fault_samples,
        live_samples=live_samples, detector=detector)
    if cand.get("id") and (verified["fault_samples"]
                           or verified["live_samples"]):
        record_candidate({**cand, "verified": verified}, life_dir=life_dir)
    return verified


def mounted_on_approve(candidate, *, config_path=None) -> dict:
    """验真通过且已批准时幂等挂载声明式规则；任何失败都返回结果而不抛异常。"""
    cand = candidate if isinstance(candidate, dict) else {}
    spec = cand.get("rule_spec")
    if not isinstance(spec, dict):
        return {"mounted": False, "ok": False, "reason": "no_rule_spec"}
    if cand.get("status") != "approved":
        return {"mounted": False, "ok": False, "reason": "not_approved"}
    verified = cand.get("verified")
    if not isinstance(verified, dict) or not verified.get("ok"):
        return {"mounted": False, "ok": False, "reason": "not_verified"}
    mount_spec = {
        key: value for key, value in spec.items()
        if key not in _SPEC_SAMPLE_KEYS}
    try:
        result = _LEARNED_GATES.upsert_rule(config_path, mount_spec)
    except _LEARNED_GATES.LearnedGateConfigError as exc:
        return {"mounted": False, "ok": False, "reason": "invalid_rule",
                "error": str(exc)[:200]}
    except OSError as exc:
        return {"mounted": False, "ok": False, "reason": "write_failed",
                "error": str(exc)[:200]}
    return {"mounted": True, "ok": True, "reason": "mounted", **result}


def _clean_ident(value) -> str:
    text = str(value or "").strip().strip("`'\"")
    if not _IDENT_RE.match(text) or keyword.iskeyword(text.split(".")[0]):
        return ""
    return text


def _first_code_dotted(text: str) -> str:
    for match in _DOTTED_RE.finditer(str(text or "")):
        token = match.group(0)
        if not _FILE_SUFFIX_RE.search(token):
            return token
    return ""


def _import_prefix_from(text: str) -> str:
    match = _IMPORT_RE.search(str(text or ""))
    return match.group(1) if match else ""


def _paired_call_from(text: str) -> str:
    match = _PAIR_RE.search(str(text or ""))
    return match.group(2) if match else ""


def _rule_id(op: str, seed: str) -> str:
    digest = hashlib.sha256(str(seed or op).encode("utf-8")).hexdigest()[:10]
    short = op.replace("forbid_", "no-").replace("require_", "req-")
    return f"auto-{short}-{digest}"


def _infer_op(blob: str, check: dict, params: dict) -> str:
    hint = str(check.get("op") or params.get("op") or "").strip()
    if hint:
        return hint
    if (_REQUIRE_CUE_RE.search(blob) or check.get("paired_call")
            or check.get("protect") or params.get("paired_call")
            or params.get("protect")):
        return "require_ast_call_with"
    if (check.get("pattern") or params.get("pattern")
            or re.search(r"正则|regex", blob, re.I)):
        return "forbid_token_regex"
    if re.search(r"导入|import", blob, re.I):
        return "forbid_import_prefix"
    if _FORBID_CUE_RE.search(blob) or re.search(r"调用|call", blob, re.I):
        return "forbid_ast_call"
    return ""


def synthesize_rule_spec(*, rule_spec=None, check=None, target="",
                         description="", principle="", op="", params=None,
                         rule_id="", fix_guide="") -> tuple[dict | None, str | None]:
    """从显式 rule_spec 或 check/description/target 合成合法规则；无法合成返回 (None, 原因)。"""
    check = check if isinstance(check, dict) else {}
    if rule_spec is not None and not isinstance(rule_spec, dict):
        return None, "rule_spec 必须是 JSON 对象"
    embedded = check.get("rule_spec")
    if embedded is not None and not isinstance(embedded, dict):
        return None, "check.rule_spec 必须是 JSON 对象"
    explicit = rule_spec if isinstance(rule_spec, dict) else embedded
    if explicit is not None:
        spec = dict(explicit)
        if not str(spec.get("id") or "").strip():
            spec["id"] = _rule_id(str(spec.get("op") or ""),
                                  str(spec.get("params") or ""))
        if not str(spec.get("fix_guide") or "").strip():
            spec["fix_guide"] = str(
                fix_guide or description or "按规则要求修改").strip()
        errors = _LEARNED_GATES.validate_rule(spec)
        if errors:
            return None, "rule_spec 非法：" + "；".join(errors[:3])
        return spec, None

    raw_params = params if isinstance(params, dict) else check.get("params")
    p = dict(raw_params) if isinstance(raw_params, dict) else {}
    cue_blob = " ".join(str(x) for x in (target, description))
    name_blob = " ".join(str(x) for x in (description, principle))
    chosen = str(op or check.get("op") or "").strip() or _infer_op(
        cue_blob, check, p)
    if chosen not in _LEARNED_GATES.RULE_OPS:
        return None, "无法从教训可靠推断规则算子（缺显式 rule_spec/op/参数）"

    if chosen == "forbid_ast_call":
        call = str(p.get("target") or "").strip() or _clean_ident(target)
        if not call:
            call = _first_code_dotted(name_blob)
        if not call:
            return None, "forbid_ast_call 缺少可识别的调用目标"
        p["target"] = call
    elif chosen == "forbid_import_prefix":
        prefix = str(p.get("prefix") or "").strip() or _clean_ident(target)
        if not prefix:
            prefix = _import_prefix_from(name_blob)
        if not prefix:
            return None, "forbid_import_prefix 缺少可识别的模块前缀"
        p["prefix"] = prefix
        if not p.get("paths"):
            p["paths"] = list(_LIVE_SAMPLE_ROOTS)
    elif chosen == "forbid_token_regex":
        pattern = str(p.get("pattern") or check.get("pattern") or "").strip()
        if not pattern:
            return None, "forbid_token_regex 缺少可编译的 pattern"
        p["pattern"] = pattern
    else:
        call = str(p.get("call") or "").strip() or _clean_ident(target)
        if not call:
            return None, "require_ast_call_with 缺少 call"
        p["call"] = call
        paired = str(p.get("paired_call") or "").strip()
        protect = p.get("protect")
        if not paired and not protect:
            paired = _paired_call_from(name_blob)
        if not paired and not protect:
            return None, "require_ast_call_with 需要 paired_call 或 protect"
        if paired:
            p["paired_call"] = paired
        if protect:
            p["protect"] = protect

    label = str(target or p.get("target") or p.get("prefix")
                or p.get("pattern") or p.get("call") or chosen)
    guide = str(fix_guide or check.get("fix_guide") or description
                or "").strip()
    if not guide:
        if chosen == "forbid_import_prefix":
            guide = f"移除或替换对 {label} 的导入"
        elif chosen == "forbid_token_regex":
            guide = f"改写命中 {label} 的代码"
        elif chosen == "require_ast_call_with":
            guide = f"为 {label} 补上配对调用或保护结构"
        else:
            guide = f"移除或替换违规调用 {label}"
    spec = {
        "id": rule_id or _rule_id(chosen, label),
        "op": chosen,
        "params": p,
        "fix_guide": guide[:400],
    }
    errors = _LEARNED_GATES.validate_rule(spec)
    if errors:
        return None, "合成 rule_spec 非法：" + "；".join(errors[:3])
    return spec, None


def format_table(rows) -> str:
    items = [r for r in (rows or []) if isinstance(r, dict)]
    if not items:
        return "（无）"
    cols = ("id", "status", "kind", "topic", "target", "description")
    cells = [[" ".join(str(r.get(c) or "-").split()) or "-" for c in cols]
             for r in items]
    widths = [max(len(c), *(len(row[i]) for row in cells))
              for i, c in enumerate(cols)]

    def _line(vals) -> str:
        return "  ".join(v.ljust(w) for v, w in zip(vals, widths)).rstrip()

    out = [_line(cols), _line("-" * w for w in widths)]
    out += [_line(row) for row in cells]
    counts = " / ".join(f"{s} {sum(1 for r in items if r.get('status') == s)}"
                        for s in STATUSES)
    out.append(f"共 {len(items)} 条：{counts}")
    return "\n".join(out)


def _topics_root(topics_dir) -> Path:
    if topics_dir:
        return Path(topics_dir)
    env = os.environ.get("AGENT_STACK_TOPICS")
    return Path(env).expanduser() if env else Path(_default_topics_dir())


def scan_repeated_defects(topics_dir=None, *, min_count=2, life_dir=None,
                          apply=True) -> list[dict]:
    root = _topics_root(topics_dir)
    seen: dict[str, dict] = {}
    for attempt_file in sorted(root.glob("*/attempts.jsonl")):
        topic = attempt_file.parent.name
        try:
            text = attempt_file.read_text(encoding="utf-8", errors="replace")
        except OSError:  # noqa: swallow（单个 topic 账本读不到就跳过，不影响其他 topic 的缺陷聚合）
            continue
        for raw in text.splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                row = json.loads(raw)
            except json.JSONDecodeError:  # noqa: swallow（坏 attempts 行跳过，半截行不当缺陷计数）
                continue
            if not isinstance(row, dict):
                continue
            fp = str(row.get("defect_fingerprint") or "").strip()
            if not fp:
                continue
            agg = seen.setdefault(fp, {"topics": set(), "count": 0,
                                       "gates": set()})
            agg["topics"].add(topic)
            agg["count"] += 1
            gate = str(row.get("gate") or "").strip()
            if gate:
                agg["gates"].add(gate)
    out: list[dict] = []
    for fp in sorted(seen):
        agg = seen[fp]
        topics = sorted(agg["topics"])
        if len(topics) < min_count:
            continue
        gates = ",".join(sorted(agg["gates"])) or "-"
        desc = (f"缺陷指纹 {fp} 在 {len(topics)} 个主题中重复出现"
                f"（共 {agg['count']} 次，gate: {gates}），应转为自动检查")
        cand = make_candidate(
            kind="test", target=f"defect:{fp}", description=desc,
            source="scan:repeated_defects",
            evidence=[f"topics:{','.join(topics)}"[:200]], fingerprint=fp)
        cid, created = cand["id"], False
        if apply:
            rec, created = record_candidate(cand, life_dir=life_dir)
            cid = rec["id"]
        out.append({"fingerprint": fp, "topic_count": len(topics),
                    "topics": topics, "candidate_id": cid, "created": created})
    return out


__all__ = ["SCHEMA", "QUEUE_FILE", "KINDS", "STATUSES", "queue_path",
           "make_candidate", "record_candidate", "load_candidates", "decide",
           "format_table", "scan_repeated_defects", "verify_candidate",
           "mounted_on_approve", "synthesize_rule_spec",
           "collect_source_samples", "derive_fault_samples"]
