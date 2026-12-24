# Spike 1: ACP client and token capture

**Result:** PASS all 24 token counts from ACP matched Claude Code's log (2 sessions, 3 turns, 4 counts each).

## Question

Do the input, output, cache-read and cache-write counts in the ACP prompt
response match Claude Code's own log, turn by turn? What do cancel, close and a
killed client leave behind?

The threshold was fixed before the run: all four counts match for all three
turns.

## Versions

Date: 2026-12-24.

- `@agentclientprotocol/claude-agent-acp` 0.119.2
- `agent-client-protocol` (Python) 1.1.0
- Claude Code 2.1.358 (installed). The CLI bundled with the adapter is 2.1.355.
- Node 26.15.1, Python 3.14.10
- Model: `claude-haiku-5-5`

## Commands

```sh
(cd spikes && npm install)
.venv/bin/python -m pip install --editable '.[dev,spikes]'
.venv/bin/python spikes/spike1_tokens.py
```

The figures below come from the run stored in
`.botbattery/spikes/spike1-20261224T180701/`. An earlier full run, with the
session left in permission mode `auto`, also matched 24 of 24.

## Token counts

Each cell is ACP and log. They were equal in every case. Both sessions gave the
same figures.

| Turn | Requests | Input | Output | Cache read | Cache write |
| --- | --- | --- | --- | --- | --- |
| a: text answer | 1 | 2 / 2 | 4 / 4 | 11903 / 11903 | 7064 / 7064 |
| b: read one file | 2 | 4 / 4 | 80 / 80 | 37984 / 37984 | 164 / 164 |
| c: two reads, one listing | 4 | 8 / 8 | 283 / 283 | 77099 / 77099 | 546 / 546 |

Observed in these 6 turns:

- The log was complete when the prompt response arrived. No request was logged
  later.
- All requests used Haiku. There were no subagents.
- In this run each message was one log line. In the earlier run one turn had 7
  lines for 5 messages. So the reader must count each message ID once.

The cancelled turns also matched: 2 / 82 / 11903 / 7078 (input, output, cache
read, cache write) in ACP and in the log, in 2 runs.

### Neither source counts everything

Each session made one extra request that is in neither the ACP `usage` nor the
log. It shows only in `_meta.quota.model_usage` of the prompt response.

| Session | Turn where it showed | Extra input | Extra output |
| --- | --- | --- | --- |
| 1 | a | 1210 | 15 |
| 2 | b | 1210 | 17 |

Cache counts did not change. The request used the same model. It is probably
the session title request, but this was not verified.

## Login and environment

One run per row. Each run sent one short prompt.

| Environment | Result | CLI used | Login reported |
| --- | --- | --- | --- |
| Full allowlist | works | installed | Claude subscription, OAuth token |
| Token, `CLAUDE_CONFIG_DIR`, `HOME` only | works | bundled | same |
| Full, without the token | `Authentication required` | - | Not logged in |
| Full, without `CLAUDE_CONFIG_DIR` | works (fresh `HOME`) | installed | same |

So the token, a fresh config directory and a fresh `HOME` are enough for a text
answer. Without `CLAUDE_CODE_EXECUTABLE` the adapter runs its bundled CLI. Tool
use without `PATH` was not tried. A run without `HOME` was left out, because
the worker could then fall back to the user's real home.

## Cancel and close

Two runs. The turn was running `sleep 30`.

| Step | Processes left |
| --- | --- |
| During the turn | adapter (node), claude, zsh, sleep |
| 3 s after cancel | adapter, claude |
| 3 s after `session/close` | adapter |
| 3 s after the client closed the adapter | none |

- The cancelled turn returned `cancelled`.
- The next prompt in the same session returned `end_turn`.
- The message log and Claude's log parsed on every line.

## A killed client

**No orphan was left** (2 runs). The client got SIGKILL while `sleep 30` was
running. The adapter, claude, zsh and sleep were all gone at the first check,
1 s later.

No extra measure was needed. The likely cause is that the adapter's stdin
closes when the client dies, and the adapter then shuts down. The client also
starts the adapter in its own process group, but nothing can signal that group
after SIGKILL.

The message log and Claude's log parsed on every line. The temporary `HOME` of
the killed client stays on disk.

## Permission mode

- A new session started in mode `auto`, not `default`. In `auto` the client is
  not the one deciding. The client therefore sets `default` right after
  `session/new`.
- In `default` mode, reads, `ls` and `sleep 30` ran with no permission request
  (every session in the table run).
- A file write did send a request. With no `decide` function it was rejected
  and no file was made (1 run, one-off script, log in
  `.botbattery/spikes/deny-check/`).

## What it changes for the design

- Token figures can come from ACP or from the log. The log also gives the
  figures per request and the 5-minute and 1-hour write split.
- For quota totals, `_meta.quota.model_usage` is more complete than both.
- Always set the permission mode. Do not rely on the default.
- `decide` does not see every tool call. A deny-by-default client alone does
  not stop reads or shell commands that Claude Code treats as safe.
- A dead client does not need a separate cleaner for the processes tested here.
  Temporary directories do need one.
- Build the adapter's environment yourself. The Python SDK's process helper
  adds `HOME`, `SHELL`, `USER` and more from the parent. The client does not
  use it.

## Not verified

- Subagents, compaction, a second model in one turn, or long contexts.
- Background shell commands (`run_in_background`, `nohup`) after cancel or a
  killed client.
- A client killed while the model was writing text, or a killed adapter.
- Whether tool processes can read the token from their environment.
- Turning off user, project or local settings.
