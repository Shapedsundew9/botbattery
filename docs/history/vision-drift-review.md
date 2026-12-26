# Vision drift: the v0.3 draft against the vision

Review of 26 December 2026, before phase 5. It compares the objectives and the first scope of the [v0.3 draft](harness-design-draft-v0.3.md) with
[vision.md](../vision/vision.md) as it was, and with the code after phase 4.

**Result:** the technology changed by decision, and those decisions hold. What drifted without one is the purpose: the draft described a neutral
framework for handing work between any workers, and the vision and the code became a coder-and-reviewer pipeline for Claude.

## Drifted without a decision

| The draft said | What happened | Response |
| :--- | :--- | :--- |
| Two protocols: a fixed framework protocol, and role protocols that each project defines (objective 4) | The vision kept one sentence on handoff. The order coder, checks, reviewer is fixed in the engine, and the prompts and the form of a review are written for code | Restored in vision.md §2.1. Built in phase 6 |
| A handoff is a payload of the project in an envelope of the framework, and changed files are one field of it (§4.2, §5.3) | Finished work must change a file (INV-1) | D-14 in the architecture. Built from phase 5 |
| Python scripts are first-class workers (objectives 2 and 3, first scope) | Half a sentence in the vision and DR-5 in the architecture. In no milestone and no backlog, and not built | Restored in vision.md §2 and §5.1. Built in phase 5 |
| Vendors are interchangeable (objective 2); Antigravity and Claude Code both in the first scope | The wait was the user's decision. But the vision named one vendor as a problem and made no principle of it, and Claude's quota windows, tool names and logs spread outside the adapter | A principle in vision.md §5.1. Built in phase 5 |
| A worker profile: provider, model, effort, tools, read-only, limits | Only a model for each of two fixed roles, with limits in the contract | Phase 5 names the worker of a role; the rest is a question for phase 6 |
| While quota is used up, go on with local models and Python workers (deferred) | In no backlog | Back in the strategic backlog |

## Changed by decision, and kept

| The draft said | Now | Decided in |
| :--- | :--- | :--- |
| Exact, deterministic replay | Re-run from recorded inputs | D-4 |
| PostgreSQL and pgvector | SQLite and JSONL | D-6, confirmed after M4 |
| A shared `git worktree` | A clone in a container for each run | D-2, D-3 |
| `git write-tree` in the workspace | A Git folder that only the harness owns | D-7 |
| Rules that look for evidence in the trace | The harness runs the checks itself | INV-2 |
| Rules for thrashing and cache loss; notebooks | Deferred until there is a need | TB-17, TB-18 |
| Parallel workers, embeddings, a live view, more adapters | Not scheduled, as in the draft | [strategic backlog](../vision/strategic-planning-backlog.md) |

D-1 to D-7 and INV-2 are in [architecture.md](../vision/architecture.md).

## Narrowed now, by the user

The flight recorder was to explain dead ends and compare prompts as well. The user decided on 26 December 2026 that it is finished: the harness keeps
the evidence, and what a failure means is for the project to say, unless the harness itself failed.

## Added since the draft, and kept

Crash recovery, human approval points, phases, an independent review, and the rule that everything read back from a worker is hostile. All but the review
are neutral. The review is a role, so it belongs to the project once phase 6 allows that.
