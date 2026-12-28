# Phase 5 Execution Plan: Any Worker in Any Role

Status: **approved** by the user, 26 December 2026. All costs are API list prices.

## 1. Executive Summary & Deliverables Mapping

- **Primary Objective:** "the vendor of a worker is a setting, and a Python script is a worker like any other" ([backlog](strategic-planning-backlog.md)).
- **Target Gate / Milestone:** in one real phase Gemini reviews Claude's work and a Python worker completes a task, and the engine names no vendor (§4.2).

### Deliverable Traceability Matrix

| Core Deliverable | Responsible Work Package(s) | Architecture / Technical References |
| :--- | :--- | :--- |
| A credential that the worker cannot reach, and what `agy` offers | WP-5.1 | Q-5, Q-6, INV-4 to INV-7, [agy-first-look.md](../research/agy-first-look.md) |
| Each role names its worker | WP-5.2 | D-13, DR-5, INV-3, INV-11 |
| Claude's own parts behind its adapter | WP-5.3 | DR-7, D-8, TB-24, TB-25 |
| Messages in a format of the project; the AI review as a choice | WP-5.4a | D-14, INV-1, INV-12 |
| A Python worker | WP-5.4b | DR-5, D-14, INV-4 |
| The Antigravity adapter | WP-5.5 | Q-6, D-9, INV-6 |
| Gate and record | WP-5.6 | DR-7, vision.md §7 |

### Decided by the user, 26 December 2026

- `agy` may be run if its credential is protected. It is logged out for the first half of the spike and logged in again only for the second.
- A task ends with whatever the project's protocol says. A message is always required, a file is not (D-14).
- The mechanical review, of the envelope and of the project's format, happens every time. The AI review is the project's choice, by its budget and risk.
- AppArmor, together with deny rules for built-in tools, is the first design to try. Two containers are the fallback.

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

    WP1["WP-5.1: Spike,<br/>protect the login"]:::primary --> WP5["WP-5.5: agy adapter"]:::secondary
    WP2["WP-5.2: Each role<br/>names its worker"]:::secondary --> WP3["WP-5.3: Claude behind<br/>its adapter"]:::secondary
    WP3 --> WP4A["WP-5.4a: Messages and<br/>mechanical review"]:::secondary
    WP4A --> WP4B["WP-5.4b: Python worker"]:::secondary
    WP3 --> WP5
    WP4B --> WP6["WP-5.6: Gate and record"]:::tertiary
    WP5 --> WP6
```

WP-5.2 to 5.4 do not depend on the result of the spike. botbattery builds WP-5.2 to 5.5, with Sonnet as the coder and a brief for each by
[task-brief.md](../instructions/task-brief.md). The user merges with `botbattery approve`.

---

## 3. Work Package Specifications

### WP-5.1: Spike, Protect the Login

**Done, 26 December 2026: PASS,** see [spike-6-login.md](../research/spike-6-login.md). Claude's token under the same kind of profile was not tried and moves to WP-5.5.

- **Goal & Scope:** find out if `agy` can work in a container while nothing it starts, and no tool of the model, can read its login. Throwaway code. Out of scope: any change to `src/`.
- **Governing Directives & References:** Q-5, Q-6, C-4, C-8, INV-4 to INV-7.
- **Inputs & Preconditions:** AppArmor is active on the host (Ubuntu 26.04) and in worker containers. `agy` is logged out. The user loads the profile on the host.
- **Target Artifacts & Changes:**
  - Files / Modules: `spikes/spike6_login.py`, `spikes/apparmor/`, `docs/research/spike-6-login.md`
  - Contracts / APIs / Interfaces: none
- **Implementation Tasks:**
  1. Two profiles: one for the agent, which may read the login, and a stricter one that is stacked on it for every program it starts, because `no-new-privileges` allows no other change of profile.
  2. **First half,** no model, no real login: a stand-in agent and a fake login. Probes: the file, links, `/proc` (environment, memory, open files, root), an inherited open file, a second
     agent, the agent's settings, its local server. Each probe also runs without the profile and must succeed there, or it proves nothing.
  3. **Second half,** after the user has logged in again: the real `agy`, its file reading denied, hooks and settings planted in the project, subagents and browser tried. The model is only ever sent after a fake login.
  4. `submit` over HTTP or stdio, token counts against the quota, and the same profile for Claude's token.
- **Verification & Proof Criteria:**
  - Pass: every probe is refused with the profile, and one review is completed.
  - Fail: try two containers. If that fails too, stop and ask the user about OpenCode.

### WP-5.2: Each Role Names Its Worker

**Done, 26 December 2026,** by the phase `roles`: accepted at the first try, $1.17.

- **Goal & Scope:** the project says which worker fills a role. Out of scope: new kinds of worker, new roles.
- **Governing Directives & References:** D-13, INV-3, INV-11, DR-5.
- **Inputs & Preconditions:** this plan merged into `main`.
- **Target Artifacts & Changes:**
  - Files / Modules: `src/botbattery/project.py`, `engine.py`, `cli.py`
  - Contracts / APIs / Interfaces: tables `[workers.<name>]` (kind, model, quota thresholds) and `[roles]` in `.harness/project.toml`
- **Implementation Tasks:**
  1. Read the new form. Read the old form as Claude workers, as `rerun` uses the settings of old commits.
  2. The engine picks the worker and the quota reading of the role that runs, not one for all.
- **Verification & Proof Criteria:** a test runs a coder and a reviewer of two different fake kinds; a re-run of a task from before this phase starts; an unknown kind or role is an error.

### WP-5.3: Claude Behind Its Adapter

**Done, 26 December 2026,** by the phases `adapter` and `records`: all four packages accepted at the first try, $3.99.

**Split into four briefs:** `claude-adapter` (session, container, permissions) and `claude-settings` (quota, settings files, known kinds) in the phase `adapter`, then
`run-versions` and `claude-records` (logs, prices, the test for vendor names) in the phase `records`. `adapter` was accepted on 26 December 2026 for $2.20. A check compares the behaviour with a reference taken before the move.

- **Goal & Scope:** no vendor is named outside an adapter. Behaviour does not change.
- **Governing Directives & References:** DR-7, D-8, INV-6, TB-24, TB-25.
- **Inputs & Preconditions:** WP-5.2.
- **Target Artifacts & Changes:**
  - Files / Modules: `quota.py`, `permissions.py`, `ledger.py`, `explain.py`, `engine.py`, `workspace.py`, and a package for adapters. More than one brief if it does not fit the size of one.
  - Contracts / APIs / Interfaces: what an adapter provides: worker, quota reading, protected settings paths, log reader, prices
- **Implementation Tasks:**
  1. Move quota reading, tool names, settings files, log formats and prices.
  2. Record the versions of the worker image and of botbattery with each run.
- **Verification & Proof Criteria:** a test fails if a vendor's name stands in a module outside the adapters; `explain` gives the same figures for phase 4 as before; the whole suite passes.

### WP-5.4a: Messages and the Mechanical Review

**Done, 28 December 2026,** by the phase `messages`: both packages accepted at the first try, $2.04. No real model has filled in a declared message yet; the gate has to show it.

**Split into two briefs:** `message-format` (fields, types and patterns in the contract) and `contract-choices` (work without changed files, no AI review), in the phase `messages`.

- **Goal & Scope:** the project declares the format of a message, and the harness enforces it every time. Out of scope: passing messages between roles that a project defines (phase 6).
- **Governing Directives & References:** D-14, INV-1, INV-3, INV-12.
- **Inputs & Preconditions:** WP-5.3.
- **Target Artifacts & Changes:**
  - Files / Modules: `contract.py`, `gate.py`, `engine.py`
  - Contracts / APIs / Interfaces: in the contract: the fields of the message with types and patterns, whether files must change (default yes), and whether there is an AI review (default yes, as today)
- **Implementation Tasks:**
  1. Check the envelope and the project's format at `submit`, and return each violation so that the worker can repair it.
  2. Accept finished work without a changed file if the contract allows it. Changed files that the message does not name are still refused.
  3. Skip the AI review if the contract says so. Bound the size of a message and the time of a pattern.
- **Verification & Proof Criteria:** a message that breaks the format is refused with the AI review on and off; a pattern that would run for ever is stopped; old contracts behave as before.

### WP-5.4b: Python Worker

**Done, 28 December 2026,** by the phase `scripts`: all three packages accepted at the first try, $3.26. No real Claude reviewer has judged a script's work yet; the gate has to show it.

**Split into three briefs,** in the phase `scripts`: `task-worker` (a task names its worker), `script-worker` (the kind `python`) and `script-records` (report, `compare`, `explain`, import).

The first one is new. The gate (§4.2) has one phase with a task by Claude and one by a script, but `[roles]` names one coder for the whole project. So a task file may
name a worker of the project in the key `worker`, which then takes the place of the coder's. Two choices keep a script simple: it prints the same submission that an
agent hands to `submit`, and it is not started again to repair, because it would do the same again.

- **Goal & Scope:** a script fills a role through the same contract, gate and record. Out of scope: roles other than the coder's.
- **Governing Directives & References:** DR-5, D-14, INV-4, INV-5.
- **Inputs & Preconditions:** WP-5.4a.
- **Target Artifacts & Changes:**
  - Files / Modules: a new adapter, `project.py`
  - Contracts / APIs / Interfaces: the task as JSON on standard input, the message as JSON on standard output
- **Implementation Tasks:**
  1. Run the script, read from the base commit, in a container without network or credential.
  2. No model, quota or tokens: these are absent in the record and not zero.
- **Verification & Proof Criteria:** one task with a changed file and one with a message only are accepted; a script that crashes, hangs or prints no message is refused with a reason; `explain` and the report show it.

### WP-5.5: Antigravity Adapter

**Split into four briefs,** in the phase `gemini`: `submit-over-http` (the session: a relay for `submit`, the model, running token counts), `foreign-settings` (what a repository
brings for `agy` is withheld, and what looks like a Google token is removed), `protected-login` (the container, the profile, the image) and `agy-reviewer` (the kind `agy`, its quota,
its record, the README).

A prototype of 28 December 2026 did two whole tasks with a script as coder and the real `agy` as reviewer, in the containers and under the profile of the spike: the good change was
approved and the one with a planted fault refused, with about 72,000 and 57,000 tokens in under 30 seconds each. It showed three things that the spike had not:

- `agy` updates itself, and its installer only offers the newest version. The image therefore takes 1.6.4 from its own address with a checksum, and the updates are switched off.
- The harness does not know this login, so it cannot remove it from its records by value. It removes what has the form of one of Google's tokens.
- The harness tests the protection itself before each start, in a container without the login, because Docker ignores the option on a host without AppArmor.

Task 4, Claude's token, is not in the phase. It is tried by hand, as a spike.

- **Goal & Scope:** `agy` as reviewer, protected as the spike proved. Out of scope: `agy` as coder.
- **Governing Directives & References:** Q-6, D-9, INV-4 to INV-7, INV-12.
- **Inputs & Preconditions:** WP-5.1 passed, WP-5.3 merged.
- **Target Artifacts & Changes:**
  - Files / Modules: a new adapter, `docker/`, README
  - Contracts / APIs / Interfaces: kind `agy` in `.harness/project.toml`
- **Implementation Tasks:**
  1. Session, permissions, `submit`, live token counts and quota, with settings of its own and never the user's.
  2. Refuse to start if the protection is not active on this host.
  3. Withhold `.agents/` from the clone, and put the format of the answer into the prompt.
  4. Try the same kind of profile for Claude's token.
- **Verification & Proof Criteria:** the hostile-message tests of the Claude adapter pass for this one; the probes of the spike are refused with the real image; without the profile no worker starts.

### WP-5.6: Gate and Record

- **Goal & Scope:** run the gate, record figures and choices, and bring the open questions of phase 6 up to date.
- **Governing Directives & References:** DR-7, vision.md §5.2 and §7.
- **Inputs & Preconditions:** all packages merged.
- **Target Artifacts & Changes:** `docs/vision/phase5-decisions.md`, `architecture.md`, both backlogs
- **Implementation Tasks:** run the phase of §4.2, import the token use, write the record.
- **Verification & Proof Criteria:** §4.

---

## 4. Phase Verification & Exit Gate

### 4.1 Verification Checklist

- [ ] `BOTBATTERY_DOCKER_TESTS=1 .venv/bin/python scripts/suite.py`: exit code 0, none skipped, and at least the 1,023 tests of phase 4.
- [ ] A message that breaks the project's format is refused, with the AI review on or off.
- [ ] Neither login is in any transcript, log or database.
- [ ] `npx markdownlint-cli2` is clean on the changed documents.

### 4.2 Gate / Milestone Demonstration

```bash
.venv/bin/botbattery phase .harness/phases/any-worker.toml
.venv/bin/botbattery show any-worker
.venv/bin/botbattery explain --since <start of the phase>
```

- **Expected Output / Observable Criteria:** all hold.
  1. The phase is accepted. Claude did one task and Gemini reviewed it; a Python worker did another.
  2. Moving the reviewer from Claude to Gemini changed only `.harness/project.toml`.
  3. The test for vendor names passes.

---

## 5. Cost

| Part | Expected | Basis |
| :--- | ---: | :--- |
| WP-5.1 | $4 | Spikes of M1: $2.00 to $3.40 |
| Five built tasks | $17.50 | $3.50 each; phase 4 averaged $3.16, or $3.51 with unplanned work |
| WP-5.6 | $4 | WP-4.4: $4.13 |
| One second attempt | $3 | |
| **Phase** | **about $29** | The user is asked before it passes $34. Gemini use comes from the Google quota on top |

## 6. Risks and What Is Left Out

| Risk | Response |
| :--- | :--- |
| Something in `agy` can still read the login | Two containers, then OpenCode. The real login goes in only after the first half has passed |
| The profile ties protected workers to hosts with AppArmor | Accepted for now. The harness refuses to start one without it |
| WP-5.3 is larger than one brief | Split it; the cost limit still holds |

Left out: roles that a project defines and their prompts (phase 6), `agy` as coder, OpenCode unless it is the fallback, parallel workers.
