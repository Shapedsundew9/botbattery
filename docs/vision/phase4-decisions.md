# Phase 4 Decision Record: Flight Recorder

Progress of [phase4-plan.md](phase4-plan.md), and the choices made while building it. Costs are API list prices.

## Progress

| Part | State, 26 December 2026 | Cost | Plan |
| :--- | :--- | ---: | ---: |
| WP-4.0 | **Done** | $0.87 | $1.10, cap $1.50 |
| Three briefs, attacked and repaired once | **Done** | $3.20 | $5.40 |
| WP-4.1, phase `flight-1` | **Merged** (`3ac32fe`), first run, one repair after review, 20 minutes | $1.68 | $3.30 |
| WP-4.2, `usage-explain` | **Accepted**, first run, no repair | $0.79 | $3.30 |
| WP-4.3, `model-rerun` | **Finished by hand** (DEC-4.6) | $1.36 + $1.10 | $3.30 |
| Showing findings and saved work of a refused run | **Done**, not planned | $1.14 | none |
| Start, proof, corrections, this record | **Done** | about $1 | $0.70 |

**Proof of step 0 (§5.1):** $3.20 / 3 + $1.68 = **$2.75**, about $3.10 with a third of the corrections. Limit $5.20, phase 3 $6.50. The saving is there: go on.

**Import tried on a copy of the real database:** the six sessions of phase 3 cost $7.30, $5.92, $7.14, $7.31, $5.20 and $7.07, as in §4.2. All 12 runs were imported.

## For the import of this phase

Lead session `a61f72ce-0dc8-4ffb-b13f-45d09e25f635`, times in UTC. A run counts for the ID of its task, so the briefs are shared under the same names:

| Period | Packages |
| :--- | :--- |
| 2026-12-26T09:45:31Z to 2026-12-26T09:54:02Z | `WP-4.0` |
| from 2026-12-26T09:54:02Z, briefs up to 10:04:42Z | `usage-ledger usage-explain model-rerun` |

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

- A wrong period can only be given other packages, not removed or moved.
- `run-3b185e6c29a5` (`version-option`) has 129,648 tokens in the ledger and 127,306 in the usage table, which leaves its hidden requests out.
- After the first import or run the database has version 5, which `main` before this phase cannot open. A backup is made.
- README does not name `scripts/suite.py` yet.
