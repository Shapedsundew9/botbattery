# Phase 3 Decision Record: Use It on Itself

Progress of [phase3-plan.md](phase3-plan.md), and the choices the orchestrator made while building it. All choices can be reversed.

## Progress

| Package | State | Cost, list price | Quota before | Quota after |
| :--- | :--- | :--- | :--- | :--- |
| WP-3.1 | **Done**, 25 December 2026 | $6.57, estimate $3 to $4 | 5 h 97%, week 89% left | 5 h 76%, week 87% left |
| WP-3.2 | **Done**, 25 December 2026 | $5.60, estimate $3 to $4 | 5 h 74%, week 86% left | 5 h 66%, week 85% left |
| WP-3.3 | **Done**, 25 December 2026 | $6.77, estimate $3 to $4 | 5 h 63%, week 85% left | 5 h 44%, week 83% left |
| WP-3.4 | **Done**, 25 December 2026 | $7.06, estimate $3 to $4 | 5 h 43%, week 82% left | 5 h 32%, week 81% left |
| WP-3.5 | **Done**, 25 December 2026 | $5.11, estimate $1 to $2 | 5 h 31%, week 81% left | 5 h 100% after a reset, week 78% left |
| WP-3.6 | **Done**, 26 December 2026 | $5.10 for the files and $2.30 for the phase, estimate $4 to $6 | 5 h 97%, week 100% left | 5 h 61%, week 95% left, after the phase |

**The gate of M3 is passed**, 26 December 2026: see [The gate](#the-gate). Next: `m3-run` into `main`, by the user, and a plan for phase 4.

## WP-3.1: ACP SDK, live limits, token from the host

All seven tasks are done, the Haiku session of task 7 included. The stop rule did not apply: every hostile-message test passes on the SDK.

### Proof

| Criterion | Result |
| :--- | :--- |
| Tests of the adapter and the containers, old assertions unchanged | 106 tests pass, also with `-X dev -W error::ResourceWarning`. In `test_harness_acp_worker.py` only an import line was replaced |
| The six requests of `run-3b185e6c29a5` | Live sum 127,306, final count 129,648 |
| Recorded Haiku 5.5 session, `tests/fixtures/haiku_session.jsonl` | Live sum 37,566, equal to `usage` of the response. With the request that `usage` leaves out: 38,854. Cost $0.0025, 4 turns |
| A worker that passes its token limit | Cancelled before its turn ends, and it received `session/cancel` |
| The token | Tests: in no record, no error text and no argument of `docker`. It is not in the recorded session either |
| Whole suite, new image, `BOTBATTERY_DOCKER_TESTS=1` | 659 tests pass, none skipped |
| `scripts/m2_demo.py` with the new image | `all steps as expected`; no container, clone or judge left |

First review: no "must fix", five other findings, two of them wrong behaviour. All five were repaired. Second, narrow review: `APPROVE`.

### Choices

| ID | Decision | Why | Undo |
| :--- | :--- | :--- | :--- |
| DEC-3.1 | Only checked and cleaned responses to our own requests reach the SDK. Permissions, `submit`, updates and unknown requests are answered in our transport | The SDK starts a task per message without a bound, logs hostile content with a traceback, and rejects odd optional fields that we tolerate | `_Transport` in `acp_worker.py` |
| DEC-3.2 | Worker lines are read in a synchronous loop. The SDK's event loop is stepped only to send a request or to finish one | Deadline, cancel and bounds stay as they were tested, and a flood cannot starve them | Run the transport inside the loop |
| DEC-3.3 | Request IDs on the wire are random; the SDK's own IDs are 0, 1, 2 | A worker could answer a prompt before it is asked | — |
| DEC-3.4 | Signals are blocked while the event loop is stepped, and always in the two reader threads | asyncio can swallow what a signal handler raises, such as the interrupt of Ctrl-C | `_signals_held` |
| DEC-3.5 | Each model request counts as a turn, next to message IDs and tool calls | It is what a turn is, and it bounds the counts that are kept | `_Turn.count` |
| DEC-3.6 | If the live count is larger than the final one, or there is no final one, the live count is the result | After a death or a cancel the tokens were counted as zero before | End of `AcpSession.prompt` |
| DEC-3.7 | The cost of a turn is unknown if the session's total is missing, odd or smaller than before. A smaller total is the new baseline | Unknown is never "free" | `_Turn.cost` |
| DEC-3.8 | Until WP-3.2, the plan limit ends a run as interrupted, so the task is ready again. It still counts towards the three interruptions | Parking is a task of WP-3.2 | `Engine._turn` |
| DEC-3.9 | `git()` in `workspace.py` drops the worker's token. The plan does not list this file | The token is now in the harness's environment, and Git does not need it | One condition |
| DEC-3.10 | The fixture leaves out two `available_commands_update` messages of the recording | 24 kB that no test uses | Record again |

### Where the plan and the code disagreed

- The plan names `cli.py`, `config.py` and `scripts/m2_demo.py`. None needed a change; `cli.py` got a test.
- The comment in `.harness/contracts/coding.toml` said that the image lacks the SDK. It was corrected.
- `quota/status_update` came three times in one short session, so WP-3.2 can expect fresh readings during a turn.

### Left open

- Notifications other than `session/update` and `_claude/sdkMessage` have no cap in the transcript, so a hostile worker could fill the disk. It was so
  before; quota messages are now among them.
- An exception in the few instructions between the start of the process and the clean-up block could leave the process alive. The window is tiny.
- No test fails if `close()` signals a process group that was already reaped.
- `-32003` has been seen only from the fake agent.

### Lessons for the next packages

- A failing assertion printed the real environment of the dev container into an agent's transcript. Tests about environments now start from a made-up one
  and compare to booleans. Briefs should ask for `env -i` when an agent runs experiments.
- Reviewers work well on a frozen copy: tests can be added meanwhile. Two tests of `test_spike_isolation` fail there, because the copy is outside `/workspaces`.
- The suite takes about 25 seconds in place of 70 when its modules and slow classes run as separate processes, eight at a time.
- The orchestrator cost $3.91 of the $6.57. Most of it was reading code, the SDK and the adapter for the brief.

## WP-3.2: Project settings, migration and quota parking

All seven tasks are done. No real worker was used. `.harness/project.toml` is new: Sonnet 5.6 in both roles, the token risk accepted, all else at its default.

### Proof of WP-3.2

| Criterion | Result |
| :--- | :--- |
| A copy of today's database | Version 1 to 2; every old value of its six tables is kept, and the backup `*.v1.bak` equals the original. The real file is upgraded by the next `botbattery run` |
| A kill halfway | SIGKILL before, inside and after the transaction, a failing backup and a failing statement: the old version stays usable, and the next start upgrades it |
| Parking, with a fake clock and fake readings | Park and resume, both windows below, at and above their threshold, unknown readings, cancel and kill while parked (also as a real process), the plan limit in mid-turn, five parked rounds without `waiting_human` |
| Refusals | Unknown key at every level, missing model, missing file; a worker's edit of `.harness/project.toml` |
| Whole suite, `BOTBATTERY_DOCKER_TESTS=1` | 709 tests pass, none skipped |
| The check of `coding.toml` in the worker image | 588 tests pass |
| `scripts/m2_demo.py` | `all steps as expected`; no container, clone or judge left |
| One real reading through `botbattery.quota` | `ok: 5h 68% left; week 86% left` |

First review: no wrong behaviour found, one missing test. The orchestrator found that a finished task whose base has no project file gave an error in place of its
outcome. Both were repaired. Second, narrow review: `APPROVE`.

### Choices in WP-3.2

| ID | Decision | Why | Undo |
| :--- | :--- | :--- | :--- |
| DEC-3.11 | `botbattery run` stays in the foreground while parked, without a time limit, and starts the next run itself | "Waits for quota by itself" | `Engine.run_task` |
| DEC-3.12 | After a plan limit, one whole interval passes before the first reading | `/usage` may not show the limit that was hit, and the harness must not spin | `pause` in `_wait_for_quota` |
| DEC-3.13 | The engine loads the settings from the task's base itself; the command loads them too, for the token risk | No caller can pass others | — |
| DEC-3.14 | The flag `repair_used` became the count `check_repairs` now, not in WP-3.3 | A setting that is read and not obeyed would mislead. WP-3.3 adds the count for reviews | — |
| DEC-3.15 | `approval`, `repairs.review`, `models.reviewer` and `tests` are checked but have no effect yet; the README says so | They belong to WP-3.3 and WP-3.4 | — |
| DEC-3.16 | Live counts are kept in the usage row of the turn, marked `complete = 0` until the turn ends. A turn that ended with a death or a protocol error stays incomplete | One place for all counts | `Engine._count` |
| DEC-3.17 | A new database is made from version 1 plus all steps | New and upgraded ones cannot differ | — |
| DEC-3.18 | `status` refuses an old database and says that the next `run` upgrades it | A command that only reads should not change the file | `_open_existing` |
| DEC-3.19 | Bounds: 0 to 5 repairs, 60 to 86,400 seconds between readings, thresholds from 0 to below 100 | At 100 nothing could ever run | `project.py` |
| DEC-3.20 | The `/usage` command does not get the worker's token | It does not need it, as with DEC-3.9 | One condition |

### Where the plan and the code disagreed in WP-3.2

- `contract.py` is not in the plan's list. Its reader of committed files is now shared with `project.py`.
- The quota windows that the worker reports are not used for parking, only recorded: the plan trusts `/usage` alone, as a worker can forge the others.
- `architecture.md` and `technical-backlog.md` still call D-12, D-13 and TB-13 planned. The plan gives no package the task of updating them.

### Left open by WP-3.2

- The plan limit is the worker's word, and it never counts as an interruption. A hostile or broken worker that always reports it is started again after every
  interval, until the quota reaches a threshold. **Decided by the user, 25 December 2026:** a small configurable cap, which changes the plan. Built in WP-3.3, which
  works on the same code. Proposed by the orchestrator: `quota.plan_limit_rounds` in `.harness/project.toml`, default 3. After that many runs in a row that ended at the plan limit, the task goes to `waiting_human`.
  A run that ends otherwise, or a human's retry, starts the count anew. Waiting because of a reading never counts. The test of five plan limits without
  `waiting_human` then sets a higher cap, and a new one covers the default.
- If a worker ignores a cancel (limits, or by the user) or dies after one, its counts are stored as complete although they may be partial. A fix needs `acp_worker.py` to say where its
  counts come from. WP-3.4 reports on this, so it should be settled there. **Settled in WP-3.4** (DEC-3.41).
- No test asserts the line "is not run again" for a task that becomes final in recovery.
- A task that was added before this package has a base without a project file. It cannot be run again and needs a new ID.

### Lessons of WP-3.2

- The suite now takes longest in a few classes that start processes. Splitting `gates` by method and seven more modules by class brings the longest part from
  45 to 29 seconds. All of it is much slower while a reviewer works, so heavy checks should not run at the same time.
- The orchestrator cost $3.66 of the $5.60, again mostly for reading code for the brief. The cost is taken just before the commit.
- The contract check takes over three minutes in one container, and half of that in three at once.

## WP-3.3: Coder-to-reviewer handoff

All eight tasks are done, and the cap on plan-limit rounds that the user decided on after WP-3.2. No real worker was used: a reviewer has only been tried with the fake agent.

### Proof of WP-3.3

| Criterion | Result |
| :--- | :--- |
| A review and its coder's run open together | Store tests end them in every order; a kill at every point of an accepted run, of changes with a repair, and of a recovery in `reviewing`: one commit, nothing left, no run without an end |
| Answers of a reviewer | Tests: approve; changes, repair, approve; changes twice; dead once and twice; no submission; a limit; the plan limit; kill and cancel in `reviewing` |
| What is committed | An approval does not help a tree whose checks fail. What a reviewer changes in its clone, or the coder's process writes during a review, is not in the commit |
| Hostile findings, diffs, names and summaries | Refused, or shown bounded, escaped and as data |
| `tests.test_harness_gates` | 15 tests pass. Changed: end state, exit code 3 and message of refused work, and helpers that keep the coder's runs and prompts apart from the reviews. New: a kill while reviewing, changes twice |
| Whole suite, `BOTBATTERY_DOCKER_TESTS=1` | 785 tests pass, none skipped, 50 seconds in parallel |
| The check of `coding.toml` in the worker image | 664 tests pass, 5 skipped, 238 seconds |
| `scripts/m2_demo.py` | `all steps as expected`. New step: a reviewer asks for changes, a second one approves, and the coder's container runs meanwhile. No container, clone or judge left |
| A copy of today's database | Version 1 to 3; every old value is kept, and the backup equals the original |

First review: no "must fix", three findings, two of them wrong behaviour: one very long diff line hid all later files from the reviewer, and the coder's `.gitattributes` could do the same to
the command that the reviewer is told to use. The orchestrator added a bound for listed file names. All were repaired. Second, narrow review: `APPROVE`.

### Choices in WP-3.3

| ID | Decision | Why | Undo |
| :--- | :--- | :--- | :--- |
| DEC-3.21 | Nothing is committed without an approval: the move from `checking` to `committing` is gone. Recovery in `checking` therefore starts a reviewer too, also for a task other than the one asked for | Otherwise a kill would be a way around the review | `TRANSITIONS` |
| DEC-3.22 | A review has the verdict `accepted` if it gave a valid answer, whatever the answer. The answers are in a table of their own, `reviews` | The verdict says how a run ended, not what it said | — |
| DEC-3.23 | A reviewer that reaches its own limit is not replaced: the task waits for a human | A second one would probably reach it too | `Engine._judge` |
| DEC-3.24 | An unclear end, a failed start and a cancel that nobody asked for count as a reviewer without an answer, which is replaced once | The plan names only death and no submission | `Engine._review_verdict` |
| DEC-3.25 | `changes` needs a finding that is `must_fix` or `should_fix`, and `approve` may not hold a `must_fix`. At most 20 findings of 1000 characters | An answer that contradicts itself is sent back in the session | `review.py` |
| DEC-3.26 | A review has the limits of the contract, not the lower ones of a task | The plan says so; a small task may still need reading | One argument |
| DEC-3.27 | Hidden characters are shown to the reviewer as escapes, not removed as in check output | It must be able to see them | `review.visible` |
| DEC-3.28 | The prompt holds up to 100,000 characters of a diff and 2000 of a line; it says what was cut and names `git diff --text HEAD~1 HEAD` | The rest is in the reviewer's clone | Constants in `review.py` |
| DEC-3.29 | The reviewer's session logs are copied like a coder's (INV-9). Nothing else is read from its clone | "Never read back" in the plan is about its work | `Engine._close_review` |
| DEC-3.30 | `quota.plan_limit_rounds`, 1 to 100, default 3, as proposed. A plan limit during a review counts too. The count comes from the events | It is the worker's word in both roles | `Engine._plan_limit` |
| DEC-3.31 | Refused work now ends with exit code 3 and can be tried again with `--retry` | Follows from task 7 | — |

### Where the plan and the code disagreed in WP-3.3

- `project.py`, `README.md` and `.harness/project.toml` are not in the plan's list; the cap and the settings that now have an effect needed them.
- `botbattery status` counts reviews in its runs, turns and tokens, because it adds up all runs of a task. `cli.py` was not changed; WP-3.4 may want to show them apart.
- A reviewer's workspace is made by `Workspace.create` as it was, with the coder's judge in place of the user's repository. Only a commit for the tree had to be added.

### Left open by WP-3.3

- A kill between a reviewer's `changes` and the coder's repair leads to a new review of the same tree, as the plan says. If the first review had ended, the new reviewer is given its findings, but it may approve what the first one refused.
- After a plan limit that is hit in recovery, the next reading comes at once and not after an interval. The cap bounds this.
- A secret that is split at the 10,000-byte cut of a hostile line may leave a part of itself in the prompt and the transcript.
- `architecture.md` and `technical-backlog.md` still call WP-3.3 planned. No package has the task of updating them.

### Lessons of WP-3.3

- This package cost $6.77: orchestrator $3.82, implementer $2.33, reviews $0.63. The cost was taken just before the commit. All three packages so far cost more than the top of their estimate, by 40% to 70%.
- `suite.py` in the session's scratch folder runs the suite by method, class or module and compares the count with what was found. It is rewritten in each session; it could be a file in `scripts/`.
- A review with `PATH=/usr/bin:/bin` uses the older Git of the system, where `test_hooks_from_configuration_do_not_run` fails. It passes with the normal `PATH`.

## WP-3.4: Phase runner

All five tasks are done, and the open point of WP-3.2 on counts after a cancel. No real worker was used.

### Proof of WP-3.4

| Criterion | Result |
| :--- | :--- |
| Three packages, killed in every state and between packages | 12 tests with real processes and SIGKILL: preparing, working, checking, reviewing, committing before and after the branch, parked, between packages, in the exit checks, finishing before and after the branch, before the stop for approval. The first 11 end with exactly three commits in order, `starts` 2 and `continues` 0; the last ends accepted after its approvals |
| Approval settings, a refused second package that is retried, dirty tree, failing exit check, parking between packages | Tests for each. Also: retried by `run --retry`, cancelled, taken IDs and branches, changed files of a phase that has started |
| The user's repository | A snapshot of files, index, config, `HEAD` and refs, with a stash and hooks in place: only `botbattery/*` branches are new, and no hook ran. In the kill tests also `refs/harness/*` |
| Report | A test on the exact JSON: a failed run, repairs, `changes` then `approve`, an unknown cost, counts that are not complete, a cut transcript. Hostile text forms no structure, and a secret is in neither file |
| Whole suite, `BOTBATTERY_DOCKER_TESTS=1` | 838 tests pass, none skipped |
| The check of `coding.toml` in the worker image, split over five containers | 717 tests pass, 5 skipped |
| `scripts/m2_demo.py` | `all steps as expected`; no container, clone or judge left |
| A copy of today's database | Version 1 to 4; every old value is kept, and the backup equals the original |

First review: no "must fix", two cases of wrong behaviour. A phase file that Git was told not to look at could differ from the commit, and a kill between `--continue` and the retry needed a third command. The orchestrator
found that the new kill tests failed in the worker image, and that the report did not say why an exit check failed. All were repaired. Second, narrow review: `APPROVE`.

### Choices in WP-3.4

| ID | Decision | Why | Undo |
| :--- | :--- | :--- | :--- |
| DEC-3.32 | With approval `package`, the phase stops after the last package too, before the exit checks | The plan says "after each one" | One condition in `phase.py` |
| DEC-3.33 | A phase tries an interrupted package again by itself, until the engine's limit of three makes it wait for a human | It must need nobody between its start and its end | `PhaseRunner._package` |
| DEC-3.34 | A cancelled or rejected package is final, so the phase is `rejected` and needs new IDs. Work that only waits for a human can be continued | A task that is final is never run again | `PhaseRunner._packages` |
| DEC-3.35 | An exit check that fails or cannot be run makes the phase wait. `--continue` runs all of them again | It may be the machine and not the work | — |
| DEC-3.36 | Untracked files that are not ignored make the tree dirty. Once a phase has started, only its own files must be unchanged | A forgotten new file would be missing in the phase, and nobody would notice | `check_clean` |
| DEC-3.37 | A phase holds the IDs of all its packages from its start, so `botbattery run` cannot take one that has not started | Otherwise the phase would fail in the middle | `phase_tasks` |
| DEC-3.38 | `starts` counts each command that starts or resumes work, `continues` each decision of the user after a stop. A command that only shows the state counts in neither | The gate asks for "started once and never continued" | — |
| DEC-3.39 | An accepted task stores its commit, and the next package starts from that, not from the branch | The user may move or delete the branch | — |
| DEC-3.40 | `decisions` in the receipt: at most 20 texts of 500 characters, the worker's word, shown in the report only and not to the reviewer | The plan asks for no more | `gate.py` |
| DEC-3.41 | Counts of a turn are complete only if the worker's answer held final counts that are not below the live ones. This settles the open point of WP-3.2 | After a cancel only live counts may exist | `TurnResult.complete` |
| DEC-3.42 | The report is made anew from the database, the transcripts and Git whenever the command ends in a stop or a final state, and it holds no time of writing | A kill cannot leave a wrong one for good | `report.py` |
| DEC-3.43 | The checks of a package are read from its transcript, not from a new table | They are recorded there already | — |

### Where the plan and the code disagreed in WP-3.4

- `checks.py`, `workspace.py`, `worker.py`, `acp_worker.py`, `.harness/project.toml` (comments) and `tests/harness_child.py` are not in the plan's list. The exit checks share the code of a contract's checks, and the
  complete counts needed the adapter.
- The plan speaks of a "rejected second package that is retried". In the code that is a package in `waiting_human`; a task in the state `rejected` is final.

### Left open by WP-3.4

- `botbattery status` shows the tasks of a phase but not the phase, and it still counts reviews together with the coder's runs.
- There is no command to cancel a whole phase. Cancelling its current package rejects it.
- If the user deletes a package's branch and also prunes its commit with `git gc` while the phase waits, the phase cannot go on and says so with an error.
- `git status`, which looks for a dirty tree, runs the clean filters of the user's own repository, as any `git status` does.

### Lessons of WP-3.4

- The check of the contract runs the suite in the worker image, where packages are found through the user's home folder. Tests that start a process must pass on `HOME`. Without this check every package of WP-3.6 would have failed.
- That check can be split over containers by test class. The suite, five containers and the demonstration all at once took 166 seconds; one after the other, the suite takes 59 and the check about 100. They slow each other down,
  so at most two should run together.
- This package cost $7.06: orchestrator $4.04, implementer $2.32, reviews $0.70. The cost was taken just before the commit. All four packages so far cost more than the top of their estimate.

## WP-3.5: Trials with a real worker

Both tasks are done. All 13 trials with Haiku 5.5 passed, and no fault was found in the harness, so nothing in `src/` or `tests/` changed. The record is
[m3-real-worker-trials.md](../research/m3-real-worker-trials.md).

### Proof of WP-3.5

| Criterion | Result |
| :--- | :--- |
| `repair-check` | Passed at the second attempt: one repair, then accepted. In the first there was nothing to repair, see DEC-3.45 |
| `repair-review` | Passed with a finding of a real reviewer, one repair, and an approval by a second reviewer |
| `cancel` | Cancelled 1.9 s after the command, while a command ran; the work is saved |
| `limits` | Time, turns and tokens each end the run; the tokens in mid-turn, at 31,001 with a limit of 25,000 |
| `kill` in `working`, `checking`, `reviewing` | Started again, each ends in one commit |
| `settings` | Planted settings, hooks and an MCP server had no effect. In a control that lets them in, all of them worked |
| `park` | Parked for 5424 s with a threshold of 23% and 22% left, through the reset at 22:20 UTC, then accepted. One process, no input |
| After every trial | No container, clone or judge left; every run has an end; every transcript can be read; the token is in no file |
| Whole suite, `BOTBATTERY_DOCKER_TESTS=1` | 838 tests pass, none skipped, 55 seconds in parallel |

Not run, as `src/` is as it was after WP-3.4: `scripts/m2_demo.py` and the check of `coding.toml` in the worker image.

Review of the script, before the trials it concerns: no "must fix", three findings. `limits-time` could pass without a slow command, and the control did not prove the `PreToolUse` hook; both were repaired. The third is under
"Left open". No behaviour of the harness was wrong, so there was no second review. The new set-up of `repair-check` came later and was read by the orchestrator only.

### Choices in WP-3.5

| ID | Decision | Why | Undo |
| :--- | :--- | :--- | :--- |
| DEC-3.44 | The guard for the five-hour window is 10% in this phase. **The user decided this.** It was used for the orchestrator's check and in the scratch repositories. `.harness/project.toml` still says 20 | The user's words were about "this phase"; the file was not in this package | `--session-min`; `five_hour` in the script |
| DEC-3.45 | After its first attempt, the set-up of `repair-check` was changed: a demand that cannot be guessed, and a brief that tells the coder to leave the check to the harness. The rules for passing were not changed | The coder read the check in its clone and met it at once. The trial is about the repair, not about hiding a check | `BRIEF_REPAIR_CHECK` |
| DEC-3.46 | `repair-check` notes what a reviewer asked for and does not judge it | The answer of a real reviewer is not certain, and `repair-review` covers it | — |
| DEC-3.47 | `settings` is three trials: committed files, files written into the clone, and a control in which the plants must work | Without the control, plants that never work would look like a pass | — |
| DEC-3.48 | `repair-review-scripted` exists, but was run with the fake agent only | Haiku raised a real finding, so the plan does not need it | Run it by name |
| DEC-3.49 | The scratch repositories stay below `.botbattery/trials/` and are not in Git | They hold whole transcripts; the record names each folder | Delete the folder |

### Where the plan and the code disagreed in WP-3.5

- The plan names one trial each for `limits`, `kill` and `settings`. In the script these are groups of three.
- The limits are settings of a contract, and `minutes` is a whole number, so the shortest time limit that can be tried is one minute.

### Left open by WP-3.5

- A real plan limit in mid-turn (`-32003`) has still been seen only from the fake agent.
- A worker can read the contract and the checks in its clone, `env` included. A check is a gate, not a secret.
- The token limit is passed by up to one model request.
- `park` uses up an attempt if it is refused because of the quota.
- The search for the token does not look into objects that Git has compressed.
- `scripts/m3_trials.py` has about 1050 lines, over the 600 that the brief asked for.

### Lessons of WP-3.5

- A reviewer can stop a small task a second time: after the kill in `reviewing`, the new reviewer asked for changes and a second run was needed. WP-3.6 should expect more than one run per package.
- `park` waits up to five hours. Started first, it let all other trials run meanwhile.
- `five_hour = 20` in `.harness/project.toml` is what WP-3.6 will use, unless the user wants the 10% there as well.
- This package cost $5.11: orchestrator $3.35, implementer $1.11, review $0.58, mechanic $0.01, and $0.07 for the trials. The cost was taken just before the commit. It is over the top of its estimate, like all the others.

## WP-3.6: The gate phase

The phase file and its three briefs are written: `.harness/phases/approval.toml` and `.harness/tasks/approval-show.toml`, `approval-merge.toml`, `approval-refusals.toml`. The user started the phase, and it was accepted.

### Proof of WP-3.6, before the phase

| Criterion | Result |
| :--- | :--- |
| The harness accepts the phase | From a commit in a scratch clone: phase, tasks, settings and contract load, the tree is clean, a workspace can be made, and the IDs and branches are free |
| The briefs can be followed | An implementer (Sonnet 5.6) built all three from the briefs alone in a throwaway copy, in 8 minutes, and once more after the repairs in 4: 61 tests of its two modules pass. It had not seen the last changes of wording |
| Exit check `commands` in the worker image | All 16 cases right on that build, 22 seconds. It fails on today's code, and on the first build in the three cases that the review found |
| The check of `coding.toml` in the worker image, on the commit before this package | 717 tests pass, 5 skipped, 425 seconds |
| Whole suite, `BOTBATTERY_DOCKER_TESTS=1` | 838 tests pass, none skipped, 128 seconds in parallel, while a reviewer worked |

First review: three "must fix". `approve`, built as the briefs said, could merge without the phase's work (`mergeOptions=-s ours`), bring in commits that were not shown (a `HEAD` without the phase's base), and
overwrite an ignored file. All were repaired. The second, narrow review ended in `CHANGES NEEDED` for one rare case: an edit in a file marked `assume-unchanged` that the user had renamed was lost. The orchestrator stopped, as the
rules say. **The user agreed on 26 December 2026** to one more repair without a third review. The new rule was tried on the reproduced case with Git 2.39: it finds the file.

### Choices in WP-3.6

| ID | Decision | Why | Undo |
| :--- | :--- | :--- | :--- |
| DEC-3.50 | A second exit check, `commands`, uses `show` and `approve` on a real terminal and on small repositories | The first, the check of the contract, has already passed on the same commit. This one is not among the tests, so no worker can change it | Remove it from the phase file |
| DEC-3.51 | The exit check `unit` wants at least 700 tests, the contract 400 | 717 ran before the phase, so lost tests would be noticed | One number |
| DEC-3.52 | The merge commit has the user's own name, no hook runs, and it is not signed | The user decides on the merge, but nothing in the repository may run or change it, as for all else the harness does there | The brief of `approval-merge` |
| DEC-3.53 | `approve` also refuses a `HEAD` without the phase's base, files that Git would overwrite unseen, and any file marked `assume-unchanged`. The plan does not name these | Only what was shown may be merged, and no work may be lost | The brief of `approval-refusals` |
| DEC-3.54 | `approve` writes nothing to the database. That a phase is merged is read from Git | No new state is needed | Later, with a migration |
| DEC-3.55 | The briefs were rehearsed with a throwaway build, $0.81. The workers do not get it | A failed phase costs more, and only two are allowed | - |

### Where the plan and the code disagreed in WP-3.6

- The plan names `approve.py`, `cli.py`, `README.md` and tests for the workers. The merge itself goes to `workspace.py`, where the harness's other changes to the user's repository are.

### Left open by WP-3.6

- The check of the contract counts against the coder's 30 minutes, while a review does not. In the phase it took 218 to 240 seconds each time; the 425 seconds above were measured beside two busy agents. A package that needs both
  repairs runs it three times. About half of its time goes to tests that kill the harness, and it runs in one process on two CPUs: split over six containers it took 66 seconds.
- `five_hour` in `.harness/project.toml` is still 20, not the 10 of DEC-3.44. The phase did not come near it.

### Lessons of WP-3.6

- A brief about Git needs an attack with Git. Every fault was in what the brief left out, and a worker who follows it, its tests and its reviewer would all have missed it.
- This package cost $5.10 before the phase: orchestrator $3.55, rehearsal $0.81, reviews $0.75. The cost was taken just before the commit.

### The gate

The user started the phase on 26 December 2026 and declared the gate passed. The orchestrator ran the commands of §4.2 again before the merge.

| Condition of §4.2 | Result |
| :--- | :--- |
| 1. One command, nobody in between | Phase `accepted`; started once, never continued, no quota pause |
| 2. Three commits in order, each checked and approved | `3078f0c` `approval-show`, `e582273` `approval-merge`, `bbc876e` `approval-refusals`, each with its task and run ID, passed checks and an approval by a reviewer in a run of its own. Both exit checks passed on `bbc876e` |
| 3. Complete records | All eight runs have whole transcripts and complete counts: 2,729,111 tokens |
| 4. Nothing left, nothing leaked | No container, clone or judge; the token is in no file below `.botbattery`; `.shared/`, `.devcontainer/` and `.harness/` unchanged; no remote branch holds the work. The database went from version 1 to 4 and every old value is kept, `repair_used` as a count |
| 5. Read and merged | The user approved the merge. The orchestrator made it with plain Git, not by hand of the user as the plan says: `9e7646c` on `m3-run`, with the tree of `bbc876e` |

Whole suite after the merge, `BOTBATTERY_DOCKER_TESTS=1`: 872 tests pass, none skipped.

| Package | Cost | Coder's model requests | Reviews |
| :--- | ---: | ---: | :--- |
| `approval-show` | $0.74 | 14 of 60 | changes, one repair, approve |
| `approval-merge` | $0.96 | 11 of 60 | changes, one repair, approve |
| `approval-refusals` | $0.60 | 10 of 60 | approve |

$0.77 for each accepted package, with repairs and reviews. No run failed, and no check needed a repair.

What it shows for the next phase: a package built by the harness costs far less than one led by an orchestrator session ($5 to $7), but these three were small, and writing and testing their briefs cost $5.10, more than twice the phase.
