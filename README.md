<div align="center">

# Agent Stack

**Recursive multi-agent orchestration: turn one goal into a tree of units, execute it in an isolated workspace, verify every step, and ship real deliverables.**

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Dependencies: none](https://img.shields.io/badge/dependencies-none-brightgreen)](#quick-start)
[![Platforms](https://img.shields.io/badge/platform-Linux%20%7C%20macOS%20%7C%20Windows-lightgrey)](#platform-support)
[![Version](https://img.shields.io/badge/version-6.63.0-informational)](CHANGELOG.md)

**English** · [简体中文](README.zh-CN.md)

[![Agent Stack banner](docs/assets/banner.svg)](docs/ARCHITECTURE_ZH.md)

</div>

## What is Agent Stack?

Agent Stack is a self-hosted **delivery system** for LLM-driven work. You submit one goal; the system registers it as a **Topic**, builds a recursive **Quad Unit** tree around it, lets leaf units execute inside an isolated project workspace, and verifies every hand-off with deterministic gates before anything is reported as done.

It is not a group chat of agents. A single control plane owns the state machine, the workspace, the budget, the prompts, the transcripts and the final delivery — so a model's own claim of "done" is never evidence.

- **Recursive plan tree** — the root unit explores, decides whether the goal splits into ≥ 2 independently deliverable sub-goals, then children recurse. Depth and unit count derive from real task budgets (calls / tokens / wall time), not a fixed depth.
- **One isolated workspace per Topic** — every unit works in `<topics>/<topic>/workspace`. Write sessions declare a `write_set`; non-overlapping tasks run in parallel, overlapping ones queue.
- **Deterministic verification gates** — C1 micro-plan → C2 explore review → E1 artifact review → C3 aggregate → C4 split/execute decision → F1 root final review. Failed gates produce structured defects and bounded rework, never silent success.
- **Program-owned authority** — verify commands, state transitions, commits/merges and delivery closure are executed by the control plane; the producer can never dispatch its own review.
- **Pluggable execution shell** — run the default CLI backend (Hermes / argv template), or point roles at an HTTP agent, an out-of-process file mailbox, or the built-in OpenAI-compatible API agent. Switch backends in `config/agents.json` without touching the flow.
- **Own transcripts and evidence** — every session's prompt, output, usage and declared artifacts are recorded by the system; switching agents never loses the conversation.
- **Idempotent external delivery** — terminal Topics collect artifacts, and external requests get receipts from a persistent delivery outbox with retry, backoff and acknowledgement.
- **Zero runtime dependencies** — Python standard library only, Python ≥ 3.10. Linux has full capabilities; macOS and Windows run the control plane, orchestration, data layer and external drivers.

## How it works

```mermaid
flowchart TD
  G["Goal — CLI · HTTP gateway · chat plugin · autonomy loop"] --> I["Intake — validate, quota, create Topic + root Unit"]
  I --> R["Root Unit — C1 micro-plan → explore → C2 → aggregate → C3 → C4 macro decision"]
  R -->|"split into ≥ 2 deliverable sub-goals"| C["Child Units — recurse"]
  R -->|"atomic, or budget limit reached"| L["Leaf Unit — execute → E1 review → commit within write_set"]
  C --> A["Leaves execute; every parent integrates its children's deliverables"]
  L --> A
  A --> F["Root F1 final review (only once, before delivery)"]
  F --> D["Deliverables + idempotent delivery receipt"]
```

1. **Intake** registers the goal as a Topic (state, budget, workspace, transcripts) and creates the root Unit in `INIT`.
2. **The single flow loop** (`scripts/flow.py --loop`, one `agent-flow` service) picks runnable units, enforces dependencies and capacity, and advances the state machine.
3. **Explore before splitting.** A unit runs C1 micro-plan → exploration → C2 review → aggregation → C3 → C4 macro decision. C4 only decides *split / execute / finish* — it is not a final review.
4. **Split or execute.** A container creates child units and waits; a leaf enters `EXECUTING`, produces artifacts, passes **E1**, and commits within its `write_set`. Siblings may declare `depends_on` (including cross-parent units), forming a global wait DAG checked for cycles and deadlocks.
5. **Integrate upward.** Every parent runs its own executor after its children finish — it reads child deliverables and produces its own integration artifacts, not just a forward.
6. **Final review and delivery.** The root runs the single **F1** final review, then the Topic closes: artifacts are collected into `~/deliverables/<topic>/` and external callers receive an idempotent receipt.

## Core concepts (60 seconds)

| Concept | Meaning |
|---|---|
| **Topic** | One submitted goal: state, budget, isolated workspace and transcripts (`received → tagged → running → closed / failed`, plus `paused / quarantined`). |
| **Quad Unit** | A node of the recursive plan. `INIT → MICRO_PLANNING → EXPLORING → AGGREGATING → MACRO_PLANNING → EXECUTING → WAITING_CHILDREN → COMPLETED / FAILED`. Containers split; leaves execute. |
| **Gates C1 / C2 / E1 / C3 / C4** | C1 micro-plan; C2 reviews only the upfront exploration; E1 reviews produced artifacts; C3 aggregates; C4 decides split / execute / finish. |
| **F1** | The one independent final review, run by the root before delivery. |
| **`write_set`** | The paths a task declares it will touch. It is the commit/merge gate and the path lock that lets non-overlapping tasks run in parallel — not an OS-level ACL. |
| **Project workspace** | One workspace per Topic (`<topics>/<topic>/workspace`), shared by the whole unit tree. |
| **Execution shell** | `src/agent_stack/agents/shell.py` — default CLI, or HTTP agent / file mailbox / built-in API agent (`config/agents.json`). |
| **Transcripts & captures** | Prompt, output, usage, rc and declared artifacts for every session, stored by the system (`store/transcripts.py`). |
| **Delivery outbox** | Persistent, idempotent external receipts with lease, retry, backoff and ack (`store/delivery_outbox.py`). |

## Design invariants

Three rules are treated as bugs when violated, not style preferences:

1. **Production and judgment are separate.** Checkers are invoked by the control plane; a producer cannot dispatch its own review.
2. **The program owns authority.** Verify commands, state transitions, commits/merges and delivery closure are executed by the control plane. A model reporting "done" is not evidence.
3. **Failure is not success.** After bounded rescue / retry / re-plan with no progress, the unit is quarantined instead of faking a delivery; unreadable values are recorded as `null`, never `0`.

## Quick start

**Requirements:** Python ≥ 3.10. No third-party packages — the runtime is standard library only.

```bash
git clone https://github.com/Darling-2/make-things-easy.git
cd make-things-easy
```

### 1. Run the offline gates (no keys, no network)

```bash
python3 tests/run-local.py          # full portable regression suite (script-style, not pytest)
python3 scripts/lint.py             # syntax / undefined names / swallow-annotation checks
python3 scripts/docscheck.py        # docs ↔ CLI consistency + single version source
python3 scripts/arch-map.py --check # layering, roles, entrypoints
python3 tests/test-architecture.py  # AST layering lock + doc link checks
```

> On Windows use `python` instead of `python3`. Tests that need Linux-only interfaces (bwrap, systemd, `/proc`) or an external Hermes runtime are reported as *skipped* — the CI workflow runs them on Linux.

### 2. Try the control plane without systemd

```bash
python3 scripts/flow.py run                                    # advance the flow one step
python3 scripts/agent-gateway.py --port 9300 --token <TOKEN>   # HTTP API for programs and agents
python3 scripts/agent-inbox.py list --channel worker           # file mailbox for out-of-process agents
python3 scripts/agent-dashboard.py --port 9200                 # web console (loopback only by default)
```

### 3. Configure real model access

Nothing model-related ships with the repository. Copy the example and fill in your own OpenAI-compatible endpoint:

```bash
mkdir -p config/private && chmod 700 config/private
cp config/stack.env.example config/private/secrets.env
chmod 600 config/private/secrets.env
# edit config/private/secrets.env: GATEWAY_URL, GATEWAY_KEY, DASH_TOKEN, ...
```

- [config/README.md](config/README.md) explains every configuration file and its safe defaults.
- Optional role backends: copy `config/agents.example.json` → `config/agents.json`.
- Autonomous implementer line: copy `config/life.example.json` → `config/life.json` (auto-integration stays off).

### Platform support

| Platform | What works |
|---|---|
| **Linux** | Full capability: bwrap sandbox (fail-closed), systemd user units, `install.sh`, worktree and commit gates. |
| **macOS / Windows** | Control plane, Quad orchestration, data layer and external drivers. `sandbox: "auto"` explicitly degrades (logged and recorded in transcripts) because bwrap is Linux-only — use only for trusted tasks, or set `sandbox: "required"` on Linux. |

## Repository map

| Path | Contents |
|---|---|
| `src/agent_stack/flow/` | Intake, scheduling, Quad runner, C1–F1 gates, escalation, delivery, compatibility |
| `src/agent_stack/contracts/` | Data shapes: Topic, QuadUnit, Verdict, Defect … (zero dependencies) |
| `src/agent_stack/agents/` | Role adapters, the execution shell (`shell.py`) and its drivers |
| `src/agent_stack/gateways/` | Model routing, external submission and projection, agent message queue |
| `src/agent_stack/runtime/` | Capacity admission, sandbox, privileges, lifecycle |
| `src/agent_stack/store/` | Topic / Quad / handoff / delivery-outbox / transcripts persistence |
| `src/agent_stack/apps/` | Console data layer (read-only) |
| `src/agent_stack/ops/` | Engine decision, lease, audit, docs and hygiene checks |
| `scripts/`, `bin/` | CLI entry points, operations, diagnostics, installers |
| `dashboard/` | Web console static assets |
| `roles/`, `skills/`, `hooks/`, `plugins/` | Role prompts, reusable skills, hooks, Hermes plugin entry |
| `config/` | Generic configuration and `*.example` templates (no secrets) |
| `systemd/` | Linux user service templates |
| `tests/` | Script-style offline tests (no live probes) |

## Documentation

Deep documentation is currently written in **Chinese** — English translations are welcome.

- [docs/README.md](docs/README.md) — full documentation index
- [AGENTS.md](AGENTS.md) — single entry point for an AI agent working on this repo
- [docs/BEGINNER_GUIDE_ZH.md](docs/BEGINNER_GUIDE_ZH.md) — how one message becomes a final delivery
- [docs/ARCHITECTURE_ZH.md](docs/ARCHITECTURE_ZH.md) — architecture, topology, execution order
- [docs/ARCHITECTURE-MAP.md](docs/ARCHITECTURE-MAP.md) — domains, module ownership, dependency direction
- [docs/adr/README.md](docs/adr/README.md) — architecture decision records
- [docs/AGENT-ADAPTER.md](docs/AGENT-ADAPTER.md) — how any CLI / HTTP / out-of-process agent plugs in
- [docs/RUNTIME-ADAPTER.md](docs/RUNTIME-ADAPTER.md) — CLI engine templates and sandbox policy
- [docs/EXTERNAL-HERMES-GUIDE.md](docs/EXTERNAL-HERMES-GUIDE.md) — external submission, topology and receipts
- [docs/TESTING-INVENTORY.md](docs/TESTING-INVENTORY.md) — test groups, how to run them, platform boundaries
- [docs/AUDIT_FINDINGS_ZH.md](docs/AUDIT_FINDINGS_ZH.md) — audit: capabilities, known defects, limits
- [docs/SECURITY_AND_GITHUB_ZH.md](docs/SECURITY_AND_GITHUB_ZH.md) — security boundaries and publication checklist
- [CHANGELOG.md](CHANGELOG.md) — version history

## Project status and scope

- **Version 6.63.0** — active development. This is a source release for review and self-hosting, **not a turnkey product**: bring your own model endpoint, and follow [config/README.md](config/README.md) on the target machine.
- **Verification scope** — the portable test suite runs on any OS, while Linux-only and external-dependency cases are skipped on macOS / Windows; the CI workflow (`.github/workflows/ci.yml`) runs Linux, macOS and Windows jobs. See the Actions tab for the current CI result, and [docs/TESTING-INVENTORY.md](docs/TESTING-INVENTORY.md) for what each gate does and does not prove. Linux/Pi full regression and real end-to-end model runs remain the authority.
- **Known gaps** — the project is explicit about its boundaries: see [docs/AUDIT_FINDINGS_ZH.md](docs/AUDIT_FINDINGS_ZH.md) and [docs/ROADMAP_ZH.md](docs/ROADMAP_ZH.md). The audit documents, not this page, are the authority on what is and is not production-ready.
- **What is never in this repo** — API keys, runtime state, personal profiles, chat logs or user data. Secrets live in the gitignored `config/private/` partition.

## Security

See [SECURITY.md](SECURITY.md) for the security posture and deployment hardening checklist (loopback-only services by default, token-gated console, fail-closed sandbox, secret isolation).

## Contributing

Issues and PRs are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md). Useful contributions include English translations of the deep docs, deterministic negative tests for the gates, and Linux runs of the platform-specific tests.

## License

[MIT](LICENSE) © agent-stack contributors

---

If this project is useful to you, a star helps others find it.
