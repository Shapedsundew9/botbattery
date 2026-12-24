# Checkpoint

Written 24 December 2026, 20:55 UTC, at a quota pause (five-hour window at 20%). Read [run-brief.md](run-brief.md) first, then this file.

- **Done:** M1, gate met. M2: WP-2.1 committed. WP-2.2 built, reviewed once and repaired; committed as `wip`.
- **Next action:** a fresh, narrow second review of the WP-2.2 repair: trailers in `commit_plan`, hooks defined in the user's Git
  configuration, `remove` after a kill and with linked folders, refusal of shallow and SHA-256 repositories. Then WP-2.3.
- **Briefs:** `.botbattery/briefs/` (ignored by Git): `common2.md` holds the rules for every M2 package, and `wp23.md` is ready to use.
  WP-2.4 to WP-2.6 still need a brief, from [phase2-plan.md](phase2-plan.md) §3.
- **Decided:** M2 runs against a fake worker only, and gate 1 stays open for the user (D-11, Q-5). Checks run in a container without
  network, token or mount (DEC-2.2).
- **Workers:** all have finished; start fresh ones. Reviews have found a real defect in nearly every code package.
- **Open problems:** the whole suite takes 20 seconds, 13 of them from older tests. None that block M2.
