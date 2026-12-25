# Botbattery: Vision

Status: draft for approval, 24 December 2026. It replaces sections 1 and 2 of the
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

Botbattery runs coding agents as short-lived workers under a small, predictable Python program. The program
decides what runs next, gives each worker a bounded task, checks the result itself, commits it, and keeps a
complete record. Models are used for judgement and writing code. Everything that can be a script is a script.

It is two products that share one record, built in this order:

1. **The orchestrator** gets a task from "ready" to "checked and committed", and survives interruption.
2. **The flight recorder** explains what happened across runs: cost, cache use, dead ends, and which model or
   prompt did better.

The orchestrator comes first. Raw transcripts are saved from its first run, though, because they cannot be
recovered later.

## 3. Who it is for, and its surroundings

- **User:** one developer, running it on their own repositories.
- **Limits:** a subscription quota is the scarce resource, not wall-clock time. Work therefore runs one task at
  a time, and pausing for quota is normal behaviour and not an error.
- **Workers:** command-line coding agents reached over the Agent Client Protocol (ACP), plus plain Python
  workers. Claude is the only provider until the user allows others.
- **Repositories:** ordinary Git repositories, both general software and scientific code.

**Not goals:** a hosted service, a team product, a custom web interface, a general workflow engine, or
replacing the coding agents themselves.

## 4. How it works

1. The scheduler picks the next ready task and checks quota.
2. A worker starts in a prepared workspace with a short brief, the tools it needs and nothing else.
3. The worker submits a structured result, called a **receipt**, that names exactly the files it is vouching for.
4. The harness checks the receipt against the files and runs the tests itself.
5. If something is missing, the worker gets one chance to repair it in the same session, while its cache is warm.
6. The harness commits accepted work. Rejected work is kept under a hidden Git reference so it can be studied.
7. The transcript, token counts and verdict are saved whatever the outcome.

One worker's accepted result can become the next worker's input, for example from coder to reviewer.

## 5. Principles and hypotheses

### 5.1 Principles that do not bend

These are stated as testable invariants in [architecture.md](architecture.md).

- A worker's own word is never enough. The harness verifies.
- A worker cannot change the rules that judge it.
- Workers do not commit, push or publish.
- Workers receive only the secrets their task needs, which is usually none.
- An interruption at any moment loses at most the current turn, never accepted work.
- Every run leaves a transcript, including failed ones.

### 5.2 Hypotheses we still have to test

- Repairing in the same session is cheaper than starting again.
- ACP adapters expose enough to enforce permissions and count tokens accurately.
- A cheaper model with a good brief and an independent review matches a dearer model working alone.
- Recorded runs will show clear enough patterns to set limits for thrashing and cache loss.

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

If M2 cannot recover from a kill, we stop and rethink. At the M3 gate the user decides from the recorded cost per accepted
task whether to go on to the flight recorder. The harness measures; whether a cost was worth it depends on the task, so that
judgement belongs to the user and to how a project sets up its agents.

## 8. Roadmap

The milestones and their gates are in [strategic-planning-backlog.md](strategic-planning-backlog.md). Only the next
milestone is planned in detail.
