"""Run all tests in parallel processes and check that every test found was run.

A unit is a module, a class of a slow module, or a single method for the gates
and for classes whose names start with Killed or Crash. Docker units start first.
"""

import os
import re
import subprocess
import sys
import time
import unittest
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BY_CLASS = {
    "acp_worker", "approve", "checks", "cli", "containers",
    "engine", "phase", "quota", "store", "workspace",
}
PARALLEL = 8
LIMIT_SECONDS = 900  # for one unit; a hung test must not hang the run


@dataclass
class Result:
    """What one unit did in its own process."""

    unit: str
    exit_code: int
    ran: int
    skipped: int
    seconds: float
    stderr: str


def cases(suite: unittest.TestSuite) -> Iterator[unittest.TestCase]:
    """Yield the single tests of a suite, however deeply nested."""
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from cases(item)
        else:
            yield item


def unit_of(test_id: str) -> str:
    """Return the name of the unit that runs the test with this id."""
    parts = test_id.split(".")
    # The id ends in module, class and method; packages may come before them.
    module = len(parts) - 3
    short = parts[module].removeprefix("test_harness_")
    by_class = short in BY_CLASS
    if short == "gates" or (by_class and parts[module + 1].startswith(("Killed", "Crash"))):
        length = module + 3
    elif by_class:
        length = module + 2
    else:
        length = module + 1
    name = ".".join(parts[:length])
    return name if name.startswith("tests.") else f"tests.{name}"


def find_tests(root: Path) -> tuple[dict[str, int], dict[str, str], int]:
    """Return the tests of each unit, the errors of broken modules, and the number of skipped modules."""
    loader = unittest.TestLoader()
    suite = loader.discover(str(root / "tests"))
    units: dict[str, int] = {}
    broken: dict[str, str] = {}
    skipped = 0
    for case in cases(suite):
        test_id = case.id()
        if test_id.startswith("unittest.loader.ModuleSkipped."):
            skipped += 1
        elif test_id.startswith("unittest.loader."):
            # A module that failed to import: the method name is the module.
            name = test_id.split(".", 3)[3]
            name = name if name.startswith("tests.") else f"tests.{name}"
            error = getattr(case, "_exception", "cannot be loaded")
            broken[name] = str(error)
        else:
            unit = unit_of(test_id)
            units[unit] = units.get(unit, 0) + 1
    return units, broken, skipped


def run_unit(unit: str) -> Result:
    """Run one unit with unittest in a new process at the repository root."""
    started = time.monotonic()
    try:
        process = subprocess.run(
            [sys.executable, "-m", "unittest", unit],
            cwd=ROOT,
            env=os.environ,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=LIMIT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return Result(unit, -1, 0, 0, time.monotonic() - started, f"no end after {LIMIT_SECONDS} s")
    ran = re.search(r"^Ran (\d+) test", process.stderr, re.MULTILINE)
    # The summary is the last such line; tests may print their own before it.
    skipped = re.findall(r"^(?:OK|FAILED) \(.*?skipped=(\d+)", process.stderr, re.MULTILINE)
    return Result(
        unit=unit,
        exit_code=process.returncode,
        ran=int(ran[1]) if ran else 0,
        skipped=int(skipped[-1]) if skipped else 0,
        seconds=time.monotonic() - started,
        stderr=process.stderr,
    )


def main() -> int:
    """Run the whole suite and return 0 only if every test found ran and passed."""
    started = time.monotonic()
    sys.path.insert(0, str(ROOT))
    units, broken, modules_skipped = find_tests(ROOT)
    order = sorted(units, key=lambda unit: ("Docker" not in unit, unit))
    with ThreadPoolExecutor(PARALLEL) as pool:
        results = list(pool.map(run_unit, order))

    bad = [r for r in results if r.exit_code or r.ran != units[r.unit]]
    for name, error in broken.items():
        print(f"BAD {name}: cannot be imported\n{error[-1500:]}")
    for result in bad:
        print(
            f"BAD {result.unit}: exit code {result.exit_code}, "
            f"ran {result.ran}, expected {units[result.unit]}\n{result.stderr[-1500:]}"
        )

    # A module that skips itself counts as one test, as in unittest.
    found = sum(units.values()) + modules_skipped
    if not units:
        print("No test was found.")
    longest = max(((r.seconds, r.unit) for r in results), default=(0.0, "none"))
    print(
        f"found {found}, ran {sum(r.ran for r in results) + modules_skipped}, "
        f"skipped {sum(r.skipped for r in results) + modules_skipped}, bad {len(bad) + len(broken)}, "
        f"{time.monotonic() - started:.0f}s, longest ({longest[0]:.1f}, {longest[1]!r})"
    )
    return 1 if bad or broken or not units else 0


if __name__ == "__main__":
    sys.exit(main())
