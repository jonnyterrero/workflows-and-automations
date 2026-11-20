---
name: harness-engineering
description: >-
  Diagnose, build, audit, and teach the harness that makes AI coding agents reliable: AGENTS.md/CLAUDE.md
  routers, feature_list.json state, init.sh verification gates, scope (WIP=1), session handoff, clean-state
  exits, memory, context budgets, tool safety, multi-agent, loop and graph engineering. Use whenever an
  agent forgets context between sessions, drifts out of scope, claims "done" before tests pass, starts
  inconsistently, or when creating or reviewing AGENTS.md, CLAUDE.md, progress or handoff files, or
  designing an agent loop/workflow graph. Also for studying the Learn Harness Engineering course.
  Use even if the user never says "harness."
license: MIT
metadata:
  version: "1.0.0"
  upstream: "walkinglabs/learn-harness-engineering (skills/harness-creator) — see upstream.json"
---

# Harness Engineering

Model capability is not execution reliability. When an agent fails, fix the harness before blaming or swapping the model. Harness = everything that is not model weights.

Not for: model selection, prompt tuning in isolation, chat UI design, or general app architecture.

## Two lenses on the same system

| Course model (conceptual, Lecture 02) | Scorer axes (structural, `validate-harness.mjs`) | Minimal artifact |
|---|---|---|
| Instructions | Instructions | `AGENTS.md` or `CLAUDE.md` — a 50–200 line router |
| State | State | `feature_list.json`, `progress.md` |
| Feedback | Verification | `init.sh` / explicit test, lint, build commands |
| Tools + Environment | Scope | Feature dependencies, done criteria, WIP=1 |
| (across all five) | Lifecycle | `session-handoff.md`, clean-state exit routine |

Feedback/verification is usually the lowest investment and highest return. Fix it first.

## Pick the mode

Classify the request, then follow exactly one path. Say which mode you chose.

### 1. Diagnose — "my agent keeps failing at X"
Walk the five failure layers in order (Lecture 01) and stop at the first one with evidence of a defect:
1. Task not clearly defined → no done criteria / no feature entry.
2. Insufficient context → fails the fresh-session test (below).
3. Misconfigured environment → cannot start or run tests from a clean checkout.
4. Missing verification → done is judged by the agent, not by a command.
5. State lost between sessions → no progress file, handoff, or git checkpoint.
Report: the failing layer, the evidence, the smallest harness change that closes it, and how to confirm the fix (rerun the same task). Treat a low subsystem score as a hypothesis until a failure log or task outcome confirms it.

### 2. Create — new or bare repository
1. Inspect what exists: instruction files, state files, manifests, test/lint/build commands, docs.
2. Ask only for what cannot be inferred: target agent (AGENTS.md vs CLAUDE.md), whether overwriting is allowed.
3. Scaffold with the bundled script (resolve `<skill-dir>` to the folder this SKILL.md was loaded from, e.g. `.claude/skills/harness-engineering` or `~/.claude/skills/harness-engineering`):
   ```bash
   node <skill-dir>/scripts/create-harness.mjs --target /path/to/project [--agent-file CLAUDE.md] [--package-manager npm|pnpm|yarn|bun] [--commands "cmd1,cmd2"]
   ```
   `--force` overwrites existing files — only after the user explicitly approves.
4. If you cannot run scripts (e.g. ChatGPT, no shell), write the files directly from `templates/`, filling every placeholder with real project commands.
5. Replace placeholder features in `feature_list.json` with real ones. Every feature needs the triple: behavior + verification command + status. Size each to finish in one session.
6. Run `./init.sh` once and record the result in `progress.md`. A harness whose verification has never run is not done.

### 3. Audit — existing harness
```bash
node <skill-dir>/scripts/validate-harness.mjs --target /path/to/project            # text report, exit 1 if < 70
node <skill-dir>/scripts/validate-harness.mjs --target /path/to/project --json
node <skill-dir>/scripts/render-assessment-html.mjs --target /path/to/project       # shareable HTML
node <skill-dir>/scripts/run-benchmark.mjs --target /path/to/project --html report.html
```
Then add the checks the scorer cannot do:
- **Fresh-session test**: from repo contents alone, can a new session answer — What is this system? How is it organized? How do I run it? How do I verify it? Where are we now?
- **Startup readiness** (all four required): can start, can test, can see progress, can pick up the next step.
- **Router size**: entry file 50–200 lines; anything else belongs in a topic doc it links to.
- **Staleness**: out-of-date docs are worse than none. Flag any instruction without a source or expiry condition.
Report the five scores, the lowest area, and the first 2–3 changes ranked by expected reliability gain. The benchmark is structural; real effectiveness needs before/after agent runs on representative tasks.

### 4. Run a session inside a harness
- **Start**: read the router → `progress.md` → `feature_list.json` → run `./init.sh` before touching code. If the baseline fails, fix that first.
- **Work**: one active feature (WIP=1). No refactoring until core behavior is verified. Do less, finish it.
- **Done** means executable evidence across three layers: syntax (build/lint/types), behavior (tests), system (end-to-end or real invocation). "Looks right" is not evidence.
- **Exit** (clean state, five dimensions): build passes, tests pass, progress recorded, no stray artifacts, startup path still works. Update `progress.md` and `session-handoff.md`, then commit. Use `templates/clean-state-checklist.md`.

### 5. Design a loop or graph (Lectures 13–14)
- Loop = goal + verification + stopping condition. Start at maturity Level 1 (one goal runner) before scheduling anything.
- Split maker and checker. A model grading its own work is not a gate.
- Add external state (a markdown run log) before adding a timer.
- Draw a graph only if all five hold: decomposable, has branches/rollbacks, intermediate state worth saving, results verifiable, coordination benefit > coordination cost. Otherwise keep the loop.
- Name the four silent costs in the design review: verification debt, comprehension rot, cognitive surrender, token blowout.
Details: [course-principles.md](references/course-principles.md) §13–14.

### 6. Teach — the user is studying the course
Answer from [course-principles.md](references/course-principles.md), cite the lecture number, and link the source lecture. Give the principle, the failure it prevents, and one concrete artifact or command that implements it. Offer the matching lecture exercise when it helps.

## References (load only what the problem needs)

- Course principles, checklists, lecture map: [course-principles.md](references/course-principles.md)
- Memory across sessions: [memory-persistence-pattern.md](references/memory-persistence-pattern.md)
- Context budget, progressive disclosure: [context-engineering-pattern.md](references/context-engineering-pattern.md)
- Reusable workflows as skills: [skill-runtime-pattern.md](references/skill-runtime-pattern.md)
- Permissions, tools, concurrency: [tool-registry-pattern.md](references/tool-registry-pattern.md)
- Delegation, parallel agents: [multi-agent-pattern.md](references/multi-agent-pattern.md)
- Hooks, startup, long-running work: [lifecycle-bootstrap-pattern.md](references/lifecycle-bootstrap-pattern.md)
- Non-obvious failure modes: [gotchas.md](references/gotchas.md)

Templates in `templates/`: `agents.md`, `feature-list.json` (+ `.schema.json`), `progress.md`, `session-handoff.md`, `init.sh`, `clean-state-checklist.md`, `evaluator-rubric.md`, `quality-document.md`.

## Design rules

- The root instruction file is a router: overview, hard constraints, links. Not an encyclopedia.
- Before adding a rule, ask whether it belongs in a topic doc instead. Each rule needs a source, a scope, and an expiry condition.
- Put project facts in the repository, near the code they describe. Knowledge outside the repo does not exist for the agent.
- Verification commands must be explicit and runnable. Error messages should say how to fix, not only that something failed.
- State transitions are earned by passing verification, never by the agent's own judgment.
- Prefer append/update state files over chat history.
- Promote every caught defect class into a permanent check (test, lint rule, architecture script).
- Harness rots like code. Audit regularly, and remove constraints the current model no longer needs.
- Never hide destructive behavior in scripts. Overwrites require explicit approval.

## Deliverable checklist (minimal harness)

- [ ] `AGENTS.md` or `CLAUDE.md` (router, 50–200 lines)
- [ ] `feature_list.json` (behavior + verification + status per feature)
- [ ] `progress.md`
- [ ] `init.sh` that has been run at least once, result recorded
- [ ] `session-handoff.md` for multi-session work
- [ ] Verification evidence or an explicit next action

If you cannot create files, output the exact file contents and the commands to run instead.
