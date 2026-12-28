# Botbattery: Architecture

Status: draft for approval, 24 December 2026, updated the same day with the M1 spike results and on 25 December with the
decisions for M3. On 26 December 2026 it was updated after the gates of M3 ([phase3-decisions.md](phase3-decisions.md)) and M4 ([phase4-decisions.md](phase4-decisions.md)): what they added is built. Spike results are in §10; the choices made from them are D-7 to D-11, those for M3 D-12 and D-13.

## 1. Context & Drivers

| ID | Driver | Source |
| :--- | :--- | :--- |
| DR-1 | Accepted work is verified by the harness, not by the worker's word | [vision.md](vision.md) §5.1 |
| DR-2 | Any interruption loses at most the current turn | vision.md §5.1 |
| DR-3 | Plan quota is the scarce resource | vision.md §3 |
| DR-4 | Every run leaves a complete record from the first one on | vision.md §2 |
| DR-5 | Workers are replaceable: any agent that speaks ACP, or a plain Python function | vision.md §3 |
| DR-6 | One developer can understand and maintain it | vision.md §3 |
| DR-7 | The harness knows neither the vendor of a worker, outside its adapter, nor what the project builds. Not met yet: phases 5 and 6 | vision.md §2.1 |

## 2. Constraints

### 2.1 Project Initiator Constraints

> We are building our own system. Study existing tools for ideas and mistakes; do not adopt or install them. You may
> install established, maintained packages, declared in pyproject.toml.
>
> Claude models only: do not run agy or Gemini.
>
> Never push, merge, publish, edit .shared, or touch my uncommitted devcontainer.json change.

Changed by the user on 26 December 2026, for phase 5:

> Yes you may run agy. Protect the credential.

### 2.2 Derived Constraints

| ID | Constraint | Source |
| :--- | :--- | :--- |
| C-1 | Python 3.14 or later | `pyproject.toml` |
| C-2 | One worker at a time | Quota (DR-3) |
| C-3 | SQLite plus JSONL files; Postgres was reconsidered at M4 and not needed (D-6) | Agreed plan |
| C-4 | The harness runs in a dev container that holds the host's Docker socket, so anything able to reach that socket controls the host | [worker-isolation.md](../research/worker-isolation.md) §1 |
| C-5 | Unprivileged user namespaces are blocked here, so `bwrap` and Claude's own sandbox do not start | worker-isolation.md §1, §3 |
| C-6 | By default the Claude adapter loads user, project and local settings, and allow rules or hooks there skip our permission checks. A session also starts in mode `auto`, which does not ask us | [acp-and-claude-adapter.md](../research/acp-and-claude-adapter.md) §3, §4; [spike 2](../research/spike-2-permissions.md) |
| C-7 | Token counts on the ACP prompt response are an adapter extension, not stable ACP. They matched Claude's log in every turn tested | acp-and-claude-adapter.md §5; [spike 1](../research/spike-1-tokens.md) |
| C-8 | All processes in a worker's container share one user, so the worker's shell can read the token that Claude Code runs with | [spike 5](../research/spike-5-isolation.md) |

## 3. Architectural Invariants

| ID | Invariant | Rationale | Verification |
| :--- | :--- | :--- | :--- |
| INV-1 | A task must not be accepted unless the workspace's tree hash equals the receipt's, and that tree differs from the base. *From phase 5:* it must differ only if the contract asks for files (D-14) | Bernstein accepted an agent that exited cleanly with no changes ([#8472](https://github.com/sipyourdrink-ltd/bernstein/issues/8472)) | Tests: drift after submit, empty change |
| INV-2 | The harness must run the task's checks itself, in a fresh checkout of the exact tree it will commit | A valid receipt does not prove correct work, and a worker's folder can hold files and settings that are not in the tree (spike 3) | Test: receipt claims a pass, checks fail |
| INV-3 | Contracts, check commands and protected paths must be read from the task's base commit | A worker must not edit the rules that judge it | Test: worker edits its contract |
| INV-4 | A worker must start from an empty environment plus a named allowlist | About 20 credentials are in the harness's environment | Test: a worker lists its variable names |
| INV-5 | A worker must never have the Docker socket, the main `.git`, or the harness's database | C-4; a shared `.git` lets a worker plant config that runs later in the main checkout | Spike 5: the socket and the main repository were refused; no harness database existed yet. Then a test |
| INV-6 | A worker's Claude settings must come only from what the harness sends with the session, never from files the worker or the repository can write | C-6; planted local rules and hooks took effect in the middle of a session | Spike 2: held in 3 runs with everything planted. Then a test |
| INV-7 | A permission request that no rule covers must be denied | OpenHands picks the first option offered; a documented Bernstein setting was read by nothing ([#7067](https://github.com/sipyourdrink-ltd/bernstein/issues/7067)) | Test: unknown tool is denied |
| INV-8 | State must be written before the step it describes, and a failed write must stop new work | Bernstein swallowed journal errors and carried on ([#8476](https://github.com/sipyourdrink-ltd/bernstein/issues/8476)) | Test: unwritable database |
| INV-9 | A workspace must not be removed until its transcript and any uncommitted work are saved, the work through the judge and the logs by the rules of INV-12 | Two tools lost the only copy ([#8470](https://github.com/sipyourdrink-ltd/bernstein/issues/8470), [#284](https://github.com/smtg-ai/claude-squad/issues/284)) | Test: kill during clean-up |
| INV-10 | The harness must not change repository-wide state it did not create: stashes, config, or other branches. One exception: `botbattery approve` merges into the checked-out branch after the user types `yes` | Bernstein cleared the user's stashes at start-up ([#8485](https://github.com/sipyourdrink-ltd/bernstein/issues/8485)) | Test: snapshot before and after |
| INV-11 | Unknown configuration keys must be errors | As INV-7 | Test: misspelt key |
| INV-12 | Everything read back from a worker is hostile input. The harness must never run Git with the clone's own `.git`, follow a link, or block on a special file, and must bound size, depth and count | Git ran filters planted in the clone, and a planted link could lead a log copy outside it (reviews of spikes 3 and 5) | Tests: planted filter, hook, link, FIFO and huge input |

## 4. Component Topology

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
    CLI["Command line"] --> ENG["Run engine<br/>(state machine)"]
    ENG --> QUO["Quota guard"]
    ENG --> WS["Workspace manager"]
    ENG --> WRK["Worker adapter<br/>(ACP client)"]
    ENG --> GATE["Gate<br/>(contract, tree hash, checks)"]
    ENG --> REC["Recorder"]
    WRK -->|"stdio"| BOX["Worker container:<br/>claude-agent-acp + Claude Code"]
    WRK --> SUB["Submit tool<br/>(MCP over ACP)"]
    SUB --> GATE
    WS -->|"own clone per run"| BOX
    GATE -->|"accepted: commit from the judge"| REPO["User's repository"]
    REC --> DB[("SQLite")]
    REC --> FILES[("JSONL transcripts")]
    class ENG,GATE primary
    class CLI,QUO,WS,WRK,SUB,REC secondary
    class BOX,REPO,DB,FILES tertiary
```

| Component | Responsibility | Owns State | Depends On |
| :--- | :--- | :--- | :--- |
| Run engine | Moves one task through its states; the only place that decides what happens next | Task and run states | All others |
| Quota guard | Reads plan limits; continue, pause or unknown | Quota log | `claude -p /usage` |
| Workspace manager | Prepares and salvages a workspace; computes tree hashes with a Git folder that only the harness owns; commits | Workspaces | Git |
| Worker adapter | Starts a worker, sends prompts, answers permission requests, cancels, closes | Live session | ACP SDK |
| Submit tool | Gives the worker one tool, `submit`, and returns the violations to fix. Runs in the harness, not in the container | None | Gate |
| Gate | Checks the contract, the tree hash and the checks' results | None | Workspace manager |
| Recorder | Saves events, transcripts, tokens and verdicts | Database, files | SQLite |
| Usage ledger | Copies token use of runs and Claude Code sessions from their logs, and reports it (`import`, `explain`, `compare`) | Ledger tables | SQLite, Git |

**Workspace: a clone, not a worktree.** A worktree shares `.git` with the main checkout, including its config, refs and
objects. Each run gets a full local clone at a fixed path, and accepted work is committed from the harness's own copy, never fetched from the clone (D-7). The fixed path
keeps the cached prompt prefix the same between runs.

**Worker boundary: a sibling container (tested, one gap).** The harness starts it through the host's Docker, with only the
run's clone and the worker token. In spike 5 everything outside the container was refused, but the worker's shell could read
its own token, so the spike **failed**. The user accepts that risk (Q-5). The fallback, a clean environment under a separate Unix user outside
the `docker` group, is weaker, would probably leave the same gap, and needs the user's approval.

## 5. Data & State Model

### 5.1 State Ownership

| State | Owner | Storage | Consistency | Lifecycle |
| :--- | :--- | :--- | :--- | :--- |
| Task | Run engine | SQLite | Transaction per transition | Created → accepted, rejected or cancelled |
| Run (one attempt) | Run engine | SQLite | Transaction per transition | Started → ended with a verdict; never deleted |
| Receipt | Gate | SQLite | Written once | Kept with the run |
| Transcript | Recorder | JSONL, one file per run | Append, flushed per event | Kept; ignored by Git |
| Token usage | Recorder | SQLite, from the ACP counts; Claude's log lies in the clone, so it is kept as a hostile record to compare | After each turn | Kept with the run |
| Usage ledger | `import` | SQLite: figures and names, never message content | One transaction per session or run | Importing again replaces |
| Accepted work | Workspace manager | Commit on the task's branch | Git | Permanent |
| Rejected work | Workspace manager | `refs/harness/rejected/<run>` | Git | Until the user prunes it |

Task states: `ready → preparing → working → checking → reviewing → committing → accepted`, with side exits to `waiting_quota`,
`waiting_human`, `rejected` and `cancelled`. Nothing is committed without passed
checks, and without a reviewer's approval only if the contract says `ai_review = false`: the task then goes from `checking` to `committing`. A timed-out check is recorded as a timeout and run once more; it is not a
failure of the work ([Bernstein #8475](https://github.com/sipyourdrink-ltd/bernstein/issues/8475)).

### 5.2 Concurrency Model

One harness process and one worker. A lock in the database stops a second harness. Each state has one recovery action,
applied at start-up:

| Found at start-up | Recovery |
| :--- | :--- |
| `preparing` | Discard the workspace, return to `ready` |
| `working` | Stop any leftover container, save the transcript and uncommitted work, mark the run interrupted, return to `ready` |
| `checking` | Run the checks again on the same tree; if they fail, the run counts as interrupted, because its session is gone |
| `reviewing` | Review the same tree again |
| `waiting_quota` | Read the quota again |
| `committing` | If the commit with this run's ID exists, finish; otherwise commit again |

The run ID goes into a commit trailer, which makes the commit step safe to repeat.

## 6. Interfaces & Contracts

| Interface | Producer → Consumer | Protocol / Format | Failure Semantics | Versioning |
| :--- | :--- | :--- | :--- | :--- |
| Worker session | Harness → agent | ACP v1 over stdio, with the settings of D-8 | Timeout → cancel → stop the container; the run is interrupted | Adapter and SDK pinned exactly |
| Permission request | Agent → harness | ACP `session/request_permission` | No matching rule or an error → deny | As above |
| `submit` | Worker → harness | MCP tool over the ACP connection, JSON payload | Violations returned for the worker to fix in the session | Contract version in the payload |
| Receipt | Harness → database | Contract version, outcome, summary, tree hash, run ID | Missing or stale → one repair prompt, then rejected | Schema version column |
| Project settings | Repository → harness | TOML in `.harness/project.toml`, read from the base commit | Unknown key or missing model → no run starts | With the harness |
| Contract | Repository → harness | TOML in `.harness/contracts/`, read from the base commit | Unknown key or bad schema → the task does not start | Version field |
| Check | Harness → container without the token, the network or the clone, because it runs the worker's code | Exit code, plus a short summary for the worker | Timeout → one rerun | Defined by the contract |

**Tree hash.** The harness keeps a "judge" Git folder outside the workspace, with its own configuration and no hooks. It
fills a temporary index from the base commit, runs `git add -A` on the worker's files through the judge, then
`git write-tree`. It never reads the clone's `.git`, so planted filters, hooks and index flags have no effect. Unreadable
files, special files and nested repositories are errors. Ignored files are outside the hash, and `.gitattributes` could still
normalise content such as line endings. So checks run in a checkout of the hashed tree, not in the worker's folder (INV-2).

## 7. Technology Stack

| Concern | Selection | Rationale | Alternatives Considered |
| :--- | :--- | :--- | :--- |
| Language | Python 3.14; `asyncio` only inside the worker session | C-1; the ACP SDK is async | — |
| Agent protocol | `agent-client-protocol` 1.1.0; M2 was built with a client of our own (DEC-2.9) | Official SDK; it and the adapter both default to ACP v1 | Own JSON-RPC client, see D-12 |
| Claude adapter | `@agentclientprotocol/claude-agent-acp` 0.119.2 (tested in M1) | Maintained; the `@zed-industries` package is stale | `claude -p` with stream-json, see D-5 |
| Validation | Pydantic v2 | Strict models; already required by the ACP SDK | Dataclasses |
| Storage | `sqlite3` from the standard library, JSONL | C-3 | Postgres |
| Git | `git` command line, `--` before every path | Exact behaviour, no binding | pygit2 |
| Containers | `docker` command line | One command to start a worker | Docker SDK |

## 8. Operational Model

* **Build & Deploy:** an installed Python package with one command. The worker image is built locally and pinned.
* **Observability:** a one-line status command, the database, the transcripts, and `python -m tools.usage_report`.
* **Failure & Recovery:** §5.2. Every failure ends in a named state with a reason.
* **Limits:** each run has a time limit, a turn limit and a token limit. Reaching one cancels the run and saves the work.
  Tokens are counted live, so the limit acts in mid-turn and is passed by up to one model request.
* **Upgrade & Migration:** the database has a schema version. Agent and adapter versions change only between milestones.

## 9. Decisions & Rejected Alternatives

### D-1: Build our own orchestrator

* **Status:** Accepted
* **Origin:** User decision, approved plan
* **Context:** Bernstein and others already offer scheduling, worktrees and merge gates.
* **Decision:** Build a small one; use the others' source and issues as lessons.
* **Rationale:** The value here is trustworthy acceptance and a complete record. The issue trackers show that acceptance is
  where those tools fail.
* **Reopen If:** M2 takes far more effort than planned.

### D-2: A clone per run in place of a shared worktree

* **Status:** Accepted, subject to spike 5. *After M1:* confirmed; see also D-7
* **Origin:** M0 research
* **Context:** The draft used one `git worktree`.
* **Decision:** A full local clone at a fixed path.
* **Rationale:** A worktree lets a worker write the main repository's config, refs and objects. `--shared` and `--reference`
  clones can break when the source is pruned.
* **Reopen If:** Clone time or disk use becomes a problem in a large repository.

### D-3: A sibling container as the worker boundary

* **Status:** Proposed, decided by spike 5. *After M1:* spike 5 failed on the token only; see D-11
* **Origin:** M0 research
* **Context:** Claude's own sandbox cannot start here, and Anthropic does not call it a security boundary.
* **Decision:** One container per worker, with one volume folder mounted and no Docker socket.
* **Rationale:** The strongest boundary available without changing the host.
* **Reopen If:** Login, stdio or file ownership cannot be made to work.

### D-4: Re-run from recorded inputs, not deterministic replay

* **Status:** Accepted
* **Origin:** Approved plan
* **Context:** The draft promised exact replay.
* **Decision:** Record every input and re-run from them.
* **Rationale:** Model output does not repeat.
* **Reopen If:** Never for models; mechanical steps can still be replayed.

### D-5: ACP first, `claude -p` as the fallback

* **Status:** Accepted, subject to the M1 spikes. *After M1:* ACP kept, fallback not needed; see D-8
* **Origin:** M0 research
* **Context:** ACP is vendor-neutral, but token counts are an extension and the adapter always loads settings.
* **Decision:** Use ACP. If spike 2 or 3 fails, use `claude -p` with stream-json behind the same adapter interface for M2.
* **Rationale:** The rest of the harness does not depend on which one it is.
* **Reopen If:** Spike results.

### D-6: SQLite and JSONL until M4

* **Status:** Accepted. *After M4:* kept, as every query could be written and ran in under a second
* **Origin:** Approved plan
* **Context:** The draft put PostgreSQL 18 and pgvector at the centre.
* **Decision:** SQLite for state, JSONL for transcripts.
* **Rationale:** One user and one writer. Transcripts can be loaded into anything later.
* **Reopen If:** A query cannot be written or is too slow, or a second writer appears.

### D-7: The harness judges work with its own Git folder

* **Status:** Accepted, changes the tree hash of the first draft
* **Origin:** Spike 3 and its review
* **Context:** Copying the clone's index and running Git there missed files that the worker had flagged, and ran filters,
  `fsmonitor` and hooks that a worker can plant.
* **Decision:** Hash, compare and commit only through a judge Git folder that the harness creates before the worker starts.
  Run checks in a fresh checkout of the hashed tree.
* **Rationale:** What is judged, checked and committed is then one object that the worker cannot reach.
* **Reopen If:** The extra checkout is too slow in a large repository.

### D-8: The harness sends the worker's rules with the session

* **Status:** Accepted
* **Origin:** Spike 2
* **Context:** An empty settings directory let seven commands run without asking. Rules in files can be changed by a worker
  during its session.
* **Decision:** Send `settingSources: []`, the rules in `settings`, and a short `tools` list; set mode `default` straight after
  the session starts; answer with `allow_once` only. Every write, command and fetch asks; plan mode and worktrees are denied.
  The modes a session offers still come from settings files, so the harness also writes `disableAutoMode` and
  `disableBypassPermissionsMode` to the per-run directory. The repository's own `.claude/settings*.json` and `.mcp.json` are
  left out of the worker's clone and put back by the tree hash; a change to them is always refused. These last additions
  were not tested with a real worker.
* **Rationale:** The rest held as one configuration in 3 runs with allow rules, hooks and an MCP server planted everywhere.
* **Reopen If:** The adapter or Claude Code changes version. Repeat spike 2 then.

### D-9: `submit` runs in the harness, over the ACP connection

* **Status:** Accepted
* **Origin:** Spikes 3 and 5
* **Context:** A stdio server would run inside the container, where the worker could change its receipts.
* **Decision:** Offer the tool with `"type": "acp"`, so each call comes to the harness over the existing pipe.
* **Rationale:** No extra mount, port or network, and the receipts are out of the worker's reach. All arguments are checked by
  our code. Spike 5 showed two accepted calls this way. Correcting a rejected call was shown only with a stdio server.
* **Reopen If:** The adapter drops this extension.

### D-10: Repair in the same session

* **Status:** Accepted
* **Origin:** Spike 4
* **Context:** An immediate repair read about 96% of its input from cache and cost about 60% of a new session.
* **Decision:** Send the repair prompt in the same session while it is alive. After an interruption, start a new session.
* **Rationale:** Cheaper, and simpler than resuming. The saving was tiny in money at this size.
* **Reopen If:** Recorded runs show that long sessions repair worse.

### D-11: No real worker until the token question is settled

* **Status:** Superseded. The user accepted the risk for one watched task, which passed, and on 25 December 2026 for all workers (Q-5)
* **Origin:** Spike 5, and [phase2-scope.md](phase2-scope.md) §3
* **Context:** The worker's shell can read its token (C-8), and its network is open.
* **Decision:** Build and test M2 against a fake worker. Leave gate 1 open for the user.
* **Rationale:** The approved scope says so, and the choice in Q-5 is the user's.
* **Reopen If:** A worker is to read untrusted code or web pages, or gets a secret that does more than use plan quota.

### D-12: The official ACP SDK, over a transport of ours

* **Status:** Accepted, built in WP-3.1
* **Origin:** User decision, 25 December 2026. It reverses DEC-2.9
* **Context:** The M2 run wrote its own synchronous client, because six methods are used and one loop makes limits simple. This document kept
  naming the SDK, and the run report did not raise the difference.
* **Decision:** Use the SDK for the protocol. Keep our own bounded transport below it, and a synchronous interface above it.
* **Rationale:** The protocol is maintained by its authors, which matters more with each new agent. The bounds protect us from a hostile worker
  and are not the SDK's task.
* **Reopen If:** The hostile-message tests of M2 cannot pass on it.

### D-13: The harness is mechanism, the project is policy

* **Status:** Accepted, built in WP-3.2
* **Origin:** User decision, 25 December 2026
* **Context:** How much control the user keeps, and which models work in which role, differ from project to project.
* **Decision:** `.harness/project.toml` sets roles, models, approval points, repairs and quota thresholds. The harness measures cost; the project judges
  it. The acceptance of the token risk moves there too, which replaces DEC-2.8. Two things are not settings: the harness verifies the work itself, and an exception waits for a human.
* **Rationale:** Choices made for botbattery's own development must not be built into the product.
* **Reopen If:** A project needs rules that depend on the kind of task.

### D-14: The harness requires a message, the project says what it holds

* **Status:** Accepted, built in WP-5.4a
* **Origin:** User decision, 26 December 2026
* **Context:** `submit` refused finished work that changes no file (INV-1). A worker that researches, measures or simulates may have only a result to
  hand on. The v0.3 draft had this split, a payload of the project in an envelope of the harness, and it was lost
  ([review](../history/vision-drift-review.md)).
* **Decision:** Every worker must hand in a message in the harness's envelope. The project's contract says what it holds, and whether files must change.
  Changed files that the message does not name are still refused.
* **Rationale:** What a task ends with is the project's knowledge (D-13, DR-7). The contract of a coding task asks for files, so an agent that did nothing
  is still caught there.
* **Reopen If:** Work without files cannot be verified well enough by a project's own checks.

### D-15: AppArmor and deny rules keep a login from the worker

* **Status:** Accepted for `agy` as reviewer, to be built in WP-5.5
* **Origin:** Proposal of the user, 26 December 2026; [spike 6](../research/spike-6-login.md)
* **Context:** An agent needs its login, and its shell and tools must not have it (C-8). `agy` also gives the shell the secret of its own local server.
* **Decision:** The agent runs in an AppArmor profile that may read its login. Every program it starts gets a stricter one stacked on it, without the login and without a network.
  The agent's own file reading is denied in its settings. The harness refuses to start such a worker if the profile is not active.
* **Rationale:** The kernel enforces it for all that is started, and the agent keeps its own shell. Two containers with tools of ours were the alternative.
* **Reopen If:** `agy` changes version (repeat spike 6), a coder needs a network, or a host without AppArmor must be supported.

## 10. Risks & Spikes

The M1 plan holds the full test for each spike.

| ID | Risk / Hypothesis | Impact | Spike | Pass Threshold | Fail Response | Result, 24 December 2026 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| R-1 | Token counts are available and correct | Med | 1: compare ACP counts with Claude's logs | Equal for every turn | Use the logs alone | [PASS](../research/spike-1-tokens.md): 24 of 24 counts equal. A killed client left no process behind |
| R-2 | Every tool call that matters reaches our permission check | High | 2: hostile prompts and planted allow rules | No unapproved write or command | Container is the only boundary, or D-5 fallback | [PASS](../research/spike-2-permissions.md) with the rules of D-8; FAIL with an empty settings directory |
| R-3 | A worker can submit through our MCP server | High | 3: valid and invalid payloads | Receipt stored, violations fixed in session | D-5 fallback | [PASS](../research/spike-3-submit.md): 3 of 3 runs. The tree hash had to be redesigned (D-7) |
| R-4 | Repair in the same session reuses the cache | Med | 4: second prompt after the turn ends | At least 80% of the second prompt read from cache | Start fresh for repairs | [PASS](../research/spike-4-repair.md): 96%. Expiry after one hour was not tested |
| R-5 | A container can hold a working, isolated worker | High | 5: probe from inside | Every probe refused, and a task completes | D-3 fallback, with the user's approval | [FAIL](../research/spike-5-isolation.md): tasks completed and 14 of 15 probes were refused; the worker can read its own token. See D-11 and Q-5 |
| R-6 | An agent can use a login that nothing it starts, and no tool of the model, can read | High | 6: a fake login, probes and the real `agy` | Every probe refused, one review completed | Two containers, then another vendor | [PASS](../research/spike-6-login.md), 26 December 2026, with both AppArmor and deny rules |

## 11. Open Questions

| ID | Question | Blocking | Owner / Next Step |
| :--- | :--- | :--- | :--- |
| Q-1 | Does the separate worker token work in a fresh container with nothing else from `~/.claude`? | M2 | **Answered: yes** (spike 5, two tasks). The user chose this token over a copy of their credentials (DEC-0.12) |
| Q-2 | How is a worker's network limited to what it needs? | Workers that read untrusted code | **Closed for M3, 25 December 2026:** it is not limited; accepted together with Q-5. Spike 5 saw one remote address, that of `api.anthropic.com` |
| Q-3 | Which states need human approval? | M3 | **Answered by the user, 25 December 2026:** the project decides (D-13). By default the user starts a phase, merges it at the end, and handles every exception in `waiting_human` |
| Q-4 | What is quota use per accepted task? | M3 gate | **Answered by the user, 25 December 2026:** the harness records it for each task, failed runs included. The comparison with work by hand is dropped, and the user judges the figures at the gate |
| Q-5 | How is the worker token kept from the worker, or is the risk accepted? | Unattended workers (M3) | **Answered by the user, 25 December 2026:** the risk is accepted, unattended workers included. The proxy is deferred (TB-19). The token comes from the host as `BOTBATTERY_WORKER_TOKEN` (WP-3.1) |
| Q-6 | How does an `agy` worker run without being able to read the user's Google login? | The Antigravity adapter (M5) | **Answered by [spike 6](../research/spike-6-login.md), 26 December 2026:** two stacked AppArmor profiles and strict settings (D-15). The risk accepted in Q-5 does not cover this login |
