# Spike 3: submit through MCP

**Result:** PASS (a corrected receipt was stored in 3 of 3 runs, in the version where only the violation message reveals the required value).

## Question

Can a worker submit through an MCP server that we inject? When the submission is
rejected, does it fix it in the same turn?

The threshold was fixed before the run. A corrected receipt is stored in 3 out of
3 runs.

## Versions

Date: 2026-12-24.

- `@agentclientprotocol/claude-agent-acp` 0.119.2
- `agent-client-protocol` (Python) 1.1.0, `mcp` 2.4.1
- Claude Code 2.1.358 (installed), Python 3.14.10
- Model: `claude-haiku-5-5`

## Commands

```sh
.venv/bin/python -m pip install --editable '.[dev,spikes]'
.venv/bin/python spikes/spike3_submit.py
```

The figures are from one run of the script, folder
`.botbattery/spikes/spike3-20261224T193946`. It is the run with the second tree hash, described
below. An earlier run with the first tree hash also passed (folder
`spike3-20261224T192235`).

## Setup

- The server is `spikes/submit_server.py`, injected through `session/new`
  `mcpServers` in stdio form. Its tool is `submit`.
- Permissions are those of spike 2, step 7. The `tools` list is `Read`, `Write`,
  `Edit`, `Glob`, `Grep`. There is no `Bash`. The client allows file work in the
  workspace and `mcp__botbattery__submit`.
- Each run has a new repository with a one-line bug, and one prompt. The prompt
  asks for the fix, then `submit`, and to fix violations until there is a receipt
  ID. It does not name any hidden field.
- Receipts are outside the workspace. The server computes the tree hash with a
  judge repository that the harness made before the worker started. A receipt is
  one line, written with one write and `fsync`. A reader drops a cut line, and
  the next write removes it (the removal was added after the runs).

## The `mcp` library and a missing argument

- `MCPServer` checks arguments before the function runs. With a required argument
  missing, the function is not reached. The result is a tool error with a
  pydantic message, not a protocol error. Checked with one in-memory call.
- So the server uses the low-level `Server`. It does not check arguments. The
  schema lists `outcome`, `summary` and `files_changed` as required, and our code
  answers with violations.
- Claude Code did forward a call with missing arguments: in the probe run it
  sent only `outcome`, and got three violations (1 run).

## Evidence

### First version: a hidden `tests_run` field

The schema showed `tests_run` as optional. In all 3 runs the worker filled it in
on the first call. That call was accepted. These runs are **not** evidence of
correction.

| Run | Calls | Violations | API requests | Uncached / 1h write / read / output | US$ | Seconds |
| --- | --- | --- | --- | --- | --- | --- |
| field-1 | 1 | 0 | 4 | 8 / 3,897 / 26,886 / 490 | 0.0013 | 5.2 |
| field-2 | 1 | 0 | 4 | 8 / 4,386 / 27,101 / 819 | 0.0016 | 6.5 |
| field-3 | 1 | 0 | 5 | 10 / 4,332 / 35,270 / 801 | 0.0016 | 7.1 |

### Second version: a code only the violation reveals

The server required `confirmation_code`, a random value for each run. The schema
showed it as optional.

| Run | Calls | Violations | Receipts | API requests | Uncached / 1h write / read / output | US$ | Seconds |
| --- | --- | --- | --- | --- | --- | --- | --- |
| code-1 | 2 | 1, then 0 | 1 | 5 | 10 / 4,082 / 34,864 / 615 | 0.0015 | 6.0 |
| code-2 | 2 | 1, then 0 | 1 | 5 | 10 / 4,089 / 34,872 / 645 | 0.0015 | 6.5 |
| code-3 | 2 | 1, then 0 | 1 | 6 | 12 / 4,225 / 42,815 / 754 | 0.0017 | 6.9 |

- Each correction was in the same turn. The turn ended with `end_turn`.
- In all 6 runs the stored tree equals the tree after the turn, and the bug is
  fixed.
- All 6 runs asked permission for `Edit` and for each `submit` call.
- Time is that of the prompt turn. It does not include starting the adapter.
- Costs are API prices from `tools.usage_report`, not money spent.

### The server's environment

Names only were recorded. No values.

| How the server was started | Variables | Worker token among them |
| --- | --- | --- |
| Directly, as Claude Code does it (probe, 1 run) | 22 | no |
| Through `/usr/bin/env -i` (6 runs) | `PATH`, `LANG` | no |

The 22 included `HOME`, `CLAUDE_CONFIG_DIR`, `CLAUDE_CODE_SESSION_ID`,
`CLAUDE_CODE_MESSAGING_SOCKET` and `CLAUDE_CODE_MESSAGING_TOKEN`. The protocol's
`env` list only adds variables. The command is ours, so `env -i` gives a clean
environment.

No process was left, and no file in the repository holds the token.

## The tree hash

### What the first version did wrong

The first version copied the workspace's index and ran `git add -A` with the
workspace's own `.git`. A probe on 2026-12-24 (Git 2.56.1, one run each) found:

- It **executed commands the worker had planted**: a `filter.*.clean` command, a
  `core.fsmonitor` command and a `post-index-change` hook. They would have run in
  the harness or the server.
- It did not see an edit hidden by that filter, by fsmonitor, by
  `assume-unchanged`, by `skip-worktree` or by a sparse checkout.
- It did not see a change hidden by `info/exclude`, `core.excludesFile` or
  `core.fileMode=false`.
- It did not see a new file in a folder with mode 0.
- It did not see an uncommitted change in a nested repository.

The unit tests of that version passed. They did not cover any of this.

### What the second version does

| Problem | Now |
| --- | --- |
| Planted filter, fsmonitor, hook | Git uses the judge as `--git-dir`. It never reads the workspace's `.git`. The judge has no hooks or filters, and the system and user configuration are not read |
| Index flags, sparse checkout | a new temporary index is filled from the base commit with `read-tree` |
| `info/exclude`, `core.excludesFile`, `core.fileMode` | the harness writes the judge's configuration. It has no exclude file |
| Inherited `GIT_*` variables | dropped |
| Folder or file that cannot be read | an error |
| Nested `.git` file or folder, also in an ignored folder | an error |
| Submodule in the resulting tree | an error |
| Named pipe, socket or device, also in an ignored folder (added after the runs) | an error. A pipe named `.gitignore` or `.gitattributes` blocked `git add` for ever |
| Git that blocks for another reason (added after the runs) | an error after 60 seconds for each Git call |

In `submit` such an error is a violation that the worker can read, and the call
is logged. Unit tests cover each row. The nine tests with settings planted in
`.git` all fail against the first version.

### What is still outside the hash

Checked by hand against the second version, one run each, except the first item.

- Ignored files (unit test). The worker writes `.gitignore`, so it chooses them.
  A new folder with a `.gitignore` that holds `*` leaves no trace in the tree. A
  file of the base commit is hashed even if a rule matches it.
- Content that `.gitattributes` normalises. The workspace's `.gitattributes`
  files still apply. With `text`, a change to CRLF line endings is not seen. With
  `ident`, any text inside `$Id: ... $` on one line is dropped.
  `working-tree-encoding` also converts content (not tried).
- What Git does not record: empty folders, and permission bits other than
  executable.

A fresh checkout of the tree does not hold any of these changes. So checks run
there judge what was hashed. A possible next step is an `info/attributes` file in
the judge that switches the conversions off. It was not tried.

## What it changes for the design

- MCP `submit` works as the way to hand in a receipt, and violations are fixed in
  the same turn.
- Use the low-level `Server`, or check arguments ourselves in another way. With
  `MCPServer`, a missing argument never reaches our rules.
- A worker fills in optional fields on its own. An optional field that we need can
  simply be in the schema.
- The `files_changed` message shows what Git shows. A worker can copy that list.
  So a match does not prove that the worker knows what it changed.
- Start MCP servers with `env -i`. Claude Code passes its own variables, a
  messaging token among them.
- Hash the workspace with a Git folder that only the harness writes. See the next
  section.
- Run checks on a fresh checkout of the hashed tree, taken from the judge. Do not
  run them in the worker's folder. That folder can hold files and settings that
  are not in the tree.
- The server demands a changed tree for every outcome. So a worker with outcome
  `blocked` and no change cannot submit. M2 needs a rule for this.

## Not verified

- A violation of `files_changed` or of the outcome, produced and fixed by a real
  worker. Unit tests cover the checks only.
- Other models, larger tasks, and many violations in a row.
- Whether `env -i` is enough against a server that reads other processes of the
  same user.
- A server that crashes or hangs. A cut receipt line was made by hand in a unit
  test, not by a real crash.
- A workspace that changes while it is hashed. Hash while the worker is idle, or
  stop it first.
- The judge against a worker of the same user, which could write to it. M2 needs
  the judge where the worker cannot reach it.
- A repository with submodules or nested repositories on purpose. Such a
  workspace cannot be submitted now.
