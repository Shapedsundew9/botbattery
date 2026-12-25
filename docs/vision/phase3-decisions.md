# Phase 3 Decision Record: Use It on Itself

Progress of [phase3-plan.md](phase3-plan.md), and the choices the orchestrator made while building it. All choices can be reversed.

## Progress

| Package | State | Cost, list price | Quota before | Quota after |
| :--- | :--- | :--- | :--- | :--- |
| WP-3.1 | **Done**, 25 December 2026 | $6.57, estimate $3 to $4 | 5 h 97%, week 89% left | 5 h 76%, week 87% left |

Next: WP-3.2.

## WP-3.1: ACP SDK, live limits, token from the host

All seven tasks are done, the Haiku session of task 7 included. The stop rule did not apply: every hostile-message test passes on the SDK.

### Proof

| Criterion | Result |
| :--- | :--- |
| Tests of the adapter and the containers, old assertions unchanged | 106 tests pass, also with `-X dev -W error::ResourceWarning`. In `test_harness_acp_worker.py` only an import line was replaced |
| The six requests of `run-3b185e6c29a5` | Live sum 127,306, final count 129,648 |
| Recorded Haiku 5.5 session, `tests/fixtures/haiku_session.jsonl` | Live sum 37,566, equal to `usage` of the response. With the request that `usage` leaves out: 38,854. Cost $0.0025, 4 turns |
| A worker that passes its token limit | Cancelled before its turn ends, and it received `session/cancel` |
| The token | Tests: in no record, no error text and no argument of `docker`. It is not in the recorded session either |
| Whole suite, new image, `BOTBATTERY_DOCKER_TESTS=1` | 659 tests pass, none skipped |
| `scripts/m2_demo.py` with the new image | `all steps as expected`; no container, clone or judge left |

First review: no "must fix", five other findings, two of them wrong behaviour. All five were repaired. Second, narrow review: `APPROVE`.

### Choices

| ID | Decision | Why | Undo |
| :--- | :--- | :--- | :--- |
| DEC-3.1 | Only checked and cleaned responses to our own requests reach the SDK. Permissions, `submit`, updates and unknown requests are answered in our transport | The SDK starts a task per message without a bound, logs hostile content with a traceback, and rejects odd optional fields that we tolerate | `_Transport` in `acp_worker.py` |
| DEC-3.2 | Worker lines are read in a synchronous loop. The SDK's event loop is stepped only to send a request or to finish one | Deadline, cancel and bounds stay as they were tested, and a flood cannot starve them | Run the transport inside the loop |
| DEC-3.3 | Request IDs on the wire are random; the SDK's own IDs are 0, 1, 2 | A worker could answer a prompt before it is asked | — |
| DEC-3.4 | Signals are blocked while the event loop is stepped, and always in the two reader threads | asyncio can swallow what a signal handler raises, such as the interrupt of Ctrl-C | `_signals_held` |
| DEC-3.5 | Each model request counts as a turn, next to message IDs and tool calls | It is what a turn is, and it bounds the counts that are kept | `_Turn.count` |
| DEC-3.6 | If the live count is larger than the final one, or there is no final one, the live count is the result | After a death or a cancel the tokens were counted as zero before | End of `AcpSession.prompt` |
| DEC-3.7 | The cost of a turn is unknown if the session's total is missing, odd or smaller than before. A smaller total is the new baseline | Unknown is never "free" | `_Turn.cost` |
| DEC-3.8 | Until WP-3.2, the plan limit ends a run as interrupted, so the task is ready again. It still counts towards the three interruptions | Parking is a task of WP-3.2 | `Engine._turn` |
| DEC-3.9 | `git()` in `workspace.py` drops the worker's token. The plan does not list this file | The token is now in the harness's environment, and Git does not need it | One condition |
| DEC-3.10 | The fixture leaves out two `available_commands_update` messages of the recording | 24 kB that no test uses | Record again |

### Where the plan and the code disagreed

- The plan names `cli.py`, `config.py` and `scripts/m2_demo.py`. None needed a change; `cli.py` got a test.
- The comment in `.harness/contracts/coding.toml` said that the image lacks the SDK. It was corrected.
- `quota/status_update` came three times in one short session, so WP-3.2 can expect fresh readings during a turn.

### Left open

- Notifications other than `session/update` and `_claude/sdkMessage` have no cap in the transcript, so a hostile worker could fill the disk. It was so
  before; quota messages are now among them.
- An exception in the few instructions between the start of the process and the clean-up block could leave the process alive. The window is tiny.
- No test fails if `close()` signals a process group that was already reaped.
- `-32003` has been seen only from the fake agent.

### Lessons for the next packages

- A failing assertion printed the real environment of the dev container into an agent's transcript. Tests about environments now start from a made-up one
  and compare to booleans. Briefs should ask for `env -i` when an agent runs experiments.
- Reviewers work well on a frozen copy: tests can be added meanwhile. Two tests of `test_spike_isolation` fail there, because the copy is outside `/workspaces`.
- The suite takes about 25 seconds in place of 70 when its modules and slow classes run as separate processes, eight at a time.
- The orchestrator cost $3.91 of the $6.57. Most of it was reading code, the SDK and the adapter for the brief.
