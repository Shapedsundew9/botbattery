# Botbattery: Technical Backlog

Component-level work. Each item names the milestone that needs it. Items move to a phase plan when that phase is
planned, and shrink to one line when done.

| ID | Item | Needed by | State |
| :--- | :--- | :--- | :--- |
| TB-1 | Quota guard: read plan limits, decide pause or continue, sleep outside the model | M0 | Done: `tools.quota_guard` |
| TB-2 | Usage report: tokens, cache reads and writes, and model per worker from Claude's logs | M0 | Done: `tools.usage_report` |
| TB-3 | Tree hash through a temporary Git index, so unstaged and new files count | M1 | Done: `botbattery.workspace`, see D-7 |
| TB-4 | ACP client wrapper: start, prompt, permission replies, cancel, close | M1 | Done: `botbattery.acp_worker`. On the ACP SDK since WP-3.1, see D-12 |
| TB-5 | MCP server with `submit`, injected into the worker's session | M1 | Done: `botbattery.gate`, over ACP, see D-9 |
| TB-6 | Worker environment allowlist, so no secret is inherited by default | M1 | Done: `botbattery.containers` |
| TB-7 | Workspace isolation beyond a worktree: container or sandbox | M1 | Done: `botbattery.containers`; the token risk is accepted (Q-5) |
| TB-8 | SQLite schema for tasks, runs, receipts and events; JSONL files for transcripts | M2 | Done: `botbattery.store` and `recorder` |
| TB-9 | Contract format, loaded from the base commit | M2 | Done: `botbattery.contract` |
| TB-10 | Crash recovery: reconcile database, workspace and processes at start-up | M2 | Done: `botbattery.engine` |
| TB-11 | Cancellation, timeouts and spend limits per run | M2 | Done: `botbattery.engine`; the limits are in the contract, and the token limit acts in mid-turn |
| TB-12 | Harness-run checks, with output returned as a short summary | M2 | Done: `botbattery.checks` |
| TB-13 | Quota parking inside the scheduler | M3 | Done: `botbattery.quota` and `engine` |
| TB-14 | Handoff rendering: one role's accepted payload into the next role's brief | M3 | Done: `botbattery.review` |
| TB-15 | Human approval points in the task state machine | M3 | Done: `botbattery.project`, `phase` and `approve`, the last one built by botbattery itself |
| TB-16 | Dependency caches shared into workspaces without dirtying the tree hash | After M3 | Deferred: the worker image holds what the checks need |
| TB-17 | Thrash and cache-loss rules, set from recorded runs | M4 | Deferred: one lost cache in phase 4, too little to set a rule |
| TB-18 | Read-only notebooks over the flight recorder | When a question needs one | Deferred: `explain` and `compare` answered those of M4 |
| TB-19 | Keep the worker token out of the worker's reach, and limit its network | Before a worker reads untrusted code | Deferred: the user accepts the risk, unattended runs included (Q-5) |
| TB-20 | Repeat spike 2 as an automatic check when the adapter or Claude Code changes version | Next version change | Deferred: versions stay pinned; `scripts/m3_trials.py settings` repeats it by hand |
| TB-21 | Remove or move a wrong period of the usage ledger | When one is wrong | Open |
| TB-22 | Check `approve` for two nits: a symlink that the phase turns into a folder may be refused falsely; a failed merge may give no reason | Next change of `approve` | Open, from reading the code only |
| TB-23 | Clean text before its secrets are removed also in `cli.py`, `engine.py` and `phase.py`, where the order is still the other way | Next change of them | Open: a suspicion of the WP-4.4 review, no route for worker text found |
| TB-24 | Record the versions of the worker image and of botbattery with each run; `compare` lists both as not recorded | M5 | Open |
| TB-25 | Take the prices of `botbattery.explain` out of `tools.usage_report`: the harness must not depend on the tools of this repository | M5 | Open |

## Notes

### TB-3: tree hash

The draft used `git write-tree` on the normal index, which misses unstaged edits and new files. The next idea, a copy of the
clone's index, missed files that the worker had flagged and ran commands planted in the clone's `.git`. The hash now goes
through a Git folder that only the harness owns (architecture.md §6, D-7). Ignored files are not covered, so a check must not
depend on them.

### TB-6: environment

This container exposes about 20 credentials to every child process, `GITHUB_TOKEN` among them. A worker should start
from an empty environment plus a named allowlist. Removing variables one by one would miss the next one added.

### TB-9: contracts

Contracts, checks and the commands that run them are read from the task's base commit. A worker that edits them in its
workspace changes a proposed file, not the rules it is judged by.

### TB-12: slow commands

Agents should not wait on slow commands: the prompt cache expires while they do. The harness runs them and returns the
exit code, the counts and the first failures.
