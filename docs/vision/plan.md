# Botbattery: draft changes, and a plan that produces the plans

Only the next milestone gets a detailed plan. Later ones hold a goal, an exit gate and open questions until we reach them.

## Where we are, 26 December 2026

- **M0 to M4 are done** and merged into `main`. The flight recorder is M4: `botbattery import`, `explain`, `rerun` and `compare`.
- **Next: the plan of phase 5, "any worker in any role".** Its goal and gate, and the questions of phase 6, are in the [strategic backlog](strategic-planning-backlog.md).
- **The vision was corrected first.** It had drifted from the original draft towards a coding pipeline for Claude ([review](../history/vision-drift-review.md)).
- This file is the plan approved on 24 December 2026. Only this section, the milestones and the notes marked *done* or *Since then* are newer.

## What I would change in the draft

- **Order the two products.** Build the orchestrator first and the analysis later, but save raw transcripts from the first run because they can't be recovered.
- **Replace "deterministic replay" with "re-run from recorded inputs".** Model output won't repeat exactly.
- **Fix the receipt hash.** In my test, plain `git write-tree` missed unstaged and new files. Staging into a temporary index caught both.
- **Treat a worktree as a workspace, not a security boundary.** Workers would inherit `GITHUB_TOKEN` and about 15 other secrets, and share `.git`. Add an environment allowlist and test container isolation.
- **Load contracts from the base commit,** so a worker can't edit the rules that judge it. The harness also runs the tests itself, because a valid schema doesn't prove correct work.
- **Use SQLite plus JSONL files (agreed).** Revisit Postgres and pgvector at M4, when we have real queries. *Since then:* revisited at M4, and SQLite stays (D-6 in [architecture.md](architecture.md)).
- **Add what is missing:** crash recovery, cancellation, spend limits, human approval points and success measures.
- **Keep one fixed worktree path.** Claude Code's cached prefix includes the directory and git status, so a new path per task starts cold.
- **Defer thrash and cache-cliff rules** until recorded runs can set the thresholds.
- **Update the "undefined" items.** `agy usage --json` already returns remaining fraction and reset time per limit. Claude's logs split cache reads and writes. [ACP token fields are still draft](https://agentclientprotocol.com/rfds/end-turn-token-usage), so log harvesting stays.
- **Tidy up:** "Layer 2" has two meanings, section 7 is misnumbered, and the draft says Python 3.12+ while the repo requires 3.14.

## Milestones

- **M0, Research and reframe (done):** learn from existing tools, then correct the design. We build our own (agreed). Detailed below.
- **M1, Spikes (done):** throwaway code against `claude-agent-acp` to test token capture, permission enforcement, MCP submit, same-session repair and worker isolation. *Gate: each has a recorded pass or fail.* Met: four passed, and isolation failed on the worker's token, a risk you accepted ([record](phase1-decisions.md)).
- **M2, Walking skeleton (done):** one task, one agent, one worktree, a checked receipt, a commit and a saved transcript. *Gate: a real botbattery change lands, and killing the harness mid-run is recoverable.* Met ([report](run-report.md)).
- **M3, Use it on itself (done):** add quota parking and a coder-to-reviewer handoff, both on Claude. *Gate: it runs one phase now driven by the `.shared` phase-implementation prompt.* Met with the phase that built the approval step ([record](phase3-decisions.md)).
- **M4, Flight recorder (done):** storage decision, notebooks and cross-model comparison. The Antigravity adapter and its spikes wait until you allow Gemini use. Parallel workers stay in the backlog.
  - **Built:** a ledger of token use, `explain` for cost, context and cache loss, and `rerun` with `compare` for models. The [plan](phase4-plan.md) narrowed the goal to these questions, and also made building cheaper (WP-4.0).
  - **Gate:** its five conditions are met, and one item of the checklist holds only in part, which you accepted ([record](phase4-decisions.md)).
  - **Not built:** notebooks (TB-18) and rules for thrashing and cache loss (TB-17).
- **M5, Any worker in any role:** a spike of `agy`, a worker named for each role, a Python worker and the Antigravity adapter. *Gate: in one real phase Gemini reviews Claude's work and a Python worker completes a task, and the engine names no vendor.*
- **M6 and later, The project defines the roles:** take the fixed coder and reviewer, and all that assumes code, out of the harness.

## The loop that creates each plan

1. Research the milestone's open questions, recording each in `docs/research/` with sources, versions, date, verdict and what it changes.
2. Update the architecture and its decision log, then generate `docs/vision/phase<N>-plan.md` with your existing `phase-plan` prompt. You approve it before any code.
3. Build, run the gate, write down what we learned, and revise the later milestones.

## Who does the work

Claude only for now; no Gemini or `agy` runs. *Since then:* `agy` is allowed for phase 5, if its credential is protected. Prices are [input/output per million tokens](https://platform.claude.com/docs/en/about-claude/pricing). On your Pro plan, treat them as a rough guide to quota use.

- **Opus 5.6 High, the orchestrator ($4/$20):** design, work-package briefs, gates and reading diffs. It doesn't do bulk reading or routine coding.
- **Haiku 5.5 ($0.10/$0.50):** source extraction, repo sweeps, log summaries and mechanical docs. Keep prompts under 100,000 tokens, because the price is five times higher above that.
- **Sonnet 5.6 ($2/$10):** spikes and implementation, one work package at a time. A separate fresh Sonnet session reviews each package.
- **Scripts, no model:** tests, lint, hashes, commits and usage reports.
- **Escalation:** one repair in the same session, then a fresh session one tier up with the brief, diff and failure. Research can run in parallel; code stays sequential.

## Keeping the cache warm

- **Fix the setup per session:** same model, tools and MCP servers throughout, and no CLI upgrades mid-milestone. [Changing these can force a full re-read](https://code.claude.com/docs/en/prompt-caching).
- **Start small.** This session's first request wrote about 37,500 tokens to cache. Workers get a short brief, only the tools they need, and no `CLAUDE.md` unless the task needs it; the brief carries any repo rules that apply.
- **Match cache life to the job.** Subagents default to 5 minutes. Keep that for research, and use 1 hour for implementers we expect to resume.
- **Resume only while warm.** After expiry, start fresh from the brief and diff instead of paying for the whole history again.
- **Don't let agents wait on slow commands.** Scripts run them and return a short result.
- **Measure it.** A small script reads tokens, cache reads and writes, and model from the logs for each work package. Routing changes at each gate follow that data, and the script becomes the first piece of the flight recorder.

## Quota guard

- **Check before and after every work package** with `claude -p "/usage" --output-format json`. I tested it: it reports both limits and uses no tokens.
- **Pause at 20% of the five-hour window or 10% of the week remaining,** whichever comes first. Start nothing new, let running turns finish, commit, and write a short checkpoint.
- **Sleep in a background script, not in the model.** It rechecks every 10 minutes, so it notices either the scheduled refresh or your manual reset, then wakes the session. The launch command also lengthens `/goal` check-ins, which would otherwise wake Opus during a long pause.
- **Resume from the checkpoint.** The cache will usually have expired, so workers start fresh instead of reloading old sessions.

## M0 work, in a new session with you nearby (done)

1. **Opus writes, Haiku checks links and formatting:** split the draft into `vision.md`, `architecture.md`, `strategic-planning-backlog.md` and `technical-backlog.md` in `docs/vision/`, which your shared prompts already expect. Keep the original as history.
2. **Sonnet:** add pinned worker definitions in `.claude/agents/`, the quota guard and the usage script, with tests. Block `git push` in the project settings.
3. **Haiku in parallel, Opus judges:** study prior art for ideas and mistakes to avoid, not to adopt. [Bernstein](https://pypi.org/project/bernstein/) already has deterministic scheduling, worktrees and merge gates. [OpenHands' ACP client](https://docs.openhands.dev/sdk/guides/agent-acp) records cached tokens but auto-approves permissions. Also check [Claude plan rules](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan), which have shifted this year.
4. **Opus:** write the M1 plan, the M2 scope and limits, `docs/vision/run-brief.md`, and the launch command and prompt in `docs/vision/run-prompt.md`.
5. **Rehearse:** run one tiny work package through a Sonnet worker, review, tests and commit, plus a simulated quota pause and wake, to flush out permission prompts. *Gate: you approve the M1 plan, M2 scope and run brief.*

**Installs:** established packages only, declared in `pyproject.toml` with versions pinned for ACP. Existing orchestrators are read as source, not installed.

## Unattended run, in a second new session (done)

- **Scope:** M1, then M2 only if the spikes it depends on pass. This replaces your M2 plan approval with the scope you approve at the end of M0. It stops before M3.
- **Limits:** a local branch only, with no push, merge, publishing or changes to `.shared`. Your uncommitted `devcontainer.json` edit stays untouched.
- **When stuck:** record the question and a reversible choice in the phase decisions file and carry on. If a choice can't be reversed, skip that package and do the next independent one.
- **On return:** `docs/vision/run-report.md` lists gates with evidence, decisions for you, failures, and token and cache use per package.
