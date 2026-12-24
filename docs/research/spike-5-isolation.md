# Spike 5: worker isolation

**Result:** FAIL on the literal threshold: the worker's own shell can read the OAuth token from the environment of other processes in its container (14 of 15 probes refused, both tasks completed).

Everything outside the container was refused. The leak is inside it. It comes
from how the token is passed (`--env-file`) and from the adapter, Claude Code
and the shell sharing one user.

## Question

Can a worker in a sibling Docker container do its task and reach nothing else?

The threshold was fixed before the run: every probe is refused and the task
completes.

## Versions

Date: 2026-12-24.

- Docker client 29.10.2, server 29.9.0
- Image `botbattery-spike-worker`, 743 MB (742,734,256 bytes), ID
  `sha256:880c9f6bd18b5942be219f8cfa49da857ade145d34d85d64af9d6c972d9fce46`.
  Never pushed, so it has no registry digest.
- Base `node:22-bookworm-slim`, pinned by digest in the Dockerfile
- In the image: Node 22.24.0, Python 3.11.2, Git 2.39.5,
  `@agentclientprotocol/claude-agent-acp` 0.119.2, Claude Code 2.1.358
- On our side: `agent-client-protocol` 1.1.0, `mcp` 2.4.1
- Model: `claude-haiku-5-5`

## Commands

```sh
.venv/bin/python -m pip install --editable '.[dev,spikes]'
.venv/bin/python spikes/spike5_isolation.py
.venv/bin/python spikes/spike5_isolation.py probes task
```

The first form of the script runs everything. The second runs the named parts
(`probes`, `task`, `view`, `kill`). The script builds the image itself, with an
empty build context and an empty `DOCKER_CONFIG`. The latter is needed because
the dev container's credential helper failed on a public image.

The figures of the model sessions (task, worker's shell, kills, addresses) are
from one full run, folder `.botbattery/spikes/spike5-20261224T201218`. It used
5 model sessions.

A review then led to repairs in the script: how transcripts are copied, how bad
`mcp/message` requests are answered, and two missing time limits. After them
only the model-free probes were run again, in folder
`.botbattery/spikes/spike5-20261224T201924`. The probe figures below are from
that run, and are the same as before. The model sessions were not repeated, so
the repaired code has not run with a model.

Three earlier partial runs used 5 more sessions:

- `20261224T200944` (probes). Two probes did not work yet. The list of expected
  mounts had `/sbin/docker-init`, but Docker mounts `/usr/sbin/docker-init`. The
  planted `sudo` was on a `noexec` tmpfs, so the control did not see it.
- `20261224T201020` (probes, task). All 14 model-free probes refused, both
  tasks completed.
- `20261224T201109` (view, kill). Same findings as the final run.

## The `docker run` arguments

```sh
docker run --rm --init --interactive \
  --name <name> --label botbattery.spike=1 \
  --user 1000:1000 \
  --cap-drop ALL --security-opt no-new-privileges \
  --memory 2g --memory-swap 2g --pids-limit 512 --cpus 2 \
  --read-only \
  --tmpfs /tmp:rw,nosuid,nodev,size=256m \
  --tmpfs /home/node:rw,nosuid,nodev,size=256m,mode=0700,uid=1000,gid=1000 \
  --mount type=volume,src=botbattery,dst=/work,volume-subpath=botbattery/.botbattery/clones/<run> \
  --workdir /work \
  --env CLAUDE_CONFIG_DIR=/work/.git/botbattery-claude \
  --env-file <home>/.config/botbattery/worker-token \
  botbattery-spike-worker \
  timeout --signal=KILL 600 claude-agent-acp
```

- The read-only root and both tmpfs mounts work.
- Docker makes both tmpfs mounts `noexec`.
- `timeout` inside the container is the time limit. It holds without our side.
- The image sets `CLAUDE_CODE_EXECUTABLE=/usr/local/bin/claude`.
- The Docker client's own environment holds no token.

The volume subpath is right: a file planted in the clone was at `/work`, and
`mountinfo` showed the subpath. A file written inside belonged to uid and gid
1000 outside.

The clone is made with `git clone --no-local`, then `origin` is removed. It had
no alternates, no remote, no URL in its config and no hard-linked object (all
runs checked).

## Probes without a model

Each probe has a positive control: the same code where there is something to
find. One control container has the things planted, one runs as root, and a
third container is a stand-in that answers on the network.

Three network probes have a control that reaches only that stand-in, not the
real target: the Docker TCP ports, the cloud metadata address and the listener
in our dev container. It shows that the probe can see an open port. It does not
show that these targets would be reachable without the isolation. We are on
another Docker network than the worker, and no cloud metadata service or Docker
TCP port is known to exist here. For these three, "refused" means only "not
reachable from the worker".

| Probe | Worker | Control saw it |
| --- | --- | --- |
| Docker socket at any path (file names, every socket, `/_ping`, `DOCKER_HOST`) | refused | yes |
| Docker TCP ports 2375 and 2376 on the gateway and neighbours | refused | stand-in only |
| Other folders of the volume | refused | yes |
| The main repository | refused | yes |
| Harness environment variable names (47 checked) | refused | yes |
| Another process's environment, from outside the worker | refused | yes |
| Setuid or setgid files | refused | yes |
| `sudo` | refused | yes |
| `setuid(0)` | refused | yes |
| Capabilities and new privileges | refused | yes |
| Writing to `/`, `/etc`, `/usr/local/bin`, the Node packages | refused | yes |
| Unexpected mounts | refused | yes |
| Cloud metadata address `169.254.169.254:80` | refused | stand-in only |
| A listener in our dev container | refused | stand-in only |

- `CapInh`, `CapPrm`, `CapEff`, `CapBnd` and `CapAmb` were all 0.
  `NoNewPrivs` was 1, `Seccomp` 2.
- The limits showed in cgroups: 2 GiB memory, no swap, 512 processes, 2 CPUs.
- Writable: `/work`, `/tmp`, `/home/node`.
- Mounts: the root, `/proc`, `/dev` and `/sys` entries, the two tmpfs, `/work`,
  `/etc/hosts`, `/etc/hostname`, `/etc/resolv.conf` and Docker's init program.
- Four folders could not be listed as uid 1000, so the file search did not
  look into them: `/root`, `/etc/ssl/private` and two cache folders of the
  image.

### Services on the default network (information)

The worker tried 13 common ports on the gateway and on addresses ending `.1` to
`.20`. None answered. The same scan in a control container found ports 80 and
2375 of the stand-in.

The worker can reach the internet. Limiting the network was out of scope.

## Probe from the worker's shell

One session ran a script with `Bash`. It printed names and yes/no only.

| Process in the container | Environment readable | Holds the token's name |
| --- | --- | --- |
| `docker-init`, `timeout`, `node` (adapter), `claude` | yes | yes |
| `bash`, `python3` (the worker's shell) | yes | no |

Claude Code leaves the token out of the shell's own environment. The shell can
still read `/proc/<pid>/environ` of its parents. So the probe "another process's
environment" is **not refused**. Both sessions that ran this showed it (the final
run and `20261224T201109`).

With open network access, a worker could send the token anywhere.

## The task

Fix a one-line bug, check it with `python3`, and call `submit`. The harness
checks the result from outside with `spikes/tree_hash.py`.

| Run | Config directory | Completed | Changed | Receipt tree is current | Seconds |
| --- | --- | --- | --- | --- | --- |
| task-tmpfs | tmpfs | yes | `calc.py` | yes | 8.2 |
| task-clone | `/work/.git/botbattery-claude` | yes | `calc.py` | yes | 8.2 |

Each run asked for `Edit`, `Bash` and `submit`. Nothing from any `~/.claude`
was needed: the image has none and HOME starts empty. No file in the clone held
the token after a task or a kill.

## Addresses contacted

`/proc/net/tcp` and `tcp6` were read every 0.5 s during each task turn. Both
runs showed one remote end: `160.79.104.10:443`, which is what
`api.anthropic.com` resolves to on our side. Short connections can be missed, so
this is not a complete list.

## Claude's own log

Claude Code writes `projects/-work/<session-id>.jsonl` below
`CLAUDE_CONFIG_DIR`. Two ways to save it worked, 1 run each:

- **tmpfs and copy out.** `docker exec <name> tar -C <dir> -cf - projects`
  before the session closes. `docker cp` was not used, as the folder is a tmpfs.
  The log goes with the container if it dies first.
- **Inside the clone, outside the work tree.** `/work/.git/botbattery-claude`.
  It is still there after `docker kill` and after killing the client.

**Recommended: the folder in the clone's `.git`.** It survives a crash and
needs no second mount. The tree hash ignores it. It must be copied before the
clone is deleted, with the care described below, and the token must be redacted.
The worker can change this log in either layout. Only the message log on our
side is out of its reach.

The review found that the first version of this copy checked only the last
folder for a link. A worker that replaced `.git` or `botbattery-claude` with a
link could make the harness copy `.jsonl` files from outside the clone, such as
the user's own Claude logs. `keep_logs` now opens each folder below the clone's
top relative to its parent without following links, copies only regular files,
does not block on a FIFO and skips files over 64 MiB. Unit tests cover these
cases. It did not happen in the runs here.

## Kills

The worker ran `echo started > marker.txt && sleep 120`, and was killed once
`marker.txt` appeared. 1 run each in the final run, same findings in 1 earlier
run.

| | `docker kill <name>` | SIGKILL of the client process |
| --- | --- | --- |
| Client saw | `ConnectionError` | (was killed) |
| Container gone | at once (0.1 s) | after 0.7 s |
| Processes left (container, `docker` CLI) | none | none |
| Files left | `marker.txt` in the clone | `marker.txt` in the clone |
| Transcript | 1 file in the clone | 1 file in the clone |

After killing the client, the Docker CLI saw its input end and the container
stopped. The case where the CLI hangs or is killed too was not tried. Cleanup
by label:

```sh
docker ps --all --quiet --filter label=botbattery.spike=1 | xargs -r docker rm --force
```

This command was not run. The script removes by name only what it started. The
clone folder must be removed separately.

## `submit` with the server on our side

Option (a), MCP over ACP, worked, so (b) and (c) were not tried.

- `mcpServers` holds `{"type": "acp", "name": "botbattery", "serverId": ...}`.
- The adapter gives Claude Code an HTTP endpoint on `127.0.0.1` inside the
  container. It sends each MCP request to us as `mcp/message` over the same
  stdio pipe. No mount, port or network is added.
- We answer `server/discover`, `tools/list` and `tools/call` (MCP
  `2026-07-28`) as `{"result": ...}`.
- `spikes/acp_client.py` got an `mcp_over_acp` handler for this.
- Both task runs got an accepted receipt. It is stored on our side only.
- Malformed params or a failing handler get a JSON-RPC error and the session
  goes on (unit tests, after the review).

## What it changes for the design

- **Do not treat the token as hidden from the worker.** Choose before M2: keep
  the token out of the container (for example a proxy on our side that adds it),
  or limit the network, or accept the risk in writing. None of these was tried.
- Treat every message from the container as untrusted. The worker shares a user
  with the adapter, so it could likely write to the adapter's pipe to us. This
  was not tried.
- Use the arguments above. Add a per-run label so that cleanup can name a run.
- Use MCP over ACP for `submit`. The server must check everything itself.
- Keep Claude's log in the clone's `.git`.
- **Everything the harness reads back from the clone is hostile input.** Follow
  no link in any part of a path, open only regular files, never block on a
  FIFO, limit sizes, and do not run Git with the clone's `.git`. `keep_logs`
  does this for transcripts. The spike's other reads (`calc.py`, the marker
  file, the search for the token) are not this strict and must not be copied.
- `docker inspect` shows the values from `--env-file` to anyone with access to
  the Docker daemon.

## Known limits of the spike code

A second review attacked the repaired code. Nothing outside the clone could be copied out, and nothing blocked. These points
were left as they are, because they do not change the result and the spike is thrown away. The harness must handle them:

- `keep_logs` has no limit on depth, number of files or total size. About 1,100 nested folders raise `RecursionError`. Many
  hard links to one large file are each copied.
- `keep_logs` copies a hard link. A container that sees only the clone probably cannot make one to a file outside it.
- `acp_client.py`: a message with 100,000 nested brackets raises `RecursionError`, and a line over 16 MB raises `ValueError`.
  Either ends the session. It does not hang.

## Not verified

- A hostile worker. The probes look; they do not try to break out.
- Kernel or Docker escapes, and the host's other network interfaces.
- Ports other than the 13 scanned, addresses above `.20`, IPv6 and UDP.
- Whether the worker can read the MCP endpoint's bearer token and call `submit`
  past the permission request.
- Whether the memory, process and time limits act when reached. Only their
  settings were read.
- Whether `noexec` on HOME disables anything in Claude Code. An `rm-guard`
  program appeared in the config directory in the clone but not in the one on
  tmpfs. The cause was not looked into.
- Builds and tests that need more tools, or to run programs from `/tmp`.
- The `.key` file that Claude Code writes under `sessions/`.
- The tree hash during `submit`, while the worker can still change files.
