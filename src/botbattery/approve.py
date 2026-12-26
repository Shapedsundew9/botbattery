"""What a finished phase would bring into the user's branch, as text the user reads.

The user decides about a merge with this text, so nothing may be missing or hidden in it:
no configuration and no `.gitattributes` file may change what Git shows, and nothing is cut.
Also here: what `approve` must know about the user's repository before it asks and merges.
"""

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

from botbattery.contract import matching
from botbattery.phase import check_clean
from botbattery.project import load_project
from botbattery.review import visible
from botbattery.store import Phase, PhaseState, Store
from botbattery.workspace import (
    GIT_TIMEOUT,
    GitFailed,
    current_branch,
    git,
    merge_unfinished,
    resolve_base,
)

MAX_PATHS = 500  # in one call of Git
MAX_CONFLICTS_NAMED = 5
_NO_MONITOR = ("-c", "core.fsmonitor=false")  # it would run a command of the configuration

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


def checked_out_branch(repo: Path) -> str:
    """Return the name of the branch that `HEAD` is on. Raises ApproveError if on none."""
    branch = current_branch(repo)
    if branch is None:
        raise ApproveError("HEAD is detached: check out the branch to merge into")
    return branch


def is_merged(repo: Path, commit: str) -> bool:
    """Say if ``commit`` is in the history of `HEAD`."""
    return not git(repo, "rev-list", "--max-count=1", commit, "^HEAD", "--")


def check_safe(repo: Path, phase: Phase, branch: str, head: str) -> None:
    """Refuse a merge of the phase that is not safe; change neither refs, files nor index.

    ``branch`` and ``head`` are the checked-out branch and its commit as the user saw them.
    Raises ApproveError, or PhaseError for a tree that is not clean.
    """
    if (now := checked_out_branch(repo)) != branch:
        raise ApproveError(f"{_one_line(now)} is checked out, not {_one_line(branch)}: run again")
    if (now := resolve_base(repo)) != head:
        raise ApproveError(f"HEAD moved from {head} to {now}: run again")
    _check_phase_branch(repo, phase)
    if git(repo, "rev-list", "--max-count=1", phase.base_commit, "^HEAD", "--"):
        raise ApproveError(
            f"HEAD does not have the base {phase.base_commit} of the phase: check out the "
            "branch that the phase started from"
        )
    if merge_unfinished(repo):
        raise ApproveError("a merge is not finished: commit it or run git merge --abort")
    check_clean(repo)
    _check_hidden_files(repo, phase)
    if (files := _conflicts(repo, phase.commit_id)) is not None:
        named = ", ".join(_one_line(name) for name in files[:MAX_CONFLICTS_NAMED])
        more = len(files) - MAX_CONFLICTS_NAMED
        place = f" in {named}{f' and {more} more' if more > 0 else ''}" if files else ""
        raise ApproveError(
            f"the merge has conflicts{place}: "
            f"merge {phase.branch} by hand and resolve them"
        )


def _check_phase_branch(repo: Path, phase: Phase) -> None:
    ref = f"refs/heads/{phase.branch}"
    out = git(repo, "for-each-ref", "--format=%(objectname) %(refname)", ref)
    # The pattern also matches the refs below it.
    found = [oid for oid, name in (line.split(" ", 1) for line in _decode(out).splitlines())
             if name == ref]
    if not found:
        raise ApproveError(
            f"the branch {phase.branch} is gone: to approve, create it again at {phase.commit_id}"
        )
    if found[0] != phase.commit_id:
        raise ApproveError(
            f"the branch {phase.branch} is at {found[0]}, not at the accepted commit "
            f"{phase.commit_id}: set it back to approve"
        )


def _check_hidden_files(repo: Path, phase: Phase) -> None:
    """Refuse a file that the merge could overwrite and that `check_clean` does not see."""
    out = git(repo, *_NO_MONITOR, "ls-files", "-v", "-z")
    letters = {os.fsdecode(entry[2:]): chr(entry[0]) for entry in out.split(b"\0")[:-1]}
    for path, letter in letters.items():
        if letter.islower():
            raise ApproveError(
                f"{_one_line(path)} is marked as assume-unchanged: run "
                "git update-index --no-assume-unchanged on it"
            )
    for _, path in _changes(repo, phase.base_commit, phase.commit_id):
        if path in letters:
            if letters[path] == "S":
                raise ApproveError(
                    f"{_one_line(path)} is marked as skip-worktree: run "
                    "git update-index --no-skip-worktree on it"
                )
        elif _in_the_way(repo, path, letters):
            raise ApproveError(
                f"{_one_line(path)}: the merge could overwrite what is there or in its "
                "parent folders and is not in the index: move it away"
            )


def _in_the_way(repo: Path, path: str, index: dict[str, str]) -> bool:
    """Say if something on disk that the index does not have is where ``path`` goes."""
    parts = path.split("/")
    for end in range(1, len(parts)):
        parent = "/".join(parts[:end])
        full = repo / parent
        if not os.path.lexists(full):
            return False
        if full.is_symlink() or not full.is_dir():
            return parent not in index  # nothing below it is on disk
    full = repo / path
    if not os.path.lexists(full):
        return False
    if full.is_symlink() or not full.is_dir():
        return True

    def unreadable(error: OSError) -> None:
        raise error

    # A folder that becomes a file: all that is in it must be in the index.
    for folder, folders, files in os.walk(full, onerror=unreadable):
        links = [name for name in folders if os.path.islink(os.path.join(folder, name))]
        for name in [*files, *links]:
            if Path(folder, name).relative_to(repo).as_posix() not in index:
                return True
    return False


def _conflicts(repo: Path, commit: str) -> list[str] | None:
    """Merge ``commit`` without changing anything: return None if clean, else the files.

    Git names no file for some conflicts, such as a folder that was split in two by renames.
    """
    try:
        git(repo, *_NO_MONITOR, "-c", "merge.directoryRenames=conflict", "merge-tree",
            "--write-tree", "--name-only", "--no-messages", "-z", "HEAD", commit)
    except GitFailed as error:
        if error.returncode != 1:
            raise
        # The ID of the tree comes first.
        return [os.fsdecode(name) for name in error.output.split(b"\0")[1:-1]]
    return None


def user_identity(repo: Path) -> dict[str, str]:
    """Return the variables that make a commit the user's. Raises ApproveError without them.

    Name and email are read as the user's own Git sees them, global configuration included.
    """
    values = {key: _user_config(repo, key) for key in ("user.name", "user.email")}
    if missing := [key for key, value in values.items() if not value.strip()]:
        commands = " and ".join(f'git config --global {key} "..."' for key in missing)
        raise ApproveError(
            f"Git has no {' and no '.join(missing)} for the merge commit: set with {commands}"
        )
    return {
        f"GIT_{role}_{field}": values[f"user.{field.lower()}"]
        for role in ("AUTHOR", "COMMITTER")
        for field in ("NAME", "EMAIL")
    }


def merge_message(phase: Phase) -> str:
    """Return the message of the commit that merges the phase."""
    return f"Merge phase {phase.id}: {_one_line(phase.title)}"


def _user_config(repo: Path, key: str) -> str:
    """Return the value of ``key``, or "" if it is not set."""
    env = {
        name: value for name, value in os.environ.items()
        if not name.startswith("GIT_") and name != "BOTBATTERY_WORKER_TOKEN"
    }
    try:
        done = subprocess.run(
            ["git", "-C", str(repo), "config", "--get", key],
            env=env, capture_output=True, check=False, timeout=GIT_TIMEOUT,
        )
    except subprocess.TimeoutExpired as error:
        raise ApproveError(f"git config --get {key} took over {GIT_TIMEOUT} s") from error
    if done.returncode == 1:  # not set
        return ""
    if done.returncode:
        message = done.stderr.decode(errors="replace").strip()
        raise ApproveError(f"git config --get {key} failed: {message}")
    return os.fsdecode(done.stdout).removesuffix("\n")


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
