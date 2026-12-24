#!/usr/bin/env python3
"""Generated model-data provenance: hash manifest for config/model-*.json.

The generated rank/limits files are large and rewritten by sync jobs;
without provenance nobody can tell whether a diff is fresh data or
corruption. --write refreshes config/model-provenance.json, --check
verifies hashes and exits nonzero on drift.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import json
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(os.environ.get("AGENT_STACK_ROOT")
            or Path(__file__).resolve().parents[1]).expanduser()
FILES = ("model-rank.json", "model-rank-kind.json", "model-limits.json")
MANIFEST = ROOT / "config" / "model-provenance.json"


def current() -> dict:
    out = {}
    for name in FILES:
        path = ROOT / "config" / name
        data = path.read_bytes() if path.is_file() else b""
        out[name] = {"sha256": hashlib.sha256(data).hexdigest(),
                     "bytes": len(data)}
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="模型生成数据 provenance")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    now = current()
    if args.write:
        MANIFEST.write_text(json.dumps(
            {"schema": "model_provenance_v1",
             "generated_at": datetime.now(timezone.utc).isoformat(),
             "generator": "scripts/model-provenance.py", "files": now},
            ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print("written", MANIFEST)
        return 0
    if args.check:
        try:
            saved = json.loads(MANIFEST.read_text(encoding="utf-8"))["files"]
        except (OSError, ValueError, KeyError):
            print("provenance manifest missing/corrupt")
            return 1
        drift = [name for name in FILES
                 if saved.get(name, {}).get("sha256") != now[name]["sha256"]]
        print(json.dumps({"ok": not drift, "drift": drift}, ensure_ascii=False))
        return 1 if drift else 0
    print(json.dumps(now, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
