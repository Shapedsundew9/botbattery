# AI Software Development Harness — Architecture & Design Document

> **Superseded.** Kept as history only. The current design is in [docs/vision/](../vision/). Do not implement from this file.

**Status:** Draft v0.3  
**Execution Model:** Sequential-First (`max_workers = 1`), Parallel-Ready  
**Primary Use Case:** Individual developer orchestrating heterogeneous LLM CLIs, local models, and deterministic Python workers across standard and scientific software repositories.

---

## 1. Overall Goals & Objectives

Modern multi-agent coding setups frequently fail due to long-lived stateful runtimes, vendor lock-in, silent protocol drift, and opaque token burn. This harness is designed as both a **reliable orchestration engine** and a **scientific flight data recorder**.

### Core Objectives

1. **Ephemeral, Stateless Workers:** Every agent or script runs as a short-lived OS process inside an isolated workspace and exits upon completion. No agent interferes with another agent's runtime.
2. **Vendor & Model Agnosticism via ACP:** Uniformly dispatch and configure Cloud LLM CLIs (**Antigravity CLI (`agy`)**, Claude Code, Codex CLI, GitHub Copilot CLI) and local models (Ollama / OpenCode wrappers) over the **Agent Client Protocol (ACP)**, while running **mechanical Python scripts** directly as first-class workers.
3. **Zero-Token Mechanical Coordination:** Offload deterministic routing, gating, git plumbing, and slow test/simulation runs to Python workers so LLMs are only invoked where reasoning is genuinely required.
4. **Two-Layer Communication Protocol:** Separate the invariant **Framework Protocol** (lifecycle, telemetry, git provenance, retries) from pluggable, project-specific **Role Communication Protocols** (typed handoff schemas and mechanical evidence checks) where one agent's validated response becomes the next agent's prompt input.
5. **Token & Cache Efficiency:** Prevent silent credit burn by detecting prompt-cache TTL cliffs via real-time ACP event timing, validating handoffs *in-session* before exit, and sending an immediate repair `session/prompt` over the still-open ACP session (while the prompt cache is hot) if a receipt is missing or stale.
6. **Scientific Observability & Deterministic Replay:** Persist the complete construction history of a project—lossless transcripts, inter-turn timing, exact cache-read/write token metrics (backfilled via native harvest hooks where ACP drafts are incomplete), reasoning embeddings, and hidden git refs for dead ends—enabling exact replay from any commit/config/prompt tuple and cross-model benchmarking.

---

## 2. Phase 1 MVP Scope

Because API quota limits—not wall-clock concurrency—are the primary constraint for a solo developer, Phase 1 enforces **strictly sequential execution** while preserving the abstractions needed for future parallelism.

| Capability | Phase 1 (Sequential MVP) | Deferred (Phase 2+) |
| --- | --- | --- |
| **Concurrency** | `max_workers = 1` (strictly sequential) | `max_workers = N` with path-glob scope locking and merge gating |
| **Workspace Isolation** | 1 managed `git worktree` cell with shared package caches | Multi-cell worktree pool (`N` concurrent branches) |
| **Worker Adapters** | Shared `AcpWorkerAdapter` covering **Antigravity CLI (`agy acp`)** & **Claude Code (`claude-agent-acp`)** + direct `MechanicalPythonAdapter` | Codex CLI (`codex-acp`), GitHub Copilot CLI (`copilot --acp`), local Ollama (`opencode acp` / Pydantic AI ACP) |
| **Quota Handling** | Pre-flight quota checks where supported (e.g., `agy usage --json`), rate-limit detection, and task parking (`WAITING_QUOTA`) | Automatic cooldown backfill with local Ollama & mechanical tasks |
| **Protocol Enforcement** | In-session `harness validate` / `harness submit` (injected as MCP server via ACP `session/new`) with `git write-tree` receipt + live-session ACP repair prompt before `session/close` | Full multi-role automated DAG workflows & cross-repo contract sharing |
| **Persistence & Flight Recorder** | PostgreSQL (`runs`, `turns`, `trace_events`, `JSONB` raw transcripts, native cache-token harvest, `git` provenance & dead-end refs) | Automated `pgvector` reasoning chunking & semantic search |
| **Visualization (UI)** | Lightweight CLI live tail (`harness watch`) + Marimo reactive notebooks over PostgreSQL | Reusable Marimo dashboard templates (cache-cliff timelines, cross-model replay comparisons, `pgvector` reasoning explorer) |

---

## 3. Top-Level Architecture

The harness is organized into five decoupled layers. In this model, the harness acts as **both** the **ACP Client** (spawning, prompting, gating permissions, and streaming updates from coding CLIs over stdio JSON-RPC) and the **MCP Server** (injected into each ACP session so workers can call `harness validate` and `harness submit`).

```mermaid
flowchart TB
    subgraph L1["Layer 1: Control & Coordination"]
        SCHED["Sequential Scheduler &<br/>Quota Governor"]
        GATE["Protocol Gate &<br/>Retry Engine"]
        SHIMS["Interface Shims<br/>(MCP Server + Internal CLI/SDK)"]
    end

    subgraph L2["Layer 2: State & Memory"]
        BOARD[("Work Queue &<br/>Message Board")]
        PG[("PostgreSQL Flight Recorder<br/>(Relational + JSONB + pgvector)")]
    end

    subgraph L3["Layer 3: Adapter & Configuration"]
        PROF["Worker Profiles<br/>(YAML)"]
        CONTRACTS["Project Role Contracts<br/>(.harness/contracts/)"]
        ADAPT["Worker Adapters<br/>(AcpWorkerAdapter + Native Hooks<br/>& MechanicalPythonAdapter)"]
    end

    subgraph L4["Layer 4: Execution (Ephemeral Workers)"]
        CLOUD["ACP Cloud CLIs<br/>(Antigravity agy acp,<br/>Claude Code, Codex, Copilot)"]
        LOCAL["ACP Local Workers<br/>(Ollama via OpenCode / ACP)"]
        MECH["Mechanical Python Workers<br/>(Tests, Commits, Routing)"]
    end

    subgraph L5["Layer 5: Workspace & Provenance"]
        WT["Git Worktree Cell Pool<br/>(1 Cell v1 -> N Cells v2)"]
        PROV["Git Provenance &<br/>Dead-End Refs"]
    end

    BOARD -->|Next eligible task| SCHED
    SCHED -->|Task + Profile| ADAPT
    PROF -->|Model, Effort, Permissions| ADAPT
    CONTRACTS -->|Prompt Schema & Evidence Rules| ADAPT
    CONTRACTS -->|Validation| SHIMS
    CONTRACTS -->|Post-exit Audit| GATE

    ADAPT -->|ACP stdio JSON-RPC| CLOUD
    ADAPT -->|ACP stdio JSON-RPC| LOCAL
    ADAPT -->|Direct subprocess| MECH

    CLOUD -->|validate / submit via MCP| SHIMS
    LOCAL -->|validate / submit via MCP| SHIMS
    MECH -->|update / metrics via SDK/CLI| SHIMS
    SHIMS -->|Atomic receipt & board write| BOARD

    ADAPT -->|end_turn + live session| GATE
    GATE -->|Verify receipt & tree hash| BOARD
    GATE -.->|Cache-warm repair session/prompt| ADAPT
    GATE -->|Commit or Archive| MECH

    ADAPT -->|ACP stream + Native harvest| PG
    GATE -->|Verdicts, cache cliffs, thrash| PG

    CLOUD -->|Edit code| WT
    LOCAL -->|Edit code| WT
    MECH -->|Slow tests, commit, reset| WT
    WT -->|SHAs & dead-end refs| PROV
    PROV -->|Link replay metadata| PG
```

---

## 4. Core Execution Flows

### 4.1 Sequential Dispatch, ACP Session Lifecycle & Native Telemetry Harvest

Because an ACP session stays open across `session/prompt` calls until the harness explicitly calls `session/close`, missing or stale `harness submit` receipts can be repaired immediately over the **same live session** (preserving the warm prompt cache) without relying on brittle vendor-specific `--resume` CLI flags.

```mermaid
sequenceDiagram
    autonumber
    participant S as Scheduler
    participant W as WorktreeManager
    participant A as AcpWorkerAdapter
    participant E as Ephemeral ACP Agent (agy / Claude)
    participant H as Harness MCP Shim
    participant G as ProtocolGate
    participant DB as PostgreSQL

    S->>DB: claim_next_task()
    S->>A: preflight_quota_check() (e.g., agy usage --json)
    S->>W: acquire_cell(base_branch, task_id)
    S->>A: spawn ACP subprocess + initialize + session/new(cwd, mcp_servers=[H])
    A->>E: session/prompt(compiled Layer 2 prompt + submit instructions)

    Note over A,E: Monotonic Streaming & Active Permission Gating
    E-->>A: session/update (thoughts, tool_call start/end, usage_update)
    E-->>A: session/request_permission (enforced against WorkerProfile)

    Note over E,H: In-Session Transactional Validation
    E->>H: harness submit (Envelope + Layer 2 Payload)
    H->>W: compute git write-tree hash
    H->>H: Validate Envelope + Role Schema + Live Evidence
    alt Validation Fails
        H-->>E: ContractViolation[] (agent self-corrects in-session)
        E->>H: harness submit (corrected)
    end
    H->>DB: Persist HandoffEnvelope + Receipt(tree_hash)
    H-->>E: PASS (receipt_id)
    E-->>A: end_turn

    Note over S,G: Pre-Close Receipt Check & Cache-Warm Repair
    S->>W: inspect_working_tree()
    S->>G: evaluate_turn(receipt, tree_hash, trace_events)
    alt Missing Receipt or Post-Submit Tree Drift
        G-->>S: NEEDS_RETRY (retry_nudge)
        S->>A: session/prompt(retry_nudge) on SAME live ACP session (max 1-2 tries)
        A->>E: Repair turn while prompt cache is hot
    end

    Note over A,DB: Ephemeral Teardown & Native Telemetry Harvest
    A->>E: session/close + reap subprocess
    A->>A: harvest_native_telemetry() (merge exact cache read/write tokens from native logs)

    alt Accepted
        S->>W: commit_changes(trailers: Task-ID, Run-ID, Profile, Cost)
    else Dead End / Thrash Aborted
        S->>W: archive_dead_end(refs/harness/dead-ends/<run_id>)
    end

    S->>DB: record_run(), record_trace_events(), record_provenance()
    S->>W: release_cell()
```

### 4.2 Two-Layer Protocol Pipeline (Response-to-Prompt)

Every handoff wraps a project-specific inner payload inside a fixed framework envelope. Once validated, the inner payload of Role A is rendered directly into the inbound prompt of Role B (or read deterministically by a mechanical Python coordinator).

```mermaid
flowchart LR
    subgraph RoleA["Role A (e.g., Researcher / Coder)"]
        A_OUT["Produces HandoffEnvelope<br/>+ Layer 2 Payload"]
    end

    subgraph Gate["ContractRegistry & Evidence Engine"]
        V1["1. Framework Envelope Check<br/>(outcome, summary, contract_id)"]
        V2["2. Layer 2 JSON Schema Check<br/>(required role fields & types)"]
        V3["3. Mechanical Evidence Check<br/>(trace tool args, exit codes, git tree)"]
    end

    subgraph Board["PostgreSQL Board (JSONB)"]
        STORED["Accepted Typed Payload<br/>+ Receipt"]
    end

    subgraph RoleB["Role B (Next LLM or Mechanical Script)"]
        RENDER["Prompt Compiler:<br/>Inject Role A Payload +<br/>Append Role B Output Schema"]
        B_EXEC["Executes with<br/>Guaranteed Inputs"]
    end

    A_OUT --> V1 --> V2 --> V3 --> STORED --> RENDER --> B_EXEC
```

---

## 5. Contracts, Interfaces & Data Models

All cross-layer payloads use immutable **Pydantic v2** models (`ConfigDict(extra="forbid", frozen=True)`), and all subsystem boundaries are defined as Python `typing.Protocol` interfaces.

### 5.1 Hybrid ACP Adapter Hierarchy (Layer 3)

ACP serves as the shared transport inside `WorkerAdapter`, not a full replacement for it. Granular per-turn cache-hit accounting (`cachedReadTokens`, `cachedWriteTokens`, `thoughtTokens`) is still a Draft RFD in ACP, and subscription quota inspection is out-of-band. Each provider therefore pairs the shared ACP client with thin provider hooks:

```text
WorkerAdapter (Protocol)
├── AcpWorkerAdapter (uses official `agent-client-protocol` Python SDK)
│   ├── AntigravityAdapter  → launches `agy acp`; pre-flight quota via `agy usage --json`;
│   │                         native harvest hook (or headless `agy -p stream-json` fallback)
│   ├── ClaudeCodeAdapter   → launches `claude-agent-acp`; native harvest hook backfills exact
│   │                         cache read/write tokens from Claude's session JSONL on exit
│   └── (Phase 2: CodexAdapter, CopilotAdapter, LocalOpenCode/OllamaAdapter)
└── MechanicalPythonAdapter → direct subprocess runner for deterministic Python workers
```

### 5.2 Core Subsystems & Responsibilities

| Protocol Interface | Primary Methods | Key Invariants |
| --- | --- | --- |
| **`BoardStore`** | `claim_next_task()`, `post_message()`, `get_thread()`, `get_handoff()`, `park_for_quota()`, `transition_task()` | Atomic claiming via `FOR UPDATE SKIP LOCKED`; immutable append-only message log. |
| **`TelemetryStore`** | `record_run()`, `record_trace_events()`, `record_provenance()`, `embed_reasoning_chunks()`, `list_cache_cliffs()`, `search_reasoning()` | Lossless `JSONB` raw vendor logs; `pgvector` embeddings restricted strictly to reasoning, decisions, and handoffs (never raw compiler/test `stdout`). |
| **`ContractRegistry`** | `get_contract()`, `render_prompt_instructions()`, `validate_handoff()` | Loads versioned project contracts from `.harness/contracts/`; runs JSON Schema + pluggable Python `EvidenceChecker`s. |
| **`WorkerAdapter`** | `preflight_quota_check()`, `start_session()`, `send_prompt()`, `close_and_harvest()` | Negotiates ACP protocol version dynamically; enforces `session/request_permission` against `WorkerProfile`; stamps `session/update` events with a monotonic clock; merges native session logs on exit. |
| **`WorktreeManager`** | `acquire_cell()`, `inspect_working_tree()`, `commit_changes()`, `archive_dead_end()`, `release_cell()` | LLMs never run `git commit`; abandoned runs are preserved under `refs/harness/dead-ends/<run_id>` to keep `git branch` clean. |
| **`ProtocolGate`** | `evaluate_run()`, `detect_cache_cliff()`, `detect_thrash()` | Verifies `receipt.tree_hash == post_exit_tree_hash`; flags cache cliffs when `turn_gap_ms > cache_ttl_seconds`; trips circuit breakers on file-churn or command-retry storms. |
| **`Scheduler`** | `dispatch_next()`, `run_once()` | Orchestrates the sequential lifecycle and routes around `WAITING_QUOTA` states. |

### 5.3 Key Data Models

* **`TaskSpec`**: `id`, `title`, `prompt_body`, `prompt_hash`, `assigned_profile`, `contract_id`, `upstream_run_id`, `base_branch`, `scope_globs` (no-op in v1), `status`, `resume_after`.
* **`WorkerProfile`**: `name`, `provider`, `model`, `effort`, `allowed_tools`, `read_only`, `timeout_seconds`, `cache_ttl_seconds`, `max_repair_retries`, `config_hash`.
* **`HandoffEnvelope` (Layer 1)**: `contract_id`, `contract_version`, `outcome`, `summary`, `artifacts_modified`, `blockers`, `next_recommended_profile`, `payload: dict[str, Any]` (Layer 2).
* **`TraceEvent`**: `run_id`, `seq`, `kind` (`turn_start`, `reasoning`, `tool_call`, `tool_result`, `turn_end`, `usage`, `handoff`), `timestamp_utc`, `duration_ms`, `turn_gap_ms`, `payload`.
* **`GitProvenance`**: `run_id`, `task_id`, `base_commit_sha`, `result_commit_sha`, `dead_end_ref`, `config_hash`, `prompt_hash`.

---

## 6. Technologies & Tooling Stack

| Layer | Selected Technology | Rationale |
| --- | --- | --- |
| **Core Language & Typing** | Python 3.12+ & Pydantic v2 | Native ecosystem for scientific tooling, strict `extra="forbid"` validation, and zero-friction mechanical workers. |
| **Agent Transport** | `agent-client-protocol` (Official Python SDK) | Standardized stdio JSON-RPC client with Pydantic models and `asyncio` transport; covers Antigravity (`agy acp`), Claude Code, Codex, Copilot, and local ACP runners. |
| **Database & Search** | PostgreSQL 18 + `JSONB` + `pgvector` + `psycopg 3` | Single self-hosted engine covering relational telemetry, lossless document archive, full-text log search (`tsvector`), semantic reasoning search, and real-time `LISTEN/NOTIFY`. |
| **Agent Interfaces** | Core Python SDK + thin MCP Server & CLI shims | One source of truth for `harness validate` / `harness submit` injected directly into ACP sessions via `mcp_servers`. |
| **Workspace Isolation** | `git worktree` + custom git refs | Near-instant branch provisioning sharing one `.git` object store; hidden dead-end refs prevent garbage collection without branch clutter. |
| **Visualization (Read-Only UI)** | `Rich` CLI tail (`harness watch`) + `Marimo` reactive notebooks | Strictly read-only over PostgreSQL (`LISTEN/NOTIFY` for live terminal tailing). Marimo (git-diffable `.py` apps) provides interactive tables, nested `JSONB` trace drill-down, `pgvector` search, and ad-hoc scientific plotting with zero custom web-frontend maintenance. |

---

## 7. Open Design Areas — Prioritized by Definition Maturity

The items below are ranked from **least defined (highest priority to elaborate)** to **most defined**, forming the working roadmap to lock down before writing v1 code.

### Priority 1 — Least Defined (Design First)

1. **ACP Provider Hooks & Native Telemetry Harvest (`agy` & Claude Code)**
   * *What's undefined:* Exact ACP `session/set_config_option` mappings for model/effort selection on `agy acp` and `claude-agent-acp`, exact `agy usage --json` response schema for the Quota Governor, and the native session log file locations/parsers used to backfill granular cache-read vs. cache-write tokens on exit.
   * *Why P1:* Everything in the flight recorder and quota governor depends on reliable ACP event capture and native cache-token reconciliation.
2. **Project Contract Format (`.harness/contracts/`) & Evidence Rule DSL**
   * *What's undefined:* Concrete directory layout, YAML/JSON schema format for Layer 2 role contracts, how prompt templates bind upstream payloads, and how live vs. post-exit `EvidenceChecker` rules (e.g., matching wrapped command parameters/exit codes) are declared or registered.
   * *Why P1:* Required to build `harness validate` / `harness submit` and prove the two-layer protocol end-to-end.
3. **PostgreSQL 18 Physical Schema & `NOTIFY` Event Contract**
   * *What's undefined:* Exact DDL (tables, foreign keys, `JSONB` indexing strategy, `pgvector` HNSW index parameters, `receipts` table, and `LISTEN/NOTIFY` trigger payloads).
   * *Why P1:* The database is the spine connecting the scheduler, shims, flight recorder, and Marimo/CLI views.

### Priority 2 — Partially Defined (Elaborate Before v1 Freeze)

1. **Thrash Detection & Cache-Cliff Heuristics**
   * *What's undefined:* Concrete quantitative thresholds for file-churn loops, command-retry storms, and high reasoning-to-progress ratios, plus how `harness run-check` wraps slow commands to record receipts and offload long runs to mechanical workers.
2. **Worktree Dependency Cache Sharing & Cleanup Policy**
   * *What's undefined:* Standardized per-repo setup hooks for sharing immutable caches (`uv`, `pip`, `pnpm`, compiled build artifacts) inside a worktree without polluting `git status` or inflating `git write-tree` hashes.
3. **Reasoning Chunking & Embedding Pipeline**
   * *What's undefined:* Choice of local vs. API embedding model, chunking boundaries for long reasoning traces, and whether embedding runs synchronously post-exit or as a background mechanical worker.

### Priority 3 — Well-Defined / Deferred to Post-MVP

1. **Reusable Marimo Analysis Notebooks & `harness watch` UX**
   * *What's undefined:* Standard `.py` Marimo notebook templates for nested run/turn drill-down, cache-cliff timelines, and cross-model replay comparisons, plus the terminal layout for `harness watch`. Deferred until real Postgres telemetry exists to explore.
2. **Parallel Execution, Scope Locking & Merge Gating**
   * *What's undefined:* Path-glob conflict resolution rules, multi-cell worktree pooling, and automated rebase/merge coordinator workers. Explicitly deferred until sequential v1 is battle-tested.
