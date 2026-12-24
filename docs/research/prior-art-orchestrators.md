# Prior art: orchestrators that run coding agents

2026-12-24. Versions read: Bernstein 4.1.3 on PyPI, main at 7dc7df288190; claude-squad main at 070eb9387c; container-use main at 3d952216c9; vibe-kanban main at 09576b3e65. Sources were read in repository source and issue trackers (read-only `gh`), not from READMEs, except where marked.

## What this changes for us

- **Done must mean a diff exists.** Bernstein counted a task done when its agent exited 0 with an untouched worktree; the empty-diff guard lived in a side path the normal run never reached ([Bernstein #8472](https://github.com/sipyourdrink-ltd/bernstein/issues/8472)). Our check must run on the normal path and compare the tree hash.
- **A timeout is not a failure.** Bernstein blocked merges and spawned repair agents when a gate only timed out ([#8475](https://github.com/sipyourdrink-ltd/bernstein/issues/8475)). Rerun once and record the rerun.
- **Never delete evidence during cleanup.** Bernstein removed worktrees holding the only copy of the agent log and uncommitted work ([#8470](https://github.com/sipyourdrink-ltd/bernstein/issues/8470)). claude-squad deleted a worktree when a transient git error made a dirty check fail ([#284](https://github.com/smtg-ai/claude-squad/issues/284)). Copy logs and salvage uncommitted work before removal.
- **Do not touch repo-wide state on start.** Bernstein ran `git stash clear` at startup, deleting the user's stashes ([#8485](https://github.com/sipyourdrink-ltd/bernstein/issues/8485)).
- **Stop when the ledger cannot be written.** Bernstein swallowed journal write errors and kept starting agents ([#8476](https://github.com/sipyourdrink-ltd/bernstein/issues/8476)). Our SQLite/JSONL write failure must halt new work.
- **Fail closed on config.** Documented `permission_mode` was read by nothing ([#7067](https://github.com/sipyourdrink-ltd/bernstein/issues/7067)). Unknown or unread keys must be errors, and a test must show each setting takes effect.
- **Key sessions by a stable ID, not the path.** Renaming a worktree broke Claude Code resume in vibe-kanban ([#2993](https://github.com/BloopAI/vibe-kanban/issues/2993)). Checkpoint after each unit of work, not after a batch ([Bernstein #8201](https://github.com/sipyourdrink-ltd/bernstein/issues/8201)).
- **Pass `--` before file names to git and reject `..`.** container-use had argument injection through file names ([#354](https://github.com/dagger/container-use/issues/354)) and path traversal ([#337](https://github.com/dagger/container-use/issues/337), [#379](https://github.com/dagger/container-use/issues/379)). Set the commit identity explicitly for each repo ([#256](https://github.com/dagger/container-use/issues/256)).

## Bernstein (sipyourdrink-ltd/bernstein)

- **Scheduling and state:** Python; per-task state in a task store; a hash-chained event journal and ledger (source: `core/tasks/task_lifecycle.py`, `core/admission/rate_limit.py`). Crash recovery is partial: a checkpoint is written only after a whole layer finishes, so a killed runner repeats side effects ([#8201](https://github.com/sipyourdrink-ltd/bernstein/issues/8201)). A live agent can lose its claim at 15 minutes ([#8468](https://github.com/sipyourdrink-ltd/bernstein/issues/8468)).
- **Done check:** Completion uses declared completion signals; `llm_judge` signals go to an LLM. Source does not show a tree-hash comparison for completion; `workspace_hash` is used only for warm/cold checkpoint decisions (`task_lifecycle.py` around line 678). An empty diff can pass ([#8472](https://github.com/sipyourdrink-ltd/bernstein/issues/8472)).
- **Isolation:** Default backend `worktree` shares the host filesystem and network ([docs/architecture/sandbox.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/sandbox.md)). Docker, microVM, E2B and Modal backends exist. I did not check which environment variables reach agents.
- **Permissions:** Four modes (`bypass`, `plan`, `auto`, `default`). `bypass` skips the approval gate at task completion except for protected files ([docs/architecture/permission-modes.md](https://github.com/sipyourdrink-ltd/bernstein/blob/main/docs/architecture/permission-modes.md)). Config-file selection was broken ([#7067](https://github.com/sipyourdrink-ltd/bernstein/issues/7067)).
- **Tokens, quota:** Rate limits decay from recorded 429 timestamps, a pure function of the ledger, so replay is deterministic (`core/admission/rate_limit.py` docstring). Token capture failed for one adapter, recording 0 tokens and $0 ([#8077](https://github.com/sipyourdrink-ltd/bernstein/issues/8077), [#8075](https://github.com/sipyourdrink-ltd/bernstein/issues/8075)).
- **Failures in practice:** #8472, #8475, #8470, #8469 (a failed gate started two agents on one task), #8468, #8485, #8476, #7067, #8201. Most were reproduced by the maintainers on one commit, bb74b3671.

## claude-squad (smtg-ai/claude-squad, Go)

- **Scheduling and state:** Each session is a tmux pane plus a git worktree. State is a JSON file (`session/storage.go`). Resume after reboot was a reported request ([#212](https://github.com/smtg-ai/claude-squad/issues/212)).
- **Done check:** None found; it trusts the agent's diff in the worktree.
- **Isolation:** One worktree per session on a new branch, on the same `.git` (`session/git/worktree_ops.go`).
- **Permissions:** A `-y` auto-accept flag exists ([#222](https://github.com/smtg-ai/claude-squad/issues/222)); it was reported not to work ([#151](https://github.com/smtg-ai/claude-squad/issues/151), closed).
- **Tokens, quota:** Not found in what I read.
- **Failures in practice:** [#284](https://github.com/smtg-ai/claude-squad/issues/284) (worktree deleted after a failed dirty check), [#144](https://github.com/smtg-ai/claude-squad/issues/144) (checkout committed and pushed without saying so), [#103](https://github.com/smtg-ai/claude-squad/issues/103) (chat history lost on resume), [#266](https://github.com/smtg-ai/claude-squad/issues/266) (prompt sent before the CLI was ready).

## container-use (dagger/container-use, Go)

- **Scheduling and state:** Each environment is a container plus a git branch in a repo-local state directory; the agent works through MCP tools (`environment/environment.go`).
- **Done check:** None found; changes are applied by the user through `merge`/`apply`.
- **Isolation:** Containers via Dagger. Git remote URLs and fork paths were not sanitised ([#379](https://github.com/dagger/container-use/issues/379)).
- **Permissions:** Not checked.
- **Tokens, quota:** Not checked.
- **Failures in practice:** [#354](https://github.com/dagger/container-use/issues/354) (argument injection), [#337](https://github.com/dagger/container-use/issues/337) (path traversal), [#248](https://github.com/dagger/container-use/issues/248) (shallow clones fail), [#323](https://github.com/dagger/container-use/issues/323), [#256](https://github.com/dagger/container-use/issues/256).

## vibe-kanban (BloopAI/vibe-kanban, Rust)

- **Scheduling and state:** Kanban board with worktree workspaces; sessions tied to Claude Code's on-disk project path.
- **Done check:** Relies on the executor's exit signal. Claude Code sessions stuck in "running" because the executor returned no exit signal ([#2495](https://github.com/BloopAI/vibe-kanban/issues/2495)).
- **Isolation:** One worktree per workspace (`crates/executors`, read only via issue text).
- **Permissions:** Not checked.
- **Tokens, quota:** Requested per-workspace cost tracking ([#3110](https://github.com/BloopAI/vibe-kanban/issues/3110), closed). Users report a change to how `claude -p` is billed ([#3417](https://github.com/BloopAI/vibe-kanban/issues/3417)).
- **Failures in practice:** [#2993](https://github.com/BloopAI/vibe-kanban/issues/2993), [#2495](https://github.com/BloopAI/vibe-kanban/issues/2495), [#2564](https://github.com/BloopAI/vibe-kanban/issues/2564) (stray empty file blocks diff and merge), [#3274](https://github.com/BloopAI/vibe-kanban/issues/3274) (cannot delete old workspaces).

## Not verified

- Bernstein's "deterministic scheduling" and "byte-identical receipts" come from its PyPI summary. I did not check them.
- Whether Bernstein's Claude adapter records real token counts. I read only the OpenAI-adapter issue.
- The claim that `claude -p` draws from a separate credit pool from 15 June 2026 is from vibe-kanban issue text. I did not check Anthropic's documentation.
- Environment-variable and credential passing in Bernstein's worktree backend, and the permission behaviour of claude-squad and container-use.
- OpenHands, SWE-agent and other tools were not studied in depth.
