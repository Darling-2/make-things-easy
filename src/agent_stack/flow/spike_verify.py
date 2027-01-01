"""Two-stage offline spike verification (whitelist cache -> offline sandbox smoke) plus internal reuse lookup."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

__all__ = [
    "SPIKE_SCHEMA", "ALLOWED_HOSTS", "SNIPPETS_FILE", "LOCKFILE_DRAFT",
    "stage1_cache", "stage2_offline", "run_spike",
    "ingest_verified_snippet", "internal_reuse_block",
]

SPIKE_SCHEMA = "spike_verify_v1"
ALLOWED_HOSTS = frozenset({
    "github.com", "raw.githubusercontent.com", "api.github.com",
    "pypi.org", "files.pythonhosted.org", "arxiv.org",
    "docs.python.org", "python.org", "readthedocs.io",
})
_ALLOWED_SUFFIXES = (".python.org", ".readthedocs.io", ".github.com")
SNIPPETS_FILE = "verified_snippets.json"
LOCKFILE_DRAFT = "requirements.lock"
_PKG_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}"
    r"(?:\[[A-Za-z0-9_,.-]{1,80}\])?"
    r"(?:(?:==|>=|<=|~=|!=)[A-Za-z0-9._*-]{1,40})?$")
_WHEEL_RE = re.compile(r"^([A-Za-z0-9_.]+)-([^-]+)(?:-\d+)?-.*\.whl$")


def _allowed_source(url: str) -> bool:
    try:
        host = (urlparse(str(url or "")).hostname or "").lower()
    except ValueError:  # noqa: swallow（坏 URL 解析失败按非白名单处理）
        return False
    if not host:
        return False
    return host in ALLOWED_HOSTS or any(host.endswith(s) for s in _ALLOWED_SUFFIXES)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _shape_result(res) -> dict:
    if isinstance(res, dict):
        rc = res.get("rc", res.get("returncode", 1))
        return {"rc": int(rc), "out": str(res.get("out", res.get("stdout", "")) or ""),
                "err": str(res.get("err", res.get("stderr", "")) or "")}
    if isinstance(res, (tuple, list)) and res:
        rc = res[0]
        out = res[1] if len(res) > 1 else ""
        err = res[2] if len(res) > 2 else ""
        return {"rc": int(rc), "out": str(out or ""), "err": str(err or "")}
    rc = getattr(res, "returncode", getattr(res, "rc", 1))
    out = getattr(res, "stdout", "") or ""
    err = getattr(res, "stderr", "") or ""
    return {"rc": int(rc), "out": str(out), "err": str(err)}


def _exec(argv, cwd, timeout, runner=None, env=None) -> dict:
    if runner is not None:
        try:
            res = runner(argv, cwd, timeout)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（注入 runner 异常转失败结果，交给调用方判分流）
            return {"rc": 127, "out": "", "err": f"{type(exc).__name__}: {exc}"}
        return _shape_result(res)
    try:
        proc = subprocess.run(
            [str(x) for x in argv], cwd=str(cwd), capture_output=True,
            text=True, timeout=max(1, int(timeout)), env=env)
    except subprocess.TimeoutExpired:
        return {"rc": 124, "out": "", "err": f"timeout > {timeout}s"}
    except OSError as exc:  # noqa: swallow（可执行文件缺失/权限错误转 127 结果）
        return {"rc": 127, "out": "", "err": f"{type(exc).__name__}: {exc}"}
    return {"rc": int(proc.returncode), "out": str(proc.stdout or ""),
            "err": str(proc.stderr or "")}


def stage1_cache(package: str, source_url: str, *, cache_dir, runner=None,
                 timeout_s: int = 180) -> dict:
    """Stage 1: whitelist checkout and wheel-only download into the spike cache."""
    pkg = str(package or "").strip()
    out = {"ok": False, "status": "rejected_source", "package": pkg,
           "source_url": str(source_url or ""), "wheels": [], "rc": None,
           "why": ""}
    if not _allowed_source(out["source_url"]):
        out["why"] = f"来源不在白名单：{out['source_url'][:160]}"
        return out
    if not _PKG_RE.fullmatch(pkg):
        out["status"] = "invalid_package"
        out["why"] = f"包规格非法：{pkg[:120]}"
        return out
    cache = Path(cache_dir)
    wheels_dir = cache / "wheels"
    wheels_dir.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, "-m", "pip", "download", "--only-binary=:all:",
            "--dest", str(wheels_dir), pkg]
    env = dict(os.environ)
    env.update({"PIP_DISABLE_PIP_VERSION_CHECK": "1",
                "PIP_NO_INPUT": "1", "PIP_NO_BUILD_ISOLATION": "1"})
    res = _exec(argv, cache, timeout_s, runner=runner, env=env)
    out["rc"] = res["rc"]
    if res["rc"] != 0:
        out["status"] = "download_failed"
        out["why"] = (res["err"] or res["out"])[-400:]
        return out
    wheels = []
    for path in sorted(wheels_dir.glob("*.whl")):
        if path.is_file() and not path.is_symlink():
            wheels.append({"file": path.name,
                           "sha256": _sha256_file(path)})
    out["wheels"] = wheels
    if not wheels:
        out["status"] = "no_wheel"
        out["why"] = "pip download 未产出任何二进制 wheel（--only-binary 禁止源码构建）"
        return out
    out["ok"] = True
    out["status"] = "cached"
    return out


def _offline_command(py: str, wheels: Path, site: Path, pkg: str,
                     work_dir: Path) -> str:
    install = (f"{shlex.quote(py)} -m pip install --no-index "
               f"--find-links {shlex.quote(str(wheels))} "
               f"--disable-pip-version-check --no-input "
               f"--target {shlex.quote(str(site))} {shlex.quote(pkg)}")
    smoke = (f"{shlex.quote(py)} {shlex.quote(str(work_dir / 'smoke.py'))}")
    if os.name == "nt":
        return f'{install} && set "PYTHONPATH={site}" && {smoke}'
    return f"{install} && PYTHONPATH={shlex.quote(str(site))} {smoke}"


def stage2_offline(package: str, snippet: str, *, cache_dir, work_dir,
                   runner=None, wrap=None, timeout_s: int = 180) -> dict:
    """Stage 2: run the smoke snippet offline inside the native sandbox."""
    out = {"ok": False, "status": "sandbox_unavailable", "exit_code": None,
           "note": "", "work_dir": str(work_dir), "why": ""}
    cache = Path(cache_dir)
    wheels = cache / "wheels"
    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    smoke = work / "smoke.py"
    smoke.write_text(str(snippet or ""), encoding="utf-8")
    site = work / ".site"
    cmd = _offline_command(sys.executable, wheels, site, str(package), work)
    try:
        if wrap is None:
            from agent_stack.runtime import sandbox as _SB
            argv, note = _SB.wrap(cmd, work, writable_wd=True,
                                  read_only_paths=(cache,), allow_network=False)
            isolated = _SB.is_isolated_note(note)
        else:
            argv, note = wrap(cmd, work, writable_wd=True,
                              read_only_paths=(cache,), allow_network=False)
            isolated = "未隔离" not in str(note or "") and "裸跑" not in str(note or "")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（沙箱不可用转结构化失败，不裸跑）
        out["why"] = f"{type(exc).__name__}: {exc}"[:300]
        return out
    out["note"] = str(note or "")
    if not isolated:
        out["status"] = "not_isolated"
        out["why"] = "沙箱未确认原生隔离，拒绝执行外部片段"
        return out
    res = _exec(argv, work, timeout_s, runner=runner)
    out["exit_code"] = res["rc"]
    out["output"] = (res["out"] + res["err"])[-600:]
    if res["rc"] != 0:
        out["status"] = "smoke_failed"
        out["why"] = f"exit_code={res['rc']}"
        return out
    out["ok"] = True
    out["status"] = "verified"
    return out


def _lock_draft(wheels: list[dict]) -> dict:
    packages = []
    lines = ["# spike_verify offline lockfile draft"]
    for wheel in wheels:
        m = _WHEEL_RE.match(str(wheel.get("file") or ""))
        if not m:
            continue
        dist, ver = m.group(1), m.group(2)
        packages.append({"name": dist, "version": ver,
                         "sha256": wheel.get("sha256", "")})
        lines.append(f"{dist}=={ver} --hash=sha256:{wheel.get('sha256', '')}")
    return {"filename": LOCKFILE_DRAFT, "packages": packages,
            "content": "\n".join(lines) + "\n"}


def run_spike(candidate: dict, *, cache_dir, work_dir, out_dir=None,
              skills_dir=None, checker: str = "", runner=None, wrap=None,
              timeout_s: int = 180, now: float | None = None) -> dict:
    """Run both spike stages and emit artifacts only when offline smoke passes."""
    cand = candidate if isinstance(candidate, dict) else {}
    package = str(cand.get("package") or "").strip()
    snippet = str(cand.get("snippet") or "")
    source_url = str(cand.get("source_url") or "").strip()
    result = {"schema": SPIKE_SCHEMA, "ok": False, "status": "",
              "package": package, "source_url": source_url,
              "wheels": [], "exit_code": None, "verified_at": "",
              "verified_snippets_path": "", "lockfile_draft": None,
              "curator_draft": None, "why": ""}
    if not package or not snippet.strip():
        result["status"] = "invalid_candidate"
        result["why"] = "candidate 必须包含 package 与非空 snippet"
        return result
    s1 = stage1_cache(package, source_url, cache_dir=cache_dir,
                      runner=runner, timeout_s=timeout_s)
    result["wheels"] = s1.get("wheels") or []
    if not s1.get("ok"):
        result["status"] = s1.get("status") or "download_failed"
        result["why"] = s1.get("why") or ""
        return result
    s2 = stage2_offline(package, snippet, cache_dir=cache_dir,
                        work_dir=work_dir, runner=runner, wrap=wrap,
                        timeout_s=timeout_s)
    result["exit_code"] = s2.get("exit_code")
    result["stage2_note"] = s2.get("note") or ""
    if not s2.get("ok"):
        result["status"] = s2.get("status") or "smoke_failed"
        result["why"] = s2.get("why") or ""
        return result
    stamp = time.strftime("%Y-%m-%d %H:%M:%S",
                          time.localtime(now if now is not None else time.time()))
    lock = _lock_draft(result["wheels"])
    payload = {"schema": SPIKE_SCHEMA, "package": package,
               "snippet": snippet, "source_url": source_url,
               "wheels": result["wheels"], "locked": lock["packages"],
               "verified_at": stamp, "offline": True, "exit_code": 0,
               "provenance": {"track": "DOM", "stage2_note": result["stage2_note"],
                              "network": False}}
    target = Path(out_dir) if out_dir is not None else Path(work_dir)
    target.mkdir(parents=True, exist_ok=True)
    snippets_path = target / SNIPPETS_FILE
    snippets_path.write_text(json.dumps(payload, ensure_ascii=False,
                                        indent=2, sort_keys=True) + "\n",
                             encoding="utf-8")
    lock_path = target / LOCKFILE_DRAFT
    lock_path.write_text(lock["content"], encoding="utf-8")
    result.update({"ok": True, "status": "verified", "verified_at": stamp,
                   "verified_snippets_path": str(snippets_path),
                   "lockfile_draft": lock, "payload": payload})
    if skills_dir is not None:
        try:
            result["curator_draft"] = ingest_verified_snippet(
                payload, skills_dir=skills_dir, checker=checker, now=now)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（DOM 草稿失败如实记入结果，不回滚已验证事实）
            result["curator_draft"] = {"ok": False,
                                       "why": f"{type(exc).__name__}: {exc}"[:240]}
    return result


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return (slug or "pkg")[:48]


def ingest_verified_snippet(verified: dict, *, skills_dir=None,
                            author: str = "spike-verify", checker: str = "",
                            now: float | None = None) -> dict:
    """Draft (and optionally publish after independent review) a DOM capsule."""
    from agent_stack.flow import skill_curator as SC
    data = verified if isinstance(verified, dict) else {}
    pkg = str(data.get("package") or "").strip()
    if not pkg or not str(data.get("snippet") or "").strip():
        return {"ok": False, "why": "verified snippet 缺 package/snippet"}
    name = f"dom-spike-{_slug(pkg.split('==')[0].split('[')[0])}"[:63]
    desc = f"离线验证过的 {pkg} 用法片段（DOM 轨）"[:180]
    snippet = str(data.get("snippet") or "").strip()
    wheels = data.get("wheels") or []
    lines = [
        "---",
        f"name: {name}",
        f'description: "{desc.replace(chr(34), chr(39))}"',
        'version: "0.1.0"',
        "track: DOM",
        f"domain: {pkg.split('==')[0].split('[')[0].split('-')[0].lower()}",
        "---",
        "",
        f"# {pkg}",
        "",
        f"- source: {data.get('source_url') or ''}",
        f"- verified_at: {data.get('verified_at') or ''}",
        "",
        "```python",
        snippet,
        "```",
    ]
    content = "\n".join(lines) + "\n"
    prov = {"track": "DOM", "source_url": data.get("source_url") or "",
            "verified_at": data.get("verified_at") or "",
            "wheels": wheels, "offline": True}
    out = {"ok": True, "name": name, "draft": None, "review": None,
           "publish": None}
    out["draft"] = SC.draft(name, content, author=author, provenance=prov,
                            topic="spike-verify", skills_dir=skills_dir,
                            now=now)
    if checker and checker.strip().lower() != author.strip().lower():
        out["review"] = SC.review(name, checker=checker, verdict="pass",
                                  note="offline spike verified", skills_dir=skills_dir,
                                  now=now)
        out["publish"] = SC.publish(name, version="0.1.0", actor=author,
                                    skills_dir=skills_dir, now=now)
    return out


def _goal_keywords(goal: str, limit: int = 4) -> list[str]:
    text = str(goal or "")
    words = [w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9_-]{2,}", text)]
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", text):
        words.append(run[:4])
    return list(dict.fromkeys(words))[:limit]


def _reuse_search_hits(goal: str, runner=None, limit: int = 5) -> list[dict]:
    keywords = _goal_keywords(goal)
    if not keywords:
        return []
    if runner is not None:
        try:
            data = runner(keywords)
        except Exception:  # noqa: BLE001  # noqa: swallow（注入检索异常=无命中，规划照常）
            return []
    else:
        script = Path(__file__).resolve().parents[3] / "scripts" / "reuse-search.py"
        if not script.is_file():
            return []
        try:
            proc = subprocess.run(
                [sys.executable, str(script), "--json", *keywords],
                capture_output=True, text=True, timeout=8)
        except (OSError, subprocess.SubprocessError):  # noqa: BLE001  # noqa: swallow（reuse 检索不可用=跳过，不阻断规划）
            return []
        if proc.returncode != 0:
            return []
        try:
            data = json.loads(proc.stdout or "{}")
        except ValueError:  # noqa: swallow（非 JSON 输出按无命中处理）
            return []
    hits: list[dict] = []
    if isinstance(data, dict):
        for src in data.get("sources") or []:
            label = str((src or {}).get("label") or "")
            for hit in (src or {}).get("hits") or []:
                if not isinstance(hit, dict):
                    continue
                hits.append({"source": label,
                             "file": str(hit.get("file") or ""),
                             "line": str(hit.get("line") or "")[:140]})
                if len(hits) >= limit:
                    return hits
    return hits


def internal_reuse_block(goal: str, *, source_policy: str = "internal_only",
                         max_chars: int = 1200, db_path=None,
                         reuse_runner=None, topic: str = "") -> str:
    """Assemble high-ground primitives from global FTS5 index and reuse-search."""
    out: list[str] = []
    try:
        from agent_stack.store import global_index as GI
        found = GI.search(str(goal or "")[:240], top_k=3,
                          max_chars=max(200, max_chars // 2), topic=topic,
                          db_path=db_path)
    except Exception:  # noqa: BLE001  # noqa: swallow（索引异常=无跨 Topic 命中）
        found = {"results": []}
    rows = [r for r in (found.get("results") or []) if isinstance(r, dict)]
    if rows:
        out.append("跨 Topic 索引命中：")
        for r in rows:
            snippet = " ".join(str(r.get("snippet") or "").split())[:180]
            out.append(f"- {r.get('topic')}/{r.get('rel')}（{r.get('kind')}）：{snippet}")
    if str(source_policy or "") == "internal_only":
        hits = _reuse_search_hits(goal, runner=reuse_runner)
        if hits:
            out.append("仓内现成实现命中（reuse-search）：")
            for h in hits[:5]:
                tail = f"：{h['line']}" if h.get("line") else ""
                out.append(f"- {h.get('source')} · {h.get('file')}{tail}")
    if not out:
        return ""
    header = "【仓内现成原语（自动检索；先评估复用，再决定是否自研）】"
    text = header + "\n" + "\n".join(out)
    if len(text) > max_chars:
        text = text[:max_chars - 1].rstrip() + "…"
    return text
