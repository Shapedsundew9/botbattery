# Phase 4 Decision Record: Flight Recorder

Progress of [phase4-plan.md](phase4-plan.md), and the choices made while building it. Costs are API list prices.

## Progress

All parts are built. State and cost on 26 December 2026, from the ledger. `tools.usage_report` split the briefs from the start:

| Part | State | Cost | Plan |
| :--- | :--- | ---: | ---: |
| WP-4.0 | **Done** | $1.04 | $1.10, cap $1.50 |
| Three briefs, attacked and repaired once | **Done** | $3.20 | $5.40 |
| Start of both flights, proof, corrections | **Done** | $1.28 | $0.90 |
| WP-4.1, `usage-ledger` | **Merged** (`3ac32fe`), first run, one repair | $1.68 | $3.30 |
| WP-4.2, `usage-explain` | **Accepted**, first run, no repair | $0.79 | $3.30 |
| WP-4.3, `model-rerun` | **Finished by hand** (DEC-4.6): failed run $1.36, by hand $1.16 | $2.52 | $3.30 |
| Showing what a refused run left | **Done**, not planned | $1.07 | none |
| WP-4.4: three re-runs $2.28, lead and review $1.85 | **Done** | $4.13 | $3.70 |

## Gate (§4.2 of the plan)

| Condition | Result |
| :--- | :--- |
| 1. Right figures | **Holds**: $7.30, $5.92, $7.14, $7.31, $5.20 and $7.07, $39.93, as in §4.2 |
| 2. WP-4.1 to 4.3 at most $5.20 each | **Holds**: $3.18, $2.28 and $4.01, mean $3.16; $3.51 with the unplanned work |
| 3. Phase at most $25, no request without a package | **Holds**: $15.71, up to the record's last import; nothing without a package |
| 4. Questions answered | **Holds**, below |
| 5. Three re-runs with a verdict, a model recommended | **Holds**, below |

Checklist (§4.1): 1023 tests with Docker, none skipped or failed; `.shared/` and `.devcontainer/` as on `main`; no remote branch holds the work; the worker's token is
in no file below `.botbattery`. **One item holds only in part:** WP-4.3 has no approval by a reviewer in a harness run, nor has the unplanned work
(`66a0688`). A reviewer in the lead session asked for changes to them; the reviewer of WP-4.4 approved the fixes.

**Decided by the user, 26 December 2026:** the partial item is acceptable, and Sonnet stays the coder for phase 5.

## The questions, for phase 4

From `botbattery explain --since 2026-12-26T09:45:00Z`, re-runs included, planning not:

- **Dearest role:** the leads, $8.05, about half. Reviewers $4.30, coders $3.37.
- **Most context from files:** `cli.py` (235,000 characters), `store.py` (227,000) and `workspace.py` (96,000), all in `src/botbattery/`. Outputs that name several files are
  divided equally among them (DEC-4.2), and re-runs add to these three.
- **Lost caches:** one wait, 18,632 tokens written again, $0.15. Nothing else was written twice.

## Models compared

Coder `claude-haiku-5-5` against `claude-sonnet-5-6`, reviewer Sonnet, same base, brief, contract and limits:

| Task | Sonnet: outcome, coder cost, all, minutes | Haiku: outcome, coder cost, all, minutes |
| :--- | :--- | :--- |
| `approval-merge` | accepted, $0.41, $0.96, 19 | accepted, $0.05, $0.33, 15 |
| `approval-refusals` | accepted, $0.36, $0.60, 9 | **refused**, $0.22, $0.70, 24 |
| `usage-ledger` | accepted, $0.96, $1.68, 16 | **refused**, $0.59, $1.25, 28 |

**Recommendation for phase 5: keep Sonnet as the coder.** Haiku's three runs cost $2.28 against $3.24, but only one was accepted: $2.28 for each accepted task against $1.08.
Running the two refused tasks again with Sonnet, at their first cost, would bring Haiku's way to $4.56. Haiku used 3 to 10 times the coder's tokens; one run needed 4.75 million.

The evidence is weaker than the table looks. The only `must_fix` that refused `approval-refusals` was a fault that Sonnet's accepted code had too (below). Counting that task as
equal, Haiku with one Sonnet retry costs $3.96, still more than $3.24. `usage-ledger` was refused over a `should_fix` after the repair. **Three tasks, run once each, are an
indication and no proof.** The versions of the worker image and of botbattery are not recorded, and may differ between the pairs.

**The accepted diff**, read by the lead: both reviews missed that the merge lacks `--cleanup=whitespace`, which the merged code has. With `commit.cleanup=strip` and
`core.commentChar=M` in the repository, Git then stops with an empty message and leaves the merge unfinished (tried with the same Git commands, not with the branch's code).
It also prints its question without `redact` and `visible`. Nothing of a re-run is merged.

## Repaired after a trial

The review of the refused `approval-refusals` re-run found a fault that the merged code, approved by Sonnet in phase 3, had too: Git can report a conflict and name no file
(a folder split in two by renames). `approve` took that for a clean merge, so it asked and then failed after `yes`; it did abort the merge. Now it refuses before the
question, with a test that fails without the repair.

## D-6 and the open questions

SQLite stays: every query of this phase could be written, and `explain` over all of the ledger took 0.7 seconds. No notebook was needed (TB-18). One lost cache in the
phase gives no threshold to set (TB-17).

## For the import of this phase

Lead session `a61f72ce-0dc8-4ffb-b13f-45d09e25f635`, times in UTC. A run counts for the ID of its task, so the briefs are shared under the same names:

| Period | Packages |
| :--- | :--- |
| 2026-12-26T09:45:00Z to 09:54:02Z | `WP-4.0` |
| 09:54:02Z to 15:33:26Z | `usage-ledger usage-explain model-rerun` |
| 15:33:26Z to 15:40:07Z | `show-refused-work` |
| from 15:40:07Z | `model-rerun` |

Planning (`7b5ae679-7637-47e2-8af0-39f308fe9396`, `30a41e17-30bd-49ae-8bfd-b493c22cce27`) is `planning-4`. WP-4.4 (`02c1945b-8ed0-4c02-b678-cc95801a5e5d`) is `WP-4.4`.

Phase 3, WP-3.1 to 3.6 in order: `26226ea1-dccc-4b3b-9ff8-8b3db155314e`, `30eb249f-4036-4f1e-b8a9-a318e8aea995`, `6553ebfa-2804-493c-9e85-59fbc4411139`,
`99b680a0-7203-4aff-b67c-93a7c43644ba`, `563b022f-a49a-46ed-8d72-313b8c28bb5f`, `d8050b17-b4fa-4e7a-a4fd-fd44b52bcd02`.

## Choices

| ID | Choice | Why |
| :--- | :--- | :--- |
| DEC-4.1 | `flight-1` asks for 750 tests, not 800; `flight-2` for 800 | The plan's 872 count the spike tests, which the worker image cannot run. It found 752 |
| DEC-4.2 | An output that names several files is divided equally among them and marked | Over half of what sessions read comes from such commands |
| DEC-4.3 | A turn's tokens that no message event shows become one more request | Each worker's session makes a hidden Haiku request; the oldest run has no events at all |
| DEC-4.4 | A period without a request is refused | Most likely a typing error |
| DEC-4.5 | Cache loss has one written rule | By it, five-minute caching would have cost the leads $21.13 for writes; by hand it was $20.80 |
| DEC-4.6 | WP-4.3 is finished on the branch `flight-2-by-hand`; phase `flight-2` stays `waiting_human` | Its second review asked only for a test. `--continue` would have built it all again. Decided by the user |

## Learned for `flight-2`

- The first review found a test of errors that passed with the checks removed. Both briefs now ask for tests in which only the tested error can stop the command.
- `explain` now names the functions that WP-4.1 built. `compare` tells a run without requests from one that was not imported.

## Open

- A wrong period can only be given other packages, not removed or moved (TB-21).
- `run-3b185e6c29a5` (`version-option`) has 129,648 tokens in the ledger and 127,306 in the usage table, which leaves its hidden requests out.
- The database is now at version 6, which `main` before this phase cannot open. Backups are made.
- README does not name `scripts/suite.py` yet.
- `model-rerun` stays `waiting_human`, and the two refused re-runs too. Their work is under `refs/harness/rejected/`.
- Two nits on `approve` from the refused re-run were not checked against the merged code (TB-22).
