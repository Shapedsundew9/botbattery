# Botbattery: Strategic Planning Backlog

Milestones in order. `M<N>` in conversation is `Phase <N>` in file names, so the M1 plan is `phase1-plan.md`.
Only the next milestone has a detailed plan; later ones hold a goal, a gate and open questions.

## Phase 0 (M0): Research and reframe

- **Primary objective:** learn from existing tools, correct the design, and prove the way of working.
- **Core deliverables:**
  1. Vision, architecture and backlogs, replacing the v0.3 draft.
  2. Quota guard, usage report, pinned worker definitions and a push block.
  3. Prior-art and platform research in `docs/research/`.
  4. The M1 plan, M2 scope, run brief and run prompt.
  5. A rehearsal of one work package and one quota pause.
- **Gate:** the user approves the M1 plan, the M2 scope and the run brief.

## Phase 1 (M1): Spikes

- **Primary objective:** find out, with throwaway code, whether the parts we depend on behave as the design assumes.
- **Core deliverables:** a recorded pass or fail, with evidence, for each of:
  1. Token capture through ACP and from Claude's logs.
  2. Permission enforcement.
  3. Submitting a receipt through an injected MCP server.
  4. Repair in the same session with a warm cache.
  5. Worker isolation: secrets, files and shared Git state.
- **Gate:** every spike has a recorded result and each failure has a design response.
- **Plan:** [phase1-plan.md](phase1-plan.md)

## Phase 2 (M2): Walking skeleton

- **Primary objective:** one task, one agent and one workspace, ending in a checked receipt, a commit and a saved
  transcript.
- **Gate:** a real botbattery change lands through the harness, and killing the harness mid-run is recoverable.
- **Scope and limits:** [phase2-scope.md](phase2-scope.md)

## Phase 3 (M3): Use it on itself

- **Primary objective:** add quota parking and a coder-to-reviewer handoff, both on Claude.
- **Core deliverables:**
  1. The worker adapter on the ACP SDK, with limits that act in mid-turn.
  2. Project settings: roles, models, approval points, repairs and quota thresholds.
  3. Quota parking.
  4. The coder-to-reviewer handoff.
  5. A phase runner that does the routing of the `.shared` phase-implementation prompt, and a report.
  6. Repair, cancel, limits, recovery and a quota pause, tried with a real worker.
- **Gate:** it runs one phase of the kind now driven by that prompt, without the user between start and end. The phase builds
  the approval step (TB-15).
- **Plan:** [phase3-plan.md](phase3-plan.md), approved 25 December 2026

## Phase 4 (M4): Flight recorder

- **State:** done and merged into `main`, 26 December 2026.
- **Primary objective:** explain runs and compare models, using the transcripts saved since M2.
- **Core deliverables:**
  1. Cheaper building: higher limits for a run, `scripts/suite.py` and the rules for a brief.
  2. The usage ledger, `botbattery import`.
  3. `botbattery explain`: cost by role, what filled the context, and lost caches.
  4. `botbattery rerun` and `compare`, and three re-runs that compare Haiku with Sonnet as the coder.
- **Gate:** the five conditions of the plan, all met on 26 December 2026. One check holds only in part, see the record.
- **Answered:** SQLite is enough. No notebook was needed. One lost cache in the phase gives no threshold. The coder stays Sonnet.
- **Plan and record:** [phase4-plan.md](phase4-plan.md), [phase4-decisions.md](phase4-decisions.md)

## Phase 5 (M5): Any worker in any role

- **State:** started, 26 December 2026.
- **Plan:** [phase5-plan.md](phase5-plan.md), approved 26 December 2026
- **Primary objective:** the vendor of a worker is a setting, and a Python script is a worker like any other.
- **Core deliverables, in this order:**
  1. A spike of Antigravity (`agy`) in a container: a credential that the worker cannot reach, permissions, `submit`, token counts
     and quota.
  2. Each role names its worker. What is Claude's own (quota windows, tool names, logs, settings files) moves behind its adapter.
  3. A Python worker, which has no model, quota or tokens. Its task may end in a message without a changed file, if the contract allows it (D-14).
  4. A message in the format of the project's contract, checked every time. The AI review becomes the project's choice.
  5. The Antigravity adapter.
- **Small, on the way:** TB-24 and TB-25 of the [technical backlog](technical-backlog.md).
- **Gate:** in one real phase Gemini reviews Claude's work and a Python worker completes a task, and the engine names no vendor.
- **If the spike fails:** deliverables 2 to 4 are still built, and the user decides on another vendor for the gate.
- **Decided:** Sonnet stays the coder ([phase4-decisions.md](phase4-decisions.md)).
- **Allowed by the user, 26 December 2026:** `agy` runs for this phase, if the Google credential is protected. A worker must not be able to
  read it. Unattended sessions still refuse `agy` (`tools.command_guard`).
- **Known so far:** [agy-first-look.md](../research/agy-first-look.md). Google's terms allow the use over ACP.

## Phase 6 (M6) and later: The project defines the roles

- **Primary objective:** the harness assumes nothing about what a project builds ([vision.md](vision.md) §2.1).
- **Open questions:**
  1. How does a project declare its roles, their order and the content of each message, without a general workflow engine?
  2. Where do the prompts and the form of a review live, once they are no longer in the engine?
  3. Does a role need a profile of its own: tools, effort, read-only, limits?
- **Gate:** set when phase 5 is done. One candidate: a project with other roles than coder and reviewer runs without a change to the
  harness.

## Backlog, not scheduled

- A proxy that keeps the worker token out of the container and limits its network, before a worker reads untrusted code.
- Retrying a failed task with a stronger model.
- Parallel workers, path locking and merge coordination.
- Codex, Copilot and local-model adapters.
- While a vendor's quota is used up, going on with tasks of Python workers, local models or another vendor.
- Embedding and searching saved reasoning.
- A terminal live view (`harness watch`).
- Sharing contracts between repositories.
