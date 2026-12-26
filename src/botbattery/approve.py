"""What a finished phase would bring into the user's branch, as text the user reads.

The user decides about a merge with this text, so nothing may be missing or hidden in it:
no configuration and no `.gitattributes` file may change what Git shows, and nothing is cut.
"""

import os
from collections.abc import Sequence
from pathlib import Path

from botbattery.contract import matching
from botbattery.project import load_project
from botbattery.review import visible
from botbattery.store import Phase, PhaseState, Store
from botbattery.workspace import git

MAX_PATHS = 500  # in one call of Git

# For the list of names and for the diff: both must see the same changes.
_COMPARE = ("--no-renames", "--ignore-submodules=none")
_PATCH = (*_COMPARE, "--no-ext-diff", "--no-textconv", "--no-color", "--text")


class ApproveError(Exception):
    """A phase cannot be shown or approved as asked."""


def finished_phase(store: Store, phase_id: str) -> Phase:
    """Return the phase. Raises UnknownPhase, or ApproveError if it is not accepted."""
    phase = store.phase(phase_id)
    if phase.state != PhaseState.ACCEPTED:
        raise ApproveError(f"phase {phase.id} is not finished: its state is {phase.state}")
    return phase


def describe(repo: Path, phase: Phase) -> str:
    """Return the commits and the whole diff of the phase, the changed tests first.

    It reads the stored commits, never the branch, which may have moved.
    """
    base, commit = phase.base_commit, phase.commit_id
    patterns = load_project(repo, base).tests
    changes = _changes(repo, base, commit)
    tests = set(matching(patterns, [path for _, path in changes]))
    changed_tests = [change for change in changes if change[1] in tests]
    others = [change for change in changes if change[1] not in tests]
    lines = [
        f"Phase {phase.id}: {_one_line(phase.title)}",
        f"Commit {commit} on {phase.branch}",
        f"Base {base}",
        "Commits:",
        *(f"  {_one_line(line)}" for line in _commits(repo, base, commit)),
        "Changed tests:",
        *_listed(changed_tests),
        "Other changed files:",
        *_listed(others),
    ]
    diffs = (
        _diff(repo, base, commit, [path for _, path in group])
        for group in (changed_tests, others)
    )
    # A line of the diff ends with "\n" alone: `visible` keeps it and escapes "\r".
    return visible("".join(f"{line}\n" for line in lines) + "".join(diffs))


def _decode(data: bytes) -> str:
    return data.decode(errors="backslashreplace")


def _one_line(text: str) -> str:
    return visible(text.replace("\n", "\\n"))


def _commits(repo: Path, base: str, commit: str) -> list[str]:
    """Return the short ID and subject of each commit, oldest first."""
    out = git(repo, "rev-list", "--reverse", "--topo-order", "--no-commit-header",
              "--format=%h %s", f"{base}..{commit}", "--")
    # Not `splitlines`: a subject may hold other characters that end a line.
    return [_decode(line) for line in out.split(b"\n")[:-1]]


def _changes(repo: Path, base: str, commit: str) -> list[tuple[str, str]]:
    """Return the letter and the path of each change."""
    out = git(repo, "diff-tree", "-r", "-z", "--name-status", *_COMPARE, base, commit, "--")
    fields = out.split(b"\0")[:-1]
    return [
        (_decode(letter), os.fsdecode(path))
        for letter, path in zip(fields[::2], fields[1::2], strict=True)
    ]


def _listed(changes: list[tuple[str, str]]) -> list[str]:
    return [f"  {letter} {_one_line(path)}" for letter, path in changes] or ["  none"]


def _diff(repo: Path, base: str, commit: str, paths: Sequence[str]) -> str:
    """Return the diff of these paths. Without paths Git is not called: it would show all."""
    return "".join(
        _decode(git(repo, "--literal-pathspecs", "diff-tree", "-r", "-p", *_PATCH,
                    base, commit, "--", *paths[start:start + MAX_PATHS]))
        for start in range(0, len(paths), MAX_PATHS)
    )
