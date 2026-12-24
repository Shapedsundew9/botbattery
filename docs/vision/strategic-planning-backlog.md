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
- **Gate:** it runs one phase of the kind now driven by the `.shared` phase-implementation prompt.
- **Open questions:** how much of that prompt becomes code? When does a human have to approve? What does an accepted
  task cost compared with driving Claude Code by hand?

## Phase 4 (M4): Flight recorder

- **Primary objective:** explain runs and compare models, using the transcripts saved since M2.
- **Gate:** to be set from real questions raised during M3.
- **Open questions:** is SQLite still enough, or do real queries justify Postgres and pgvector? Which notebooks get
  used? What thresholds do recorded runs suggest for thrashing and cache loss?
- **Waiting on the user:** the Antigravity adapter and its spikes, until Gemini use is allowed.

## Backlog, not scheduled

- Parallel workers, path locking and merge coordination.
- Codex, Copilot and local-model adapters.
- Embedding and searching saved reasoning.
- A terminal live view (`harness watch`).
- Sharing contracts between repositories.
