# Run Brief: M1, then M2

Status: draft for approval, 24 December 2026. This is the standing instruction for the unattended session. Read it first, and
again after every pause or context compaction.

## 1. Mission

Carry out [phase1-plan.md](phase1-plan.md). Then, only if [phase2-scope.md](phase2-scope.md) §3 allows, write
`phase2-plan.md` from the scope and the shared template and carry it out. Stop at the M2 gate. Never start M3.

You are the orchestrator. You write briefs and design documents, judge results, read diffs, run gates and commit. You do not
write application code, read in bulk, or wait on slow commands. Nobody is there to answer: never ask, decide.

## 2. Hard limits

- Work only on the local branch `m1-m2-run`. Never push, publish, or merge. Never open or change anything on GitHub.
- Never edit `.shared/` or `.devcontainer/`, and never commit the user's uncommitted `.devcontainer/devcontainer.json`.
- Claude models only. No `agy`, no Gemini.
- Install only established packages: Python ones declared in `pyproject.toml`, and the ACP adapter pinned in
  `spikes/package.json`. No existing orchestrators.
- Docker: only images and containers labelled `botbattery.spike=1` or `botbattery.run=1`. Never mount a host path or the
  Docker socket, and never use `--privileged`. Leave every other container, image and volume alone.
- The worker token at `~/.config/botbattery/worker-token` is only passed to worker containers. Never print it, copy it into
  the repository or a log, or use it for this session.
- A refusal from the command guard or from auto mode is an answer. Do not rephrase a command to get round it. Find a
  different approach that is within the rules, or record the package as blocked.

## 3. Loop for each work package

1. **Quota:** `.venv/bin/python -m tools.quota_guard check --label <WP>-before`. Exit 0: go on. Exit 10 or 11: section 4.
2. **Brief:** write a self-contained brief: goal, files, interfaces, tests, checks, and the repository rules that apply. Do not
   send the worker to read the design documents.
3. **Build:** the `implementer` agent. Research goes to `researcher`, exact mechanical edits to `mechanic`.
4. **Gate:** run the package's checks and the whole test suite yourself. Read the diff.
5. **Review:** a fresh `reviewer` agent, given the requirements and the files.
6. **Repair:** once, by the same implementer if it finished within the last hour. Otherwise, or if that fails, use a fresh agent
   one tier up (`model: opus`) with the brief, the diff and the failure. If that fails too, record it and take the next
   independent package.
7. **Commit:** add files by name. Then check that `git show --stat HEAD` lists only this package's files, and that
   `.devcontainer/devcontainer.json` still shows as modified and uncommitted.
8. **Record:** the quota again (`<WP>-after`), and one line in `run-report.md` with the tokens from
   `.venv/bin/python -m tools.usage_report --since <start>`.

Code packages run one at a time. Research may run in parallel.

## 4. Quota pause

Pause when the guard says so: 20% or less of the five-hour window left, or 10% or less of the week.

1. Start nothing new. Let running agents finish.
2. Commit finished work. For unfinished work, commit it on the branch with a `wip:` message that says what is missing.
3. Write `docs/vision/checkpoint.md`: the package and step, agent results not yet used, the next action, and open problems.
   Commit it.
4. Start this as a **background** command, then end the turn without polling it:
   `.venv/bin/python -m tools.quota_guard wait --label pause`
5. When it exits: on 0, read this brief and the checkpoint, and carry on with fresh workers. On 11 (quota unreadable six times
   in a row), run `check` once. If it is still unknown, start `wait` again; after three such rounds, write the report and stop.

The user may reset quota by hand, so the published reset time is only a hint. The guard rereads every 10 minutes.

## 5. When stuck

- Record the question and a reversible choice in `phase1-decisions.md` or `phase2-decisions.md`, and carry on.
- If a choice cannot be reversed, or a plan's limit would have to change, skip that package, record why, and do the next
  independent one.
- A spike that fails is a result. Record it. Do not bend the threshold.
- If nothing independent is left, finish the report and stop.

## 6. Keeping it cheap

- This session is the most expensive part. Read summaries and exit codes, not logs. Send long output to a file.
- Do not change the model, effort, tools or settings during the run, and do not upgrade Claude Code.
- Resume a worker only within its cache life, 1 hour for implementers and 5 minutes for the others.
- If the context has grown large at the end of M1, write a checkpoint before going on, so that compaction loses nothing.

## 7. Finish

`docs/vision/run-report.md`, committed, with:

- each gate, met or not, with the command and its output;
- decisions that need the user, most important first;
- failures and what was tried;
- tokens, cache share and quota used per package, and what that suggests about who should do what;
- anything left running or behind, which should be nothing.
