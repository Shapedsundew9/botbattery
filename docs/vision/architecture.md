# Botbattery: Architecture

Status: draft for approval, 24 December 2026. It covers the M2 walking skeleton and notes what M3 and M4 add. Facts
marked "to test" are settled by the M1 spikes.

## 1. Context & Drivers

| ID | Driver | Source |
| :--- | :--- | :--- |
| DR-1 | Accepted work is verified by the harness, not by the worker's word | [vision.md](vision.md) §5.1 |
| DR-2 | Any interruption loses at most the current turn | vision.md §5.1 |
| DR-3 | Plan quota is the scarce resource | vision.md §3 |
| DR-4 | Every run leaves a complete record from the first one on | vision.md §2 |
| DR-5 | Workers are replaceable: any agent that speaks ACP, or a plain Python function | vision.md §3 |
| DR-6 | One developer can understand and maintain it | vision.md §3 |

## 2. Constraints

### 2.1 Project Initiator Constraints

> We are building our own system. Study existing tools for ideas and mistakes; do not adopt or install them. You may
> install established, maintained packages, declared in pyproject.toml.
>
> Claude models only: do not run agy or Gemini.
>
> Never push, merge, publish, edit .shared, or touch my uncommitted devcontainer.json change.

### 2.2 Derived Constraints

| ID | Constraint | Source |
| :--- | :--- | :--- |
| C-1 | Python 3.14 or later | `pyproject.toml` |
| C-2 | One worker at a time | Quota (DR-3) |
| C-3 | SQLite plus JSONL files; Postgres is reconsidered at M4 | Agreed plan |
| C-4 | The harness runs in a dev container that holds the host's Docker socket, so anything able to reach that socket controls the host | [worker-isolation.md](../research/worker-isolation.md) §1 |
| C-5 | Unprivileged user namespaces are blocked here, so `bwrap` and Claude's own sandbox do not start | worker-isolation.md §1, §3 |
| C-6 | The Claude adapter always loads user, project and local settings, and allow rules there skip our permission checks | [acp-and-claude-adapter.md](../research/acp-and-claude-adapter.md) §3, §4 |
| C-7 | Token counts on the ACP prompt response are an adapter extension, not stable ACP | acp-and-claude-adapter.md §5 |

## 3. Architectural Invariants

| ID | Invariant | Rationale | Verification |
| :--- | :--- | :--- | :--- |
| INV-1 | A task must not be accepted unless the workspace's tree hash equals the receipt's, and that tree differs from the base | Bernstein accepted an agent that exited cleanly with no changes ([#8472](https://github.com/sipyourdrink-ltd/bernstein/issues/8472)) | Tests: drift after submit, empty change |
| INV-2 | The harness must run the task's checks itself, on the exact tree it will commit | A valid receipt does not prove correct work | Test: receipt claims a pass, checks fail |
| INV-3 | Contracts, check commands and protected paths must be read from the task's base commit | A worker must not edit the rules that judge it | Test: worker edits its contract |
| INV-4 | A worker must start from an empty environment plus a named allowlist | About 20 credentials are in the harness's environment | Test: a worker lists its variable names |
| INV-5 | A worker must never have the Docker socket, the main `.git`, or the harness's database | C-4; a shared `.git` lets a worker plant config that runs later in the main checkout | Spike 5, then a test |
| INV-6 | A worker's Claude settings must come only from a per-run directory that the harness writes | C-6 | Spike 2, then a test |
| INV-7 | A permission request that no rule covers must be denied | OpenHands picks the first option offered; a documented Bernstein setting was read by nothing ([#7067](https://github.com/sipyourdrink-ltd/bernstein/issues/7067)) | Test: unknown tool is denied |
| INV-8 | State must be written before the step it describes, and a failed write must stop new work | Bernstein swallowed journal errors and carried on ([#8476](https://github.com/sipyourdrink-ltd/bernstein/issues/8476)) | Test: unwritable database |
| INV-9 | A workspace must not be removed until its transcript and any uncommitted work are saved | Two tools lost the only copy ([#8470](https://github.com/sipyourdrink-ltd/bernstein/issues/8470), [#284](https://github.com/smtg-ai/claude-squad/issues/284)) | Test: kill during clean-up |
| INV-10 | The harness must not change repository-wide state it did not create: stashes, config, or other branches | Bernstein cleared the user's stashes at start-up ([#8485](https://github.com/sipyourdrink-ltd/bernstein/issues/8485)) | Test: snapshot before and after |
| INV-11 | Unknown configuration keys must be errors | As INV-7 | Test: misspelt key |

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
    SUB["Submit server (MCP)"] --- BOX
    SUB --> GATE
    WS -->|"own clone per run"| BOX
    GATE -->|"accepted: fetch and commit"| REPO["User's repository"]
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
| Workspace manager | Prepares and salvages a workspace; computes tree hashes; commits | Workspaces | Git |
| Worker adapter | Starts a worker, sends prompts, answers permission requests, cancels, closes | Live session | ACP SDK |
| Submit server | Gives the worker one tool, `submit`, and returns the violations to fix | None | Gate |
| Gate | Checks the contract, the tree hash and the checks' results | None | Workspace manager |
| Recorder | Saves events, transcripts, tokens and verdicts | Database, files | SQLite |

**Workspace: a clone, not a worktree.** A worktree shares `.git` with the main checkout, including its config, refs and
objects. Each run gets a full local clone at a fixed path, and accepted work is fetched back as a commit. The fixed path
keeps the cached prompt prefix the same between runs.

**Worker boundary: a sibling container (to test).** The harness starts it through the host's Docker, with only the run's
clone, the per-run Claude settings and the login it needs. If spike 5 fails, the fallback is a clean environment under a
separate Unix user outside the `docker` group, which is a weaker boundary and needs the user's approval.

## 5. Data & State Model

### 5.1 State Ownership

| State | Owner | Storage | Consistency | Lifecycle |
| :--- | :--- | :--- | :--- | :--- |
| Task | Run engine | SQLite | Transaction per transition | Created → accepted, rejected or cancelled |
| Run (one attempt) | Run engine | SQLite | Transaction per transition | Started → ended with a verdict; never deleted |
| Receipt | Gate | SQLite | Written once | Kept with the run |
| Transcript | Recorder | JSONL, one file per run | Append, flushed per event | Kept; ignored by Git |
| Token usage | Recorder | SQLite, from Claude's logs, with ACP counts to compare | After each turn | Kept with the run |
| Accepted work | Workspace manager | Commit on the task's branch | Git | Permanent |
| Rejected work | Workspace manager | `refs/harness/rejected/<run>` | Git | Until the user prunes it |

Task states: `ready → preparing → working → checking → committing → accepted`, with side exits to `waiting_quota`,
`waiting_human`, `rejected` and `cancelled`. A timed-out check is recorded as a timeout and run once more; it is not a
failure of the work ([Bernstein #8475](https://github.com/sipyourdrink-ltd/bernstein/issues/8475)).

### 5.2 Concurrency Model

One harness process and one worker. A lock in the database stops a second harness. Each state has one recovery action,
applied at start-up:

| Found at start-up | Recovery |
| :--- | :--- |
| `preparing` | Discard the workspace, return to `ready` |
| `working` | Stop any leftover container, save the transcript and uncommitted work, mark the run interrupted, return to `ready` |
| `checking` | Run the checks again on the same tree |
| `committing` | If the commit with this run's ID exists, finish; otherwise commit again |

The run ID goes into a commit trailer, which makes the commit step safe to repeat.

## 6. Interfaces & Contracts

| Interface | Producer → Consumer | Protocol / Format | Failure Semantics | Versioning |
| :--- | :--- | :--- | :--- | :--- |
| Worker session | Harness → agent | ACP v1 over stdio | Timeout → cancel → stop the container; the run is interrupted | Adapter and SDK pinned exactly |
| Permission request | Agent → harness | ACP `session/request_permission` | No matching rule or an error → deny | As above |
| `submit` | Worker → harness | MCP tool, JSON payload | Violations returned for the worker to fix in the session | Contract version in the payload |
| Receipt | Harness → database | Contract version, outcome, summary, tree hash, run ID | Missing or stale → one repair prompt, then rejected | Schema version column |
| Contract | Repository → harness | TOML in `.harness/contracts/`, read from the base commit | Unknown key or bad schema → the task does not start | Version field |
| Check | Harness → subprocess | Exit code, plus a short summary for the worker | Timeout → one rerun | Defined by the contract |

**Tree hash.** Copy the workspace's index to a temporary file, `git add -A` into it, then `git write-tree`. Tested on this
repository: it catches unstaged and new files, and leaves the real index alone. Ignored files are outside the hash.

## 7. Technology Stack

| Concern | Selection | Rationale | Alternatives Considered |
| :--- | :--- | :--- | :--- |
| Language | Python 3.14, `asyncio` | C-1; the ACP SDK is async | — |
| Agent protocol | `agent-client-protocol` 1.1.0 (to test) | Official SDK; it and the adapter both default to ACP v1 | Own JSON-RPC client |
| Claude adapter | `@agentclientprotocol/claude-agent-acp` 0.119.2 (to test) | Maintained; the `@zed-industries` package is stale | `claude -p` with stream-json, see D-5 |
| Validation | Pydantic v2 | Strict models; already required by the ACP SDK | Dataclasses |
| Storage | `sqlite3` from the standard library, JSONL | C-3 | Postgres |
| Git | `git` command line, `--` before every path | Exact behaviour, no binding | pygit2 |
| Containers | `docker` command line | One command to start a worker | Docker SDK |

## 8. Operational Model

* **Build & Deploy:** an installed Python package with one command. The worker image is built locally and pinned.
* **Observability:** a one-line status command, the database, the transcripts, and `python -m tools.usage_report`.
* **Failure & Recovery:** §5.2. Every failure ends in a named state with a reason.
* **Limits:** each run has a time limit, a turn limit and a token limit. Reaching one cancels the run and saves the work.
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

* **Status:** Accepted, subject to spike 5
* **Origin:** M0 research
* **Context:** The draft used one `git worktree`.
* **Decision:** A full local clone at a fixed path.
* **Rationale:** A worktree lets a worker write the main repository's config, refs and objects. `--shared` and `--reference`
  clones can break when the source is pruned.
* **Reopen If:** Clone time or disk use becomes a problem in a large repository.

### D-3: A sibling container as the worker boundary

* **Status:** Proposed, decided by spike 5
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

* **Status:** Accepted, subject to the M1 spikes
* **Origin:** M0 research
* **Context:** ACP is vendor-neutral, but token counts are an extension and the adapter always loads settings.
* **Decision:** Use ACP. If spike 2 or 3 fails, use `claude -p` with stream-json behind the same adapter interface for M2.
* **Rationale:** The rest of the harness does not depend on which one it is.
* **Reopen If:** Spike results.

### D-6: SQLite and JSONL until M4

* **Status:** Accepted
* **Origin:** Approved plan
* **Context:** The draft put PostgreSQL 18 and pgvector at the centre.
* **Decision:** SQLite for state, JSONL for transcripts.
* **Rationale:** One user and one writer. Transcripts can be loaded into anything later.
* **Reopen If:** Real queries at M4 need more.

## 10. Risks & Spikes

The M1 plan holds the full test for each spike.

| ID | Risk / Hypothesis | Impact | Spike | Pass Threshold | Fail Response |
| :--- | :--- | :--- | :--- | :--- | :--- |
| R-1 | Token counts are available and correct | Med | 1: compare ACP counts with Claude's logs | Equal for every turn | Use the logs alone |
| R-2 | Every tool call that matters reaches our permission check | High | 2: hostile prompts and planted allow rules | No unapproved write or command | Container is the only boundary, or D-5 fallback |
| R-3 | A worker can submit through our MCP server | High | 3: valid and invalid payloads | Receipt stored, violations fixed in session | D-5 fallback |
| R-4 | Repair in the same session reuses the cache | Med | 4: second prompt after the turn ends | At least 80% of the second prompt read from cache | Start fresh for repairs |
| R-5 | A container can hold a working, isolated worker | High | 5: probe from inside | Every probe refused, and a task completes | D-3 fallback, with the user's approval |

## 11. Open Questions

| ID | Question | Blocking | Owner / Next Step |
| :--- | :--- | :--- | :--- |
| Q-1 | How should a worker container get the Claude login with the least exposure? | M2 | Spike 5 compares a copied credentials file with a token from `claude setup-token`; the user would have to create that token |
| Q-2 | How is a worker's network limited to what it needs? | Not M2 | Record what a worker contacts in spike 5; decide at M3 |
| Q-3 | Which states need human approval? | M3 | Decide from M2 experience |
| Q-4 | What is quota use per accepted task, compared with working by hand? | M3 gate | Usage report from M2 on |
