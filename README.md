# Botbattery

Gives one coding task to one AI worker in a container, checks the work itself, and commits it on a branch of its own.

The design and the plans are in [docs/vision](docs/vision), and the result of the last milestone is in
[run-report.md](docs/vision/run-report.md).

## Running a task with botbattery

Build the worker and check image once, in the dev container:

```bash
docker build --label botbattery.run=1 --tag botbattery-worker - < docker/worker.Dockerfile
```

**Token risk:** the worker can read its own token and, with an open network, send it away.
To accept that, set `accept_token_risk = "the worker can read its own token"` in
`~/.config/botbattery/config.toml`. The harness reads the token from the variable
`BOTBATTERY_WORKER_TOKEN` in its own environment:

```bash
read -rs BOTBATTERY_WORKER_TOKEN && export BOTBATTERY_WORKER_TOKEN  # paste the token
```

The contract (`.harness/contracts/`) must be committed, as it is read from the base commit:

```bash
botbattery run .harness/tasks/version-option.toml  # run a task, or continue after a stop
botbattery status                                  # show all tasks
botbattery cancel version-option                   # cancel a task
```

Accepted work is one commit on the branch `botbattery/<task>`, refused work is under
`refs/harness/rejected/<run>`, and transcripts and check logs are in `.botbattery/runs/`.
Read the whole diff (`git log -p HEAD..botbattery/<task>`), tests included, before you merge
with `git merge --no-ff botbattery/<task>`: the checks run tests the worker may have changed.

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
