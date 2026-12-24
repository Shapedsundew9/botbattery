# Spike 4: repair in the same session

**Result:** PASS (both immediate repair turns read 96.7% and 96.4% of their input from cache and cost about 0.0010 US$, against 0.0017 US$ in a new session).

## Question

The workspace changes after a valid submission. Does the tree hash show it? Can
the same session submit again, and what does that cost compared with a new
session?

The threshold was fixed before the run. At least 80% of the immediate repair
prompt's input is read from cache, and it costs less than the new-session repair.
Input is uncached plus cache write plus cache read, over the whole repair turn.

## Versions

Date: 2026-12-24.

- `@agentclientprotocol/claude-agent-acp` 0.119.2
- `agent-client-protocol` (Python) 1.1.0, `mcp` 2.4.1
- Claude Code 2.1.358 (installed), Python 3.14.10
- Model: `claude-haiku-5-5`

## Commands

```sh
.venv/bin/python -m pip install --editable '.[dev,spikes]'
.venv/bin/python spikes/spike4_repair.py
```

The figures are from one run of the script, folder
`.botbattery/spikes/spike4-20261224T194103`. It is the run with the second tree hash (see spike 3).
An earlier run with the first tree hash also passed (folder
`spike4-20261224T192353`).

## Setup

The server, permissions and task are those of spike 3, without a hidden field.

1. The worker fixes the bug and submits.
2. The script adds a line to `README.md`.
3. A repair prompt says that the workspace changed after the submission, that
   `README.md` differs, and to submit again.

Two runs each of:

- **immediate:** the repair prompt goes to the same session at once.
- **new session:** a new session gets the task and the same violation. It works
  on the same changed workspace, just after the immediate repair.
- **delayed:** the same session, after 360 s.

## Results

### The tree hash

In all 4 same-session runs the hash before the change equalled the receipt's.
After the change it differed.

### The repair

All 6 repair turns ended with `end_turn` after one `submit` call, accepted at
once. The new receipt's tree equals the current tree. `files_changed` named
`calc.py` and `README.md`.

### Cache life

The sessions wrote **1-hour** cache entries. No 5-minute writes were seen in the
immediate or new-session runs. A one-hour cache cannot be tested in 10 minutes.
So **expiry of the normal session cache was not tested.**

As a substitute, the delayed runs set `FORCE_PROMPT_CACHING_5M=1`. Their writes
were then all 5-minute writes. This shows an expired cache, but not the normal
setup.

### The whole repair turn

| Run | API requests | Uncached | Write 5m | Write 1h | Read | Output | Read share | US$ | Seconds |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| immediate-1 | 4 | 8 | 0 | 1,113 | 33,029 | 824 | 96.7% | 0.00097 | 6.1 |
| immediate-2 | 4 | 8 | 0 | 1,235 | 33,232 | 955 | 96.4% | 0.00106 | 6.6 |
| new-1 | 4 | 8 | 0 | 4,593 | 27,415 | 1,135 | 85.6% | 0.00176 | 8.3 |
| new-2 | 4 | 8 | 0 | 4,499 | 27,318 | 1,079 | 85.8% | 0.00171 | 8.2 |
| delayed-1 (5m) | 4 | 8 | 4,930 | 0 | 29,098 | 785 | 85.5% | 0.00130 | 5.7 |
| delayed-2 (5m) | 4 | 8 | 4,947 | 0 | 29,092 | 841 | 85.5% | 0.00133 | 6.2 |

Costs are API prices from `tools.usage_report`, not money spent. The delayed runs
pay the lower 5-minute write price. So their cost does not compare directly with
the others. The ACP `usage` of each turn matches the sums from the log.

### Every API request of the repair turns

Each cell is uncached / cache write / cache read.

| Run | 1 | 2 | 3 | 4 |
| --- | --- | --- | --- | --- |
| immediate-1 | 2 / 193 / 7,962 | 2 / 167 / 8,155 | 2 / 268 / 8,322 | 2 / 485 / 8,590 |
| immediate-2 | 2 / 177 / 7,957 | 2 / 268 / 8,134 | 2 / 337 / 8,402 | 2 / 453 / 8,739 |
| new-1 | 2 / 3,415 / 4,101 | 2 / 249 / 7,516 | 2 / 268 / 7,765 | 2 / 661 / 8,033 |
| new-2 | 2 / 3,416 / 4,101 | 2 / 199 / 7,517 | 2 / 268 / 7,716 | 2 / 616 / 7,984 |
| delayed-1 | 2 / 4,032 / 4,101 | 2 / 166 / 8,133 | 2 / 266 / 8,299 | 2 / 466 / 8,565 |
| delayed-2 | 2 / 4,030 / 4,101 | 2 / 166 / 8,131 | 2 / 266 / 8,297 | 2 / 485 / 8,563 |

Read share of the first request: immediate 97.6% and 97.8%, new session 54.6%
and 54.5%, delayed 50.4% twice.

No process was left, and no file in the repository holds the token.

## What it changes for the design

- Repair in the same session is worth it while the cache lives. It cost about 58%
  of a new session here, and the first request shows the largest difference.
- These sessions wrote 1-hour entries, so a repair within the hour should still
  hit. Waiting between these times was not tested.
- After expiry, the first request reads only about 4,100 tokens and writes the
  conversation again. The later requests of the turn read it from cache. The read
  share of a whole turn therefore stays high (85%) and hides the miss. Judge a
  miss by the first request.
- The 4,101 tokens are probably a prefix shared with other sessions. New sessions
  read the same number.
- The difference in money is tiny at this size. It grows with the length of the
  session, and so may the cost of a miss. This was not measured.
- The tree hash is enough to see that a receipt is stale.

## Not verified

- Expiry of the 1-hour cache.
- A cold cache, with no other session's prefix. Earlier sessions had probably
  written the shared part.
- Long sessions, other models, and several repairs in a row.
- A change that breaks the task, so that the worker must edit again. Here it only
  had to submit again.
- Whether a forced 5-minute cache expires like the 1-hour one. Only the effect of
  `FORCE_PROMPT_CACHING_5M` on the writes was checked.
- A session that was closed and resumed.
