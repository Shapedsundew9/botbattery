# Checkpoint

Written 24 December 2026 at the end of M1. Read [run-brief.md](run-brief.md) first, then this file.

- **Done:** M1, all five packages committed, gate met ([run-report.md](run-report.md) §2). Spike 5 failed, so M2 uses a fake worker
  only and gate 1 stays open for the user (D-11, Q-5).
- **Now:** M2 by [phase2-plan.md](phase2-plan.md), packages 2.1 to 2.6 in order. Decisions go in
  [phase2-decisions.md](phase2-decisions.md).
- **Next action:** WP-2.1, or the first package without a row in run-report.md §1.
- **How packages were run:** a common rules file plus one brief per package, in the session's scratch folder. If that folder is gone,
  write the brief again from the plan. An implementer builds, a fresh reviewer attacks, one repair, a second narrow review if
  behaviour was wrong. Reviews have found a real defect in every code package so far, so do not skip them.
- **Worth passing on to workers:** the attacks listed in the spike 2, 3 and 5 files, and "Known limits of the spike code" in spike 5.
- **Open problems:** none that block M2.
