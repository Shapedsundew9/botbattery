# Phase 1 Decision Record: Spikes

Choices the orchestrator made during the unattended M1 run, 24 December 2026. All can be reversed. Design decisions D-7 to D-11
are in [architecture.md](architecture.md) §9.

## May M2 start?

Checked against [phase2-scope.md](phase2-scope.md) §3.

| Spike | Needed | Result | Allows M2 |
| :--- | :--- | :--- | :--- |
| 1 Tokens | Counts from ACP or the logs | PASS, both | Yes |
| 2 Permissions | PASS, or spike 5 passes | PASS with rules sent by the harness | Yes |
| 3 Submit | PASS over ACP or the fallback | PASS over ACP; the fallback was not needed | Yes |
| 4 Repair | Any result | PASS | Yes |
| 5 Isolation | PASS | **FAIL** | Only against a fake worker, with gate 1 left open |

**M2 may start, against a fake worker only.** No real worker is run, and gate 1 stays open for the user.

## For the user: the worker's token (Q-5)

Claude Code must hold a token to work, and the worker's shell runs as the same user in the same container. It can read the
token from the environment of the other processes. With an open network, a hostile or misled worker could send it away. The
token is separate from the user's login and can be revoked on its own.

| Option | What it gives | What it costs | Tested |
| :--- | :--- | :--- | :--- |
| A. Accept the risk for M2, in writing | Gate 1 can be met at once, for our own repository and our own prompts | The token can leak if a worker is misled by something it reads | The leak is shown, not an attack |
| B. A small proxy in the harness that adds the token, on an internal network with no other exit | The token never enters the container, and Q-2 is solved too | A new component, and the container needs a route to the harness | No |
| C. Pass the token through a file descriptor in place of the environment | A small change | The token stays in the memory of a process with the same user, so it is weaker than B | No |

**Recommendation:** A for the one small change of gate 1, watched by the user, then B before workers run unattended (M3).

## Decisions

| ID | Decision | Why | Undo |
| :--- | :--- | :--- | :--- |
| DEC-1.1 | Spike 5 is recorded as FAIL, although nothing outside the container was reached | The threshold says every probe, and may not be changed afterwards | — |
| DEC-1.2 | No second attempt with another way to pass the token | The choice between the options is the user's, and an untested one would not have unlocked a real worker | Try option B or C |
| DEC-1.3 | Spike 2 is judged on rules that the harness writes, not on an empty directory; both results are recorded | The plan asks whether a per-run settings directory closes the gaps, and the harness writes that directory | Read the FAIL line for the empty directory |
| DEC-1.4 | The tree hash was redesigned inside WP-1.3 | Its review showed planted commands running in the harness, and M2 copies this code | `git log -- spikes/tree_hash.py` |
| DEC-1.5 | The official `mcp` package was added to the `spikes` extra, pinned to 2.4.1 | The brief allows it for the submit server | Remove the extra |
| DEC-1.6 | Known robustness limits in `spikes/spike5_isolation.py` and `spikes/acp_client.py` were listed, not fixed | They do not change a result, and M2 writes this code anew | The list is in the spike 5 file |
| DEC-1.7 | The worker image `botbattery-spike-worker` (743 MB, label `botbattery.spike=1`) was kept | It can serve gate 1, and building it again needs downloads | `docker image rm botbattery-spike-worker` |
