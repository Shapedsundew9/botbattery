# Phase 2 Decision Record: Walking Skeleton

Choices the orchestrator made during the unattended M2 run. All can be reversed.

| ID | Decision | Why | Undo |
| :--- | :--- | :--- | :--- |
| DEC-2.1 | The harness lives in `src/tools/harness/`, with a new command `botbattery` next to `protoproject` | Repository rule for package code; renaming is only to be proposed | Move the folder |
| DEC-2.2 | Checks run in a container without network, token or mount | They run code that the worker wrote, and the harness sits next to the Docker socket and the user's credentials | `CheckRunner` in the harness |
| DEC-2.3 | Accepted work lands on its own branch, `botbattery/<task>`, and is never merged by the harness | INV-10: the harness leaves the user's branches alone | A setting later |
| DEC-2.4 | The commit is made from recorded fields with a fixed time, so repeating it gives the same commit ID | A kill while committing cannot make a second commit | — |
| DEC-2.5 | The single-harness lock is a file lock next to the database, not a row in it | The kernel drops it when the process is killed, so no stale lock is left | `Store` |
| DEC-2.6 | A run gets one repair prompt in total, for a missing or stale receipt or a failing check | The scope allows one repair | Contract setting later |
| DEC-2.7 | After three interrupted runs a task waits for a human | Otherwise a task that crashes the harness repeats for ever | Constant in the engine |
| DEC-2.8 | A real Claude worker starts only if the user's configuration accepts the token risk by name | Q-5 is the user's decision, and D-11 | Remove the setting |
| DEC-2.9 | The worker adapter is a plain synchronous client without the ACP SDK | We use six methods, and the spike already had to handle most messages before the SDK saw them; one loop makes limits and cancelling simple, and it saves a dependency | Put the SDK behind the `Worker` interface |
| DEC-2.10 | When the harness is killed in `checking` and the checks then fail, the run counts as interrupted and the task starts again | The session is gone, so the one repair cannot be given in the same session (D-10); a fresh run is fairer than a refusal | `recover` in the engine |
| DEC-2.11 | `.claude/settings*.json` and `.mcp.json` of the base commit are left out of the worker's clone and put back by the tree hash; changing them is always refused | D-8 refused such a base, and botbattery's own repository has these files, so gate 1 could never run here. The purpose of D-8 is kept: the worker's settings come only from the harness | Refuse the base commit again (`_check_base`) |
| DEC-2.12 | The harness deletes stale Git lock files in its own judge folder, never in the user's repository; there it names the file and says what to do | Another Git command of the user may hold that lock | `_publish` in `workspace.py` |
| DEC-2.13 | `botbattery` refuses to run in a linked worktree | It would have its own database and lock, so two harnesses could run on one repository | Share the data folder of the main checkout |

## Decided by the user, 25 December 2026

- **Token risk (Q-5):** accepted for the first real task, while the user watches.
- **Settings files (DEC-2.11, D-8):** confirmed. They are left out of the worker's clone and put back in the commit.
- **Merging (DEC-2.3):** by hand for now. The user reads the diff of `botbattery/<task>`, tests included, and merges it.
- **Names:** the distribution is now `botbattery` in place of `Python-Base`, the harness moved from `src/tools/harness/` to
  `src/botbattery/`, and the template command `protoproject` with `src/cli.py` is gone. This replaces DEC-2.1. Plans and reports written
  before keep the old names. The guards and reports stay in `src/tools/`.
