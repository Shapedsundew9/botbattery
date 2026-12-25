# Botbattery

Gives one coding task to one AI worker in a container, checks the work itself, has a second worker review it, and commits
it on a branch of its own.

The design and the plans are in [docs/vision](docs/vision), and the result of the last milestone is in
[run-report.md](docs/vision/run-report.md).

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
| `models.coder` | none, required | the model that does the work |
| `models.reviewer` | none, required | the model that reviews the work |
| `repairs.checks` | 1 | repairs after failed checks, 0 to 5 |
| `repairs.review` | 1 | repairs after a review, 0 to 5 |
| `quota.five_hour` | 20 | no run starts with this percentage or less of the five-hour limit left |
| `quota.week` | 10 | the same for the week |
| `quota.interval_seconds` | 600 | seconds between two readings while waiting, 60 to 86400 |
| `quota.plan_limit_rounds` | 3 | runs in a row that may end at the plan limit before a human must look, 1 to 100 |
| `approval` | `phase` | `phase` or `package` |
| `accept_token_risk` | none | the text above, to allow a Claude worker |
| `tests` | `["tests/**"]` | where the tests are |

`approval` and `tests` are only read and checked so far. Later versions will use them.

### Running a task

The contract (`.harness/contracts/`) must be committed, as it is read from the base commit:

```bash
botbattery run .harness/tasks/version-option.toml  # run a task, or continue after a stop
botbattery status                                  # show all tasks
botbattery cancel version-option                   # cancel a task
```

Work that passed its checks is judged by a fresh reviewer: a second worker with its own container, its own clone and the
reviewer's model. It approves or asks for changes. The worker of the task then gets the findings, its repair passes the
checks again, and a new reviewer judges it. A reviewer that gives no answer is replaced once.

Refused work (checks or a review that still object after the repairs, a blocked worker, a reached limit) leaves the task
in the state `waiting_human`. Look at the reason, then try again with `botbattery run <task file> --retry`.

Accepted work is one commit on the branch `botbattery/<task>`, refused work is under
`refs/harness/rejected/<run>`, and transcripts and check logs are in `.botbattery/runs/`.
Read the whole diff (`git log -p HEAD..botbattery/<task>`), tests included, before you merge
with `git merge --no-ff botbattery/<task>`: the checks run tests the worker may have changed.

### Waiting for quota

Before each run, the harness reads the plan quota. If too little is left, or it cannot be read,
the task is parked in the state `waiting_quota`. The harness keeps running and reads again after
each interval, without end. A run that hits the plan limit saves its work and is parked too; after
`quota.plan_limit_rounds` such runs in a row the task waits for a human instead.
You can stop a waiting harness with Ctrl-C and run the same command later, or use `cancel`.

### Database upgrades

A newer botbattery upgrades `.botbattery/harness.db` at the next `botbattery run`. It first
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
