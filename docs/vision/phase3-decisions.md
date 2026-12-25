# Phase 3 Decision Record: Use It on Itself

Progress of [phase3-plan.md](phase3-plan.md), and the choices the orchestrator made while building it. All choices can be reversed.

## Progress

| Package | State | Cost, list price | Quota before | Quota after |
| :--- | :--- | :--- | :--- | :--- |
| WP-3.1 | **Done**, 25 December 2026 | $6.57, estimate $3 to $4 | 5 h 97%, week 89% left | 5 h 76%, week 87% left |
| WP-3.2 | **Done**, 25 December 2026 | $5.60, estimate $3 to $4 | 5 h 74%, week 86% left | 5 h 66%, week 85% left |
| WP-3.3 | **Done**, 25 December 2026 | $6.77, estimate $3 to $4 | 5 h 63%, week 85% left | 5 h 44%, week 83% left |

Next: WP-3.4. It should also settle which counts are complete after a cancel (see "Left open by WP-3.2").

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
  counts come from. WP-3.4 reports on this, so it should be settled there.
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
