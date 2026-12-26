# Phase 4 Execution Plan: Flight Recorder

Status: **done**, 26 December 2026: all packages are built and the five conditions of §4.2 are met; one item of §4.1 holds only in part, which the user accepted. Results, choices and
costs are in [phase4-decisions.md](phase4-decisions.md). Approved by the user on 26 December 2026. The user chose the goal, step 0, the lead models and the cost gate (§6). All costs are API list prices.

## 1. Executive Summary & Deliverables Mapping

- **Primary Objective:** "explain runs and compare models, using the transcripts saved since M2" ([backlog](strategic-planning-backlog.md)), narrowed to
  the questions that phase 3 raised: what did a package cost, by role; what filled the context; where was the cache lost; would a cheaper model have done?
- **Target Gate / Milestone:** the five conditions in §4.2. Built packages cost at most $5.20 each on average, and the phase at most $25.

### Deliverable Traceability Matrix

| Core Deliverable | Responsible Work Package(s) | Architecture / Technical References |
| :--- | :--- | :--- |
| Phase 4 is built for less than phase 3 | WP-4.0, proven on WP-4.1 | DR-3 in [architecture.md](architecture.md), TB-11 |
| Usage of harness runs and Claude Code sessions in one record | WP-4.1 | §5.1, D-6, INV-8, INV-12, TB-2 |
| Explain runs: cost, context, cache loss | WP-4.2 | vision.md §2 and §7 |
| Compare models | WP-4.3, used in WP-4.4 | D-4, vision.md §5.2 and §6 |
| Gate from real questions; open questions of the backlog answered | WP-4.4 | D-6, TB-17, TB-18 |

### Expected cost

Based on what phase 3 measured, not on the size we hope for.

| Part | Expected | Basis |
| :--- | ---: | :--- |
| WP-4.0 | $1.10, cap $1.50 | Implementer $0.30, reviewer $0.25, the lead session's share $0.55 |
| Briefs for WP-4.1 to 4.3, one Opus session | $5.40 | WP-3.6: orchestrator $3.55 and attack $0.75 for three small briefs, plus 25% for larger ones |
| Start `flight-1`, prove the saving, correct the briefs of `flight-2` | $0.70 | The same Opus session, while its cache is warm: about ten requests with 200,000 tokens of context. $1.60 more if it waits over an hour |
| WP-4.1, 4.2 and 4.3, run by botbattery | $3.30 each | WP-3.1 to 3.4: implementer $2.00 and reviews $0.64 on average, plus 25% for runs that fail. Range $2.10 to $5.60 |
| WP-4.4, and starting `flight-2` | $3.90 | Orchestrator of WP-3.5, $3.35, at half the price on Sonnet; three re-runs $2.00; start and check $0.20 |
| **Phase with step 0** | **$21.00** | |
| **Phase without step 0** | **$23.20** | Three packages at $6.50, the mean of WP-3.1 to 3.4, and WP-4.4 at $3.70. With Opus leading WP-4.4 too, as in phase 3: $24.85 |

**The gate of $5.20 per built package is tight.** The estimate is $5.33: $3.30 for the runs and a third of the $6.10 for briefs and corrections. It is $4.67 if no run
fails, and $5.55 if one of the three packages has to be built twice. Planning is not included. It cost $5.50 for phase 3.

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

    WP0["WP-4.0: Cheaper building"]:::tertiary --> BRIEFS["Briefs: one Opus session"]:::tertiary
    BRIEFS --> WP1["WP-4.1: Usage ledger<br/>phase flight-1"]:::secondary
    WP1 --> PROOF["Proof of the saving:<br/>go on, or stop"]:::primary
    PROOF --> WP2["WP-4.2: Explain<br/>phase flight-2"]:::secondary
    WP2 --> WP3["WP-4.3: Re-run and compare<br/>phase flight-2"]:::secondary
    WP3 --> WP4["WP-4.4: Trials and record"]:::secondary
    WP4 --> GATE["Phase 4 exit gate"]:::primary
```

Two sessions lead the phase. An Opus session does WP-4.0, writes the three briefs, has them attacked, starts `flight-1`, checks the proof and corrects the briefs of
`flight-2`. A Sonnet session starts `flight-2` and does WP-4.4. The user merges each of the two phases with `botbattery approve`.

---

## 3. Work Package Specifications

### WP-4.0: Cheaper Building

- **Goal & Scope:** make botbattery able to run packages of the size of phase 3. Out of scope: everything in §5.2.
- **Governing Directives & References:** INV-3; `contracts/coding.toml`; the user's decision of 26 December 2026 on 60 minutes and 10 million tokens.
- **Inputs & Preconditions:** this plan merged into `main` by the user; a branch `m4-run` from it; the quota guard says go.
- **Target Artifacts & Changes:**
  - Files / Modules: `src/botbattery/contract.py`, `tests/test_harness_contract.py`, `.harness/contracts/coding.toml`, `scripts/suite.py`, `docs/instructions/task-brief.md`
  - Contracts / APIs / Interfaces: `Minutes` allows 60 in place of 30. `Turns` stays at 60: no implementer of phase 3 needed more than 26 requests.
- **Implementation Tasks:**
  1. An implementer raises the maximum in `contract.py`, with tests that 60 is accepted and 61 refused, and does task 3. A reviewer checks both. This is the only change
     to the harness: 30 minutes is fixed in its code, not only in the contract.
  2. Set `minutes = 60` and `tokens = 10000000` in `coding.toml`. Implementers of phase 3 took 19 to 35 minutes, or 10 to 19 without the long waits for their reviews, which the
     harness does not count. Up to three checks of four minutes do count. They used up to 4.8 million tokens. So the present limits could stop a package that is going well.
  3. Copy the last `suite.py` from the scratch folder of an earlier session to `scripts/suite.py`. It runs the tests in
     parallel and compares their number with those found. It must exit with 1 if a test fails or is missing; now it only prints that.
  4. Write `docs/instructions/task-brief.md`, at most 3,000 characters, with the rules of §5.3.
- **Verification & Proof Criteria:**
  - `.venv/bin/python scripts/suite.py` exits with 0 and prints `bad 0`; with one test broken on purpose it exits with 1.
  - `.venv/bin/python -m unittest tests.test_harness_contract` passes; the test of 60 fails if the maximum is set back to 30.
  - `python -m tools.usage_report --since <start> --until <end>` shows at most $1.50. At $1.50, drop what is
    left of tasks 3 and 4 and go on; §4.1 then uses `unittest discover`.

---

### Briefs for WP-4.1 to 4.3

Not a package of its own; its cost is shared equally by the three packages. The Opus session reads the code once, through `codegraph explore` and not as whole
files, and writes:

- `.harness/tasks/usage-ledger.toml`, `usage-explain.toml` and `model-rerun.toml`, by the rules of §5.3
- `.harness/phases/flight-1.toml` with the first task and `flight-2.toml` with the other two. The exit checks are those of `approval.toml` with `FEWEST_TESTS = 800`, plus one
  check per phase that uses the new commands as a user would

One fresh reviewer attacks all three briefs against the code, and the session repairs them once. There is no rehearsal: rehearsing a large package means building it twice.
WP-4.1 is the rehearsal, and `flight-2` starts only after the same Opus session has corrected its briefs from what WP-4.1 showed.

---

### WP-4.1: Usage Ledger

- **Goal & Scope:** one record of token use for harness runs, Claude Code sessions and their subagents. It holds figures and names only, never message content or the text of
  a command: a transcript of phase 3 once held a printed environment. Out of scope: any analysis or new report.
- **Governing Directives & References:** INV-8, INV-11, INV-12, D-6, TB-2, TB-8; architecture.md §5.1
- **Inputs & Preconditions:** WP-4.0 done. Claude Code deletes its logs after 30 days by default, so the sessions of phase 3 must be imported before 23 January 2027.
- **Target Artifacts & Changes:**
  - Files / Modules: `src/botbattery/ledger.py` (new), `store.py`, `cli.py`, `tests/test_harness_ledger.py`, `tests/test_harness_store.py`, `README.md`
  - Contracts / APIs / Interfaces: `botbattery import <session> --package <name>... [--since T] [--until T]` and `botbattery import --runs`; schema version 5 with
    - `sources`: ID, kind (`session`, `subagent`, `run`), role, parent
    - `shares`: source, period, and the packages that share its cost in that period, in equal parts
    - `requests`: source, number, time, model, the five token counts of `tools.usage_report.Request`, cost
    - `outputs`: source, number of the request that first reads it, tool, characters, and the path if it is one that `git ls-files` lists
- **Implementation Tasks:**
  1. Migrate the database from version 4 to 5 as before: with a backup, in one transaction, and with every old value kept.
  2. Import a session and its subagents with the parser and the prices of `tools.usage_report`. The same session can be imported for several
     periods, so that WP-4.0 and the briefs are told apart. The same period again replaces the first; periods that overlap are refused.
  3. `--runs` imports every run that has ended, failed ones too, with its task's ID as the package. It reads `transcript.jsonl`, which the harness writes, and never from the worker's own log. Compare with the `usage` table and say if they differ.
  4. Treat every log as hostile: bound its size, depth and number of lines, and count unreadable lines in place of failing.
- **Verification & Proof Criteria:**
  - Tests: a migration of a version 4 database; import twice; two periods that touch and two that overlap; a cut last line; an unknown model has no cost and is named; a made-up secret in a command, an
    output and a path is in no table.
  - The six sessions of phase 3 import with $39.93 in total, within 2% (the figures in §4.2).
  - **Proof of step 0**, by §5.1.

---

### WP-4.2: Explain

- **Goal & Scope:** `botbattery explain <package>...` answers three questions from the ledger: cost, context and cache. Out of scope: thresholds, advice, charts, notebooks.
- **Governing Directives & References:** vision.md §7; the hand-made figures in §5.2, which the command must replace.
- **Inputs & Preconditions:** the tables of WP-4.1; `flight-1` merged with `botbattery approve`.
- **Target Artifacts & Changes:**
  - Files / Modules: `src/botbattery/explain.py` (new), `cli.py`, `tests/test_harness_explain.py`, `README.md`
  - Contracts / APIs / Interfaces: `botbattery explain [<package>...] [--since T] [--json]`; without packages it takes all; opens the database read-only
- **Implementation Tasks:**
  1. Cost: by package and role (lead, coder, reviewer, other), split into cache writes, cache reads, input and output. Failed runs are included and
     marked, and requests that no package has are shown on a line of their own, so that the total of a period leaves nothing out.
  2. Context: tokens at the first request, the largest request, characters by tool, the ten files with the most characters, and how often each was read again.
  3. Cache: waits longer than the cache's lifetime with the tokens written again, and what the same requests would have cost with the other lifetime.
- **Verification & Proof Criteria:**
  - Tests on a small, made-up ledger with sums worked out by hand, among them a shared source, a source without a price, a wait just under and just over five minutes, and no data.
  - For the six lead sessions of phase 3 the cost of the cache writes under five-minute caching is within 5% of the $20.80 in §5.2, or the record explains why the figure by hand was wrong.

---

### WP-4.3: Re-run and Compare

- **Goal & Scope:** run a recorded task again with another coder model, and set the results side by side. Out of scope: choosing a winner, retrying failed tasks with a stronger
  model, running several at once.
- **Governing Directives & References:** D-4, INV-1 to INV-3, INV-10; vision.md §5.2 and §6
- **Inputs & Preconditions:** WP-4.2 accepted in the same phase.
- **Target Artifacts & Changes:**
  - Files / Modules: `src/botbattery/compare.py` (new), `store.py`, `engine.py`, `cli.py`, `tests/test_harness_compare.py`, `tests/test_harness_engine.py`, `README.md`
  - Contracts / APIs / Interfaces: `botbattery rerun <task> --coder <model>`; `botbattery compare <task> <task>... [--json]`; schema version 6: `tasks.rerun_of`, `tasks.coder_model`
- **Implementation Tasks:**
  1. `rerun` makes a new task `<task>-rerun-<n>` with the recorded base commit, prompt, contract and limits, on its own branch. The reviewer's model stays that of the project.
  2. The engine takes the coder's model from the task if it has one, also after a kill and a recovery.
  3. `compare` shows outcome, repairs, findings by severity, requests, minutes, tokens and cost, failed runs included. It names every recorded input that differs, and
     says which inputs are not recorded, such as the version of the image.
- **Verification & Proof Criteria:**
  - Tests: the model of the re-run survives a kill; a missing base commit and an unknown task are clear errors; the first task and its branch are unchanged; `compare` names a different base.
  - `botbattery show` and `approve` refuse a re-run, as it belongs to no phase.

---

### WP-4.4: Trials and Record

- **Goal & Scope:** use the commands on the real questions and close the phase. Led by the Sonnet session. Out of scope: new code, except repairs that a trial shows to be needed.
- **Governing Directives & References:** vision.md §5.2, D-6, TB-17, TB-18
- **Inputs & Preconditions:** `flight-2` merged by the user with `botbattery approve`.
- **Target Artifacts & Changes:**
  - Files / Modules: `docs/vision/phase4-decisions.md` (at most 8,000 characters; that of phase 3 has 34,910), `architecture.md`, both backlogs
- **Implementation Tasks:**
  1. Import all runs and all sessions of phases 3 and 4, and explain them.
  2. Run `approval-merge`, `approval-refusals` and `usage-ledger` again with `claude-haiku-5-5` as coder and Sonnet as reviewer, and compare. Read the diffs of accepted re-runs for faults
     that the reviewer missed. Nothing of a re-run is merged.
  3. Recommend the coder's model for phase 5. Three re-runs are an indication, not a proof, and the record says so.
  4. Settle D-6: SQLite stays, unless a query of this phase was too slow or could not be written.
- **Verification & Proof Criteria:** §4.2.

---

## 4. Phase Verification & Exit Gate

### 4.1 Verification Checklist

- [ ] `BOTBATTERY_DOCKER_TESTS=1 .venv/bin/python scripts/suite.py`: exit code 0, none skipped, and at least the 872 tests of phase 3.
- [ ] Every built package has passed checks and an approval by a reviewer in a run of its own.
- [ ] `npx markdownlint-cli2` is clean on the changed documents.
- [ ] `.shared/` and `.devcontainer/` are unchanged, no remote branch holds the work, and the worker's token is in no file below `.botbattery`.

### 4.2 Gate / Milestone Demonstration

```bash
.venv/bin/botbattery explain WP-3.1 WP-3.2 WP-3.3 WP-3.4 WP-3.5 WP-3.6
.venv/bin/botbattery explain --since <start of WP-4.0>  # everything in phase 4, with re-runs and retries
.venv/bin/botbattery compare approval-merge approval-merge-rerun-1
.venv/bin/botbattery compare approval-refusals approval-refusals-rerun-1
.venv/bin/botbattery compare usage-ledger usage-ledger-rerun-1
```

- **Expected Output / Observable Criteria:** all five hold.
  1. **Right figures.** The cost of the six sessions of phase 3 is within 2% of what `tools.usage_report` gave on 26 December 2026: $7.30, $5.92, $7.14, $7.31, $5.20 and $7.07, $39.93 together.
     They are a little higher than in the phase 3 record, where the cost was taken just before each commit.
  2. **Cost of a package.** WP-4.1 to 4.3 cost at most $5.20 each on average: briefs, their attack and corrections, failed runs, repairs, reviews and
     tasks repeated under a new ID included.
  3. **Cost of the phase.** At most $25 for the whole period, step 0 and re-runs included, planning not. No request is without a package.
  4. **Questions answered.** For phase 4 the record names, from the commands alone, the dearest role, the three files that filled the most context, and what lost caches cost.
  5. **Models compared.** Three re-runs ended with a verdict of the harness, and the record recommends a coder's model.

If only 2 or 3 fails, the software is finished, and the record says that the way of building it did not pay. The user then decides how phase 5 is built.

---

## 5. How the Phase Gets Cheaper

### 5.1 Step 0: the sum, the proof and the way back

| | Amount |
| :--- | ---: |
| Three packages led by an Opus session, 3 × $6.50 | $19.50 |
| Run by botbattery: briefs $5.40, corrections $0.70, runs 3 × $3.30, starting `flight-2` $0.20 | $16.20 |
| Saved | $3.30 |
| Cost of WP-4.0 | $1.10 |
| **Net saving** | **$2.20** |

At its cap of $1.50 step 0 still saves $1.80. The margin is small because this phase has only three packages to share the briefs; the limits and the template stay
for later phases. Sonnet as the lead of WP-4.4 saves another $1.65, but that needs no step 0 and is not counted here.

**Proof on WP-4.1.** Its cost is a third of the $5.40 for briefs plus all its runs, from `usage_report` and the report of `flight-1`, against $6.50 in phase 3:

| Result | What happens |
| :--- | :--- |
| Up to $5.20 | The saving is there. Go on |
| $5.20 to $6.50 | Go on. The record names the cause, and the briefs of `flight-2` are corrected for it |
| Over $6.50, or two failed runs | Stop and ask the user. Recommendation then: finish WP-4.2 with a Sonnet orchestrator session, and leave WP-4.3 for later |

### 5.2 The ideas, judged

| Idea | Decision | Saving in phase 4 | Own cost | Risk to quality | Measured by |
| :--- | :--- | ---: | ---: | :--- | :--- |
| 1. botbattery runs the packages | Keep | $3.30 | $1.10 | A fault in a brief reaches coder, tests and reviewer alike. So: attack on the briefs, a stop after WP-4.1 | Cost per package, §5.1 |
| 2. Sonnet leads | Keep for WP-4.4 only | $1.65 | none | Low there. Briefs stay with Opus: every fault of WP-3.6 was in what a brief left out | Cost of the session by role |
| 3. Less reading | Keep as rules, build nothing | about $0.50 | none | Something is missed; the reviewer still reads the whole diff | Characters read per session, against 370,000 to 700,000 |
| 4. Lean session | Keep | $0.35 | none | None seen | Tokens at the first request: 24,000, not 41,000 |
| 5. Five-minute caching | **Drop** | **−$9** | | | Computed from the logs of phase 3 |
| 6. Scripts | Keep `suite.py` only | cents, and time | cents | None | |
| 7. Faster contract check | Drop; a higher limit instead | none | $1 to $3 | | |

- **Idea 5 would have cost more.** Orchestrators waited over five minutes about twice each, with 200,000 to 300,000 tokens of context, all of which would have been written again. Their cache
  writes would have cost $20.80 in place of $12.50, and those of the implementers $5.20 in place of $4.30. Reviewers, who never wait, already use five minutes.
- **Idea 3.** `src/` made up about half of all the characters read, and `git diff` a sixth. A signature index would have 55,000 characters in place of 366,000, but `codegraph explore`
  gives the same already, and only two sessions are left that would use it. The savings of ideas 3 and 4 are in no sum above.
- **Idea 4** needs no work: `claude --setting-sources project --strict-mcp-config`, as in `scripts/unattended-run.sh`. Sessions started that way began with 24,000 tokens.
- **Idea 7** costs time and no money: workers cache for an hour, so four minutes lose nothing.
- **Not on the list: Haiku as coder.** Its tokens cost a twentieth of Sonnet's, or a quarter above 100,000 tokens of context. Workers are now more than half of the cost, so this is the largest
  saving left. Using it untested in phase 4 would gain about nothing on average, as a failed run also costs its reviews. WP-4.4 measures it instead.

### 5.3 What a brief for a larger package must have

1. One result, at most three source files besides the wiring in `cli.py`, and a list of what the next package builds and this one must not.
2. Signatures, table definitions and messages word for word, wherever a later package or a test depends on them.
3. The existing functions to use, by name, with what they do not do. Each fact is checked against the code by the writer.
4. Failure cases as a list: bad input, a kill between two steps, hostile content, nothing to do. One named test for each.
5. The test command with `env -i`, only for the modules that change. The harness runs the whole suite.
6. A budget: about 40 requests and 35 minutes, and at most 16,000 characters for the brief itself. If it needs more, the package is too large.

## 6. Decisions, Risks and What Is Left Out

Decided by the user on 26 December 2026: cost first, then models; step 0 with a cap of $1.50; Opus for the briefs and Sonnet for the rest; the gate of $5.20 and $25.

| Risk | Response |
| :--- | :--- |
| Estimates are too low again, as all were in phase 3 | They are phase 3's own averages plus 25%; the stop after WP-4.1 |
| A larger package fails in the harness | At most one retry. Two failed runs mean stop and ask |
| The briefs of `flight-2` do not fit what WP-4.1 built | Two phases in place of one; the briefs are corrected in between |
| Logs of phase 3 are deleted first | Import by 23 January 2027 |

| Left out | Why |
| :--- | :--- |
| Notebooks (TB-18), Postgres and pgvector | Nobody has asked for one, and there are nine runs in SQLite |
| Limits for thrashing and cache loss (TB-17) | Nine runs are too few. WP-4.2 collects the figures for them |
| Antigravity adapter | Waits for the user's permission to use Gemini |
| Choosing a model by itself, retrying with a stronger one | First see what WP-4.4 shows |
