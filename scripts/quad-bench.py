#!/usr/bin/env python3
"""Quad/single 同预算基准入口（实现住在 flow/quad_bench.py）。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agent_stack.flow.quad_bench import (  # noqa: E402,F401
    ReportRefusedError, bench_report, command_run, equal_budget_audit,
    fake_run, main, paired_summary, require_reportable, validate_manifest)

if __name__ == "__main__":
    raise SystemExit(main())
