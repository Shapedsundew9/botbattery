# Phase 3 Execution Plan: Use It on Itself

Status: **done**, 26 December 2026: all six packages are built and the gate of §4.2 is passed. Approved by the user on 25 December 2026. Results, choices and costs are in
[phase3-decisions.md](phase3-decisions.md).

## 1. Executive Summary & Deliverables Mapping

- **Primary Objective:** botbattery runs one small phase of its own development: quota parking and a coder-to-reviewer handoff, both on
  Claude, under a phase runner that needs nobody between its start and its end.
- **Target Gate / Milestone:** the five conditions in §4.2, shown with the phase that builds the approval step (TB-15).

### Deliverable Traceability Matrix

| Core Deliverable (from Strategic Backlog) | Responsible Work Package(s) | Architecture / Technical References |
| :--- | :--- | :--- |
| Worker adapter on the ACP SDK, limits that act in mid-turn, token from the environment | WP-3.1 | §7, §8, D-5, D-8, D-9, D-12, C-7, INV-4, INV-12, TB-4, TB-11 |
| Project settings in place of hard-coded choices | WP-3.2 | D-13, INV-3, INV-11, Q-3 |
| Quota parking | WP-3.2 | TB-13, DR-3, §5.1 |
| Coder-to-reviewer handoff | WP-3.3 | TB-14, D-10, DR-1 |
| Phase runner and report | WP-3.4 | DR-2, DR-4, INV-8, INV-10 |
| Repair, cancel, limits, recovery and a quota pause with a real worker | WP-3.5 | §5.2, INV-6, TB-10, TB-11 |
| One real phase run by the harness | WP-3.6 | TB-15, INV-10 |

### Decisions behind this plan

Made by the user on 25 December 2026:

- **Approval (Q-3):** configurable per project. Default: the user starts a phase, merges it at the end, and handles every exception.
- **Token (Q-5, TB-19):** no proxy. The risk of a token in the worker's environment, with an open network, is accepted, unattended runs included.
  This replaces the earlier rule that a proxy comes first. The token comes from the host as `BOTBATTERY_WORKER_TOKEN`.
- **Quota per task (Q-4):** the harness measures, the project judges. There is no comparison run by hand.
- **SDK:** the harness uses the official ACP SDK. This reverses DEC-2.9.
- **Models for this project:** Sonnet 5.6 as coder and as reviewer, Haiku 5.5 for trials. They are settings, not code.

### Rules for every package

- **Limits:** local branches only. Never push, merge or publish. Never edit `.shared/` or `.devcontainer/`. Claude models only.
- **Loop:** quota check, brief, one `implementer`, checks and the whole test suite, a fresh `reviewer` who attacks the code, one repair, a second
  narrow review if behaviour was wrong, commit, quota check. Exact edits go to the `mechanic`. If the repair fails, stop and tell the user.
- **Sessions:** one short orchestrator session for each package. The next one starts from this plan, `phase3-decisions.md` and the Git log.
- **Quota:** do not start a package when `tools.quota_guard check` says pause (20% of five hours, 10% of the week).
- **Tests:** unit tests use no model, network, Docker or real waiting. Docker tests are skipped unless `BOTBATTERY_DOCKER_TESTS=1`.
- **Database:** each package that needs new columns adds its own migration step to the mechanism of WP-3.2.
- **Dependencies:** `agent-client-protocol==1.1.0` moves from the `spikes` extra to the runtime dependencies. Nothing else is added.

---

## 2. Work Package Dependency Flow

```mermaid
%%{init: {
  'theme': 'base',
  'themeVariables': {
    'darkMode': true,
    'background': '#161922',
    'mainBkg': '#1e2230',
    'nodeBorder': '#434c5e',
    'textColor': '#e2e8f0',
    'fontFamily': 'ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif',
    'fontSize': '14px',
    'lineColor': '#8892b0',
    'primaryColor': '#422026',
    'primaryTextColor': '#fde8ec',
    'primaryBorderColor': '#e06c75',
    'secondaryColor': '#1b3528',
    'secondaryTextColor': '#e6f7ee',
    'secondaryBorderColor': '#73c991',
    'tertiaryColor': '#1d2c44',
    'tertiaryTextColor': '#e4f0fc',
    'tertiaryBorderColor': '#61afef',
    'clusterBkg': '#13161f',
    'clusterBorder': '#373e51',
    'noteBkgColor': '#2e271a',
    'noteTextColor': '#fdf4db',
    'noteBorderColor': '#e5c07b',
    'edgeLabelBackground': '#1a1d27'
  }
}}%%
flowchart TD
    classDef primary fill:#422026,stroke:#e06c75,stroke-width:1.5px,color:#fde8ec;
    classDef secondary fill:#1b3528,stroke:#73c991,stroke-width:1.5px,color:#e6f7ee;
    classDef tertiary fill:#1d2c44,stroke:#61afef,stroke-width:1.5px,color:#e4f0fc;

    WP1["WP-3.1: ACP SDK, live limits, host token"]:::secondary --> WP2["WP-3.2: Project settings and quota parking"]:::secondary
    WP2 --> WP3["WP-3.3: Reviewer handoff"]:::secondary
    WP3 --> WP4["WP-3.4: Phase runner"]:::secondary
    WP4 --> WP5["WP-3.5: Trials with a real worker"]:::secondary
    TOKEN["User: worker token from the host"]:::tertiary --> WP1
    WP5 --> WP6["WP-3.6: The gate phase"]:::secondary
    WP6 --> GATE["Phase 3 gate: the user reads and merges"]:::primary
```

| Package | Estimate, list price | Based on | Can run unattended |
| :--- | :--- | :--- | :--- |
| WP-3.1 | $3 to $4 | WP-2.4, $3.18 | Yes; one short Haiku session, so the token must be there |
| WP-3.2 | $3 to $4 | WP-2.1, $1.97, plus parking | Yes, fake worker only |
| WP-3.3 | $3 to $4 | WP-2.5, $3.95 | Yes, fake worker only |
| WP-3.4 | $3 to $4 | WP-2.5, $3.95 | Yes, fake worker only |
| WP-3.5 | $1 to $2 | Gate 1 cost under one cent; the rest is the orchestrator | Yes |
| WP-3.6 | $4 to $6 | Three small Sonnet builds with two reviews each at most | Yes, after the user starts it |

**Total: $17 to $24**, against $18.18 for M2. WP-1.1 to WP-2.5 used 15 points of the week for $26.90, so expect 10 to 14 points, and at
least one pause of the five-hour window.

---

## 3. Work Package Specifications

### WP-3.1: ACP SDK, live limits, token from the host

- **Goal & Scope:** the worker adapter speaks ACP through the official SDK, stops a worker at its token limit in mid-turn, and takes the token from
  the environment. Out of scope: storing live counts (WP-3.2), new roles, any proxy.
- **Governing Directives & References:** D-5, D-8, D-9, D-12, C-7, INV-4, INV-6, INV-7, INV-12, TB-4, TB-11
- **Inputs & Preconditions:** `spikes/acp_client.py` puts its own transport below the SDK's `ClientSideConnection`; use it as a model, do not import it.
  **The user:** `BOTBATTERY_WORKER_TOKEN` on the host, its line in `devcontainer.json`, and a rebuilt container. Without it, do everything except task 7
  and record that as open; it must be done before WP-3.2 is accepted.
- **Target Artifacts & Changes:**
  - Files / Modules: `src/botbattery/acp_worker.py`, `worker.py`, `containers.py`, `engine.py`, `cli.py`, `config.py`, `pyproject.toml`,
    `docker/worker.Dockerfile`, `README.md`, `scripts/m2_demo.py`, `docs/vision/phase3-decisions.md` (new), `tests/fake_acp_agent.py`, and the
    tests of the changed modules
  - Contracts / APIs / Interfaces: `Worker` and `WorkerSession` stay synchronous; the event loop lives inside the session. `Handlers` gains one call
    for live usage and one for quota windows. `TOKEN_FILE` is replaced by the variable `BOTBATTERY_WORKER_TOKEN`
- **Implementation Tasks:**
  1. Build the session on the SDK, over a transport of ours that keeps every bound of today: line size, depth, junk count, pending output, stderr.
     `submit` stays an `mcp/message` request answered by the harness. The adapter options of D-8 are sent unchanged.
  2. Count tokens live. `usage_update` has no request ID, so it cannot be used safely. Set `emitRawSDKMessages: [{"type": "stream_event"}]` next to
     `options` in `_meta.claudeCode`. The adapter then also sends `_claude/sdkMessage`: `message_start` holds the message ID and its usage, and
     `message_delta` cumulative values, where a missing field keeps the earlier one. Keep the four counts per message ID, cancel when their
     sum passes the limit, and do not record the text pieces a second time.
  3. At the end of a turn, take the four counts from `_meta.quota.model_usage` (per turn; it also holds the request that `usage` leaves out),
     and fall back to `usage`. Take the cost from the last `usage_update`; it is a running total of the session, so a turn costs the difference.
     `TurnResult` gains the cost.
  4. Pass on `quota/status_update` (used percent and reset time of each window). A prompt that fails with error `-32003` hit the plan limit: give it
     a `StopReason` of its own, since it ends as a protocol error today. Missing or odd data means "unknown", never "fine".
  5. Give the container the token as `CLAUDE_CODE_OAUTH_TOKEN`, by name on the command line and by value only in the Docker client's environment.
     An empty or missing variable stops the run before anything is created.
  6. Install the SDK in the worker image, because the checks import it. Rebuild the image.
  7. With the user's token in place, run one short Haiku 5.5 session through the new adapter and keep its messages, without secrets, as a fixture.
     Tasks 2 to 4 come from the adapter's source (0.119.2, `dist/v1/acp-agent.js` and `dist/quota-status.js`) and have not been seen in a run.
- **Verification & Proof Criteria:**
  - `.venv/bin/python -m unittest tests.test_harness_acp_worker tests.test_harness_containers`: every hostile-message, cancel, hang and death test
    of today passes with its assertions unchanged.
  - A test built from the six requests of run `run-3b185e6c29a5` gives a live sum of 127,306, and its prompt response a final count of 129,648.
  - In the recorded Haiku session, the live sum equals `usage` of the prompt response.
  - A fake worker that passes its token limit is cancelled before its turn ends.
  - Tests show that the token is in no record, no error text and no argument of `docker`.
  - `BOTBATTERY_DOCKER_TESTS=1` with the whole suite, and `scripts/m2_demo.py`, pass with the new image.
  - **Stop rule:** if a hostile-message test cannot pass on the SDK after the one repair, keep the current client, commit the rest, and tell the user.

---

### WP-3.2: Project settings, migration and quota parking

- **Goal & Scope:** a project decides how much control its user keeps, and the harness waits for quota by itself. Out of scope: judging whether a
  task was worth its cost, retrying with a stronger model.
- **Governing Directives & References:** D-13, INV-3, INV-8, INV-11, DR-3, TB-13, Q-3
- **Inputs & Preconditions:** WP-3.1 (quota windows, live counts); `src/tools/quota_guard.py`.
- **Target Artifacts & Changes:**
  - Files / Modules: `src/botbattery/project.py`, `quota.py`, `store.py`, `engine.py`, `config.py`, `containers.py`, `cli.py`,
    `src/tools/quota_guard.py`, `.harness/project.toml`, `README.md`, `scripts/m2_demo.py`, `tests/harness_child.py`, and tests
  - Contracts / APIs / Interfaces: `.harness/project.toml`, read from the base commit, with
    - the model of each role, `coder` and `reviewer`, without a default;
    - `approval`: `phase` (default) or `package`;
    - the number of repairs after checks and after a review (default 1 and 1);
    - the quota thresholds (default 20 and 10) and the seconds between readings (default 600);
    - which paths are tests (default `tests/**`);
    - `accept_token_risk`, with the exact text of today.

    `model` and `accept_token_risk` leave the user's `config.toml`; `image` stays there
- **Implementation Tasks:**
  1. Strict model for the settings. No setting can switch off the harness's own checks or the wait for a human on an exception.
  2. Migration steps by schema version: back the file up next to itself, then upgrade in one transaction. The first step adds what this package
     needs: role and model of a run, the live counts, and the cost of each turn. A run that is killed keeps its last live counts, marked as incomplete.
  3. Move the quota reading to `botbattery.quota`. `tools.quota_guard` keeps its command and uses it.
  4. Before a run starts, read the quota. At or below a threshold, or if it is unknown, the task goes to `waiting_quota`, and the harness reads
     again after the interval until it is fine. A running turn is not stopped by a threshold.
  5. New moves: `ready` and `working` to `waiting_quota`, and from there to `ready` and `cancelled`. `Store.transition` ends a run only for states in
     `_VERDICT_OF`, so a move from `working` must end the open run as interrupted in the same transaction.
  6. If the plan limit ends a turn, save the work and park the task. Neither this nor the way back from
     `waiting_quota` to `ready` counts towards the three interruptions (`Engine._settle` counts every move to `ready` today).
  7. Cancel works while parked. A harness that is killed while parked parks again.
- **Verification & Proof Criteria:**
  - A copy of today's database keeps its task, run, receipt and usage after the upgrade; a kill halfway leaves the old version usable.
  - Tests with a fake clock and fake readings: park and resume, two windows, unknown readings, cancel and kill while parked, a limit in mid-turn,
    and five parked rounds without `waiting_human`.
  - Unknown key, missing model, and a worker's edit of `.harness/project.toml` are refused.

---

### WP-3.3: Coder-to-reviewer handoff

- **Goal & Scope:** work that passed its checks is judged by a fresh reviewer before it is committed. Out of scope: other roles, parallel workers.
- **Governing Directives & References:** DR-1, D-7, D-10, INV-1, INV-2, INV-5, INV-12, C-2, TB-14
- **Inputs & Preconditions:** WP-3.2 (roles, repairs, migration).
- **Target Artifacts & Changes:**
  - Files / Modules: `src/botbattery/review.py`, `engine.py`, `gate.py`, `store.py`, `worker.py`, `acp_worker.py`, `containers.py`, `workspace.py`,
    `scripts/m2_demo.py`, `tests/fake_acp_agent.py`, `tests/harness_child.py`, and tests
  - Contracts / APIs / Interfaces: state `reviewing` between `checking` and `committing`; the submit tool gets its schema from the role;
    a review's payload is `approve` or `changes`, with findings (severity, file, line, text). A run knows its role, and a review the run it judges
- **Implementation Tasks:**
  1. Make room for a second open run. Today the index `one_open_run` allows one per task, `Store.transition` closes every open run of the task,
     and `Engine.recover` resumes each one as a coder. A review becomes a run with its own role, ID, transcript, usage, folders and container label:
     - the index allows one open run per task and role, through a migration step;
     - a change of the task's state acts on the coder's run only, and a review is opened and ended by calls of its own;
     - recovery ends an open review as interrupted, stops its container and removes its folders before it looks at the coder's run;
     - ending the coder's run for any reason ends its review too;
     - a review has the limits of the contract, counted for itself;
     - repairs are counted by cause, in place of the single flag `repair_used`, and the folders of check logs are numbered by check round.
  2. Render the reviewer's brief: the task, the contract's rules, the diff, and the coder's summary, marked as data that nobody has verified.
     Bound its size; the reviewer can read the rest in its clone.
  3. Start the reviewer in its own container, on its own clone of the exact tree under review, made from the coder's judge: `Workspace.create`
     needs a commit in the user's repository today, and this tree has none. It may run and change
     anything there. Its files are never read back.
  4. The coder's session stays open and idle meanwhile, so one worker is active at a time (C-2). The time of a review does not count against the
     coder's limit, and the container's lifetime must cover it.
  5. On `changes`: one repair in the coder's session, the checks again, then a second reviewer who gets the earlier findings and what changed since.
  6. A reviewer that dies or submits nothing is replaced once; after that the run is interrupted. A plan limit during a review is not a death: end both
     runs as interrupted, save the work and park the task from `reviewing`, without counting it. No threshold is checked before a review.
  7. A failed repair, a standing objection, a blocked worker, a reached limit and an unclear end of a turn end the run as rejected, with the work saved, and put the task in
     `waiting_human`, in one transaction. `working`, `checking` and `reviewing` need that move. A bad contract or a taken branch still rejects the task.
  8. Recovery in `reviewing`: review the same tree again. If it needs changes and the coder's session is gone, the run counts as interrupted.
- **Verification & Proof Criteria:**
  - Tests: a review and its coder's run open together, ended and recovered in every order; approve; changes, repair, approve; changes twice; a reviewer that dies once and twice; a kill in `reviewing`; a cancel in `reviewing`.
  - An approval does not help a tree whose checks fail, and a file that the reviewer changes is not in the commit.
  - Hostile findings (huge, control characters, forged marks) reach the coder bounded and as data.
  - The kill and refusal tests of `tests.test_harness_gates` pass, changed only where task 7 says so.

---

### WP-3.4: Phase runner

- **Goal & Scope:** the routing part of the phase-implementation prompt becomes code. Out of scope: writing plans and briefs, reading Markdown
  plans, updating upstream documents, merging.
- **Governing Directives & References:** DR-2, DR-4, INV-3, INV-8, INV-10, Q-3
- **Inputs & Preconditions:** WP-3.3.
- **Target Artifacts & Changes:**
  - Files / Modules: `src/botbattery/phase.py`, `report.py`, `contract.py`, `store.py`, `gate.py`, `engine.py`, `cli.py`, `README.md`, and tests
  - Contracts / APIs / Interfaces: `botbattery phase <file>`, with `--continue` after an approval stop or an exception; a phase file in
    `.harness/phases/` with an ID, a title, the task files in order and the exit checks; an optional list `decisions` in the coder's receipt
- **Implementation Tasks:**
  1. Read the phase, its tasks and the settings from one commit. Refuse a dirty tree, a task with its own `base`, and an ID or branch that is taken.
     The phase and its tasks may not share an ID, because their branches would.
  2. Run the packages in order. Each starts from the commit of the one before. Stop at the first that is not accepted. With approval `package`,
     stop after each one.
  3. After the last package, run the exit checks on its commit in the check container, then create `botbattery/<phase>` there. The user's own
     branch, index and files are not touched.
  4. Write the report to `.botbattery/phases/<phase>/`, as Markdown and JSON. For each package: outcome, commit, runs with role, model, verdict and tokens, the
     answer of each review (`approve` or `changes`), checks, repairs, cost, decisions, changed tests, and whether each transcript can be read to its end. For the phase: the exit checks, the pauses
     and how often it was started or continued. Failed runs count; a cost that is not known is shown as unknown.
  5. The same command after a stop or a kill carries on. A changed phase file is refused.
- **Verification & Proof Criteria:**
  - A phase of three packages with a scripted worker, killed in every state and between packages, ends with three commits in order, none twice.
  - Tests for both approval settings, a rejected second package that is retried, a dirty tree, a failing exit check, and parking between packages.
  - A snapshot of the user's repository before and after shows only new `botbattery/*` branches and `refs/harness/*`.

---

### WP-3.5: Trials with a real worker

- **Goal & Scope:** what has only been tried with a fake worker is tried with Haiku 5.5. Out of scope: new features. Faults found here go through the
  normal loop.
- **Governing Directives & References:** §5.2, D-8, D-10, INV-6, INV-9, TB-10, TB-11, TB-13
- **Inputs & Preconditions:** WP-3.4, and the token of WP-3.1.
- **Target Artifacts & Changes:**
  - Files / Modules: `scripts/m3_trials.py`, `docs/research/m3-real-worker-trials.md`
  - Contracts / APIs / Interfaces: `scripts/m3_trials.py [name ...]`, which works on a scratch repository below `.botbattery/`
- **Implementation Tasks:**
  1. Write the script, with the expected outcome of each trial fixed before it runs. At most two attempts per trial.
  2. Run the trials below and record outcome, tokens and transcript path.
- **Verification & Proof Criteria:** every trial ends as expected, without manual repair, and leaves no container or clone:
  - `repair-check`: the brief leaves out what a check demands; one repair, then accepted.
  - `repair-review`: a second repair caused by a reviewer. If Haiku raises nothing, a scripted reviewer may give the finding, and the record says so.
  - `cancel`: `botbattery cancel` while a command runs; the task is cancelled and the work saved.
  - `limits`: time, turns and tokens, the last cancelled before the turn ends.
  - `kill`: SIGKILL in `working`, `checking` and `reviewing`; started again, it ends in one commit.
  - `settings`: planted Claude settings, hooks and an MCP server have no effect (spike 2, on the final adapter).
  - `park`: with a threshold just above what is left, the harness parks through a real reset of the five-hour window and carries on alone.

---

### WP-3.6: The gate phase

- **Goal & Scope:** botbattery builds its own approval step. Out of scope: approving from anywhere but a terminal, pushing.
- **Governing Directives & References:** TB-15, INV-3, INV-10, DR-1
- **Inputs & Preconditions:** WP-3.5 passed. **The user** starts the phase.
- **Target Artifacts & Changes:**
  - Files / Modules, written by the orchestrator and committed first: `.harness/phases/approval.toml`, `.harness/tasks/approval-show.toml`,
    `approval-merge.toml`, `approval-refusals.toml`
  - Files / Modules, written by the harness's workers: `src/botbattery/approve.py`, `cli.py`, `README.md`, and tests
  - Contracts / APIs / Interfaces: `botbattery show <phase>`, `botbattery approve <phase>`
- **Implementation Tasks:**
  1. `approval-show`: the commits and the diff of a finished phase, with changed tests named first.
  2. `approval-merge`: show the same, ask, and merge with `--no-ff` into the checked-out branch only after a typed `yes`.
  3. `approval-refusals`: refuse a branch that is not at the accepted commit, a dirty tree, a conflict (leaving nothing half merged) and an input that is no
     terminal; describe both commands in the README.
- **Verification & Proof Criteria:**
  - The gate in §4.2. Each brief must fit a run of 30 minutes and 60 turns.
  - **If a package is not accepted,** the gate is not met. Mend the brief or the harness, and start a new phase, with new IDs for the phase and its tasks. After two failed phases,
    stop and rethink with the user.

---

## 4. Phase Verification & Exit Gate

### 4.1 Verification Checklist

- [x] All work package tests and automated checks passing.
- [x] Today's database upgraded without loss.
- [x] All trials of WP-3.5 passed, a real quota pause among them.
- [x] No container labelled `botbattery.run` and no clone left behind.
- [x] The token is in no record, and nothing was pushed.
- [x] `.shared/` and `.devcontainer/` are unchanged, except by the user.

### 4.2 Gate / Milestone Demonstration

```bash
.venv/bin/python -m unittest discover -s tests  # the harness that will run the phase
.venv/bin/botbattery phase .harness/phases/approval.toml </dev/null; echo "exit $?"
git log --reverse --format='%h %s%n%(trailers:only)' HEAD..botbattery/approval
.venv/bin/botbattery status
cat .botbattery/phases/approval/report.md
docker ps --all --filter label=botbattery.run=1 --format '{{.Names}}'
ls -A .botbattery/clones .botbattery/judges
git diff --stat HEAD botbattery/approval -- .shared .devcontainer .harness
printenv BOTBATTERY_WORKER_TOKEN | grep -rlFf - .botbattery  # names files that hold the token
git branch -r --contains botbattery/approval
```

- **Expected Output / Observable Criteria:** all five hold.
  1. The phase command ends with `exit 0`, and the report says that it was started once and never continued. Quota pauses are allowed.
  2. The log shows exactly three commits, in the order of the phase file, each with its task and run ID. The report shows, for each,
     passed checks and an approval by a reviewer in a run of its own, and for the phase that the exit checks passed on the last commit.
  3. The report shows a complete transcript and token count for every run, failed ones included, and gives the cost per accepted package with failed runs,
     repairs and reviews included.
  4. Everything in §4.1 is ticked. The container list, both folders, the diff, the search for the token and the list of
     remote branches are empty.
  5. The user has read the diff, tests included, merged it by hand, and judged from the report whether the cost is worth it (vision.md §7).

## 5. Risks and What Is Left Out

| Risk | Response |
| :--- | :--- |
| The SDK swap weakens code that two reviews hardened | First package, unchanged hostile-message tests, and the stop rule |
| Live usage and quota windows are adapter extensions, and a hostile worker could forge them | Versions stay pinned. Time and turn limits, and `/usage` read by the harness, do not depend on the worker |
| A real plan limit in mid-turn has not been seen | The adapter's source says error `-32003`, and the fake agent sends it. An unclear end saves the work and waits for the user (WP-3.3) |
| A misled worker leaks its token | Accepted by the user. The token is separate and can be revoked. Look again before a worker reads untrusted code |
| `accept_token_risk` in a committed file lets a repository accept the risk for its user, unlike DEC-2.8 | Fine for the user's own repositories. Do not run botbattery on a repository from someone else before this is looked at again |
| A package is too big for one run | Small briefs. The caps of 30 minutes and 60 turns stay |

| Left out | Why |
| :--- | :--- |
| Proxy and network limit (TB-19, Q-2) | User decision |
| Comparison with work by hand (Q-4) | User decision: it depends on the task, and judging it is above the harness |
| Shared dependency caches (TB-16) | The worker image holds what the checks need |
| Automatic adapter check (TB-20) | Versions stay pinned in M3; the `settings` trial covers the final adapter once |
| Retry with a stronger model | The gate does not need it; the task waits for the user |
| Parallel workers, phases read from Markdown, automatic merging | Not needed for the gate |
