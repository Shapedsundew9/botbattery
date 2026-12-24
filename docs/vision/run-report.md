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
