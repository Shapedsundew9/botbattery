# Botbattery: Vision

Status: draft for approval, 24 December 2026, revised on 26 December after phase 4: §2 to §5 and §7. It replaces sections 1 and 2 of the
[v0.3 design draft](../history/harness-design-draft-v0.3.md), which is kept as history.

## 1. The problem

A solo developer can already hand real work to coding agents, but running several of them over a long
project goes wrong in predictable ways:

- **Work is hard to trust.** An agent says it is finished. Nobody independent checked, and the files may
  have changed after the last test run.
- **Quota disappears quietly.** Long sessions, expired prompt caches and agents waiting on slow commands
  all spend plan quota without moving the work forward.
- **Runs are fragile.** A crash, a rate limit or a closed laptop loses the thread, and picking it up again
  means paying to re-read everything.
- **The history is lost.** The reasoning, dead ends and costs behind a change live in vendor logs that
  rotate away, so it is impossible to learn which way of working was better.
- **Everything is tied to one vendor.** Each tool has its own way to launch, permit, resume and measure.

## 2. The vision

**Botbattery hands work reliably from one worker to the next, whoever the workers are: a coding agent of any vendor, or a
plain Python script.**

It runs workers one after another, each short-lived, under a small, predictable Python program. The program decides what
runs next, gives each worker a bounded task, checks the result itself, saves it, and keeps a complete record. Three things
make it worth having:

1. **Robust handoff.** Work passes on only after it is verified, and an interruption loses at most the current turn.
2. **Interchangeable workers.** The vendor of an agent is a setting. Moving a role to another one changes no other part.
3. **Scripts as equals.** A Python worker gets its task, hands in its result and is recorded in the same way as an agent.
   Models are used for judgement and writing. Everything that can be a script is a script.

It is two products that share one record, built in this order:

1. **The orchestrator** gets a task from "ready" to "checked and committed", and survives interruption.
2. **The flight recorder** shows what runs cost, what filled the context, where the cache was lost, and how two models
   did on the same task. It was built in M4 and is finished.

Raw transcripts are saved from the first run, because they cannot be recovered later.

### 2.1 The two layers

The harness does not know what a project builds, or what its workers are doing. That knowledge belongs to the project.

| The harness (framework) | The project (configuration) |
| :--- | :--- |
| Starts, limits, stops and recovers workers | Which roles there are, and which worker fills each |
| Requires a message from every worker, wraps it in an envelope of its own, and carries it to the next role | What a role is asked, what its message holds, and what a task ends with: files, a finding, figures or anything else |
| Runs the checks, and refuses changes to files that the message does not name | Which checks there are, and what passing means |
| Parks work when a vendor's quota is low | Which thresholds apply |
| Records inputs, transcripts, cost and refused work | What a failure means, and what to do about it |
| Explains its own failures: a crash, a timeout, a lost connection | Explains why the work was not good enough |

**A protocol inside a protocol.** The project's protocol travels inside the harness's. The harness insists that a worker
communicates: a run that ends in silence is never accepted. It does not insist on a file. Whether a task must change files is
for the project's contract to say.

**The test for a new feature:** if it needs to know that the work is code, or which vendor does it, it does not belong in the
harness. A vendor's details belong in its adapter, and a project's in `.harness/`.

**Not there yet.** After M4 the order coder, checks, reviewer is fixed in the engine, the prompts and the form of a review are
written for code, finished work without a changed file is refused, and Claude's quota windows are in the project settings.
Phase 5 removes the vendor and the need for a file from the harness, and phase 6 takes on the roles. The [drift review](../history/vision-drift-review.md) says how this came about.

## 3. Who it is for, and its surroundings

- **User:** one developer, running it on their own repositories.
- **Limits:** a subscription quota is the scarce resource, not wall-clock time. Work therefore runs one task at
  a time, and pausing for quota is normal behaviour and not an error.
- **Workers:** command-line coding agents reached over the Agent Client Protocol (ACP), and Python workers. Claude is the
  only vendor so far. Antigravity (`agy`) is next, and others and local models can follow.
- **Repositories:** ordinary Git repositories, both general software and scientific code. A task starts from
  a commit, but need not end in one.

**Not goals:** a hosted service, a team product, a custom web interface, a general workflow engine, or
replacing the coding agents themselves.

## 4. How it works

1. The scheduler picks the next ready task and checks the quota of its worker, if it has one.
2. A worker starts in a prepared workspace with a short brief, the tools it needs and nothing else.
3. The worker submits its message: the project's content in the harness's envelope. It names every file that the worker changed, if any.
4. The harness checks the message against the contract and the files, runs the project's checks itself, and keeps a **receipt**.
5. If something is missing, the worker gets a chance to repair it in the same session, while its cache is warm.
6. The accepted result becomes the input of the next role, for example from coder to reviewer.
7. The harness saves the accepted message and commits changed files, if there are any. Rejected work is kept under a hidden Git reference so it can be studied.
8. The transcript, token counts and verdict are saved whatever the outcome.

## 5. Principles and hypotheses

### 5.1 Principles that do not bend

The first six are stated as testable invariants in [architecture.md](architecture.md). The last four get theirs in the phase that
builds them.

- A worker's own word is never enough. The harness verifies all that the contract makes checkable.
- A worker cannot change the rules that judge it.
- Workers do not commit, push or publish.
- Workers receive only the secrets their task needs, which is usually none.
- An interruption at any moment loses at most the current turn, never accepted work.
- Every run leaves a transcript, including failed ones.
- The harness names no vendor outside that vendor's adapter (phase 5).
- A Python worker and an agent meet the same contract, gate and record (phase 5).
- Every accepted run has handed in a message. Only the project's contract can ask for files as well (phase 5).
- The harness assumes nothing about what a project builds or which roles it has (phase 6).

### 5.2 Hypotheses

| Hypothesis | State, 26 December 2026 |
| :--- | :--- |
| Repairing in the same session is cheaper than starting again | Held in one spike: about 60% of the cost of a new session (D-10) |
| ACP adapters expose enough to enforce permissions and count tokens accurately | Held for Claude, with extensions of its adapter. Open for other vendors |
| A cheaper model with a good brief and an independent review matches a dearer model working alone | Not seen so far: with Haiku as the coder, one of three tasks was accepted |
| Recorded runs will show clear enough patterns to set limits for thrashing and cache loss | Open: too few cases |
| One small worker interface fits two vendors and a Python script | Open: phase 5 tests it |
| A project can define its roles without the harness becoming a workflow engine | Open: phase 6 tests it |

If the fifth one fails, the promise of interchangeable workers has to be narrowed or dropped, and not hidden behind special cases.

## 6. Re-running, not replaying

The draft promised exact, deterministic replay. Model output does not repeat, so that cannot be kept. What we can
do is record every input (commit, prompt, contract, model, settings and tool versions) and **re-run from those
recorded inputs**, then compare the outcomes.

## 7. How we will know it works

| Measure | Target | First measured |
| :--- | :--- | :--- |
| Accepted work that later turns out not to match its receipt | 0 | M2 |
| Runs with a complete transcript and token record | 100% | M2 |
| Harness killed mid-run and recovered without manual repair | Every injected kill | M2 |
| Tasks accepted without human help | Record a baseline, then improve | M3 |
| Quota used per accepted task | Record it for every task; the project judges it | M3 |
| Quota pauses that resumed unattended | Every pause | M3 |
| Vendor names in the harness outside an adapter | 0 | M5 |
| Changes to the engine to move a role to another worker | 0 | M5 |

Two points could have stopped the project, and both are settled: M2 recovers from a kill, and after M3 the user went on to the
flight recorder. The harness measures; whether a cost was worth it depends on the task, so that judgement belongs to the user and to how a project sets up its agents.

## 8. Roadmap

The milestones and their gates are in [strategic-planning-backlog.md](strategic-planning-backlog.md). Only the next
milestone is planned in detail.
