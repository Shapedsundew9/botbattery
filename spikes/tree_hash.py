"""Hash a Git workspace as it is now, without trusting anything in its ``.git``.

The worker can write its workspace's ``.git``: filters, hooks, fsmonitor, ignore
and sparse rules and index flags. So Git runs here with a "judge" Git folder
that only the harness writes, outside the workspace. The workspace only gives
the files. What its ``.gitignore`` files ignore stays outside the hash, and its
``.gitattributes`` may still normalise content, such as line endings.
"""

import os
import stat
import subprocess
import tempfile
from pathlib import Path

JUDGE_CONFIG = {
    "core.bare": "false",
    "core.fileMode": "true",
    "core.autocrlf": "false",
    "core.fsmonitor": "false",
    "core.untrackedCache": "false",
    "core.hooksPath": "/dev/null",
    "core.excludesFile": "/dev/null",
    "core.attributesFile": "/dev/null",
    "core.symlinks": "true",
    "core.sparseCheckout": "false",
}
GITLINK = "160000"
GIT_TIMEOUT = 60  # seconds for one Git call


class TreeHashError(Exception):
    """The workspace cannot be hashed completely."""


def git(folder: Path, *args: str, env: dict[str, str] | None = None) -> str:
    """Run Git in ``folder`` and return its output. ``env`` adds variables.

    Inherited ``GIT_*`` variables are dropped, and the system and user
    configuration are not read. Raises TreeHashError if Git fails or takes
    longer than ``GIT_TIMEOUT``.
    """
    clean = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    clean |= {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    try:
        done = subprocess.run(
            ["git", "-C", str(folder), *args],
            env=clean | (env or {}), capture_output=True, check=False, timeout=GIT_TIMEOUT,
        )
    except subprocess.TimeoutExpired as error:
        raise TreeHashError(f"git {' '.join(args)} took over {GIT_TIMEOUT} s") from error
    if done.returncode:
        message = done.stderr.decode(errors="replace").strip()
        raise TreeHashError(f"git {' '.join(args)} failed: {message}")
    return os.fsdecode(done.stdout)


def make_judge(source_repo: Path, base: str, judge_dir: Path) -> None:
    """Make a bare judge repository that holds ``base`` from ``source_repo``.

    Call it before the worker can write ``source_repo``. ``base`` is a full
    commit hash. The judge has no hooks, remote or alternates.
    """
    judge = Path(judge_dir).resolve()
    judge.mkdir(parents=True)  # an existing folder could hold planted settings
    git(judge, "init", "--quiet", "--bare", "--template=")
    for name, value in JUDGE_CONFIG.items():
        git(judge, "config", name, value)
    git(judge, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
        str(Path(source_repo).resolve()), base)
    git(judge, "update-ref", "refs/judge/base", base)


def _check_files(workspace: Path) -> None:
    """Fail on anything that Git would leave out without an error, or wait on.

    Git blocks on a named pipe called ``.gitignore`` or ``.gitattributes``, and
    skips other special files. It records a symlink without following it, also
    under those two names, so a symlink to a special file is harmless.
    """

    def fail(error: OSError) -> None:
        raise TreeHashError(f"cannot read {error.filename}: {error.strerror}")

    top = str(workspace)
    for folder, subfolders, files in os.walk(top, onerror=fail):
        if folder == top:
            subfolders[:] = [name for name in subfolders if name != ".git"]
            files = [name for name in files if name != ".git"]
        for name in [*subfolders, *files]:
            path = os.path.join(folder, name)
            if name.casefold() == ".git" and folder != top:
                raise TreeHashError(f"nested Git repository: {path}")
            try:
                mode = os.lstat(path).st_mode
                if stat.S_ISREG(mode):
                    with open(path, "rb"):
                        pass
                elif not (stat.S_ISDIR(mode) or stat.S_ISLNK(mode)):
                    raise TreeHashError(f"special file (pipe, socket or device): {path}")
            except OSError as error:
                fail(error)


def tree_hash(workspace: Path, judge_dir: Path, base: str) -> str:
    """Return the Git tree of everything in ``workspace`` that is not ignored.

    Files of ``base`` count even if an ignore rule matches them. The tree and
    its files are written to the judge. Raises TreeHashError if the tree could
    not show everything.
    """
    workspace, judge = Path(workspace).resolve(), Path(judge_dir).resolve()
    if judge.is_relative_to(workspace):
        raise TreeHashError("the judge must be outside the workspace")
    _check_files(workspace)
    repo = (f"--git-dir={judge}", f"--work-tree={workspace}")
    with tempfile.TemporaryDirectory(prefix="tree-hash-") as temp:
        # An index made from the base has no flags and no file times to trust.
        env = {"GIT_INDEX_FILE": str(Path(temp) / "index")}
        git(workspace, *repo, "read-tree", base, env=env)
        git(workspace, *repo, "add", "-A", env=env)
        tree = git(workspace, *repo, "write-tree", env=env).strip()
    for entry in git(judge, "ls-tree", "-r", "-z", tree).split("\0"):
        if entry.startswith(GITLINK):
            path = entry.partition("\t")[2]
            raise TreeHashError(f"the tree holds a submodule, whose files are not hashed: {path}")
    return tree
