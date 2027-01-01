<div align="center">

# mte

**Make Things Easy — a self-hosted multi-agent delivery system for complex tasks.**
**Decompose only when it pays, verify with evidence, and record failures as failures.**

[![CI](https://github.com/Darling-2/make-things-easy/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Darling-2/make-things-easy/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Dependencies: none](https://img.shields.io/badge/dependencies-none-brightgreen)](#quick-start)
[![Platforms](https://img.shields.io/badge/platform-Linux%20%7C%20macOS%20%7C%20Windows-lightgrey)](#platform-support)
[![Version](https://img.shields.io/badge/version-6.88.0-informational)](CHANGELOG.md)

**English** · [简体中文](README.zh-CN.md)

[![mte banner](docs/assets/banner.svg)](docs/ARCHITECTURE_ZH.md)

[30-second demo](#try-it-in-30-seconds) · [Why mte](#why-mte) · [How it works](#how-it-works) · [Quick start](#quick-start) · [Safety](#safety-boundaries) · [Known limits](#known-limits) · [Docs](#documentation)

</div>

## Try it in 30 seconds

**No API key. No network. No third-party runtime dependencies.** Run the real Quad control plane end-to-end with a deterministic scripted agent — the verification command is genuinely executed:

```bash
git clone https://github.com/Darling-2/make-things-easy.git
cd make-things-easy
python3 scripts/demo.py
```

```
Unit 状态链  : MICRO_PLANNING → EXECUTING → AGGREGATING → MACRO_PLANNING
verify 命令  : python3 -m unittest -q test_greeting.py
  ✓ rc=0  Ran 3 tests in 0.000s  OK
final_verify : True · scorecard: 100/100
结果    : closed / COMPLETED · 5 步 · ~1.5s · 0 API keys · 0 network
产物    : README.md, greeting.py, test_greeting.py
```

[![mte 30-second demo](docs/assets/demo.svg)](docs/assets/demo.svg)

The planner, agent and checker in this demo are **deterministic scripts** (`mode=fake`); the state machine, gates, verify execution, task brief, scorecard and delivery closure are the **real production code**. It exercises the control plane end to end; real-model output quality is covered in [Quick start](#quick-start).

## What is mte?

mte turns one goal into a **Topic** with an isolated workspace, a recursive **Quad Unit** tree, a task brief, budgets, transcripts and a delivery package. A single deterministic control plane owns state, scheduling, verification, commits/merges and delivery closure. Models produce work and judgments; the control plane owns authority and treats a model's claim of "done" as pending evidence.

It is built for long, complex development, research and operations tasks where decomposition, context isolation, independent verification and an audit trail matter.

## Why mte?

Most agent frameworks are either chat loops or fixed DAGs where the model decides when it is done. mte flips the authority: **models produce work and judgments; the program owns state, verification, commits and delivery.**

| | mte | Typical agent frameworks | Coding agents (CLI/IDE) |
|---|---|---|---|
| Unit of work | Typed **Unit contract** (goal, deliverable, acceptance, write set, budget share) | Message / prompt / graph node | Session / turn |
| Who decides "done" | Deterministic `verify_commands` + independent checker gates (C1/C2/E1/C3/C4/F1) | Model self-report or human | Model self-report |
| Decomposition | Adaptive: solo by default, split only when parallel/context/risk benefit beats coordination cost | Often fixed roles or static graph | Implicit / manual |
| Execution boundary | Project-level workspace, verified-before-merge branches, native OS sandbox on Linux (bubblewrap), macOS (Seatbelt) and Windows (AppContainer + Job Object) | Varies / often host-only | Host-only |
| Auditability | Task brief, transcripts, attempt ledger, delivery scorecard, `RESULT.md` | Usually logs only | Session history |
| Runtime footprint | **Python stdlib only**, runs on a 4 GB Raspberry Pi | Often many dependencies | Native binary + cloud service |

If you want an inspectable, self-hosted runtime built to attempt long tasks with evidence-backed delivery, keep reading.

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

The state machine is a single truth in `contracts/unit.py` (`QuadUnit`): **nine `QuadPhase` values** (`INIT / MICRO_PLANNING / EXPLORING / EXECUTING / AGGREGATING / MACRO_PLANNING / WAITING_CHILDREN / COMPLETED / FAILED`) × **four `ScheduleState` values** (`ready / blocked / running / done`) × **six `ControlState` values** (`running / requested / pausing / paused / replanning / retired`), with `ALLOWED_TRANSITIONS` and 74 legal `LEGAL_STATES` checked by `validate_state()`. The demo output above prints only the four phases that run visits. Gates: C1 plan, C2 exploration, E1 execution, C3 aggregation, C4 split/execute decision, F1 root final review. Direct mode skips redundant review but still requires executable verification; rubric-only direct work is promoted to standard review.

## Design principles

1. **Default to one capable lead agent.** Split only when parallel benefit + context-isolation benefit + risk-isolation benefit exceeds coordination, handoff, aggregation, checking, token and latency cost.
2. **A Unit is a work contract**: goal, deliverable, acceptance, interface, independence, write set, budget share and typed ports.
3. **Evidence before decomposition.** Planners see a deterministic workspace index and may request bounded read-only excerpts before committing to a plan.
4. **Production and judgment are separate.** Checkers are dispatched by the control plane; a producer cannot review itself.
5. **The program owns authority.** Verify commands, state transitions, merges and delivery are executed deterministically.
6. **Failure is localized.** Failed children are quarantined for parent decision, replacement or explicit degradation; partial delivery is labelled before final review.
7. **Calibrate by measurement.** Attempt ledger, checker confidence and an equal-budget benchmark harness calibrate strategy claims.

## Constitutional guardrails

1. **Production path locked to k=1 (no Best-of-N).** `flow/arena.py::requested_k()` returns 1 by default; multi-candidate Arena is reachable only with an explicit `AGENT_STACK_ARENA_ALLOW_EXPERIMENT=1` experiment flag (executor task with non-hollow verify commands, `AGENT_STACK_ARENA_K=2..5`). Production delivery never buys pass rate by parallel sampling.
2. **Dual low-cost model families + ≤5% high-tier escalation slots.** Routine generation and cross-family review prefer two independent low-cost model families (avoiding `family_degraded`); flagship models are limited to C4 decomposition, F1 final review and same-fingerprint 2-fail diagnosis (`c4_decompose` / `f1_final` / `same_error_diag`), hard-capped at ≤5% of topic calls by `gateways/model/policy_scoring/escalation.py::claim_escalation()`. Never bind routine planner/checker roles wholesale to expensive reasoning models.
3. **Frozen blind exam is isolated.** `eval/equal-budget-pilot.json` (20 tasks) is a 100% frozen final blind exam and must never be wired into automatic RSI promotion loops, hyperparameter search or policy screening gates; `flow/evolution.py::leakage_critic` blocks eval leakage at runtime, `scripts/lint.py::check_benchmark_leakage` is the static iron curtain, and `_benchmark_ids()` skips this frozen file. Automated strategy evolution only uses the local historical World Pool (0-token counterfactual replay), an isolated internal dev calibration set, and online observation windows (`L0 <= 2` / `L2 CoP` purchasing-power lock).
4. **Harness² dual-track boundary.** Manager (`INV` internal track, offline file-only tools) only proposes 0-token static rules — accepted into `config/learned-gates.json` after fault-sample positive blocks plus repo-wide zero-false-positive blind verification — or issues a ResearchBounty; Explorer (`DOM` external track, 70% bounty / 30% free exploration) runs through offline-sandbox spike verification and may write domain capsules only, physically prohibited from modifying `src/agent_stack/` kernel source (`kernel_path_hits`).
5. **State machine truth.** `contracts/unit.py` is the single source (see the nine-state three-axis paragraph above).
6. **Engineering guardrails.** Python stdlib only; one-way layering enforced by `scripts/arch-map.py --check` (Rank 0 = `contracts/ports/core/runtime`); every file <1500 lines and `config/god-file-exemptions.json == {}`; new code has 0 plain comments and single-line docstrings; no real local private paths.

## Core mechanisms

### Adaptive unit tree
- **Dynamic delegation:** an executor that discovers an isolatable subproblem mid-work can emit an explicit `DELEGATION_JSON` charter; the control plane validates deliverable/acceptance/interface/independence/budget/write-set overlap, appends a child wave, waits, then the parent resumes and integrates. Single-child delegation and replacement of a failed child are supported; policy-rejected work cannot delegate around the rejection.
- **Exploration can change the plan:** declared unknowns or an explicit `PLAN_CHANGE:` trigger one evidence-based confirm/revise replan before executors run.
- **Typed spec & handoff:** Units carry normalized spec and structured handoff (decisions, assumptions, risks, open questions, evidence, deliverables, verification), so aggregation preserves semantics.
- **Typed ports:** JSON schema subset, Python symbol/parameter checks, file artifacts and CLI/HTTP declarations are validated before an export may publish READY. A changed port fingerprint bumps the export version and supersedes the old shape; consumers may pin `expected_port_sha256`.

### Planning with evidence
- Deterministic planner evidence pack: bounded workspace index, tests, sibling state/handoff decisions and failures — never file bodies, never head-clipped JSON — plus a coupling map: Python import edges and a multilingual RepoMap (TS/JS/Go/Rust/C/C++ import edges and symbol skeletons, `core/repomap.py`).
- **Investigation loop:** Micro/Macro planners may first answer `{"investigate": [...]}`; the control plane returns bounded read-only excerpts/search hits from inside the workspace (sensitive paths and escapes refused, total capped, max 2 rounds), then the planner commits to a decomposition.

### Budget as allocation and circuit breaker
- Each subtree gets a share of root calls/tokens/wall time (product of `budget_share` along the path, children total ≤ 85%, ≥15% reserved for parent integration/final review).
- Usage is attributed to the owning Unit. At the 85% soft limit, new delegation is refused and parallelism is capped to serial convergence; the hard root budget still fail-closes.

### Scheduling
- Ready Units are scored by downstream unlocks, phase, depth and waiting age, so critical work goes first and low-fanout work cannot starve.
- **Continuous refill:** when a running Unit finishes, the next ready Unit is admitted immediately (reloaded and rechecked) instead of waiting for a whole wave barrier. Fatal pause/budget/infra signals stop refill.

### Verification economics & failure handling
- Objective verify failure does not buy a model checker; `NO_CHANGE:` is a legitimate outcome when verification passes.
- Isolated task changes are verified before merge; verify-failed branches are discarded. Merged results are re-verified, and failure resets to the pre-merge HEAD. Shared-workspace verify failure rolls back changed paths.
- **Attempt strategy ladder:** defect fingerprints are normalized so rewording does not reset the count — first failure fixes precisely, second forces a fresh session and strategy change, third forbids same-route retry (delegate, replan or degrade explicitly).
- Checker pass requires numeric confidence/evidence coverage ≥ 0.5 (standard/full), raised to ≥ 0.75 under single-family degraded review; a `pass` with unresolved blocker/major issues or missing scores under degraded review is downgraded to rework (`quad_verdict_rules.py`).

### Measurement
- Append-only attempt ledger (locked, bounded fields, spec hashed) plus `recommend()` calibration by success rate and tokens per success; insufficient samples produce no recommendation.
- `scripts/quad-bench.py` compares `single_lead`, `quad_direct`, `quad_adaptive`, `flat_fanout` and `Q1` arms under equal budgets with hidden acceptance the adapter never sees. Fake mode validates harness shape; pilot tasks are calibration placeholders.
- `scripts/eval_paper.py run-matrix --task <tasks.json> --arms Q1` is the current Quad benchmark arm (`pilot` wraps the frozen equal-budget exam; `run`/`run-matrix` take any tasks file): it submits a Quad topic in a temporary store, drives it, runs hidden acceptance afterwards, and ledgers `tokens`/`wall_s`/`tool_calls` against the same-budget fields. Fake rows are labeled `mode=fake`, `capability_claim=false` (harness evidence). Hard token/wall budgets are enforced by pre-dispatch reservation: parallel dispatches reserve estimated tokens/wall atomically and are refused fail-closed past the cap, then settle against actuals. The 20-task `eval/equal-budget-pilot.json` is a 100% frozen final blind exam — run manually only, never as automatic RSI input.

### Pluggable execution shell
- Any CLI agent (argv template), HTTP agent, file mailbox, or built-in OpenAI-compatible API agent can back a role — swap the shell without changing the workflow. Every prompt, output, usage record and artifact is written to `store/transcripts/`. The built-in API agent exposes an ACI tool engine (`edit_file` unique-hit edits, paged `read_file`, `outline_file`, `search_code`) with depth-tier step budgets and repeated-failure correction, so edits no longer require whole-file rewrites. Dirty worktrees are snapshotted to `refs/quad/checkpoints` on timeout and restored deterministically on retry (`flow/worktree_checkpoint.py`).

## Safety boundaries

- Verify/hypothesis commands and agent sessions run inside the platform-native OS sandbox: bubblewrap on Linux, Seatbelt (`sandbox-exec`) on macOS, and AppContainer + Job Object on Windows. All three use default-deny minimal visibility, read-only system/toolchain allowlists, writes only to the workspace/explicit writable paths, cleared environment with an explicit allowlist, and **no network by default** (Seatbelt `deny network*`; AppContainer starts with no network capability SID; bwrap uses a network namespace when available, else explicit fail-closed/opt-in semantics). Missing or unbuildable backend fails closed on every platform (with an event recorded for `sandbox: auto`). Agent sessions that need model APIs opt in to network explicitly.
- Frozen-zone manifest is fail-closed; delegation cannot bypass policy rejection; budget/depth/cycle/acceptance checks fail closed.
- Gateway/dashboard enforce Host/Origin/Sec-Fetch/Content-Type checks; transcript capture refuses sensitive paths and redacts secret shapes before writing; captured copies are `0600`.
- Secrets live only in gitignored `config/private/` (0700/0600) or environment variables. Nothing secret ships in this repo.

## Quick start

**Requirements:** Python ≥ 3.10, standard library only at runtime. The installer's config check also uses PyYAML (`python3 -m pip install pyyaml`) if you run `install.sh` or installer tests on Linux. `install.sh` re-applies customization to an existing Hermes deployment; new users follow the path below.

One path end to end — demo → generate config → confirm → submit →
run → cockpit → result:

```bash
python3 scripts/demo.py                # 30s, zero keys — start here
python3 scripts/flow.py setup --init   # generate config from installed agents (never overwrites, no secrets)
# full equivalent: python3 scripts/bootstrap.py --check   # capability matrix, zero writes
python3 scripts/bootstrap.py           # ...or bootstrap directly (also merges secrets.env template keys)
python3 scripts/flow.py setup          # confirm: ready or not, and the one next command
# development checks:
python3 tests/run-local.py          # full portable regression (script-style, not pytest)
python3 scripts/lint.py
python3 scripts/docscheck.py
python3 scripts/privacy-scan.py
python3 scripts/arch-map.py --check
python3 tests/test-architecture.py
```

> On Windows use `python` instead of `python3`. Platform capabilities are native on all three OSes: bubblewrap / systemd --user on Linux, Seatbelt / launchd LaunchAgent on macOS, AppContainer+Job Object / Task Scheduler on Windows; v7 tests are self-contained (the external-dependency skip list is empty) and the current local run has 0 skips. CI runs the same suite on Linux, macOS and Windows.
> The `bin/agent-stack` wrapper exposes the same entry points (`demo`, `setup`, `submit`, `brief`, `result`, `doctor`). Use `bin/agent-stack` (bash) on Linux/macOS, and the native `bin\agent-stack.cmd` or `bin\agent-stack.ps1` (backed by `bin/agent-stack.py`) on Windows; the Windows entry delegates to the same Python CLIs and preserves arguments/exit codes.

```bash
python3 scripts/flow.py submit "Build a tool that organizes my desktop files, must be cross-platform" --origin human --name my-task
python3 scripts/flow.py run --topic my-task   # advance one round (submit only accepts; or --loop / agent-flow daemon)
python3 scripts/flow.py brief my-task     # how the system understood the goal
python3 scripts/flow.py cockpit           # what's running, what's blocked, what needs you
python3 scripts/flow.py result my-task    # delivery result card (--json for machines)
python3 scripts/flow.py accept my-task    # accept the delivery (or reject --reason "...")
python3 scripts/agent-gateway.py --port 9300 --token <TOKEN>
python3 scripts/agent-dashboard.py --port 9200

# Native desktop app (Electron): own window/menu/tray/notifications, starts the local control plane
cd desktop && npm install && npm start    # see desktop/README.md
```

After closure, `~/deliverables/<topic>/` contains `RESULT.md`, `BRIEF.md`, `report.md`, `scorecard.json`, `manifest.json` and `files/`.

Configure model access (nothing model-related ships with the repo):

```bash
mkdir -p config/private && chmod 700 config/private
cp config/stack.env.example config/private/secrets.env
chmod 600 config/private/secrets.env
# edit: GATEWAY_URL, GATEWAY_KEY, DASH_TOKEN, ...
```

See [config/README.md](config/README.md). Optional role backends: `config/agents.example.json` → `config/agents.json` (CLI default; HTTP agent, file mailbox and built-in OpenAI-compatible API agent are supported). Explorer/manager state, calibration data and benchmark outputs use the `life/` runtime directory.

**Data stays separate from code.** Runtime state lives outside the repository: desktop settings/logs/cache in the OS application-data directory (or `MTE_USER_DATA_DIR`), and projects/transcripts/deliverables under `$AGENT_STACK_HOME` when set or `$HOME` by default (`topics/`, `life/`, `deliverables/`, `agent-stack-mailbox/`, `epics/`). Only generic `*.example.*` templates are tracked; local `config/agents.json`, `config/hermes-profiles.json`, `config/private/` and runtime data are gitignored and excluded from desktop packages. A clean clone or Release package starts with empty user data and never embeds personal paths or history.

### Platform support

| Platform | What works |
|---|---|
| **Linux** | Full capability: bubblewrap OS sandbox (fail-closed, minimal visibility), systemd `--user` services via `agent_stack.ops.services`, `install.sh`, worktree/commit gates, Linux `priv-exec` helper with allow/deny lists. |
| **macOS** | Full capability with native mechanisms: Seatbelt `sandbox-exec` sandbox (default deny, read-only allowlist, writes only to workspace/explicit paths, real `deny network*`, cleared env, fail-closed; overlay sessions explicitly log read-only fallback and can be made hard-fail with `AGENT_STACK_REQUIRE_OVERLAY_DISCARD=1`), launchd LaunchAgent services (auto-generated plist, `launchctl bootstrap/bootout/kickstart`, real status/MainPID via `services`), native liveness/process tokens, `LockFileEx`-equivalent POSIX `flock` shared/exclusive locks, real resource metrics (`proc_pid_rusage`/host_statistics), `bin/agent-stack`. Privileged `priv-exec` helper is explicitly unavailable (fail-closed) on macOS without a separately installed admin helper. |
| **Windows** | Full capability with native mechanisms: AppContainer + Job Object sandbox via pure-ctypes (`CreateAppContainerProfile`, per-SID ACL grants, no network capability unless `allow_network`, `KILL_ON_JOB_CLOSE`, fail-closed), Task Scheduler user-task services (`schtasks` + generated XML + `service_runner` PID/log wrapper), `LockFileEx`/`UnlockFileEx` true shared/exclusive file locks, `GetProcessTimes` start tokens and process-tree termination, GlobalMemoryStatusEx/GetSystemTimes metrics with honest `None` where no native equivalent exists, native entry `bin\agent-stack.cmd` / `.ps1` / `bin/agent-stack.py`. Privileged `priv-exec` helper is explicitly unavailable (fail-closed) on Windows. |

The shared service abstraction (`agent_stack.ops.services`) exposes `install/uninstall/start/stop/restart/status/is_active/is_enabled/main_pid/list_installed/failed_units/diagnose` on all three platforms; `bin/agent-stack`, `doctor`, diagnostics and console use it instead of calling `systemctl` directly. Tests run natively on all three platforms; `EXTERNAL_DEPS` is empty (no external Hermes runtime needed) and the current local run has 0 skips. Detailed runtime contracts are in [docs/RUNTIME-ADAPTER.md](docs/RUNTIME-ADAPTER.md) and [docs/ARCHITECTURE_ZH.md](docs/ARCHITECTURE_ZH.md).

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
| `desktop/` | Native Electron desktop app (own window/menu/tray/notifications; probes and drives the local control plane) |
| `tests/` | Script-style offline tests with negative cases for gates |

**Engine note:** Quad is the sole delivery engine — the legacy unit engine and classic pipeline are physically removed (listed in `scripts/arch-map.py::RETIRED_LEGACY_MODULES`); intake rejects legacy topics and `scripts/legacy-drain.py` only observes leftover legacy records. Model-supply data carries a provenance manifest (`scripts/model-provenance.py`).

## Current status (2027-01-01)

- Version **6.88.0**; core runtime stays **stdlib-only**.
- Current tracked inventory: **1144** files, **320** `tests/unit` test files, **66** top-level test scripts and **525** Python files covered by `scripts/lint.py`. Latest local macOS run: **390 passed / 0 failed / 0 skipped** (`tests/run-local.py -j 8`, 2027-01-01); lint, lint-gate, docscheck, privacy-scan, arch-map, entrypoint-check, hygiene and test-architecture green. Details: [docs/TESTING-INVENTORY.md](docs/TESTING-INVENTORY.md); [docs/STATUS_ZH.md](docs/STATUS_ZH.md) keeps dated batch evidence.
- v7 added the ACI tool engine, worktree checkpoints, sandbox profiles, multilingual repository mapping and learned gates. The old automatic life-integration production files and the removed legacy-life top-level tests are gone.
- Recent releases: v6.87 deepened the interaction protocol (QUESTION creates a decision gate, rework convergence and defect memory); v6.86 tightened agent-to-agent feedback/handoff fidelity, closed approval-bypass and A2A outbound security holes, and removed six retired legacy modules; v6.85 added A2A client/server, multi-source triggers, decision gates, guardrail adjudication and OTel metrics. Full history: [CHANGELOG.md](CHANGELOG.md).

## Known limits

- No equal-budget single-agent benchmark result yet: the mechanism design follows established principles; measured gains await the bench pilot with a real adapter.
- Planner investigation is control-plane excerpt readback. Delegation/scheduling/budget scores are heuristics awaiting calibration data.
- Sandbox: verify commands and strict Quad agent sessions are default-deny minimal-visibility on Linux (network off for verify where the kernel supports it); API-agent shell mode and compatibility CLI overlay sessions have coarser isolation.
- This is a self-hosted source release. Current boundaries are in [docs/STATUS_ZH.md](docs/STATUS_ZH.md) and [docs/ROADMAP_ZH.md](docs/ROADMAP_ZH.md); [docs/AUDIT_FINDINGS_ZH.md](docs/AUDIT_FINDINGS_ZH.md) and [docs/HEALTH_AUDIT_2026-12-28.md](docs/HEALTH_AUDIT_2026-12-28.md) are dated snapshots.

## Contributing & community

Contributions are welcome — especially **English documentation** (deep docs are currently mostly Chinese), real-model benchmark pilots, cross-platform CI fixes, and splitting up the large modules listed by `scripts/hygiene.py --summary`.

- [CONTRIBUTING.md](CONTRIBUTING.md) — dev setup, gates, frozen-zone rules
- [GOVERNANCE.md](GOVERNANCE.md) — maintainer roles & decision process
- [docs/GOOD_FIRST_ISSUES.md](docs/GOOD_FIRST_ISSUES.md) — curated, data-backed starter tasks
- [docs/GETTING_STARTED_EN.md](docs/GETTING_STARTED_EN.md) — English 10-minute walkthrough
- [.github/CODEOWNERS](.github/CODEOWNERS) — review ownership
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

[MIT](LICENSE) © mte contributors.