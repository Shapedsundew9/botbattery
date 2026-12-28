# Botbattery

Gives one coding task to one AI worker in a container, checks the work itself, has a second worker review it, and commits
it on a branch of its own. A contract can leave out the second worker's review, or allow a result without changed files.

The design and the plans are in [docs/vision](docs/vision). [plan.md](docs/vision/plan.md) says where the project is, and the
result of the last milestone is in [phase4-decisions.md](docs/vision/phase4-decisions.md).

## Running a task with botbattery

Build the worker and check image once, in the dev container:

```bash
docker build --label botbattery.run=1 --tag botbattery-worker - < docker/worker.Dockerfile
```

**Token risk:** the worker can read its own token and, with an open network, send it away.
To accept that, set `accept_token_risk = "the worker can read its own token"` in the project's
`.harness/project.toml` and commit it. The harness reads the token from the variable
`BOTBATTERY_WORKER_TOKEN` in its own environment:

```bash
read -rs BOTBATTERY_WORKER_TOKEN && export BOTBATTERY_WORKER_TOKEN  # paste the token
```

Your own file `~/.config/botbattery/config.toml` has one key, `image` (default `botbattery-worker`).

### Project settings

`.harness/project.toml` holds what the project decides. It is read from the task's base commit,
so commit it. Unknown keys are errors.

| Key | Default | Meaning |
| --- | --- | --- |
| `workers.<name>.kind` | none, required | the kind of a worker: `claude`, an agent, or `python`, [a script](#a-script-as-a-worker) |
| `workers.<name>.model` | none | the model of an agent; required for `claude`, not allowed for a script |
| `workers.<name>.script` | none | the script, as a path from the repository root; required for `python`, not allowed otherwise |
| `workers.<name>.five_hour` | 20 | no run starts with this percentage or less of the five-hour limit left; not for a script |
| `workers.<name>.week` | 10 | the same for the week |
| `roles.coder` | none, required | the name of the worker that does the work |
| `roles.reviewer` | none, required | the name of the worker that reviews the work, where the contract asks for it |
| `repairs.checks` | 1 | repairs after failed checks, 0 to 5 |
| `repairs.review` | 1 | repairs after a review, 0 to 5 |
| `quota.interval_seconds` | 600 | seconds between two readings while waiting, 60 to 86400 |
| `quota.plan_limit_rounds` | 3 | runs in a row that may end at the plan limit before a human must look, 1 to 100 |
| `approval` | `phase` | `phase`, or `package` to have a phase stop after every package |
| `accept_token_risk` | none | the text above, to allow a Claude worker |
| `tests` | `["tests/**"]` | where the tests are; the report of a phase names the changed ones |

A file in the old form, with `models.coder` and `models.reviewer` in place of `workers` and `roles`, still works: it means two workers of the kind `claude` with those models, and `quota.five_hour` and `quota.week` as their thresholds.

### Running a task

The contract (`.harness/contracts/`) must be committed, as it is read from the base commit:

```bash
botbattery run .harness/tasks/version-option.toml  # run a task, or continue after a stop
botbattery status                                  # show all tasks
botbattery cancel version-option                   # cancel a task
```

A task file can name the worker that does the task, in place of the one of `roles.coder`, so that the tasks of one
phase can have different workers. The reviewer stays that of `roles.reviewer`, and the kinds of all workers in
`.harness/project.toml` must still be known. The old form names no workers.

```toml
id = "version-option"
worker = "writer"      # [workers.writer] of .harness/project.toml
```

A contract can also declare a message: fields that the worker of a task must hand in with its submission.

```toml
[message.duration_ms]
type = "number"
description = "How long the slowest query took."

[message.sources]
type = "texts"
description = "Where each figure comes from."
required = false
pattern = "https://.+"
max_length = 300
max_items = 10
```

There are at most 20 fields. A name is a lower-case letter and up to 39 more of `a-z`, `0-9` and `_`.

- `type`: `text`, `integer` (at most 2**53 in size), `number` (finite), `boolean` or `texts` (a list of texts).
- `description`: one line of at most 500 characters. It is all that the worker learns of the meaning.
- `required`: default `true`. It applies when the worker says that it is done; a blocked worker may leave all out.
- `pattern`: a Python regular expression of at most 500 characters that the whole text, or each text of a list, must
  match. Only for `text` and `texts`.
- `max_length`: characters of one text, 1 to 20000, default 1000. Only for `text` and `texts`.
- `max_items`: texts of a list, 1 to 100, default 20. Only for `texts`.

A text may not be blank, `null` is never a value (leave an optional field out) and unknown fields are refused. As JSON
the whole message has at most 50,000 characters. The patterns of one submission get 5 seconds together; a text that
is not decided by then is refused. A violation goes back to the worker, which can repair it. The accepted message is
stored with the receipt, without the secrets, and the reviewer is asked to judge it. The harness checks the form of a
message, not whether it is true.

Two keys of a contract, both `true` by default, stand next to `[message]`. They go before the first `[...]` table of the
file, and each works without the other and without `[message]`. The checks always run.

```toml
files_must_change = false
ai_review = false
```

- `files_must_change = false`: a worker may say that it is done without changing a file, for a task whose result is a
  message. The commit on the branch then has the tree of its base. You give up the one sign that the harness sees by
  itself that something was done: a worker that did nothing is accepted if it submits and the checks pass, and checks
  that passed before the task will pass again. Every other rule on files stays.
- `ai_review = false`: passed checks are enough to commit, and no reviewer runs or needs quota. You give up every
  judgment that your checks do not make: wrong or unmet parts of the task, weakened tests, and whether the message is
  true. Nobody but you looks at the work.

Unless its contract says `ai_review = false`, work that passed its checks is judged by a fresh reviewer: a second worker
with its own container, its own clone and the reviewer's model. It approves or asks for changes. The worker of the task
then gets the findings, its repair passes the checks again, and a new reviewer judges it. A reviewer that gives no
answer is replaced once.

Refused work (checks or a review that still object after the repairs, a blocked worker, a reached limit) leaves the task
in the state `waiting_human`. Look at the reason, then try again with `botbattery run <task file> --retry`.

Accepted work is one commit on the branch `botbattery/<task>`, refused work is under
`refs/harness/rejected/<run>`, and transcripts and check logs are in `.botbattery/runs/`.
That is a Git ref, not a folder: see the work with `git show refs/harness/rejected/<run>`.
Read the whole diff (`git log -p HEAD..botbattery/<task>`), tests included, before you merge
with `git merge --no-ff botbattery/<task>`: the checks run tests the worker may have changed.

### A script as a worker

A worker can be a Python script of the repository instead of an agent. Its task goes through the same contract,
checks, review and record. A script has no model and no quota, and it cannot review.

`.harness/project.toml`:

```toml
[workers.measure]
kind = "python"
script = "tools/measure.py"

[workers.judge]
kind = "claude"
model = "<model>"

[roles]
coder = "judge"       # tasks that name no worker
reviewer = "judge"
```

(A `claude` worker also needs `accept_token_risk`. A script needs neither that nor a token; with
`ai_review = false` in the contract no reviewer runs, but the kind of `roles.reviewer` is still built.)

The task file, say `.harness/tasks/measure.toml`:

```toml
id = "measure"
title = "Count the lines"
contract = "code"
prompt = "Write the number of lines of README.md to data/lines.csv."
worker = "measure"
```

The script, `tools/measure.py`, committed, as it is read from the base commit:

```python
import json
import sys
from pathlib import Path

task = json.load(sys.stdin)
count = len(Path("README.md").read_text(encoding="utf-8").splitlines())
Path("data").mkdir(exist_ok=True)
Path("data/lines.csv").write_text(f"lines\n{count}\n")
print(f"counted {count} lines", file=sys.stderr)  # notes go to standard error
json.dump({
    "outcome": "done",
    "summary": f"README.md has {count} lines.",
    "files_changed": ["data/lines.csv"],
    "contract_version": task["contract_version"],
}, sys.stdout)
```

**Input**, one JSON object on standard input: `version` (1), `task` (its id), `title`, `prompt`, `contract` (its name)
and `contract_version`.

**Output**, one JSON object on standard output, with nothing but white space around it: what an agent gives to
`submit`, that is `outcome` (`done` or `blocked`), `summary`, `files_changed`, `contract_version`, and `decisions` and
`message` where they apply. At most 4 MiB. So nothing else may be printed there: notes belong on standard error, of
which the first 1 MiB is kept in `.botbattery/runs/<run>.stderr.log`.

**The container** has the run's clone at `/work`, which is the working folder, so that the script can import the
modules next to it. It runs `python3` of the worker's image. It has no network and no credential, only `/work`, `/tmp`
and its home can be written, and Python writes no bytecode. The limit of time is that of the contract.

**Failure.** The run is refused and the task waits for a human if the script ends with an exit code other than 0
(what it printed is then not submitted; the reason has the last lines of standard error), prints nothing or no JSON
object or too much, has its submission refused, or takes too long. If Docker cannot run it, the run is interrupted,
as for an agent.

**There is no repair.** A script is started once in a run, as it would do the same again. If the checks or the
reviewer object, the run is refused, whatever `repairs` says. `botbattery rerun` does not apply to it, as there is no
model to change.

A script that a worker may not change belongs under a `protected` path of the contract, or an agent's task can
rewrite what a later task runs.

### Running a phase

A phase runs several tasks in order, each on the commit of the one before, without you in between.
Its file names the task files, as paths from the repository root, and the exit checks, which have
the form of the checks of a contract:

```toml
id = "approval"
title = "Approval step"
tasks = [".harness/tasks/a.toml", ".harness/tasks/b.toml"]

[[checks]]
name = "unit"
command = ["python", "-m", "unittest", "discover", "-s", "tests"]
timeout_seconds = 900
```

```bash
botbattery phase .harness/phases/approval.toml             # start it, or go on after a stop
botbattery phase .harness/phases/approval.toml --continue  # go on with a phase that waits
```

A new phase starts at `HEAD` and needs a clean working tree. The phase file, the task files, the
contracts and the settings are read from that commit, so commit them. A task of a phase has no
`base`, and no ID may be in use. To go on, the phase file and the task files must still be as
they were; `HEAD` may have moved. After Ctrl-C or a crash, run the same command again.

The phase stops and waits for you:

- after every package, if `approval` is `package`: look at the work, then use `--continue`;
- when a package waits for a human, or an exit check does not pass: `--continue` tries again. A
  package starts anew, without the refused work. What the last review asked for, and the
  command that shows the work, are printed and are in the report;
- when its branch cannot be created: remove what is in the way, then use `--continue`.

A rejected or cancelled package rejects the phase. To cancel, use `botbattery cancel` with the
task ID of the package. After the last package the exit checks run on its commit; if all pass,
the branch `botbattery/<phase>` is created there.

| Exit code | Meaning |
| --- | --- |
| 0 | accepted |
| 1 | rejected |
| 2 | error |
| 3 | waiting for you |
| 4 | another harness is running |
| 130 | stopped |

Each time the phase stops or ends, `report.md` and `report.json` are written to
`.botbattery/phases/<phase>/`: each package with its outcome, changed tests, the worker's decisions and message, whether
an AI review was left out, runs, checks, tokens and cost, and whether the transcripts are whole. A cost or count that is
not known is shown as unknown or incomplete.
A run of a script has no model, tokens or cost: the report says `none`, and sums leave such runs out.

### Approving a phase

```bash
botbattery show approval     # read what the finished phase would bring
botbattery approve approval  # read it, type yes, and it is merged
```

`show` prints the phase's commits, the changed files and the whole diff. Changed tests come first:
the checks of the phase ran with them, so a weakened test can make wrong work pass.

`approve` prints the same and merges with `--no-ff` into the checked-out branch, only after a typed
`yes`. The merge commit has your own name. No hook of the repository runs and nothing is pushed.
It refuses, before the text and again after the `yes`:

- input that is not a terminal, a detached `HEAD`, or no `user.name` or `user.email`;
- a phase branch that is gone or not at the accepted commit, or a `HEAD` without the phase's base;
- a tree that is not clean, or an unfinished merge;
- files marked `assume-unchanged`, changed paths marked `skip-worktree`, or ignored files in the way;
- a merge with conflicts.

Exit codes: 0 merged, or merged already; 1 not merged, as the answer was not `yes`; 2 refused or
an error.

### Importing token use

```bash
botbattery import <session> --package WP-1 WP-2 [--since 2026-12-26T09:00Z] [--until ...]
botbattery import --runs
```

`import` copies token use into tables of `.botbattery/harness.db`, the ledger.

The first form takes a Claude Code session of this repository and its subagents. The whole session
is stored. `--package` names the packages that share the cost of the requests from `--since` up to,
not including, `--until`, in equal parts. A time without a zone is UTC. Importing again replaces
what was stored; the same period replaces its packages, and another period must not overlap it.

The second form takes the transcript of every run that has ended. Its cost counts for its task.

Stored are the time, model, token counts and cost of each request (cost at API list price), and for
each result of a tool the tool's name, the length of the result and the files named in the call that
Git tracks. Not stored are message content, the text of a command or a result, and any other path.
Runs of a script are passed over, as they have no tokens.

### Explaining token use

```bash
botbattery explain                                        # everything in the ledger
botbattery explain WP-1 WP-2 --since 2026-12-26T09:00Z --json
```

`explain` reads the ledger and changes nothing. A package gets an equal part of each request that
it shares with others. Without names, requests of no package are listed as `(no package)`.
The runs of scripts that have ended are counted in a section of their own, with or without an import.

- **Cost:** what each package cost, by role (lead, coder, reviewer, other), split into cache
  writes, cache reads, input and output, and what went into runs that were not accepted.
- **Context:** the sources by cost with their first and largest input, the characters that each
  tool returned, and the ten files with the most characters and how often they were read again. A
  result that names several files is divided equally among them.
- **Cache:** by role, the tokens that had to be written to the cache again, after a wait longer
  than the cache lives or for another reason, what that cost, and what writes and reads would have
  cost with the other lifetime (five minutes or one hour).

Costs are at API list price. If today's prices no longer match the stored costs, `explain` says to
import again.

### Running a task again and comparing

```bash
botbattery rerun add-login --coder <model>                # makes add-login-rerun-1
botbattery compare add-login add-login-rerun-1 [--json]
```

`rerun` runs a task that has ended, or waits for a human, once more with another model for the
coder. The new task has the same title, base commit, contract, prompt and limits, and a branch of
its own. The settings are those of the base commit, so the reviewer's model stays. The first task,
its runs and its branch stay as they are, and nothing is merged. After a kill, the same command
goes on with the re-run that has not ended.

`compare` sets the figures of tasks side by side, and names the recorded inputs that differ and
those that are not recorded. Compared are the base commit, the contract and its file, the project
file, the prompt, the limits, the coder's and the reviewer's model, and, of all runs of a task, the
worker kind, the worker image and botbattery (its version and a hash of its code). It changes nothing and names no winner. For the number of requests,
run `botbattery import --runs` first.
For a script, the coder is shown as `script <path>`, and tokens, cost and requests count the other runs only, or are `none`.

One re-run is an indication and no proof: a model does not do the same twice.

### Waiting for quota

Before each run, the harness reads the plan quota, of the coder's worker only if the contract says `ai_review = false`.
If too little is left, or it cannot be read, the task is parked in the state `waiting_quota`. The harness keeps running
and reads again after each interval, without end. A run that hits the plan limit saves its work and is parked too; after
`quota.plan_limit_rounds` such runs in a row the task waits for a human instead.
You can stop a waiting harness with Ctrl-C and run the same command later, or use `cancel`.

### Database upgrades

A newer botbattery upgrades `.botbattery/harness.db` at the next `botbattery run`; `import`
upgrades it too. It first
writes a backup of the old database next to it, as `harness.db.v<old version>.bak`. `status` does not
upgrade, and says so.

## Project Structure

```text
.
├── .harness/          contracts and task files
├── docker/            the image of the worker and its checks
├── docs/              vision, plans, research and instructions
├── scripts/           one-off utilities and the demonstration
├── spikes/            throwaway experiments of milestone 1
├── src/
│   ├── botbattery/    the harness and the `botbattery` command
│   └── tools/         guards and reports for working on this repository
└── tests/
```

## Development

```bash
.venv/bin/python -m pip install --editable '.[dev,spikes]'
.venv/bin/python -m unittest discover -s tests
.venv/bin/python scripts/m2_demo.py   # the same path with real containers, without a model
```

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE) for details.
