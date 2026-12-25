# Run Report: M1, then M2

Status: in progress. Started 24 December 2026, 18:01 UTC, on branch `m1-m2-run`.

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
