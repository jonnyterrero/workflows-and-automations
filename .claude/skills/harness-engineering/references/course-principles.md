# Course Principles — Learn Harness Engineering (distilled)

Hub-owned summary of the 14 lectures in
[walkinglabs/learn-harness-engineering](https://github.com/walkinglabs/learn-harness-engineering) (MIT).
Each section lists the claim, the failure it prevents, and the artifact that implements it.
Source lectures: `https://github.com/walkinglabs/learn-harness-engineering/tree/main/docs/en/lectures/<slug>`.

## Lecture map

| # | Slug | One-line principle |
|---|---|---|
| 01 | `lecture-01-why-capable-agents-still-fail` | Capability ≠ reliability; check the harness before the model |
| 02 | `lecture-02-what-a-harness-actually-is` | Harness = Instructions + Tools + Environment + State + Feedback |
| 03 | `lecture-03-why-the-repository-must-become-the-system-of-record` | If it isn't in the repo, the agent can't see it |
| 04 | `lecture-04-why-one-giant-instruction-file-fails` | Entry file is a router, 50–200 lines |
| 05 | `lecture-05-why-long-running-tasks-lose-continuity` | Persist state; minimize rebuild cost |
| 06 | `lecture-06-why-initialization-needs-its-own-phase` | Initialize first, implement second |
| 07 | `lecture-07-why-agents-overreach-and-under-finish` | WIP=1; executable completion evidence |
| 08 | `lecture-08-why-feature-lists-are-harness-primitives` | Feature = behavior + verification + state |
| 09 | `lecture-09-why-agents-declare-victory-too-early` | Externalize the done-judgment; 3-layer verification |
| 10 | `lecture-10-why-end-to-end-testing-changes-results` | E2E catches boundary defects; executable architecture rules |
| 11 | `lecture-11-why-observability-belongs-inside-the-harness` | Runtime signals + process artifacts; rubrics |
| 12 | `lecture-12-why-every-session-must-leave-a-clean-state` | Clean state is part of done |
| 13 | `lecture-13-loop-engineering` | Loop = goal + verification + stop; split maker/checker |
| 14 | `lecture-14-graph-engineering` | A loop is a one-node graph; draw graphs only when they pay |

## 01 — Why capable agents still fail
- Model capability and execution reliability are different properties. Swapping models is the most expensive fix and often the wrong one.
- Every failure signals a structural harness defect. Check five layers in order: task definition, context, environment, verification, cross-session state.
- One good `AGENTS.md` can beat a more expensive model.

## 02 — What a harness actually is
- If it is not model weights, it is harness: Instructions, Tools, Environment, State, Feedback. All five are required.
- Feedback (verification) is usually the lowest-investment, highest-return subsystem.
- Measure marginal contribution with controlled-variable exclusion (disable one subsystem, rerun fixed tasks). Locate bottlenecks from failure records, not ablation alone.
- Harness rots like code — audit and pay down harness debt.

## 03 — The repository is the system of record
- Rules in Slack, Confluence, Jira, or people's heads are invisible to the agent. Move decision-critical knowledge into repo files.
- **Fresh-session test** — a new session with only the repo must answer:
  1. What is this system? → `AGENTS.md` / README
  2. How is it organized? → `ARCHITECTURE.md` / module docs
  3. How do I run it? → Makefile / `init.sh` / package scripts
  4. How do I verify it? → test, lint, check commands
  5. Where are we now? → `progress.md` / feature list / git history
- Knowledge lives near code, minimal but complete, updated with the code.
- ACID for agent state: atomic commits, consistency checks, concurrency isolation, durable critical knowledge.
- Stale docs are worse than none: they mislead with confidence.

## 04 — One giant instruction file fails
- "Add a rule" is short-term relief, long-term poison. First ask whether it belongs in a topic doc.
- Entry file = router: overview, hard constraints, links. 50–200 lines.
- "Lost in the middle": critical items at top or bottom; the rest in topic docs.
- Every instruction needs a source, an applicability condition, and an expiry condition.
- Splitting raises signal-to-noise and frees context for the task.

## 05 — Long-running tasks lose continuity
- Context windows are finite; long tasks span sessions; sessions lose information.
- Fix with persistence, not bigger windows: progress files + decision logs + git checkpoints.
- Treat the agent as an engineer whose short-term memory is wiped each session: before clocking out, record what was done, why, and what's next.
- Key metric: **rebuild cost** — time for a new session to recover working state.

## 06 — Initialization needs its own phase
- Initialization and implementation optimize different things; mixing degrades both.
- The first session produces infrastructure only: runnable environment, one passing example test, a startup readiness document, a task breakdown, a clean committed checkpoint.
- **Startup readiness (all four required):** can start, can test, can see progress, can pick up the next step.
- Start from a template, not from scratch. Metrics: time to first passing test; success rate of later sessions without implicit knowledge.
- The investment is recovered within 3–4 sessions.

## 07 — Overreach and under-finish
- **WIP=1** is the safe default: finish one feature, then start the next.
- Completion evidence must be executable ("curl returns 201", not "code looks fine").
- Externalize scope as a machine-readable file in the repo.
- Overreach and under-finish share a cause; fixing one fixes the other. Do less, finish it.

## 08 — Feature lists are harness primitives
- The feature list is the single source of truth for what to do; scheduler, verifier, and handoff all read it.
- Each item needs the triple: **behavior description + verification command + current state**.
- The harness controls state transitions; passing verification is the only upgrade path.
- Granularity: completable within one session.

## 09 — Agents declare victory too early
- Agents are systematically overconfident. Written code is not correct code.
- Externalize the completion judgment; the harness verifies independently.
- Three verification layers, no shortcuts: **syntax** (build/lint/types) → **behavior** (tests) → **system** (end-to-end).
- Error messages should carry repair steps so the agent can self-correct.
- No refactoring until core functionality is verified.

## 10 — End-to-end testing changes results
- Unit tests are blind to component-boundary defects by design.
- E2E tests both catch defects and shift how agents write code toward integration.
- Architecture rules must be executable (checked on every commit), not prose.
- **Review-feedback promotion:** every caught defect class becomes a permanent check.

## 11 — Observability belongs inside the harness
- Design observability in from the start. Two layers: runtime signals (what happened) and process artifacts (why it was done).
- **Sprint contracts** align generator and evaluator before work starts.
- **Scoring rubrics** make evaluation reproducible across evaluators (`templates/evaluator-rubric.md`).
- Observability turns a vague rejection into a specific, fixable defect.

## 12 — Every session must leave a clean state
- Clean state is part of the definition of done.
- **Five dimensions, all checked:** build, tests, progress record, artifacts (no stray/half-done files), startup path.
- Keep a quality document grading each domain A–D (`templates/quality-document.md`).
- Cleanup operations must be idempotent.
- Periodically simplify: disable a harness component, rerun benchmarks, keep/remove/replace.
- "Clean up later" means never. Entropy is the default.

## 13 — Loop engineering
- Loop engineering sits one floor above harness engineering: the harness makes one run reliable; the loop makes continuous runs autonomous.
- Simplest loop (`/goal`): **goal + verification + stopping condition** — moves you from inside the loop to outside it.
- **Six primitives:** Automations (heartbeat/timer), Worktrees (isolation), Skills (stop re-explaining), Connectors (real tools), Sub-agents (keep maker away from checker), External state (loop memory).
- **Maker ≠ checker.** An independent verifier, sometimes a different model, is the baseline guarantee.
- Loops make generation nearly free; judgment becomes the scarce resource.
- **Four silent costs:** verification debt, comprehension rot, cognitive surrender, token blowout.
- **Build your first loop:** (1) pick a task you do ≥2×/week, (2) write goal + stop condition, (3) split maker/checker, (4) add a markdown memory file read at the start of each run, (5) schedule it daily and observe for a week.
- **Maturity ladder:** L1 goal runner → L2 scheduled single task → L3 maker/checker with worktrees → L4 self-feeding from external state → L5 fleet sharing a memory layer. Most teams sit at L2–L3.

## 14 — Graph engineering
- Stack: prompt → context → loop → graph. A loop is a node; goal/verification/stop become the node's internals.
- Graph parts: nodes, edges, shared state, routing.
- Three structural failures of a single loop at scale: **Goodhart** (metric up, business down), **blindness upward** (never asks "right goal?"), **conflict** (independent loops fight). Pin loops to reality with anchors.
- Graph vs workflow: functions in nodes make a workflow; agents in nodes make a graph.
- **Four design questions before drawing:** which loops feed which; who owns the targets; who can veto/roll back; which metrics may move and which stay frozen. Can't answer → don't draw.
- **Five criteria to justify a graph:** independently decomposable, has branches or rollbacks, intermediate state worth saving, results verifiable, coordination benefit > coordination cost.
- Review bandwidth is the ceiling; the orchestration tax doesn't vanish with more nodes.
- Shape isn't load-bearing; replayability, observability, and recoverability are.

## Projects (hands-on)

| # | Project | Practices |
|---|---|---|
| 01 | Baseline vs minimal harness | Measure the delta a minimal harness makes |
| 02 | Agent-readable workspace | Fresh-session test, repo as system of record |
| 03 | Multi-session continuity | Progress + handoff + clean-state checklist |
| 04 | Incremental indexing | Executable architecture checks |
| 05 | Grounded QA verification | Three-layer verification, evidence |
| 06 | Runtime observability & debugging | Runtime signals + process artifacts |
| 07 | First automated loop | Goal loop → timer loop → maker/checker loop |
| 08 | First graph | Draw loop as graph, fan-out/fan-in, rollback + human approval node |

## Frontier harness breakdowns (course section)

Pi (minimal kernel, programmable expansion), Claude Code (four-layer memory, five-level compaction, hooks, sub-agent isolation), Codex (repo as source of truth, AGENTS.md as directory page, worktree isolation), DeepSeek (everything is a plugin, capability seams, event pipeline). Source: `docs/en/harness-designs/`.
