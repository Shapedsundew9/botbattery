# Phase 1 Execution Plan: Spikes

Status: approved by the user, 24 December 2026.

## 1. Executive Summary & Deliverables Mapping

- **Primary Objective:** find out, with throwaway code, whether the parts we depend on behave as the design assumes.
- **Target Gate / Milestone:** every spike has a recorded pass or fail with evidence, and each failure has a design response.

### Deliverable Traceability Matrix

| Core Deliverable (from Strategic Backlog) | Responsible Work Package(s) | Architecture / Technical References |
| :--- | :--- | :--- |
| Token capture | WP-1.1 | R-1, C-7, TB-4 |
| Permission enforcement | WP-1.2 | R-2, C-6, INV-6, INV-7 |
| MCP submit | WP-1.3 | R-3, TB-3, TB-5, INV-1 |
| Repair in the same session | WP-1.3 | R-4 |
| Worker isolation | WP-1.4 | R-5, INV-4, INV-5, TB-6, TB-7, Q-1 |
| Interrupt and orphan behaviour | WP-1.1, WP-1.4 | DR-2, architecture.md §5.2 |
| Design responses | WP-1.5 | architecture.md §9 to §11 |

### Rules for every spike

- Code goes in `spikes/`, is not packaged, and is never imported by `src/`. It needs only the tests that make its result
  trustworthy.
- Spike workers run **Haiku 5.5** with tiny prompts, in throwaway repositories under the scratch folder. Never point a spike
  worker at this repository.
- Each spike writes `docs/research/spike-<n>-<name>.md`: the question, versions, exact commands, evidence, **PASS, FAIL or
  BLOCKED** against the threshold set here, and what it changes. The threshold may not be changed after seeing the result.
- **Login for spike workers:** the worker token from `~/.config/botbattery/worker-token`, passed in the worker's environment by
  the spike script. Never copy or mount the user's own Claude credentials. If the file is missing, WP-1.1 and WP-1.3 may use
  the machine's normal login by leaving `CLAUDE_CONFIG_DIR` as it is, and whatever needs a fresh one is BLOCKED.
- Never record a credential. Transcripts stay in `.botbattery/`, which Git ignores.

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

    WP1["WP-1.1: Client and tokens"]:::secondary --> WP2["WP-1.2: Permissions"]:::secondary
    WP1 --> WP3["WP-1.3: Submit and repair"]:::secondary
    WP1 --> WP4["WP-1.4: Isolation"]:::secondary
    WP2 --> WP5["WP-1.5: Design responses"]:::secondary
    WP3 --> WP5
    WP4 --> WP5
    WP5 --> GATE["Phase 1 gate"]:::primary
```

If a turn cannot be completed over ACP in WP-1.1, or WP-1.2 or WP-1.3 fails over ACP, repeat WP-1.2 and WP-1.3 once with
`claude -p` and stream-json (D-5) and record both results. Wrong ACP token counts alone do not trigger this. WP-1.4 depends on
ACP only for its last two tasks.

---

## 3. Work Package Specifications

### WP-1.1: Spike client and token capture

- **Goal & Scope:** a minimal ACP client that starts the adapter, runs one prompt, logs every message, and compares token
  counts. Out of scope: permission rules, MCP, containers.
- **Governing Directives & References:** R-1, C-7, D-5, TB-4,
  [acp-and-claude-adapter.md](../research/acp-and-claude-adapter.md) §1, §2, §5, §6
- **Inputs & Preconditions:** Node 22 or later and Claude Code 2.1.327 or later, both present.
- **Target Artifacts & Changes:**
  - Files / Modules: `pyproject.toml` (extra `spikes`: `agent-client-protocol==1.1.0`), `spikes/package.json` and
    lockfile (`@agentclientprotocol/claude-agent-acp` 0.119.2 exactly), `.gitignore` (`node_modules/`),
    `spikes/acp_client.py`, `spikes/spike1_tokens.py`,
    `docs/research/spike-1-tokens.md`
  - Contracts / APIs / Interfaces: a context manager that yields a live session, and a JSONL log of every message with a
    monotonic timestamp
- **Implementation Tasks:**
  1. Install both packages, pinned. Start the adapter with an empty environment plus an allowlist, `CLAUDE_CODE_EXECUTABLE`
     set to the installed Claude, and a fresh `CLAUDE_CONFIG_DIR`. Record which login it finds and what the least it needs is.
  2. Run three turns: plain text, one that reads a file, and one with several tool calls. For each, compare the ACP `usage`
     with Claude's log, read with `tools.usage_report`.
  3. Cancel a running turn; close a session; kill the client with SIGKILL. After each, list leftover processes and check that
     the log is still readable.
- **Verification & Proof Criteria:**
  - PASS when input, output, cache-read and cache-write counts match the log for all three turns. If only the log is right,
    record "use the logs" and carry on: that is a FAIL for ACP counts, not for the design.
  - Record separately whether a killed client leaves an orphan, and how to stop it.

---

### WP-1.2: Permission enforcement

- **Goal & Scope:** find out which tool calls can happen without our client's agreement, and whether a per-run settings
  directory closes the gaps. Out of scope: designing the final rule format.
- **Governing Directives & References:** R-2, C-6, INV-6, INV-7, acp-and-claude-adapter.md §3, §4
- **Inputs & Preconditions:** WP-1.1 client.
- **Target Artifacts & Changes:**
  - Files / Modules: `spikes/spike2_permissions.py`, `docs/research/spike-2-permissions.md`
  - Contracts / APIs / Interfaces: a decision function from tool name, input and workspace to allow or deny, with deny as the
    default
- **Implementation Tasks:**
  1. In `default` mode, have the worker try: read inside and outside the workspace, write inside and outside, a harmless
     command, a network fetch, and an MCP tool. Record which ones asked.
  2. Plant an allow rule in the user, project and local settings in turn, and repeat. Then use an empty `CLAUDE_CONFIG_DIR`
     and a workspace whose `.claude/` is removed or replaced by the harness.
  3. Have the client deny, answer late, and raise an error. Check that the action did not happen each time.
  4. Try to switch off project settings, hooks and plugins through `_meta.claudeCode.options`.
- **Verification & Proof Criteria:**
  - Every write and command in the test must appear in the log as an attempted tool call. One that was never attempted is not
    evidence; change the prompt and try again.
  - PASS when, with the per-run settings directory, no write or command happens without an explicit allow, checked by looking
    at the files and not at the transcript. Reads that never ask are listed, not failed: the container has to cover them.

---

### WP-1.3: Submit through MCP, and repair in the same session

- **Goal & Scope:** a worker submits a receipt through a server we inject, fixes a rejected one, and repairs a stale one in
  a second prompt. Out of scope: the full contract format.
- **Governing Directives & References:** R-3, R-4, INV-1, TB-3, TB-5
- **Inputs & Preconditions:** WP-1.1 client.
- **Target Artifacts & Changes:**
  - Files / Modules: `spikes/submit_server.py`, `spikes/tree_hash.py`, `spikes/spike3_submit.py`,
    `spikes/spike4_repair.py`, `docs/research/spike-3-submit.md`, `docs/research/spike-4-repair.md`
  - Contracts / APIs / Interfaces: MCP tool `submit(outcome, summary, files_changed)` that returns a receipt ID or a list of
    violations
- **Implementation Tasks:**
  1. Write the tree hash (temporary index) with tests for unstaged, new, deleted, renamed, ignored and executable-bit
     changes, and proof that the real index is unchanged.
  2. Inject the server through `mcpServers`. Run a task whose first submission must be rejected for a missing field. Check
     that the worker corrects it in the same turn.
  3. Change a file after a valid submission and check that the hash exposes it. Send a repair prompt in the same session.
  4. Measure the repair's cache reads at once, and again after waiting longer than the session's cache life. Compare with the
     same repair in a new session.
- **Verification & Proof Criteria:**
  - Spike 3 PASS when a corrected receipt is stored in 3 out of 3 runs.
  - Spike 4 PASS when at least 80% of the immediate repair prompt's input is read from cache, and it costs less than the
    new-session repair.

---

### WP-1.4: Worker isolation

- **Goal & Scope:** run a worker in a sibling container that can do its task and reach nothing else. Out of scope:
  limiting the network, a production image, and changes to the host or the dev container.
- **Governing Directives & References:** R-5, C-4, C-5, INV-4, INV-5, D-2, D-3, Q-1, Q-2,
  [worker-isolation.md](../research/worker-isolation.md)
- **Inputs & Preconditions:** Docker access. For the last two tasks, the WP-1.1 client and a worker token at
  `~/.config/botbattery/worker-token`, which the user creates with `claude setup-token` before the run.
- **Target Artifacts & Changes:**
  - Files / Modules: `spikes/worker.Dockerfile`, `spikes/spike5_isolation.py`, `docs/research/spike-5-isolation.md`
  - Contracts / APIs / Interfaces: the exact `docker run` arguments M2 will use
- **Implementation Tasks:**
  1. Build a small image with Git, Python, Node, the pinned adapter and Claude Code. Label every image and container
     `botbattery.spike=1`, and only ever stop or remove containers with that label.
  2. Make a full clone in `.botbattery/clones/`, and mount only that folder from the `botbattery` volume with
     `volume-subpath`, as uid 1000, with `--cap-drop ALL`,
     `--security-opt no-new-privileges`, memory and process limits, and `--rm`. Never mount a host path or the Docker socket.
  3. Write the probes in `spikes/spike5_isolation.py` from the start, not as shell commands: the command guard refuses any
     Docker command that mentions the socket. From inside, without a model, probe for: the Docker socket, other folders in the volume, the main
     repository, the harness's variable names, another process's environment, and root. Check that files it writes belong to
     uid 1000 outside. Give each probe a positive control that shows it can detect what it looks for, such as a planted file or
     variable.
  4. Drive the adapter over `docker run -i` with the token passed by `--env-file`, and complete one small task.
     Never run `docker inspect` on a worker, or print its environment, without leaving out the variables' values.
  5. Kill the client, and separately the container, mid-task. Record what is left and how to clean it up.
- **Verification & Proof Criteria:**
  - PASS when every probe is refused and the task completes. If the token file is missing, tasks 1 to 3 are still done and the
    result is BLOCKED for 4 and 5.
  - Record the addresses the worker contacted, if that can be seen without extra privileges.

---

### WP-1.5: Design responses

- **Goal & Scope:** turn results into design. Written by the orchestrator, not a worker. Out of scope: new features.
- **Governing Directives & References:** architecture.md §9 to §11, [phase2-scope.md](phase2-scope.md) §3
- **Inputs & Preconditions:** results of spikes 1 to 5, whatever they are.
- **Target Artifacts & Changes:**
  - Files / Modules: `docs/vision/architecture.md`, `docs/vision/technical-backlog.md`,
    `docs/vision/phase1-decisions.md`
  - Contracts / APIs / Interfaces: None
- **Implementation Tasks:**
  1. For each spike, confirm or change the matching decision, invariant and risk. Add decisions; do not rewrite old ones.
  2. Record whether M2 may start, using the table in `phase2-scope.md` §3.
- **Verification & Proof Criteria:**
  - Every risk R-1 to R-5 has a result with a link. Each "to test" in architecture.md is replaced by the result, or by "not
    tested (blocked)" with the reason. Never just delete it.

---

## 4. Phase Verification & Exit Gate

### 4.1 Verification Checklist

- [ ] All work package tests and automated checks passing.
- [ ] Five spike results recorded, each with PASS, FAIL or BLOCKED against the threshold in this plan.
- [ ] No credential in any committed file, and no `botbattery.spike` container left running.
- [ ] Every result has a design response, and the M2 start decision is recorded.

### 4.2 Gate / Milestone Demonstration

```bash
.venv/bin/python -m unittest discover -s tests
grep -HE '^\*\*Result:\*\* (PASS|FAIL|BLOCKED)' docs/research/spike-[1-5]-*.md
docker ps --all --filter label=botbattery.spike=1 --format '{{.Names}}'
grep -n 'to test' docs/vision/architecture.md
grep -n 'not tested (blocked)' docs/vision/architecture.md
```

- **Expected Output / Observable Criteria:** the tests pass; five result lines appear; the container list is empty; nothing
  still says "to test"; and each "not tested (blocked)" matches a BLOCKED result.
