# Phase 2 Execution Plan: Walking Skeleton

Status: carried out, see [run-report.md](run-report.md). Written by the orchestrator on 24 December 2026 from the approved
[phase2-scope.md](phase2-scope.md), whose limits apply to every package. Spike 5 failed, so no real worker is run and gate 1 stays open for the user
([phase1-decisions.md](phase1-decisions.md)).

## 1. Executive Summary & Deliverables Mapping

- **Primary Objective:** one task, one agent and one workspace, ending in a checked receipt, a commit and a saved transcript.
- **Target Gate / Milestone:** gates 2 and 3 of the scope, shown with a fake worker; gate 1 prepared for the user.

### Deliverable Traceability Matrix

| Core Deliverable (from Strategic Backlog) | Responsible Work Package(s) | Architecture / Technical References |
| :--- | :--- | :--- |
| State, transcript and token record for every run | WP-2.1 | §5.1, TB-8, INV-8, DR-4 |
| Workspace, contract from the base commit, tree hash, commit with a run ID | WP-2.2 | D-2, D-7, TB-3, TB-9, INV-1, INV-3, INV-9, INV-10, INV-12 |
| Receipt and harness-run checks | WP-2.3 | TB-5, TB-12, INV-1, INV-2, INV-7 |
| Claude adapter in the form M1 proved | WP-2.4 | D-3, D-8, D-9, TB-4, TB-6, INV-4, INV-5, INV-6 |
| `botbattery run`, `status`, `cancel`; recovery; limits; one repair | WP-2.5 | §5.2, D-10, TB-10, TB-11 |
| Gates 2 and 3 shown, gate 1 prepared | WP-2.6 | phase2-scope.md §1 |

### Rules for every package

- Code goes in `src/tools/harness/`, imported as `tools.harness`. Nothing imports from `spikes/`; code is rewritten from it.
- New runtime dependencies: `agent-client-protocol==1.1.0` and Pydantic, nothing else. `submit` is answered over ACP, so the
  `mcp` package is not needed.
- Unit tests need no Docker, model or network. Everything that needs Docker is in the demonstration script of WP-2.6 and in
  tests that are skipped unless `BOTBATTERY_DOCKER_TESTS=1`.
- Containers and images carry the label `botbattery.run=1`.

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

    WP1["WP-2.1: Store and recorder"]:::secondary --> WP5["WP-2.5: Engine and command"]:::secondary
    WP2["WP-2.2: Workspace and contract"]:::secondary --> WP3["WP-2.3: Gate and checks"]:::secondary
    WP3 --> WP5
    WP4["WP-2.4: Worker adapter"]:::secondary --> WP5
    WP5 --> WP6["WP-2.6: Gate demonstration"]:::secondary
    WP6 --> GATE["Phase 2 gate"]:::primary
```

Packages 2.1, 2.2 and 2.4 do not depend on each other, so one can fail without stopping the next.

---

## 3. Work Package Specifications

### WP-2.1: Store and recorder

- **Goal & Scope:** the SQLite state and the JSONL transcript. Out of scope: deciding what happens next.
- **Governing Directives & References:** architecture.md §5.1, §5.2, INV-8, DR-4, TB-8
- **Inputs & Preconditions:** none.
- **Target Artifacts & Changes:**
  - Files / Modules: `src/tools/harness/__init__.py`, `store.py`, `recorder.py`, `tests/test_harness_store.py`
  - Contracts / APIs / Interfaces: `Store` with tables `tasks`, `runs`, `receipts`, `events`, `usage` and a schema version;
    `transition(task, from, to, reason)` that fails if the state is not `from`; a single-harness lock that the kernel drops when
    the process dies; `Recorder` with one flushed JSONL file per run
- **Implementation Tasks:**
  1. Create the schema, with allowed states and transitions checked in one place and one transaction per transition.
  2. Add the lock, a cancel request that another process can write, and read-only access for `status`.
  3. Add the recorder. It removes a given secret from every line, and a failed write raises.
- **Verification & Proof Criteria:**
  - Tests: every allowed and refused transition; an unwritable database stops new work; a second harness is refused and a
    killed one leaves no lock; a cut last line is reported and not read as valid; a newer schema version is refused.

---

### WP-2.2: Workspace, task and contract

- **Goal & Scope:** clone, judge, tree hash, salvage, commit, and the task and contract files. Out of scope: running checks.
- **Governing Directives & References:** D-2, D-7, INV-1, INV-3, INV-9 to INV-12, TB-3, TB-9, spike 3 and 5 results
- **Inputs & Preconditions:** `spikes/tree_hash.py` and `keep_logs` in `spikes/spike5_isolation.py` as models.
- **Target Artifacts & Changes:**
  - Files / Modules: `src/tools/harness/workspace.py`, `contract.py`, `hostile.py`, `pyproject.toml` (Pydantic), and one test file for each
  - Contracts / APIs / Interfaces: `Workspace.prepare / tree / changed_files / export / commit / salvage / remove`; `load_task(path)`;
    `load_contract(judge, base, name)`; strict Pydantic models that refuse unknown keys
- **Implementation Tasks:**
  1. Judge and clone from the base commit. The judge's `info/attributes` switches off every conversion, export and filter rule.
     Refuse a base commit that holds `.claude/` settings or `.mcp.json` (D-8).
  2. Tree hash, changed paths and protected paths, all through the judge; `export(tree)` gives the exact files as a tar stream.
  3. Commit from recorded fields (tree, parent, message with run trailers, fixed time), so a repeat gives the same commit ID. Bring
     it to the user's repository as `refs/heads/botbattery/<task>` with a compare-and-swap, and touch no other ref, config or index.
  4. Salvage to `refs/harness/rejected/<run>`, copy logs out by the rules of INV-12 with limits on depth, count and size, and only then remove the clone.
- **Verification & Proof Criteria:**
  - Tests: all spike 3 attacks; a line-ending or `$Id$` change is seen; a contract edited in the workspace has no effect and is
    reported as a protected path; a misspelt key is an error; committing twice gives one commit; the user's repository is the same
    before and after except for the one new ref; removal is refused before salvage.

---

### WP-2.3: Gate, submit and checks

- **Goal & Scope:** decide whether work is good. Out of scope: starting workers, the state machine.
- **Governing Directives & References:** INV-1, INV-2, INV-7, D-8, TB-5, TB-12, architecture.md §5.1 on timed-out checks
- **Inputs & Preconditions:** WP-2.2.
- **Target Artifacts & Changes:**
  - Files / Modules: `src/tools/harness/gate.py`, `checks.py`, `permissions.py`, and one test file for each
  - Contracts / APIs / Interfaces: `submit(arguments) -> receipt or violations`; `verify(receipt) -> verdict`; `CheckRunner` with
    one container implementation; `decide(tool, input) -> bool`; `worker_rules()` with the settings of D-8
- **Implementation Tasks:**
  1. Validate a submission: outcome `done` needs a change and a matching file list; `blocked` needs a reason and may have no change.
  2. Run each check in a new container with no mount, no network and no token, the tree sent in as a tar stream. The result is the
     exit code, a short summary and the full output in a file. A timeout is a timeout, not a failure, and is run once more.
  3. Permission rules: file tools inside `/work` except configuration; `Bash` only when the worker is in a container; all else denied.
- **Verification & Proof Criteria:**
  - Tests: empty change, stale tree, protected path, false claim of a passing check, a check that times out once and twice, a check
    that prints without end, unknown tool, and every attack of spike 2 on `decide`. The container arguments are asserted exactly.

---

### WP-2.4: Worker adapter

- **Goal & Scope:** start a worker, talk to it, and stop it. Out of scope: running a real Claude worker.
- **Governing Directives & References:** D-3, D-5, D-8, D-9, D-11, INV-4 to INV-6, INV-12, TB-4, TB-6, spikes 1, 2 and 5
- **Inputs & Preconditions:** `spikes/acp_client.py` and the arguments in `spike-5-isolation.md` as models.
- **Target Artifacts & Changes:**
  - Files / Modules: `src/tools/harness/worker.py`, `acp_worker.py`, `containers.py`, `docker/worker.Dockerfile`, `pyproject.toml` (ACP SDK),
    `tests/fake_acp_agent.py`, and one test file for each module
  - Contracts / APIs / Interfaces: `Worker.start(spec, handlers) -> WorkerSession` with `prompt`, `cancel`, `close`; handlers for
    permission, `submit` and logging; `ClaudeContainerWorker`, which refuses to start unless the user's configuration accepts Q-5
- **Implementation Tasks:**
  1. ACP client with a raw log, bounded messages, denial by default, and `submit` over ACP.
  2. Container start with exact arguments and a label per run; stop by name and clean up by run label; image with Python 3.14, Node, Git,
     the pinned adapter and Claude Code.
  3. Turn, time and token limits that cancel, then close, then stop the container.
- **Verification & Proof Criteria:**
  - Tests against the fake agent over real pipes: a full turn, submit, denial, cancel, hang, death in mid-turn, junk and huge messages,
    and each limit. The start of a real worker is refused without the user's setting.

---

### WP-2.5: Engine and command

- **Goal & Scope:** the state machine, recovery, limits, one repair, and the command. Out of scope: quota parking, reviewer, approvals.
- **Governing Directives & References:** architecture.md §5.1, §5.2, §8, D-10, INV-8, INV-9, TB-10, TB-11
- **Inputs & Preconditions:** WP-2.1 to WP-2.4.
- **Target Artifacts & Changes:**
  - Files / Modules: `src/tools/harness/engine.py`, `cli.py`, `config.py`, `pyproject.toml` (command `botbattery`), and tests
  - Contracts / APIs / Interfaces: `botbattery run <task file>`, `botbattery status`, `botbattery cancel <task>`
- **Implementation Tasks:**
  1. Drive one task through its states. Write each state before the step it describes.
  2. Recover at start-up by the table in §5.2, then carry on with the task.
  3. One repair prompt per run in the same session, for a missing or stale receipt or a failing check, then `rejected`. After three
     interrupted runs the task goes to `waiting_human`.
  4. Run limits from the contract, never above 30 minutes and 60 turns; cancel from another process.
- **Verification & Proof Criteria:**
  - Tests with a scripted worker for every path to `accepted`, `rejected`, `cancelled` and `waiting_human`; an unwritable database;
    a snapshot of the user's repository before and after.

---

### WP-2.6: Gate demonstration

- **Goal & Scope:** show gates 2 and 3, and prepare gate 1. Out of scope: running a real worker.
- **Governing Directives & References:** phase2-scope.md §1, D-11
- **Inputs & Preconditions:** WP-2.5.
- **Target Artifacts & Changes:**
  - Files / Modules: `tests/test_harness_gates.py`, `scripts/m2_demo.py`, `.harness/contracts/coding.toml`, `.harness/tasks/version-option.toml`, `README.md`
  - Contracts / APIs / Interfaces: None
- **Implementation Tasks:**
  1. Kill the harness process with SIGKILL in each of `preparing`, `working`, `checking` and `committing`, start it again, and check the outcome.
  2. Show the four refusals of gate 3.
  3. Run the same path once with Docker: the fake agent in the worker container and the checks in the check container, on a scratch clone.
  4. Write the task for gate 1 (a `--version` option) and the exact steps for the user.
- **Verification & Proof Criteria:**
  - The commands in section 4.2.

---

## 4. Phase Verification & Exit Gate

### 4.1 Verification Checklist

- [x] All work package tests and automated checks passing.
- [x] Gate 2: four kills recovered, with one commit each and no lost transcript.
- [x] Gate 3: four kinds of bad work refused.
- [x] Gate 1: left open for the user, with the task file and steps ready.
- [x] No container labelled `botbattery.run` or `botbattery.spike` left, and no clone left behind.

### 4.2 Gate / Milestone Demonstration

```bash
.venv/bin/python -m unittest discover -s tests
.venv/bin/python -m unittest -v tests.test_harness_gates
.venv/bin/python scripts/m2_demo.py
docker ps --all --filter label=botbattery.run=1 --format '{{.Names}}'
```

- **Expected Output / Observable Criteria:** the tests pass; each kill and each refusal is named with its outcome; the demonstration ends
  with an accepted task on a scratch clone; and the container list is empty.
