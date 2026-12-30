# Beginner's Guide: Run Your First Task in Ten Minutes

Users only need to remember eight verbs:
`setup / submit / cockpit / watch / pause / resume / steer / result`
(plus acceptance `accept/reject` and revision `amend`).

Follow one path all the way through: demo it to confirm it runs, generate the
configuration, run the health check, submit a task, advance it, open the
cockpit, and accept the result:

```bash
git clone https://github.com/Darling-2/make-things-easy.git
cd make-things-easy
python3 scripts/demo.py                # 30-second key-free demo: see the control plane really run
python3 scripts/flow.py setup --init   # Generate config from agents installed on this machine (does not overwrite files or touch secrets; if an agent is missing, it says what to install)
# Equivalent full version: python3 scripts/bootstrap.py (also merges secrets.env template keys; --check is a read-only dry run)
python3 scripts/flow.py setup          # Health check: whether you can start and which command to run first
python3 scripts/flow.py submit "Generate a README draft in the current directory: explain what this project does and how to run it, then list the commands you actually verified" --name first-task
python3 scripts/flow.py run --topic first-task   # Advance one round (submit only accepts the task; use run --loop for a persistent auto-runner)
python3 scripts/flow.py cockpit        # What is running, where it is stuck, how much it cost, and what it needs from you
python3 scripts/flow.py watch first-task
python3 scripts/flow.py result first-task
python3 scripts/flow.py accept first-task        # Accept it when satisfied
# If not satisfied: python3 scripts/flow.py reject first-task --reason "What is wrong"
```

> `install.sh` is not the installation entry point for new users. It is an
> operations script that reapplies customizations to an **existing Hermes
> deployment** and requires a preinstalled Hermes runtime and gateway keys.
> New users should use the path above and not run it first.

If you change your mind midway: run
`pause first-task --instruction "new requirement"`, then `resume first-task`
to replan with the new requirement. To add only one sentence, use
`steer first-task "prioritize cross-platform support"`; to change the goal or
add a hard constraint, use
`amend first-task --constraint "must support Windows"` (recorded in versioned
ledger entries).

For the web cockpit, run
`python3 scripts/agent-dashboard.py --port 9200` and open `/cockpit`.

## Example Tasks (From Easy to Hard — Copy and Change the Goal)

1. Documentation: `submit "Write a CONTRIBUTING draft for this repository, including local verification commands and actually run them"`
2. Research: `submit "Compare the licenses, maintenance status, and embedded support of three local vector databases, and give a selection recommendation with evidence links"`
3. Tooling: `submit "Build a tool that organizes a downloads directory: classify by type, do not overwrite duplicate names, remain cross-platform, and include tests"`
4. Refactoring: `submit "Unify this project's configuration loading into one module while preserving behavior and passing all tests"`

The trick to writing a goal is to state the deliverable, hard constraints, and
what completion means. The system turns it into a task brief for planning,
execution, and final review. If the acceptance criteria are unsatisfactory,
revise them with `amend` instead of repeating them in chat.

---

# How It Works: From One Message to a Final Delivery

## Three Entry Points to Understand First

1. **Ordinary chat**: A user sends a message through Telegram, WeCom, or another
   channel, and the Hermes Gateway handles it directly as a normal assistant.
   Such messages do not necessarily create a task or enter the multi-agent
   pipeline.
2. **Complex tasks**: Hermes calls `stack_submit`, or the user submits a task
   from the CLI. The system registers the task as a Topic, and the background
   Quad engine takes over. A submission may include `request_id` /
   `reply_to`; after the Topic reaches a terminal state, the system writes the
   delivery summary and artifact list to `delivery-outbox`. External callers
   retrieve it with `stack_deliveries` and acknowledge it with
   `stack_delivery_ack`.
3. **Messages between agents**: `agent_tell` or room messages enter a separate
   message queue and wake a Hermes profile through the bridge. This is the
   instant-messaging path; it is not equivalent to creating a Quad task.

Autonomous managers and explorers can also discover problems during idle time
and propose tasks. Proposals still pass through the same Intake and task-run
pipeline after admission, preserving the autonomous line without bypassing
budget, permission, or review rules.

## The Complete Path for a Complex Task

### 1. Intake: Registration, Rate Limiting, and Workspace Creation

External `stack_submit` first passes Gateway admission, quota, and request
checks, then enters `flow.intake.submit`. The CLI and autonomous proposals
use the same Intake; only the source label differs. Intake creates Topic
metadata, a working directory, and the initial Quad root unit (state `INIT`).
It also deterministically generates the task brief `brief.json` / `BRIEF.md`
through `flow/task_brief.py`: task type, deliverables and acceptance criteria,
constraints, default assumptions, quality rubric, and definition of done.
C1/C4/F1 all compare against the same contract. Users can inspect how the
system understands the goal with `agent-stack brief <topic>`.

### 2. The Unique Execution Loop Claims the Task

`agent-flow.service` continuously runs `flow.py --loop`. `flow.runner`
selects Topics satisfying priority, dependency, and capacity conditions, and
acquires an execution lease through the kernel `flock` so two main loops do not
advance the same task simultaneously. The JSON in `loop.lease` retains only
the last write record and does not prove that the process still holds the lock;
success of the lock claim is determined by the result of `claim()`. The Engine
Router sends a new task to the Quad engine based on the Topic's
`engine_version`. The legacy engine has been deleted; old Topics retain only
their ledgers and are no longer advanced (`intake.retry` explicitly rejects
them; they must be resubmitted through Quad).

### 3. Explore from the Root Down and Decide How to Split

The Quad runner finds currently runnable units, checks cancellation and
human-intervention state and dependencies, then schedules by wave/capacity.
A unit passes through C1 micro-planning, exploration + C2, aggregation + C3,
and macro planning + C4 in sequence; leaf execution then passes E1, and the
root node passes F1 final review before submission to the user. C1 decides the
number of tasks (at most 32; each task is an independent explorer/executor
session) and parallelism (enabled by default, capped at 8). Tasks without
dependencies in the same phase run in parallel, and only one C2 or E1 gate is
called after all of them finish (there is no separate checker per task;
ready waves across Units can also run in parallel). C2 judges only early
exploration and is skipped when there are no exploration tasks; E1 judges
execution artifacts; C4 judges only "continue splitting / switch to
execution / finish", not final review. C3 performs aggregation (collecting
artifacts, writing reports and evidence, and passing the assembly gate). The
`unit_handoff_v1` generated by `build_handoff` is only a completion summary for
the parent, not a session handoff. Session handoff happens in the execution
shell: after same-session compression reaches a threshold, a handoff package
starts a new session to replace the same session slot. Exploration
conclusions, evidence, and workspace changes are saved, and the parent task
passes goals, constraints, and available context to child units.

If C4 determines that the goal can still be reasonably split, the parent unit
creates one or more child units (at least two) in a single `subdivide` call
through the `children` array and waits for them. Child units repeat the
"explore—split" process. Splitting no longer has a fixed tree depth, but requires
at least two independently deliverable sub-goals and checks remaining Unit
budget, explicit depth, and economic limits derived from the Topic's real
calls/tokens/duration. Each Unit performs macro splitting only once; later
dynamic delegation during execution appends more units. When the unit cannot
be decomposed further, is judged atomic, or has insufficient budget, it becomes
a leaf and switches to execution.

### 4. Dependencies Control Parallelism

Child units under the same parent may declare dependencies. Only units whose
dependencies have succeeded enter the ready wave; dependent units wait for
upstream results. Wave size is controlled by run configuration and capacity.
Failed dependencies propagate upward as failures, preventing a parent unit
from waiting forever.

Under the project-level single workspace, **write sessions parallelize by
write set**: tasks/Units with disjoint write sets can modify the same tree
simultaneously; only tasks writing the same file or directory queue. Planning,
review, and other read-only phases can always run in parallel. Different
Topics have independent workspaces and lock directories, so file layers do
not affect one another. Global dependencies across parents remain constrained
by the DAG. Therefore, "there is a DAG" does not mean all work is parallel,
but independent parts do run in parallel.

### 5. Execute and Aggregate from Leaves Upward

Every Unit explores first and then executes; execution is not limited to the
bottom leaf. After child Units finish, a parent Unit also enters its own
execution phase: it reads child deliverables and produces the parent's own
integration/delivery files rather than merely forwarding them. Execution
modifies the **isolated workspace shared by the whole project** within the
authorized work scope. Sessions with disjoint write sets can run in parallel;
overlapping paths queue under path locks. After code paths pass E1, write-set
/commit checks, and sandbox-boundary validation, changes enter the git history
of the project workspace. Child reports, evidence, and delivery information
return to the parent, which then goes through aggregation and the C4 decision.
This continues level by level upward until the root unit forms the complete
delivery.

Context includes inherited goals/constraints as well as exploration results and
child deliverables. Current child delivery reports are passed to the parent as
inline text, which creates context-bloat risk; the robust approach is a short
summary plus verifiable artifact references.

### 6. Final Review, Topic Closure, and Result Presentation

After the root node completes aggregation and the C4 decision, it runs **F1
pre-delivery final review** once (the only independent final review in the
whole project). Before F1, the control plane's `flow/delivery_standard.py`
computes a deterministic delivery scorecard: complete brief, report
containing the standard four sections (conclusion/deliverables/verification/
limitations), readable aggregated evidence, byte-identical artifact SHA-256
hashes, runtime-level acceptance signals, and no failed members in the Unit
tree. If required items fail, the task is rejected with defects before spending
a model final-review call. After F1 passes, the Topic state becomes completed
or failed. The system first gathers the delivery package into
`~/deliverables/<topic>/` (including `RESULT.md`, `BRIEF.md`, `report.md`,
`scorecard.json`, `manifest.json`, and `files/`), then writes the summary,
artifact hashes, and verification conclusion into `delivery-outbox`. Users
view the result card directly with `agent-stack result <topic>`; external
entries retrieve the receipt with `stack_deliveries(reply_to)`, so there is no
need to poll the Topic repeatedly or inspect the console.

## Roles and Services

- **Hermes Gateway / plugins**: receive messages, call tools, carry role
  sessions and model access.
- **Intake / TopicStore**: register tasks, attribute sources, and maintain
  state and workspaces.
- **Agent Flow / Quad Runner**: the single task-advancement loop; builds the
  tree, schedules dependencies, and advances the state machine.
- **Role adapters**: the Manager manages/reviews, the Explorer finds
  information and new ideas, the Planner plans, the Executor changes code,
  the Checker reviews, the Assembler aggregates, and Scribe/Handoff records and
  transfers context. Checkers are dispatched by the control plane; producers
  cannot assign reviews to themselves. Cross-model-family blind review is not
  mandatory yet.
- **Model Router / Allocator**: selects available models by task type, supply,
  and budget. Real routing depends on local configuration.
- **SQLite/file state**: stores Topics, Units, sessions, queues, handoffs,
  events, and run records.
- **Sandbox / project workspace**: one isolated workspace per Topic; sessions
  with disjoint write sets run in parallel while overlapping ones queue; the
  commit gate rejects changes outside the write set.
- **Supervisor / Dashboard**: supervises services, recovers failures, and
  provides status queries. The Dashboard displays progress but does not
  replace final review.
- **Autonomy Manager / Explorer**: produces autonomous proposals in an
  independent background service; proposals enter the same run pipeline
  through Intake.

## Current Capability Boundaries

The system already has the core shape of a recursive Unit tree, project-level
isolated workspaces, leaf execution, upward result aggregation, sibling
dependencies, and capacity-limited scheduling. It cannot yet guarantee that
every arbitrary large complex task is split correctly. Splitting no longer has
a fixed tree depth, but depends on the quality judgment that there are "at
least two independently deliverable sub-goals" and on real resource budgets.
Task quality still depends on the model, input quality, constraint extraction,
context capacity, and checker effectiveness. The project-level single
workspace trades isolation and attribution for write-set locks; independent
parts can run in parallel, while truly conflicting writes queue. Read the
[audit findings](AUDIT_FINDINGS_ZH.md) and [completion roadmap](ROADMAP_ZH.md)
for known boundaries.
