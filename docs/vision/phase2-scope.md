# Phase 2 (M2) Scope and Limits: Walking Skeleton

Status: approved by the user, 24 December 2026. Approving this replaces approval of a detailed M2 plan. The orchestrator writes
`phase2-plan.md` from it after M1 and carries on only if section 3 allows.

## 1. Goal and gate

One task, one agent and one workspace, ending in a checked receipt, a commit and a saved transcript.

**Gate, all three:**

1. A real, small botbattery change lands on the local branch through the harness.
2. Killing the harness in each of `preparing`, `working`, `checking` and `committing` is recovered by starting it again, with
   no manual repair, no duplicate commit and no lost transcript.
3. Bad work is refused: an empty change, a file changed after submission, a failing check, and an edited contract.

## 2. What is in and out

### 2.1 In

- One command: `botbattery run <task file>`, plus `status` and `cancel`.
- The run engine, SQLite state and recovery table from architecture.md §5.
- One clone per run, the tree hash, and commit by the harness with a run ID.
- The Claude adapter in the form M1 proved: ACP, or `claude -p` as the fallback (D-5).
- One contract type, for a coding task, read from the base commit.
- Harness-run checks, one repair prompt, and time, turn and token limits per run.
- A saved transcript and token record for every run, including failed ones.

### 2.2 Out

- Quota parking inside the scheduler, reviewer handoff and approval states (M3).
- More than one worker or provider, notebooks, embeddings, a live view.
- Changes to `.shared`, `.devcontainer`, CI, or anything outside this repository.
- Renaming the package or the existing `protoproject` command. That is proposed in the report, not done.

## 3. When M2 may start

| Spike | Needed result | If not |
| :--- | :--- | :--- |
| 1 Tokens | Counts from ACP **or** from the logs | Do not start |
| 2 Permissions | PASS, **or** spike 5 passes so that the container is the boundary | Do not start |
| 3 Submit | PASS over ACP **or** over the `claude -p` fallback | Do not start |
| 4 Repair | Any result | Repair in a fresh session |
| 5 Isolation | PASS | Build and test everything against a fake worker. Do not run a real worker, and leave gate 1 open for the user |

The weaker fallback for isolation, a separate Unix user, needs the user's approval and is not chosen unattended.

## 4. Limits

- At most 6 work packages. Each has one implementer, one fresh review, one repair, and one retry a tier up. After that it is
  recorded as failed and the next independent package starts.
- New runtime dependencies: only the ACP SDK and Pydantic, plus the official `mcp` package if the submit server needs it.
- A run the harness starts uses Sonnet 5.6 or Haiku 5.5, with a limit of 30 minutes and 60 turns.
- The change that lands for gate 1 is chosen from: a `--version` option, a corrected README, or a small fix found on the way.
- Stop at the M2 gate. Do not start M3.
