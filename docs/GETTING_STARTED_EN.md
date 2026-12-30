# Getting Started (English)

> A 10-minute path from "I've never seen this before" to a real, verified delivery.
> Deep design docs are currently in Chinese ([docs/README.md](README.md)); this guide covers the everyday path in English.

## 0. Requirements

- Python ≥ 3.10, standard library only at runtime.
- Optional: `pyyaml` for installer checks (`python3 -m pip install pyyaml`).
- Linux uses the bwrap sandbox; macOS uses Seatbelt and Windows uses AppContainer plus a Job Object. `sandbox: auto` fails closed when the native backend or required platform capability is unavailable. See [STATUS_ZH.md](STATUS_ZH.md) and `AGENTS.md` for the current verification boundary.

## 1. 30 seconds: see the control plane run (no keys)

```bash
git clone https://github.com/Darling-2/make-things-easy.git
cd make-things-easy
./bin/agent-stack demo
```

Or via Python directly: `python3 scripts/demo.py --json`, or keep the generated workspace: `./bin/agent-stack demo --keep /tmp/my-first-delivery`.

This runs the **real** Quad state machine, gates, `verify_commands`, task brief, scorecard and delivery closure with deterministic fake llm/session/checker scripts (`mode=fake`, `capability_claim=false`). It writes a real `greeting.py` + `test_greeting.py`, and the control plane really executes `python3 -m unittest -q test_greeting.py`. No API key, no network.

## 2. Check what your machine can do (read-only)

```bash
./bin/agent-stack setup               # 5s blocked-only check + one next command
python3 scripts/bootstrap.py --check  # capability matrix, zero writes
```

`setup` tells you exactly what is missing; it does not fake readiness.

## 3. Connect a real model

Nothing model-related ships with the repo. mte can use any CLI agent (Hermes / custom argv), an HTTP agent, a file mailbox, or an OpenAI-compatible API.

**A) Private secrets** (gitignored, `0700` / `0600`):

```bash
mkdir -p config/private && chmod 700 config/private
cp config/stack.env.example config/private/secrets.env
chmod 600 config/private/secrets.env
```

Set at least `GATEWAY_URL` (an OpenAI-compatible endpoint, local or remote) and `GATEWAY_KEY`. `DASH_TOKEN` is only needed for the web console.

**B) Agent shell / driver** (optional, gitignored):

```bash
cp config/agents.example.json config/agents.json
```

`default: "cli"` uses the Hermes CLI; switch to `api-model` (set `endpoint`, `model`, `api_key_env`) or `http-agent` / `mailbox` as needed. `python3 scripts/bootstrap.py` generates a config from what is actually installed without overwriting existing files.

**C) Verify before spending tokens:**

```bash
./bin/agent-stack doctor --quick
./bin/agent-stack config validate
./bin/agent-stack route           # which model a dispatch would land on
```

`./bin/agent-stack selftest models` makes a small real paid call — run it only after configuring credentials.

## 4. Submit your first real goal

```bash
python3 scripts/flow.py submit "Build a tiny CLI tool that counts words in a directory, with unit tests" --name my-task
python3 scripts/flow.py brief my-task       # how the system understood the goal (deliverable / acceptance / assumptions)
python3 scripts/flow.py run --topic my-task # advance one round (or --loop for continuous driving)
python3 scripts/flow.py cockpit             # what is running, where it is stuck, what it costs
python3 scripts/flow.py watch my-task       # block until terminal or a human decision is needed
python3 scripts/flow.py result my-task      # final result card (--json for machines)
```

The CLI equivalent is `./bin/agent-stack submit "..."`, `brief`, `result`, `status`. On completion, `~/deliverables/<topic>/` contains `RESULT.md`, `BRIEF.md`, `report.md`, `scorecard.json`, `manifest.json` and `files/`.

### What the gates mean

| Gate | Question it answers |
|---|---|
| C1 | Is the micro-plan executable and aligned to the task brief? |
| C2 | Is the early exploration sufficient (only when exploration tasks exist)? |
| E1 | Do execution artifacts actually pass objective verification? |
| C3 | Does the aggregated report match real merged artifacts? |
| C4 | Should the parent decompose further, execute, or close? |
| F1 | Root final review before the delivery package is sealed |

`direct` mode skips redundant model gates but still requires executable `verify_commands`; rubric-only direct work is promoted to `standard`. A model saying "done" is never evidence — the program runs verification and owns state transitions.

## 5. Inspect the run

```bash
./bin/agent-stack search "my-task"     # cross-topic read-only FTS5 search
./bin/agent-stack activity             # who did what recently
./bin/agent-stack delivery my-task     # collect the delivery package
./bin/agent-stack dash open            # web console (loopback + ?t=<DASH_TOKEN>)
```

Every prompt, output, usage record and artifact is written under `<topics>/<topic>/transcripts` and `captures`.

## 6. Develop or contribute

```bash
python3 tests/run-local.py             # full offline script-style regression
python3 scripts/lint.py
python3 tests/test-architecture.py
python3 scripts/arch-map.py --check
python3 scripts/docscheck.py
python3 scripts/entrypoint-check.py
python3 scripts/privacy-scan.py
python3 scripts/hygiene.py --summary   # complexity / duplication / doc-drift reconnaissance
```

Tests are **script-style** (`tests/unit/test_*.py` with `check()` / `unittest`, run by `tests/run-local.py`), not pytest. Read [CONTRIBUTING.md](../CONTRIBUTING.md), [GOVERNANCE.md](../GOVERNANCE.md) and [GOOD_FIRST_ISSUES.md](GOOD_FIRST_ISSUES.md) before opening a PR.

## Troubleshooting

| Symptom | What to check |
|---|---|
| `setup` reports blocked items | Follow the single next command it prints; do not skip to `submit`. |
| `submit` accepted but nothing advances | Run `./bin/agent-stack status` and `./bin/agent-stack loop status`; a missing agent backend or paused lease is reported, not hidden. |
| Checker rejects repeatedly | Inspect `<topics>/<topic>/nodes/<unit_id>/events.jsonl` and the feedback file; defects and fingerprints are recorded. |
| `scripts/docscheck.py` fails after your edit | It prints the exact `file:line` and missing command/flag/path. |
| `privacy-scan.py` fails | A key-shaped token, private home path or personal email appeared in a tracked file — remove it before committing. |
| Linux sandbox refuses a command | Do **not** weaken `runtime/sandbox.py`; open an issue describing the exact wall you hit. |

## Honest boundaries

- No equal-budget single-agent benchmark result yet; mechanism design is principled, superiority is **not** measured. Run `python3 scripts/quad-bench.py` with a real adapter to collect evidence.
- Single-family model setups degrade cross-family blind review to same-family isolation with a stricter 0.75 threshold (`family_degraded` events are recorded).
- This is a self-hosted source release for review and experimentation, not a turnkey SaaS.
