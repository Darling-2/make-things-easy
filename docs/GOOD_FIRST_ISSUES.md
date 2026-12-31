# Good First Issues (curated from real repo data)

> Updated 2026-12-28 from `scripts/hygiene.py --json` and `docs/HEALTH_AUDIT_2026-12-28.md`; **re-triaged 2026-12-31** against current code and gates.
> These are **real, measurable backlog items**, not invented beginner tasks. Claim one by opening an issue referencing its ID before starting.
>
> **2026-12-31 re-triage（认领前先看这里，避免做已完成项）**
>
> - **已解决，无需认领**：GF-5 覆盖率（`scripts/coverage-gate.py` + `tests/coverage-baseline.json` + CI `coverage-ratchet` 已落地）；GF-6 复杂度热点（`scripts/hygiene.py --summary` 当前报告 0 处复杂度热点 / 0 个上帝模块，原文的 139 处 / 6 个 >3000 行模块已收敛）。
> - **部分完成**：GF-1（`docs/BEGINNER_GUIDE_EN.md` 已补齐并在 `docs/README.md` 登记；`ARCHITECTURE_ZH.md` 仍无英文对应）；GF-2（2026-12-31 批次又收敛 `_atomic_json`/`_node_dir`、`_clean`、`_now_ts`/`_ts` 三组，当前榜单以 `hygiene.py --json` 的 `small_dups` 为准）。
> - **仍开放**：GF-3（当前 `stale_docs` 候选为 `EXTERNAL-HERMES-GUIDE.md`、`GETTING_STARTED_EN.md`、`GOOD_FIRST_ISSUES.md`、`SELF_EVOLUTION_ZH.md`，属时间启发式，逐条裁定见 `STATUS_ZH.md` §7）、GF-4、GF-7、GF-8（真实 pilot 仍未跑，见 `STATUS_ZH.md` §8）。
> - **别误修的"重复"**：`_unsandboxed_opt_in`（`agents/drivers/api_agent_guard.py` 与 `gateways/mcp.py`）读的是不同环境开关（`AGENT_STACK_ALLOW_UNSANDBOXED_SHELL` / `..._MCP`），语义独立，不要合并。
> - **2026-12-30 旧 triage note（历史）**：this is a time-bound backlog snapshot, not an automatically current issue tracker. The config-coverage, small-duplicate helper, and English beginner-guide work in `feat/config-hygiene` addressed selected hygiene items; remaining duplicate/stale-doc findings are recorded in `docs/STATUS_ZH.md` §7. Do not close unrelated GF items solely because this snapshot is old.

## Before you start

```bash
./bin/agent-stack demo                 # see the real control plane in 30s, no keys
python3 tests/run-local.py             # full offline regression baseline
python3 scripts/hygiene.py --summary   # live reconnaissance numbers
```

See [CONTRIBUTING.md](../CONTRIBUTING.md) for the pre-PR gate list and [GETTING_STARTED_EN.md](GETTING_STARTED_EN.md) for the English walkthrough.

---

## GF-1 · Translate one core doc to English ⭐ Easy

**Status (2026-12-31):** 部分完成 —— `docs/BEGINNER_GUIDE_EN.md` 已存在；`docs/ARCHITECTURE_ZH.md` 仍只有中文版，可认领。

**Why:** The README is bilingual but most deep docs are Chinese; this is the main barrier for non-Chinese contributors and users.
**Where:** Pick the Chinese beginner guide or the Chinese architecture doc under `docs/`; write an accurate English counterpart in the same directory, keeping all `path:line` references and commands. Register it in `docs/README.md`.
**Acceptance:** `python3 scripts/docscheck.py` green; no broken paths; link added in `docs/README.md` and mentioned in PR.

## GF-2 · Fix one small-duplicate group ⭐ Easy

**Why:** `scripts/hygiene.py` currently reports 10 groups of <40-node duplicated functions. Each is a maintenance trap where two copies drift apart.
**Where:** Run `python3 scripts/hygiene.py --json` and look at `small_dups`. Example pair: `src/agent_stack/apps/swarm/doctor.py::_trend_number` and `src/agent_stack/flow/verify_tier.py::_num`. Extract the shared helper into the appropriate `src/agent_stack/ops/` module (dependency direction must stay downward), keep behavior identical.
**Acceptance:** `small_dups` count decreases; `python3 scripts/lint.py`, `python3 scripts/arch-map.py --check`, `python3 tests/test-architecture.py` and affected unit tests green; add a test pinning the shared helper.

## GF-3 · Refresh one stale doc ⭐ Easy

**Why:** `stale_docs` flags documents whose referenced source files were changed after the doc's last commit (file still exists, description may not).
**Where:** Run `python3 scripts/hygiene.py --json` → `stale_docs`. Good candidates: `docs/ENTRYPOINTS.md` (CLI entry list) and `docs/AGENT-ADAPTER.md` (agent shell contract). Verify the described commands/flags against actual code and update.
**Acceptance:** `stale_docs` count decreases for that doc; `python3 scripts/docscheck.py` green; PR lists which code changes made the doc stale.

## GF-4 · Add a screenshot-free visual walkthrough for the web console ⭐ Easy–Medium

**Why:** The console (`:9200`) has rich data but no English visual guide.
**Where:** `docs/GETTING_STARTED_EN.md` §5 and `dashboard/`. Document the 5 most useful read-only screens with exact URLs/query params (token-gated).
**Acceptance:** All URLs verified against `scripts/agent-dashboard.py`; `python3 scripts/docscheck.py` green; no real tokens or host paths in examples.

## GF-5 · Coverage measurement for the offline suite ⭐⭐ Medium

**Status (2026-12-31): 已解决，无需认领** —— `scripts/coverage-gate.py`、`tests/coverage-baseline.json` 与 CI `coverage-ratchet` job 已落地（docs/ROADMAP_ZH.md 记本机 macOS 实测 80.42% / 基线 80.0%）。

**Why:** 350+ offline test scripts exist, but the project has **no coverage number** — a key engineering gap in `docs/HEALTH_AUDIT_2026-12-28.md`.
**Where:** `scripts/` + `.github/workflows/ci.yml`. Propose a zero-runtime-dependency or single-CI-leg approach (e.g. `coverage` with `COVERAGE_PROCESS_START` + subprocess sitecustomize) that measures `src/agent_stack` across `tests/run-local.py` child processes.
**Acceptance:** Reproducible command outputs a coverage percentage on macOS and Ubuntu; CI step reports without failing the matrix; doc updated in `docs/TESTING-INVENTORY.md`.

## GF-6 · Split one god function ⭐⭐ Medium–Hard

**Status (2026-12-31): 已失效（按原判据）** —— `scripts/hygiene.py --summary` 当前报告 0 处复杂度热点、0 个上帝模块；原文的 139 处 ≥40 复杂度与 6 个 >3000 行模块已收敛。若仍想做重构，请以 hygiene 的实时输出另开条目。

**Why:** `scripts/hygiene.py --summary` reports 139 complexity hotspots (≥40 cyclomatic complexity) and 6 modules >3000 lines. Top target: `src/agent_stack/agents/session.py::_run_inner` (complexity 253, 728 lines).
**Where:** Choose one of the Top 3 reported in `complexity_hotspots.top`; extract cohesive pure helpers with unit tests, preserving exact behavior.
**Acceptance:** Reported complexity number drops; no new `lint.py` or `arch-map.py` violations; full `tests/run-local.py` green; PR explains the decomposition boundaries.

## GF-7 · Triage & fix a cross-platform CI failure ⭐⭐ Medium

**Why:** Public CI on `main` has been red; recent `ci.yml` now uploads `run-local.log` as an artifact on failure, making this debuggable without repo admin rights.
**Where:** Download a failing matrix job artifact, identify the first failing test, reproduce locally, fix the root cause (not the test skip list unless the skip is genuinely platform-bound), and document why.
**Acceptance:** 5/5 matrix jobs green on a PR; if a skip is added, `tests/run-local.py` prints the concrete reason.

## GF-8 · Run a real-model equal-budget pilot ⭐⭐⭐ Advanced

**Why:** The README honestly states that Quad's superiority over a single lead agent is **not yet measured**; real data would be the single strongest evidence for the project.
**Where:** `scripts/quad-bench.py` and `scripts/eval_paper.py` (use `--mode command --adapter-cmd` with a real adapter and explicit token caps).
**Acceptance:** A reproducible run ledger with `mode=live`, `capability_claim` audited by `quad_bench.equal_budget_audit`, submitted as `eval/` data + short write-up. Never mix fake rows into live reports.

---

## What NOT to do

- Do not weaken `runtime/sandbox.py`, `src/agent_stack/ops/checker.py`, `src/agent_stack/ops/privacy.py`, or any gate to make a test pass.
- Do not silently expand skip lists in `tests/run-local.py`: every skip must print a concrete reason.
- Do not commit real API keys, personal home paths or live logs — `scripts/privacy-scan.py` runs in CI and will reject them.
- Changes under `config/frozen.json` require Maintainer confirmation per [GOVERNANCE.md](../GOVERNANCE.md).
