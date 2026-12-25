# Run Report: M1, then M2

Status: finished, 25 December 2026. Started 24 December 2026, 18:01 UTC, on the local branch `m1-m2-run`. Nothing was pushed.

**In short:** M1 is done and its gate is met. M2 is built, and all three gates are met. The unattended run stopped with gate 1 open,
because spike 5 showed that a worker can read its own token. The user then accepted that risk for one watched task, and it passed at the
first attempt. M3 was not started.

## 1. Work packages

Cost is API-equivalent at list price, including the orchestrator. Quota is what was left of the five-hour window and of the week, before
and after the package.

| Package | Result | Review and repair | Requests | Tokens in (cache share) | Tokens out | Cost | Quota 5 h | Quota week |
| :--- | :--- | :--- | ---: | ---: | ---: | ---: | :--- | :--- |
| WP-1.1 | Spike 1 **PASS** | Clean-up tests were too weak; repaired once | 42 | 2.97 M (93%) | 66 k | $2.00 | 98% → 87% | 42% → 41% |
| WP-1.2 | Spike 2 **PASS** with harness-written rules; an empty settings directory fails | `decide` could be led to configuration through links; repaired once, second review, three small edits | 74 | 6.65 M (94%) | 131 k | $3.40 | 87% → 58% | 41% → 37% |
| WP-1.3 | Spikes 3 and 4 **PASS** | The first tree hash ran commands planted by a worker; rewritten, then a hang and a cut receipt fixed by a worker one tier up | 53 | 4.37 M (94%) | 101 k | $2.84 | 58% → 36% | 37% → 34% |
| WP-1.4 | Spike 5 **FAIL**: the worker's shell can read its own token; everything outside the container was refused | Log copy could be led outside the clone; repaired once. Robustness limits left and listed | 57 | 5.60 M (95%) | 104 k | $2.94 | 36% → 30% | 34% → 34% |
| WP-1.5 | Design responses D-7 to D-11, M2 decision | Fact-checked by a fresh reviewer; 11 corrections made | 10 | 1.22 M (93%) | 21 k | $0.89 | 30% → 29% | 34% → 34% |
| WP-2.1 | Store and recorder done | Approved at first review; missing tests and small guards added | 23 | 2.72 M (95%) | 74 k | $1.97 | 29% → 25% | 34% → 33% |
| WP-2.2 | Workspace and contract done | No way through the trust boundary found; lost trailers and hooks defined in Git configuration repaired once. Second review: repairs hold; one unbounded integer closed | 46 | 4.10 M (93%) | 122 k | $3.31 | 25% → 20%, then 100% → 96% | 33% → 32% |
| WP-2.3 | Gate, checks and permission rules done | Planted bytecode made a broken tree pass its checks, and brace patterns could name configuration; the first repair left two gaps, closed after a second review and tried again with 16 attacks | 50 | 3.42 M (93%) | 90 k | $2.42 | 96% → 86% | 32% → 31% |
| WP-2.4 | Worker adapter, containers, worker image and fake agent done; settings files of the repository are withheld from the worker | A worker could stop refused work from being saved with a folder mode, and could answer a prompt before it was sent; repaired once, approved at second review | 49 | 5.41 M (94%) | 128 k | $3.18 | 86% → 74% | 31% → 29% |
| WP-2.5 | Engine with recovery, and the `botbattery` command, done | One run that could not be recovered blocked all tasks, and a linked worktree had its own lock; repaired once, approved after 624 random kills | 62 | 7.81 M (95%) | 146 k | $3.95 | 74% → 60% | 29% → 27% |
| WP-2.6 | Gate tests, demonstration with real containers, coding contract and the task for gate 1 done | The proof held against every broken harness that the reviewer made; one weak test, a contract check that could be passed without running tests, and a clean-up gap repaired once | 67 | 8.41 M (95%) | 87 k | $3.35 | 60% → 55%, then 96% | 27% → 26%, then 100% |

The five-hour window refilled at its published time during the one pause (20:54 to 22:44 UTC). Both windows rose again between 01:04 and
01:34 UTC, before their published reset times.

## 2. Gates

### M1: met

Every spike has a result against its fixed threshold, and each has a design response in [architecture.md](architecture.md) §9 and
§10. Spike 5 failed, so M2 is built against a fake worker only ([phase1-decisions.md](phase1-decisions.md)).

| Command from phase1-plan.md §4.2 | Output, 24 December 2026, 20:27 UTC |
| :--- | :--- |
| `.venv/bin/python -m unittest discover -s tests` | `Ran 216 tests in 16.790s`, `OK` |
| `grep -HE '^\*\*Result:\*\* (PASS\|FAIL\|BLOCKED)' docs/research/spike-[1-5]-*.md` | Five lines: spikes 1 to 4 PASS, spike 5 FAIL |
| `docker ps --all --filter label=botbattery.spike=1 --format '{{.Names}}'` | Empty |
| `grep -n 'to test' docs/vision/architecture.md` | Empty |
| `grep -n 'not tested (blocked)' docs/vision/architecture.md` | Empty, and no spike is BLOCKED |

### M2: gates 2 and 3 met with a fake worker, gate 1 met with a real one

Commands from phase2-plan.md §4.2, run on commit `934af9e`, 25 December 2026, 01:36 UTC:

| Command | Output |
| :--- | :--- |
| `.venv/bin/python -m unittest discover -s tests` | `Ran 608 tests in 92.631s`, `OK (skipped=4)`. The 4 need Docker; with `BOTBATTERY_DOCKER_TESTS=1` all 608 pass |
| `.venv/bin/python -m unittest -v tests.test_harness_gates` | `Ran 12 tests in 9.061s`, `OK`; 7 kills and 5 refusals, listed below |
| `.venv/bin/python scripts/m2_demo.py` | Exit 0, `all steps as expected, 12 s`; output below |
| `docker ps --all --filter label=botbattery.run=1` | Empty; the same for `botbattery.spike=1` |

- **Gate 1, a real change through the harness: met** on 25 December 2026, 02:31 to 02:33 UTC, after the unattended run. That run had left it
  open for the user, as [phase2-scope.md](phase2-scope.md) §3 demands when spike 5 is not PASS. `botbattery run
  .harness/tasks/version-option.toml` ended with exit code 0 and commit `403d917` on the local branch `botbattery/version-option`:
  - Haiku 5.5 did it in 7 turns and 35 seconds, with 127 k tokens, 77% of them read from cache, and no repair.
  - The harness's check ran 490 tests in 128 seconds, and they passed.
  - The transcript and Claude's own log were saved. No container, clone or judge was left, and the token is in no record.
- **Gate 2, a killed harness: met.** A real harness process gets SIGKILL in `preparing`, `working`, `checking` (3 tests) and `committing`
  (before the commit exists, and after the branch was made). Starting it again ends in `accepted`, with one commit, all transcripts
  readable, and no clone, judge, lock or process left. The second review of the engine added 624 random kills without a failure.
- **Gate 3, bad work: met.** An empty change, a file changed after submission, a failing check and an edited contract each get one repair
  prompt and are then rejected. No branch is made, and the refused work is kept under `refs/harness/rejected/<run>`.

```text
1. refused, repaired, accepted: botbattery/repair e65a87397982; Botbattery-Task: repair; Botbattery-Run: run-d33b985abe63
2. harness killed with SIGKILL: task working, its container still runs
   started again: leftover container gone, accepted, one commit 1b483904489d
3. a check that tries to connect fails: Network is unreachable
4. left of 4 runs: containers by label: none, clones: none, judges: none
all steps as expected, 12 s
```

**What this does not show.** One small real task passed at the first attempt. A repair, a cancel, a limit and a kill have been tried only
with the fake worker.

## 3. Decisions for you, most important first

Answered on 25 December 2026: 1 yes, for this one task; 2 done; 3 by hand for now; 4 confirmed; 5 done; 6 merged
into the local `main`, together with `botbattery/version-option`, and not pushed. The setting of
item 2 was removed after the task, so another real task needs it again. The list is kept as it was written at the end of the run.

1. **The worker's token (Q-5).** It decides whether gate 1 can run. The options are in [phase1-decisions.md](phase1-decisions.md).
   Recommended: accept the risk for the one small change of gate 1 while you watch, and build the proxy that keeps the token out of the
   container before workers run unattended (M3).
2. **Gate 1 itself**, if you accept. The task (a `--version` option) and the contract are committed, and the contract's checks pass on
   commit `934af9e` in the check container (487 tests, 119 s).
   - Put `accept_token_risk = "the worker can read its own token"` in `~/.config/botbattery/config.toml`.
   - Run `.venv/bin/botbattery run .harness/tasks/version-option.toml`. It uses Haiku 5.5 unless the file sets `model`.
   - Look at `git log -p HEAD..botbattery/version-option`, the tests included, and merge it by hand.
3. **How accepted work is merged.** The harness only makes the branch `botbattery/<task>` (DEC-2.3). A pass is as good as the diff you
   read: checks run tests that the worker may change, and code that runs as a test can forge a result.
4. **Settings files in the repository (DEC-2.11).** The harness refused a base commit with `.claude/settings.json`, so it could never have
   worked on botbattery. It now leaves these files out of the worker's clone and puts them back. This changes part of D-8, which you
   may want to confirm. It was not tried with a real worker.
5. **Names.** Proposed, not done: call the distribution `botbattery` in place of `Python-Base`, move `tools.harness` to its own package
   `botbattery`, and drop the template command `protoproject`.
6. **The branch.** `m1-m2-run` is local. Review it, then merge or push it yourself.

All smaller choices are in [phase1-decisions.md](phase1-decisions.md) and [phase2-decisions.md](phase2-decisions.md), each with a way
back.

## 4. Failures and what was tried

- **Spike 5 failed its threshold:** 14 of 15 probes were refused, but the worker's shell can read the token of its parent process. No
  second way was tried, because choosing one is your decision.
- **An empty settings directory does not hold a worker back** (spike 2). Rules that the harness sends with the session do.
- **Reviews found wrong behaviour in most code packages.** The worst: planted Git filters ran commands in the harness (WP-1.3), planted
  bytecode made broken code pass its checks (WP-2.3), a worker could stop its refused work from being saved (WP-2.4), and one stuck run
  blocked all others (WP-2.5). All are fixed, each with a test.
- **Repairs that were not enough at first:** WP-1.3 needed a worker one tier up. WP-2.3 needed a few more exact edits after its second
  review.
- **Known limits, left as they are:**
  - If Git itself is killed while it writes to your repository, its lock file stays. The harness names the file and does not delete it.
  - If Docker stops in the middle of a check, the check counts as failed and not as an error. It never counts as passed.
  - The whole suite takes 60 to 90 seconds, against 17 at the end of M1.
- **Refused by the command guard:** one `git add` with the file names in a variable. The files were then named one by one.

## 5. Tokens, cache and quota

The whole run cost $32.66 at list price (568 requests, 56.7 M tokens in, 94% from cache, 1.09 M out).

| Role | Agents | Tokens in (cache share) | Tokens out | Cost | Share |
| :--- | ---: | ---: | ---: | ---: | ---: |
| Implementer, Sonnet 5.6 | 10 | 25.66 M (95%) | 707 k | $15.00 | 46% |
| Orchestrator, Opus 5.6 | 1 | 22.97 M (98%) | 138 k | $11.20 | 34% |
| Reviewer, Sonnet 5.6 | 18 | 7.71 M (85%) | 231 k | $5.94 | 18% |
| Implementer one tier up, Opus 5.6 | 1 | 0.13 M (73%) | 10 k | $0.51 | 2% |
| Mechanic, Haiku 5.5 | 4 | 0.26 M (70%) | 9 k | $0.02 | 0% |

- **The orchestrator is no longer the largest part:** 34%, against 69% in the rehearsal. Its cost is almost all rereading its own context,
  so shorter sessions would help more than shorter answers.
- **Review is worth its price.** 18% of the cost found every serious defect named above. Keep a fresh reviewer who attacks the code, and a
  second narrow review after each repair of wrong behaviour.
- **Sonnet can build from a full brief.** Only one package needed a worker one tier up.
- **Exact edits belong to the mechanic.** Four jobs cost two cents together.
- **Quota:** up to the second rise the run used about 16 points of the week. The five-hour window forced one pause.

## 6. What is left

- **Running:** nothing. No container of either label, and no process that the run started.
- **Kept on purpose:** the image `botbattery-worker` (738 MB), which gate 1 needs. The spike image was removed.
- **Ignored by Git:** `.botbattery/` (57 MB), with the raw logs of the spikes, the briefs and the quota record. Delete it if you do not
  want to look things up. `node_modules/` in `spikes/` is ignored too.
- **Files that are not ours:** none appeared in `git status`. The ignored folder `scratchpad/` was there before and was not touched.
