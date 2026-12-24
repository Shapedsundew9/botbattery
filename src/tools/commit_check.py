"""Check that a commit did not sweep in paths it must never commit.

Usage: ``python -m tools.commit_check [REV] [--expect PATH]...``
"""

import argparse
import os
import subprocess
import sys
from collections.abc import Sequence
from typing import NoReturn

FORBIDDEN = (".shared", ".devcontainer", ".botbattery", "scratchpad")


class CheckError(Exception):
    """The commit could not be checked."""


class _Parser(argparse.ArgumentParser):
    """Argument parser that reports bad arguments as a CheckError instead of printing usage."""

    def error(self, message: str) -> NoReturn:
        raise CheckError(message)


def _git(*args: str) -> bytes:
    """Run git on the repository of the current directory and return its stdout."""
    # GIT_DIR and GIT_WORK_TREE would point git away from the current directory.
    env = {name: value for name, value in os.environ.items() if name not in ("GIT_DIR", "GIT_WORK_TREE")}
    try:
        # Replace refs could show a different commit from the one that was made.
        result = subprocess.run(["git", "--no-replace-objects", *args], capture_output=True, env=env, check=False)
    except (OSError, ValueError) as error:
        raise CheckError(f"cannot run git: {error}") from error
    if result.returncode != 0:
        lines = os.fsdecode(result.stderr).splitlines()
        raise CheckError(lines[0] if lines else f"git {args[0]} failed")
    return result.stdout


def _resolve(rev: str) -> str:
    """Return the full hash of the commit that rev names."""
    _git("rev-parse", "--git-dir")  # Outside a repository, fail with git's own message.
    not_a_commit = f"not a commit: '{rev}'"
    if not rev:
        raise CheckError(not_a_commit)
    verify = ("rev-parse", "--verify", "--quiet", "--end-of-options")
    try:
        # REV on its own first: in ":/text^{commit}" the suffix would be part of the search text.
        name = _git(*verify, rev).decode("ascii").strip()
        if not name.isalnum():  # "^HEAD" resolves to a negated hash.
            raise CheckError(not_a_commit)
        return _git(*verify, f"{name}^{{commit}}").decode("ascii").strip()
    except CheckError as error:
        raise CheckError(not_a_commit) from error


def _changed_paths(*commits: str) -> list[str]:
    """Return the paths changed by one commit, or between a parent and a commit."""
    output = _git(
        "diff-tree", "-r", "-z", "--root", "--no-commit-id", "--name-only", "--no-renames", "--no-relative",
        "--ignore-submodules=none", *commits,
    )  # fmt: skip
    return [os.fsdecode(name) for name in output.split(b"\0") if name]


def _escape(text: str) -> str:
    """Return text as a single line that stdout can always print."""
    encoding = sys.stdout.encoding or "utf-8"
    parts = []
    for char in text:
        if "\udc80" <= char <= "\udcff":  # A byte that os.fsdecode could not decode.
            parts.append(f"\\x{ord(char) - 0xDC00:02x}")
        elif char == "\\" or not char.isprintable():
            parts.append(char.encode("unicode_escape").decode("ascii"))
        else:
            try:
                char.encode(encoding)
                parts.append(char)
            except UnicodeEncodeError:
                parts.append(char.encode("unicode_escape").decode("ascii"))
    return "".join(parts)


def _offence(path: str, expected: Sequence[str]) -> str | None:
    """Return why a changed path is not allowed, or None if it is."""
    top = path.split("/", 1)[0]
    if top in FORBIDDEN:
        return f"forbidden path ({top})"
    if expected and path not in expected:
        return "not an expected path"
    return None


def _check(rev: str, expected: Sequence[str]) -> int:
    """Print the verdict on a commit and return the exit code."""
    commit = _resolve(rev)
    short = commit[:12]
    parents = _git("rev-list", "--parents", "-n", "1", commit).decode("ascii").split()[1:]
    is_merge = len(parents) > 1
    paths = _changed_paths(parents[0], commit) if is_merge else _changed_paths(commit)
    offences = [f"commit {short}: merge commit"] if is_merge else []
    for path in paths:
        reason = _offence(path, expected)
        if reason:
            offences.append(f"{_escape(path)}: {reason}")
    if offences:
        print("\n".join(offences))
        return 1
    print(f"OK: commit {short}, {len(paths)} changed path(s), no offence")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run the check. Return 0 if clean, 1 on an offence, 2 if the commit cannot be checked."""
    parser = _Parser(prog="commit_check", description="Check the paths changed by a commit.")
    parser.add_argument("rev", nargs="?", default="HEAD", metavar="REV", help="commit to check (default: HEAD)")
    parser.add_argument(
        "--expect", action="append", default=[], metavar="PATH", help="allow only the listed paths; repeatable"
    )
    try:
        args = parser.parse_args(argv)
        return _check(args.rev, args.expect)
    except CheckError as error:
        print(f"commit_check: {_escape(str(error))}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
