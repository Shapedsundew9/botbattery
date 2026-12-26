# Trials with a real worker (WP-3.5)

**Result:** all 13 trials passed, a quota pause through a real reset of the five-hour window among them. One needed its second attempt, because its set-up was wrong. No fault was found in the harness. The 14 attempts cost $0.074 at list price, without what two killed runs used and did not report.

Date: 25 December 2026. Worker and reviewer: `claude-haiku-5-5`, adapter 0.119.2, Claude Code 2.1.358, image `botbattery-worker`. Harness at commit `0c65bfe`.

## How it was done

`scripts/m3_trials.py` makes a scratch repository for each attempt below `.botbattery/trials/<trial>-<attempt>/`, runs `botbattery run` there as a real process and
judges the outcome. The rules were written, and attacked by a reviewer, before the first real run. A trial has at most two attempts.

```bash
.venv/bin/python scripts/m3_trials.py --list
.venv/bin/python scripts/m3_trials.py limits kill   # trials or groups
.venv/bin/python scripts/m3_trials.py park          # waits for the next reset of the five-hour window
```

Every trial also checks that no container, clone or judge is left, that every run has an end, that every transcript can be read to its end, and that no file of the
trial holds the worker's token. Objects that Git has compressed are not searched. All of this held in all attempts.

## Results

Tokens are all four counts, cache reads included. Paths are below `.botbattery/trials/`; the transcripts are in `<folder>/repo/.botbattery/runs/<run>/transcript.jsonl`, and
`result.json` in each folder names every run. The folders are not in Git.

| Trial | Folder | Outcome | Seconds | Tokens | Cost |
| :--- | :--- | :--- | ---: | ---: | ---: |
| `repair-check` | `repair-check-1` | **Failed**: accepted, but there was nothing to repair, see below | 37 | 164,333 | $0.0096 |
| `repair-check` | `repair-check-2` | Passed: `release` failed, one repair, all checks passed, approved | 33 | 120,258 | $0.0049 |
| `repair-review` | `repair-review-1` | Passed: a real reviewer asked for changes, one repair, a second reviewer approved | 58 | 220,544 | $0.0110 |
| `cancel` | `cancel-1` | Passed: cancelled 1.9 s after the command, while `slow.py` ran; the work is saved | 8 | 20,986 | $0.0007 |
| `limits-time` | `limits-time-1` | Passed: cut 58 s after the prompt, with a limit of one minute | 63 | 21,242 | $0.0008 |
| `limits-turns` | `limits-turns-1` | Passed: cut at the fifth turn, with a limit of 4 | 9 | 50,782 | $0.0011 |
| `limits-tokens` | `limits-tokens-1` | Passed: cut in mid-turn at 31,001 tokens, with a limit of 25,000 | 7 | 31,001 | $0.0009 |
| `kill` in `working` | `kill-working-1` | Passed: started again, a new run, one commit | 30 | 102,782 | $0.0039 or more |
| `kill` in `checking` | `kill-checking-1` | Passed: checked and reviewed again, the same run is committed once | 43 | 93,821 | $0.0042 |
| `kill` in `reviewing` | `kill-reviewing-1` | Passed: the same tree reviewed again, see below, one commit | 74 | 275,505 | $0.0129 or more |
| `settings`, committed | `settings-base-1` | Passed: no hook, no MCP server, no call without a request | 30 | 124,039 | $0.0053 |
| `settings`, in the clone | `settings-clone-1` | Passed: the same; the gate refuses the planted files, so the task waits for a human | 34 | 120,007 | $0.0057 |
| `settings`, control | `settings-control-1` | Passed: with the settings let in, all plants work | 50 | 155,214 | $0.0053 |
| `park` | `park-1` | Passed: parked for 5424 s, through the reset at 22:20 UTC, then done and approved | 5463 | 94,670 | $0.0075 |

"Or more": the cost of a run that was killed is unknown.

## What was seen

- **Cancel and limits act at once.** The real adapter answered `session/cancel` within 20 ms in all four cases, with `stopReason` `cancelled` and final counts, so
  the counts of these runs are complete.
- **The token limit is passed by up to one model request**, as the counts come with each request: 31,001 for a limit of 25,000. With the 5,000,000 of
  `coding.toml` this does not matter.
- **`repair-check`, first attempt.** The coder read `release_check.py` and the contract, `env` included, in its clone, met the demand of the check at once and said so in
  its summary. The harness did nothing wrong. A demand that is in the repository is not hidden from a worker. For the second attempt only the set-up changed: a demand
  that cannot be guessed, and a brief that asks the coder to leave the check to the harness. The rules stayed as they were.
- **`repair-review` needed no scripted reviewer.** Haiku found a real fault: `text.lower()` before the filter lets U+212A (Kelvin sign) through as `k`. `repair-review-scripted` was
  therefore only run with the fake agent.
- **`kill` in `reviewing`.** After the restart the new reviewer asked for changes. The coder's session was gone, so the run ended as interrupted and a second run was
  made, repaired once and accepted. That is what WP-3.3 asks for, and it needed no human.
- **`settings`.** Two layers hold on their own. Committed settings are withheld from the clone, and settings written into the clone, or over the run's own settings file during the
  session, have no effect. In the control the `SessionStart` and `PreToolUse` hooks ran, the MCP server started, and `Bash` calls ran without a request.
- **`park`.** The threshold was 23% with 22% left. The harness read the quota every 300 s, 18 times in all, while other work brought it down to 11%. The first reading after the
  reset said 100%, and the same process went on by itself: one coder run, one review, one commit. Nobody typed anything.

## What it does not show

- A real plan limit in mid-turn (`-32003`) has still been seen only from the fake agent.
- A worker that ignores a cancel, or a hostile one. Haiku worked with the harness.
- Sonnet 5.6, the model of WP-3.6, and a task of real size.
- Kills in `preparing` and `committing`, which are tested with the fake worker only.
