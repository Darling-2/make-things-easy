<div align="center">

# Agent Stack

**A multi-agent autonomous delivery system for complex tasks: decompose only when it pays, verify with evidence, and ship auditable deliverables.**

[![CI](https://github.com/Darling-2/make-things-easy/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Darling-2/make-things-easy/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Dependencies: none](https://img.shields.io/badge/dependencies-none-brightgreen)](#quick-start)
[![Platforms](https://img.shields.io/badge/platform-Linux%20%7C%20macOS%20%7C%20Windows-lightgrey)](#platform-support)
[![Version](https://img.shields.io/badge/version-6.85.0-informational)](CHANGELOG.md)

**English** · [简体中文](README.zh-CN.md)

[![Agent Stack banner](docs/assets/banner.svg)](docs/ARCHITECTURE_ZH.md)

[30-second demo](#try-it-in-30-seconds) · [Why Agent Stack](#why-agent-stack) · [How it works](#how-it-works) · [Quick start](#quick-start) · [Safety](#safety-boundaries) · [Limits](#honest-limits) · [Docs](#documentation)

</div>

## Try it in 30 seconds

**No API key. No network. No third-party runtime dependencies.** Run the real Quad control plane end-to-end with a deterministic scripted agent (the verification command is genuinely executed):

```bash
git clone https://github.com/Darling-2/make-things-easy.git
cd make-things-easy
python3 scripts/demo.py        # or: ./bin/agent-stack demo
```

```
Unit 状态链  : MICRO_PLANNING → EXECUTING → AGGREGATING → MACRO_PLANNING
verify 命令  : python3 -m unittest -q test_greeting.py
  ✓ rc=0  Ran 3 tests in 0.000s  OK
final_verify : True · scorecard: 100/100
结果    : closed / COMPLETED · 5 步 · ~1.4s · 0 API keys · 0 network
产物    : README.md, greeting.py, test_greeting.py
```

[![Agent Stack 30-second demo](docs/assets/demo.svg)](docs/assets/demo.svg)

The planner, agent and checker in this demo are **deterministic scripts** (`mode=fake`); the state machine, gates, verify execution, task brief, scorecard and delivery closure are the **real production code**. It proves the control plane works — not that a real model produces this quality. For real tasks, see [Quick start](#quick-start).

## Why Agent Stack

Most agent frameworks are either chat loops or fixed DAGs where the model decides when it is done. Agent Stack flips the authority: **models produce work and judgments; the program owns state, verification, commits and delivery.**

| | Agent Stack | Typical agent frameworks | Coding agents (CLI/IDE) |
|---|---|---|---|
| Unit of work | Typed **Unit contract** (goal, deliverable, acceptance, write set, budget share) | Message / prompt / graph node | Session / turn |
| Who decides "done" | Deterministic `verify_commands` + independent checker gates (C1/C2/E1/C3/C4/F1) | Model self-report or human | Model self-report |
| Decomposition | Adaptive: solo by default, split only when parallel/context/risk benefit beats coordination cost | Often fixed roles or static graph | Implicit / manual |
| Execution boundary | Project-level workspace, verified-before-merge branches, bwrap sandbox on Linux | Varies / often host-only | Host-only |
| Auditability | Task brief, transcripts, attempt ledger, delivery scorecard, `RESULT.md` | Usually logs only | Session history |
| Runtime footprint | **Python stdlib only**, runs on a 4 GB Raspberry Pi | Often many dependencies | Native binary + cloud service |

If you want a turnkey SaaS or a chat-with-your-repo assistant, this is not it. If you want an inspectable, self-hosted runtime that can be trusted to attempt long tasks and **refuse to call failure a success**, keep reading.

## What this is

Agent Stack turns one goal into a **Topic** with an isolated workspace, a recursive **Quad Unit** tree, a task brief, budgets, transcripts and a delivery package. A single deterministic control plane owns state, scheduling, verification, commits/merges and delivery closure. Models produce work and judgments; they never own authority. A model's claim of "done" is never evidence.

It is built for long, complex development, research and operations tasks where decomposition, context isolation, independent verification and an audit trail matter. It is not a group chat, not a fixed pipeline of simulated job roles, and not a turnkey SaaS product.

## Design philosophy

1. **Default to one capable lead agent.** Split only when parallel benefit + context-isolation benefit + risk-isolation benefit exceeds coordination, handoff, aggregation, checking, token and latency cost.
2. **A Unit is a work contract**, not a persona: goal, deliverable, acceptance, interface, independence, write set, budget share and typed ports.
3. **Evidence before decomposition.** Planners see a deterministic workspace index and may request bounded read-only excerpts before committing to a plan.
4. **Production and judgment are separate.** Checkers are dispatched by the control plane; a producer cannot review itself.
5. **The program owns authority.** Verify commands, state transitions, merges and delivery are executed deterministically.
6. **Failure is localized, never disguised.** Failed children are quarantined for parent decision, replacement or explicit degradation; partial delivery cannot pass final review as success.
7. **Measure, don't ritualize.** Attempt ledger, checker confidence and an equal-budget benchmark harness exist so strategy claims can be calibrated instead of asserted.

## How it works

```mermaid
flowchart TD
  G["Goal"] --> I["Intake: Topic + Task Brief + root Unit"]
  I --> P["Planner evidence + investigation loop"]
  P --> D{"Decompose?"}
  D -->|"no: direct lead"| E["Execute + objective verify"]
  D -->|"yes: child Units"| C["Children recurse / dynamic delegation"]
  C --> A["Parent integrates real child deliverables"]
  E --> V["E1 / C3 / C4 gates as risk requires"]
  A --> V
  V --> F["F1 final review + delivery scorecard"]
  F --> O["Deliverables + idempotent outbox receipt"]
```

Unit phases: `INIT → MICRO_PLANNING → EXPLORING → AGGREGATING → MACRO_PLANNING → EXECUTING → WAITING_CHILDREN → COMPLETED / FAILED`. Gates: C1 plan, C2 exploration, E1 execution, C3 aggregation, C4 split/execute decision, F1 root final review. Direct mode skips redundant review but still requires executable verification; rubric-only direct work is promoted to standard review.

## Core mechanisms

### Adaptive unit tree
- **Dynamic delegation:** an executor that discovers an isolatable subproblem mid-work can emit an explicit `DELEGATION_JSON` charter; the control plane validates deliverable/acceptance/interface/independence/budget/write-set overlap, appends a child wave, waits, then the parent resumes and integrates. Single-child delegation and replacement of a failed child are supported; policy-rejected work cannot delegate around the rejection.
- **Exploration can change the plan:** declared unknowns or an explicit `PLAN_CHANGE:` trigger one evidence-based confirm/revise replan before executors run.
- **Typed spec & handoff:** Units carry normalized spec and structured handoff (decisions, assumptions, risks, open questions, evidence, deliverables, verification), so aggregation preserves semantics instead of flattening reports.
- **Typed ports:** JSON schema subset, Python symbol/parameter checks, file artifacts and CLI/HTTP declarations are validated before an export may publish READY. A changed port fingerprint bumps the export version and supersedes the old shape; consumers may pin `expected_port_sha256`.

### Planning with evidence
- Deterministic planner evidence pack: bounded workspace index, tests, sibling state/handoff decisions and failures — never file bodies, never head-clipped JSON.
- **Investigation loop:** Micro/Macro planners may first answer `{"investigate": [...]}`; the control plane returns bounded read-only excerpts/search hits from inside the workspace (sensitive paths and escapes refused, total capped, max 2 rounds), then the planner commits to a decomposition.

### Budget as allocation, not just a circuit breaker
- Each subtree gets a share of root calls/tokens/wall time (product of `budget_share` along the path, children total ≤ 85%, ≥15% reserved for parent integration/final review).
- Usage is attributed to the owning Unit. At the 85% soft limit, new delegation is refused and parallelism is capped to serial convergence; the hard root budget still fail-closes.

### Scheduling
- Ready Units are scored by downstream unlocks, phase, depth and waiting age, so critical work goes first and low-fanout work cannot starve.
- **Continuous refill:** when a running Unit finishes, the next ready Unit is admitted immediately (reloaded and rechecked) instead of waiting for a whole wave barrier. Fatal pause/budget/infra signals stop refill.

### Verification economics & failure handling
- Objective verify failure does not buy a model checker; `NO_CHANGE:` is a legitimate outcome when verification passes.
- Isolated task changes are verified before merge; verify-failed branches are discarded. Merged results are re-verified, and failure resets to the pre-merge HEAD. Shared-workspace verify failure rolls back changed paths.
- **Attempt strategy ladder:** defect fingerprints are normalized so rewording does not reset the count — first failure fixes precisely, second forces a fresh session and strategy change, third forbids same-route retry (delegate, replan or degrade explicitly).
- Checker-reported confidence/evidence coverage gate pass: below 0.5 (standard/full), or below 0.75 under single-family degraded review, a pass is downgraded to rework; under single-family degraded review missing numeric scores also fail closed (`missing_scores_downgrade`). These fixed thresholds are not yet calibrated against a real ledger (see `flow/verify_tier.py`).

### Measurement
- Append-only attempt ledger (locked, bounded fields, spec hashed) plus `recommend()` calibration by success rate and tokens per success; insufficient samples produce no recommendation.
- `scripts/quad-bench.py` compares `single_lead`, `quad_direct`, `quad_adaptive`, `flat_fanout` and `Q1` arms under equal budgets with hidden acceptance the adapter never sees. Fake mode validates harness shape only; pilot tasks are calibration placeholders, not capability evidence.
- `scripts/eval_paper.py --arms Q1` is the current Quad benchmark arm (S0/C0/R1 retired, R0 pending): it submits a Quad topic in a temporary store, drives it, runs hidden acceptance afterwards, and ledgers `tokens`/`wall_s`/`tool_calls` against the same-budget fields. Fake rows are labeled `mode=fake`, `capability_claim=false` — harness evidence, not capability scores. Hard token/wall budgets are enforced by pre-dispatch reservation: parallel dispatches reserve estimated tokens/wall atomically and are refused fail-closed past the cap, then settle against actuals.

## Safety boundaries

- Verify/hypothesis commands run in bwrap on Linux: read-only root, writable workspace only, `.git` read-only, cleared environment, secret paths masked, **no network by default** (kernel support probed; explicit opt-in only). Agent sessions keep network for model APIs.
- Frozen-zone manifest is fail-closed; delegation cannot bypass policy rejection; budget/depth/cycle/acceptance checks fail closed.
- Gateway/dashboard enforce Host/Origin/Sec-Fetch/Content-Type checks; transcript capture refuses sensitive paths and redacts secret shapes before writing; captured copies are `0600`.
- Secrets live only in gitignored `config/private/` (0700/0600) or environment variables. Nothing secret ships in this repo.

## Quick start

**Requirements:** Python ≥ 3.10, standard library only at runtime. The installer's config check also uses PyYAML (`python3 -m pip install pyyaml`) if you run `install.sh` or installer tests on Linux.

```bash
./bin/agent-stack demo              # 30s, zero keys — start here
./bin/agent-stack setup             # 5s blocked-only check, one next command
python3 scripts/bootstrap.py --check   # capability matrix, zero writes
python3 scripts/bootstrap.py           # generate config from what is installed
# development checks:
python3 tests/run-local.py          # full portable regression (script-style, not pytest)
python3 scripts/lint.py
python3 scripts/docscheck.py
python3 scripts/privacy-scan.py
python3 scripts/arch-map.py --check
python3 tests/test-architecture.py
```

> On Windows use `python` instead of `python3`. Linux-only (bwrap/systemd/`/proc`) and external-Hermes cases are skipped with reasons; CI runs the same suite on Linux, macOS and Windows.

```bash
python3 scripts/flow.py submit "Build a tool that organizes my desktop files, must be cross-platform" --origin human --name my-task
python3 scripts/flow.py run --topic my-task   # advance one round (submit prints this path; or run --loop / agent-flow daemon)
python3 scripts/flow.py brief my-task     # how the system understood the goal
python3 scripts/flow.py result my-task    # delivery result card (--json for machines)
python3 scripts/agent-gateway.py --port 9300 --token <TOKEN>
python3 scripts/agent-dashboard.py --port 9200
```

After closure, `~/deliverables/<topic>/` contains `RESULT.md`, `BRIEF.md`, `report.md`, `scorecard.json`, `manifest.json` and `files/`.

Configure model access (nothing model-related ships with the repo):

```bash
mkdir -p config/private && chmod 700 config/private
cp config/stack.env.example config/private/secrets.env
chmod 600 config/private/secrets.env
# edit: GATEWAY_URL, GATEWAY_KEY, DASH_TOKEN, ...
```

See [config/README.md](config/README.md). Optional role backends: `config/agents.example.json` → `config/agents.json` (CLI default; HTTP agent, file mailbox and built-in OpenAI-compatible API agent are supported). Autonomy policy: `config/life.example.json` → `config/life.json` (auto-integration off by default).

### Platform support

| Platform | What works |
|---|---|
| **Linux** | Full capability: bwrap sandbox (fail-closed), systemd user units, `install.sh`, worktree/commit gates. |
| **macOS / Windows** | Control plane, Quad orchestration, data layer, external drivers. `sandbox: "auto"` degrades explicitly (logged) because bwrap is Linux-only; use trusted tasks only, or `sandbox: "required"` on Linux. macOS has no systemd: use the `launchd/` plist templates (`launchd/README.md`) for the flow loop and dashboard; `agent-supervisor` is systemd-only and stays absent on macOS (launchd `KeepAlive` covers crash restart). |

## Repository map

| Path | Contents |
|---|---|
| `src/agent_stack/flow/` | Intake, Quad runner, delegation, planner evidence/investigation, budget envelope, attempt ledger/strategy, bench, gates, delivery |
| `src/agent_stack/contracts/` | Topic, QuadUnit, spec, typed ports, verdicts (zero dependencies) |
| `src/agent_stack/agents/` | Execution shell and drivers (CLI / HTTP / mailbox / API) |
| `src/agent_stack/runtime/` | Capacity admission, sandbox, privileges, lifecycle |
| `src/agent_stack/store/` | Topic / Quad / transcripts / delivery outbox persistence |
| `src/agent_stack/gateways/`, `apps/`, `ops/` | Model routing, console data layer, leases/audit/hygiene |
| `scripts/`, `bin/` | CLI entry points (see [docs/ENTRYPOINTS.md](docs/ENTRYPOINTS.md)), operations, diagnostics |
| `dashboard/`, `roles/`, `skills/`, `config/`, `systemd/` | Web console, role prompts, skills, config templates, service units |
| `tests/` | Script-style offline tests with negative cases for gates |

Legacy note: Quad is the sole delivery engine — intake routing rejects legacy topics and `scripts/legacy-drain.py` only observes leftover legacy records. Legacy pipeline/unit modules are still present in the tree (referenced by tests, a few console/autonomy paths) and are pending archival/deletion; they are not an active engine path. Model-supply data carries a provenance manifest (`scripts/model-provenance.py`).

<details>
<summary>Release notes &amp; stabilization log (v6.65–v6.85) — click to expand</summary>

## 2026-12-28 stabilization, validation & cleanup

File-based prompt packs (`flow/prompt_pack.py`) for capable CLI agents with inline fallback; verify-command normalization now only rewrites the `python`/`pytest` command word outside quotes and heredocs; checker gates receive the current Unit goal and explicit child-Unit scope so sub-units are not judged against the whole root brief; macOS CLI fixes (`hostname -I` fallback, self-contained `keys`, working `flow phases`); real Topic validation passed both single-executor (`e2e-multi-1228`: 10/10 checks) and macro-split (`e2e-split-1228`: 3 child Units + root integration, 21/21 verify checks, scorecard 100, F1 pass — its generated holdout was degraded/not executed in that run, now disclosed in the scorecard and result card). Cleanup removed internal analysis reports, v7 design drafts and the stale deletion plan from the public tree (892 tracked files), rewrote the runbook and synchronized docs. Final local macOS regression: **324 passed / 0 failed / 31 skipped**; lint, docscheck, privacy-scan (tracked files: 0 findings), arch-map, entrypoint-check and test-architecture all green. Details: [docs/STATUS_ZH.md](docs/STATUS_ZH.md) · [CHANGELOG.md](CHANGELOG.md).

## What changed in v6.81–v6.85

Strict default-deny sandbox for overlay sessions and ApiAgent, dashboard convergence to a single console surface (v6.81); seven-line integration — consistency/pilot readiness, capability ceiling, portable ecosystem, Swarm/Orca reuse, self-evolution, product UX, reliability & security (v6.84); full Swarm batches 13–70 — tool-execution approval, A2A client/stream/push/OAuth, multi-source trigger intake (GitHub/Slack/Linear), decision gates, guardrail adjudication, ledger rotation, console Swarm panels, OTel metrics (v6.85). 2026-12-26 stabilization: defect-fix batch (hygiene divide-by-zero, batch-CAS rollback, state tmp/path guards, unit_spec duplicate keys, Windows filelock), CI gates for hygiene/entrypoint-check/executable bits plus Python 3.10–3.12 matrix, first-run `setup` / `doctor --quick`, read-only `config explain/profile` and `validate --strict`, cockpit linked into console, per-bucket tokens in console life band, dead-code candidates to 0. Core runtime stays stdlib-only; new Swarm switches default off. See [CHANGELOG.md](CHANGELOG.md) and [docs/STATUS_ZH.md](docs/STATUS_ZH.md).

## What changed in v6.75–v6.80

External-reuse batch (progress-ledger stall detection, proposal novelty dedup, cognitive types); portable plugin architecture (agent registry discovery, per-Unit agent routing, magpie/LiteLLM gateway presets); enterprise hardening (per-Unit dispatch wired, feedback loop, checker confidence, terminal lock, corrupt-Unit isolation); deletion of design-conflicting legacy (omniroute shim, legacy unit engine, classic pipeline — Quad is the sole engine); OTel gen_ai export and agent/gateway discovery; autonomy landing via Quad intake, Q1 equal-budget bench arm (fake executor only), hard token/wall budget gate, first-use closure; MCP client and tool-surface injection with audit; checker cross-family independence by default; explorer-outward / manager-inward autonomy roles with model analyzer; bounded calibration auto-tuning; human intervention closure (numbered needs-human actions, one-click quarantine recovery); structured JSON observability with Prometheus export; default-deny minimal-visibility sandbox for verify and strict Quad agent sessions alike (toolchain closure mounted explicitly, degradation is an explicit event, never a silent full-disk fallback). See [CHANGELOG.md](CHANGELOG.md) and [docs/PR2_SUMMARY_ZH.md](docs/PR2_SUMMARY_ZH.md).

## What changed in v6.65–v6.74

Adaptive dynamic delegation and typed handoff; whole-project hardening (sandbox env/`.git`, frozen fail-closed, gateway checks, typed ports, checker confidence, attempt ledger, bench skeleton, CI isolation); subtree budget quotas and planner evidence; merge re-verify and shared rollback; attempt strategy ladder, capture/dashboard hardening, bench command adapter; outbox/terminal guards, legacy-drain observability, entrypoint manifest, model provenance; CI repair across three OSes; planner investigation loop, scheduling value+aging, budget degradation action; sandbox network policy and port fingerprint invalidation; transcript redaction and calibration consumer; continuous-refill scheduling. See [CHANGELOG.md](CHANGELOG.md) and [docs/UNIT_TREE_REDESIGN_ZH.md](docs/UNIT_TREE_REDESIGN_ZH.md).

</details>

## Honest limits

- No equal-budget single-agent benchmark result yet: mechanism design is principled, superiority is **not** yet measured. Run the bench pilot with a real adapter before claiming gains.
- Planner investigation is control-plane excerpt readback, not a free tool session. Delegation/scheduling/budget scores are heuristics awaiting calibration data.
- Sandbox: verify commands and strict Quad agent sessions are default-deny minimal-visibility on Linux (network off for verify where the kernel supports it); API-agent shell mode and the legacy scripts/ overlay sessions still have weaker isolation.
- Legacy engine/classic pipeline are off the routing path (Quad is the only engine), but legacy modules still exist in the tree pending archival/deletion; plane split, CLI consolidation and generated-data removal remain roadmap items, not done.
- This is a self-hosted source release for review, not a turnkey product. Audit and roadmap docs are the authority on boundaries: [docs/AUDIT_FINDINGS_ZH.md](docs/AUDIT_FINDINGS_ZH.md), [docs/ROADMAP_ZH.md](docs/ROADMAP_ZH.md).

## Contributing & community

Contributions are welcome — especially **English documentation** (deep docs are currently mostly Chinese), real-model benchmark pilots, cross-platform CI fixes, and splitting up the large modules listed by `scripts/hygiene.py --summary`.

- [CONTRIBUTING.md](CONTRIBUTING.md) — dev setup, gates, frozen-zone rules
- [GOVERNANCE.md](GOVERNANCE.md) — maintainer roles & decision process
- [docs/HEALTH_AUDIT_2026-12-28.md](docs/HEALTH_AUDIT_2026-12-28.md) — current health score, risks and prioritized work
- [.github/CODEOWNERS](.github/CODEOWNERS) — review ownership
- [docs/GOOD_FIRST_ISSUES.md](docs/GOOD_FIRST_ISSUES.md) — 8 curated, data-backed starter tasks
- [docs/GETTING_STARTED_EN.md](docs/GETTING_STARTED_EN.md) — English 10-minute walkthrough
- Please run `python3 scripts/demo.py` first and include its output in bug reports.

If this project saves you time or teaches you something, **star the repo** — it helps a solo-maintained open-source project grow a community.

## Documentation

Deep docs are currently in Chinese; translations welcome.

- [docs/README.md](docs/README.md) — documentation index
- [AGENTS.md](AGENTS.md) — entry point for an AI agent working on this repo
- [docs/UNIT_TREE_REDESIGN_ZH.md](docs/UNIT_TREE_REDESIGN_ZH.md) — adaptive unit-tree redesign
- [docs/ARCHITECTURE_ZH.md](docs/ARCHITECTURE_ZH.md) · [docs/ARCHITECTURE-MAP.md](docs/ARCHITECTURE-MAP.md) · [docs/adr/README.md](docs/adr/README.md)
- [docs/BEGINNER_GUIDE_ZH.md](docs/BEGINNER_GUIDE_ZH.md) · [docs/AGENT-ADAPTER.md](docs/AGENT-ADAPTER.md) · [docs/RUNTIME-ADAPTER.md](docs/RUNTIME-ADAPTER.md)
- [docs/TESTING-INVENTORY.md](docs/TESTING-INVENTORY.md) · [docs/ENTRYPOINTS.md](docs/ENTRYPOINTS.md) · [CHANGELOG.md](CHANGELOG.md)
- [SECURITY.md](SECURITY.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)

## License

[MIT](LICENSE) © agent-stack contributors. The web console vendors Light UI from Lancer / pi-gui under MIT; see [dashboard/vendor/light-ui/NOTICE](dashboard/vendor/light-ui/NOTICE).
