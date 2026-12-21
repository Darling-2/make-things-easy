#!/usr/bin/env python3
"""Legacy drain report: when can the old engine chain be deleted?

Scans topic records for engine_version/phase and reports active legacy
topics. Deletion readiness requires zero active legacy topics; this
tool only observes, it never deletes or migrates state.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agent_stack.flow.engine_router import QUAD_ENGINE  # noqa: E402
from agent_stack.runtime.paths import topics_dir as _topics_dir  # noqa: E402

TERMINAL = {"closed", "failed", "cancelled", "quarantined"}


def scan(topics_root: Path) -> dict:
    legacy_active, legacy_done, quad, unknown = [], 0, 0, 0
    if topics_root.is_dir():
        for path in sorted(topics_root.glob("*/topic.json")):
            try:
                row = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                unknown += 1
                continue
            engine = str(row.get("engine_version") or "")
            phase = str(row.get("phase") or "")
            if engine == QUAD_ENGINE:
                quad += 1
            elif phase in TERMINAL:
                legacy_done += 1
            else:
                legacy_active.append({"topic": path.parent.name, "phase": phase,
                                      "engine_version": engine})
    return {"legacy_active": legacy_active, "legacy_terminal": legacy_done,
            "quad_topics": quad, "unreadable": unknown,
            "deletion_ready": not legacy_active and unknown == 0}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="legacy drain 观测")
    parser.add_argument("--topics", default=str(_topics_dir()))
    args = parser.parse_args(argv)
    print(json.dumps(scan(Path(args.topics)), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
