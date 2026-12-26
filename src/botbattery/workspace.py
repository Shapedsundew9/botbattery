"""Everything the harness does with Git and with a worker's files.

The user's repository only ever gets one branch and, for refused work, one ref. The one
exception is a merge that the user approves: the checked-out branch, index and files then get
a merge commit, which is the user's. Each run has
two folders below the data folder: `clones/<run-id>/`, which the worker writes and which is
hostile afterwards, and `judges/<run-id>/`, a bare Git folder that only the harness writes.
Once the worker has started, no Git command uses the clone's `.git`: the clone only gives files.

The base's files that an agent would take as its settings (`known.SETTINGS_PATHS`) are
withheld from the clone, because the worker's adapter would read them; the tree of the
clone's work holds them as the base does.
"""

import contextlib
import fnmatch
import io
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import unicodedata
import uuid
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import IO, Any, Self

from botbattery import hostile
from botbattery.adapters import known

GIT_TIMEOUT = 60  # seconds for one Git call
MAX_ENTRIES = 100_000  # files and folders in a clone, ignored ones included
MAX_DEPTH = 64
MAX_TOTAL_BYTES = 1024 * 1024 * 1024
MAX_IGNORED = 1000  # names returned by `Workspace.ignored_files`
MAX_DIFF_LINE = 10_000  # bytes kept of one line by `Workspace.diff`
IDENTITY_NAME = "Botbattery"
IDENTITY_EMAIL = "botbattery@localhost"

# Git settings of the judge. The worker cannot reach them.
_JUDGE_CONFIG = {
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
# $GIT_DIR/info/attributes beats every .gitattributes file, so bytes are taken as they are.
_ATTRIBUTES = "* -text -eol -ident -filter -working-tree-encoding -export-ignore -export-subst\n"
# For commands in the user's repository: none of its hooks or maintenance may run.
_QUIET_REPO = (
    "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
    "-c", "gc.auto=0", "-c", "maintenance.auto=false", "-c", "fetch.writeCommitGraph=false",
)
_GITLINK = b"160000"
_REGULAR = (b"100644", b"100755")
_SAVED_MARK = "harness-saved"
_LOCK_NAMED = re.compile(r"'([^'\n]+\.lock)'")  # as Git names a lock file in its errors
_FULL_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_SAFE_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}")
# A line that could pass for a trailer of ours, or that makes Git stop looking for trailers.
_FORGED_LINE = re.compile(r"\s*(botbattery-[\w-]*\s*:|---)", re.IGNORECASE)


class WorkspaceError(Exception):
    """A Git or file operation of the workspace failed, or the workspace cannot be trusted."""


class GitFailed(WorkspaceError):
    """Git exited with something else than 0."""

    def __init__(self, message: str, returncode: int, output: bytes) -> None:
        super().__init__(message)
        self.returncode = returncode
        self.output = output


class UnsuitableBase(WorkspaceError):
    """The base commit holds something the harness does not work with."""


class BranchTaken(WorkspaceError):
    """The ref to create already exists with other content."""


class NotSaved(WorkspaceError):
    """The workspace may hold work that has not been saved."""


def git(
    folder: Path,
    *args: str,
    env: dict[str, str] | None = None,
    data: bytes | None = None,
    stdout: IO[bytes] | None = None,
) -> bytes:
    """Run Git in ``folder`` and return its output, or write it to ``stdout``.

    Inherited ``GIT_*`` variables and the worker's token are dropped, and the system and
    user configuration are not read. ``env`` adds variables, ``data`` is the input.
    Raises GitFailed if Git fails, WorkspaceError if it takes longer than ``GIT_TIMEOUT``.
    """
    clean = {
        name: value for name, value in os.environ.items()
        if not name.startswith("GIT_") and name != "BOTBATTERY_WORKER_TOKEN"
    }
    clean |= {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_NO_REPLACE_OBJECTS": "1",
    }
    command = " ".join(args)
    try:
        done = subprocess.run(
            ["git", "-C", str(folder), *args],
            env=clean | (env or {}),
            input=data or b"",
            stdout=stdout or subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=GIT_TIMEOUT,
        )
    except subprocess.TimeoutExpired as error:
        raise WorkspaceError(f"git {command} took over {GIT_TIMEOUT} s") from error
    if done.returncode:
        message = done.stderr.decode(errors="replace").strip()
        failure = f"git {command} failed: {message}"
        raise GitFailed(failure, done.returncode, done.stdout or b"")
    return done.stdout or b""


def resolve_base(repo: Path, base: str | None = None) -> str:
    """Return the full commit ID of ``base`` in ``repo``, of ``HEAD`` if it is None."""
    name = f"{base or 'HEAD'}^{{commit}}"
    return git(repo, "rev-parse", "--verify", "--end-of-options", name).decode().strip()


def check_branch_free(repo: Path, branch: str) -> None:
    """Raise BranchTaken if ``branch`` cannot be created in ``repo`` as things are.

    It may exist, or a branch may have the name of one of its folders, or the reverse.
    """
    ref = f"refs/heads/{branch}"
    top = f"refs/heads/{branch.split('/')[0]}"
    for name in os.fsdecode(git(repo, "for-each-ref", "--format=%(refname)", top)).splitlines():
        if name == ref:
            raise BranchTaken(f"{ref} exists already with other content")
        if ref.startswith(f"{name}/") or name.startswith(f"{ref}/"):
            raise BranchTaken(
                f"{ref} cannot be created while {name} exists: rename or delete that branch"
            )


def create_branch(repo: Path, branch: str, commit: str) -> None:
    """Create ``branch`` at a commit that the user's repository has. No hook runs.

    It is no error if the branch is there at that commit. Raises BranchTaken, and
    changes nothing, if it holds something else or cannot be created.
    """
    ref = f"refs/heads/{branch}"
    existing = _ref_value(repo, ref)
    if existing == commit:
        return
    if existing is not None:
        raise BranchTaken(f"{ref} exists already with other content")
    check_branch_free(repo, branch)
    _create_ref(repo, commit, ref, _disabled_hooks(repo))


def rejected_ref(run_id: str) -> str:
    """Return the ref that holds the refused work of a run."""
    return f"refs/harness/rejected/{run_id}"


def current_branch(repo: Path) -> str | None:
    """Return the name of the branch that `HEAD` is on, or None if it is on none."""
    try:
        ref = os.fsdecode(git(repo, "symbolic-ref", "--quiet", "HEAD")).removesuffix("\n")
    except WorkspaceError:
        return None
    return ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else None


def merge_unfinished(repo: Path) -> bool:
    """Say if `MERGE_HEAD` exists."""
    path = os.fsdecode(git(repo, "rev-parse", "--git-path", "MERGE_HEAD")).removesuffix("\n")
    return os.path.lexists(repo / path)


def merge_commit(repo: Path, commit: str, message: str, identity: dict[str, str]) -> str:
    """Merge ``commit`` into the checked-out branch and return the ID of the merge commit.

    There is always a merge commit. No hook runs. ``identity`` holds the variables of the
    author and committer. Raises WorkspaceError if `HEAD` is on no branch, a merge is not
    finished or Git fails. A merge that fails is aborted.
    """
    branch = current_branch(repo)
    if branch is None:
        raise WorkspaceError("HEAD is on no branch")
    env = _disabled_hooks(repo)
    # Git would add these options to ours. A variable, as the branch name may hold `=`.
    number = int(env["GIT_CONFIG_COUNT"])
    env[f"GIT_CONFIG_KEY_{number}"] = f"branch.{branch}.mergeOptions"
    env[f"GIT_CONFIG_VALUE_{number}"] = ""
    env["GIT_CONFIG_COUNT"] = str(number + 1)
    if merge_unfinished(repo):  # not ours: nothing may abort it
        raise WorkspaceError("a merge is not finished: MERGE_HEAD exists")
    # Each option is there so that the repository's configuration cannot change the merge.
    try:
        git(repo, *_QUIET_REPO, "-c", "merge.directoryRenames=conflict", "merge",
            "--no-ff", "-s", "ort", "--commit", "--no-squash", "--no-autostash", "--no-edit",
            "--no-gpg-sign", "--no-stat", "--no-log", "--no-verify-signatures",
            "--cleanup=whitespace", "-m", message, commit, env=env | identity)
    except BaseException as error:  # also Ctrl-C: nothing may be left half merged
        if merge_unfinished(repo):
            try:
                git(repo, *_QUIET_REPO, "merge", "--abort", env=env | identity)
            except WorkspaceError as abort:
                raise WorkspaceError(f"{error}; and {abort}") from error
        raise
    return git(repo, "rev-parse", "--verify", "HEAD").decode().strip()


def export_tree(git_dir: Path, tree: str, out: IO[bytes]) -> None:
    """Write the files of a tree or commit, byte for byte, to ``out`` as a tar stream.

    It only reads ``git_dir``, the judge or the user's repository.
    """
    entries = list(_tree_entries(git_dir, tree))
    with tempfile.TemporaryFile() as blobs:
        wanted = "".join(f"{oid}\n" for _, oid, _ in entries).encode()
        git(git_dir, "cat-file", "--batch", data=wanted, stdout=blobs)
        blobs.seek(0)
        with tarfile.open(
            fileobj=out, mode="w|", format=tarfile.GNU_FORMAT,
            encoding="utf-8", errors="surrogateescape",
        ) as tar:
            folders: set[str] = set()
            for mode, oid, path in entries:
                header = blobs.readline().split()
                if header[:2] != [oid.encode(), b"blob"]:
                    raise WorkspaceError(f"cannot read the file {path!r} of the tree")
                content = blobs.read(int(header[2]))
                blobs.read(1)  # the newline after each object
                parts = path.split("/")
                for end in range(1, len(parts)):
                    folder = "/".join(parts[:end])
                    if folder not in folders:
                        folders.add(folder)
                        tar.addfile(_tar_info(folder, tarfile.DIRTYPE, 0o755))
                if mode == b"120000":
                    info = _tar_info(path, tarfile.SYMTYPE, 0o777)
                    info.linkname = os.fsdecode(content)
                    tar.addfile(info)
                else:
                    permissions = 0o755 if mode == b"100755" else 0o644
                    info = _tar_info(path, tarfile.REGTYPE, permissions)
                    info.size = len(content)
                    tar.addfile(info, io.BytesIO(content))


def _tree_entries(git_dir: Path, tree: str) -> Iterator[tuple[bytes, str, str]]:
    """Yield mode, object ID and path of every file of a tree."""
    listing = git(git_dir, "ls-tree", "-r", "-z", "--full-tree", tree)
    for entry in listing.split(b"\0")[:-1]:
        info, _, path = entry.partition(b"\t")
        mode, _, oid = info.split()
        yield mode, oid.decode(), os.fsdecode(path)


def _ref_value(repo: Path, ref: str) -> str | None:
    out = git(repo, "for-each-ref", "--format=%(refname) %(objectname)", ref)
    for line in os.fsdecode(out).splitlines():
        name, _, value = line.partition(" ")
        if name == ref:
            return value
    return None


def _disabled_hooks(repo: Path) -> dict[str, str]:
    """Return the environment that switches off the hooks of the repository's config.

    `core.hooksPath` does not stop these. The settings go in variables, because a
    `-c` option would cut a hook name at its first `=`.
    """
    out = git(repo, "config", "--null", "--list", "--name-only")
    names = set()
    for key in os.fsdecode(out).split("\0"):
        section, _, rest = key.partition(".")
        name, dot, _ = rest.rpartition(".")
        if section == "hook" and dot:
            names.add(name)
    env = {"GIT_CONFIG_COUNT": str(len(names))}
    for number, name in enumerate(sorted(names)):
        env[f"GIT_CONFIG_KEY_{number}"] = f"hook.{name}.enabled"
        env[f"GIT_CONFIG_VALUE_{number}"] = "false"
    return env


def _create_ref(repo: Path, commit: str, ref: str, quiet: dict[str, str]) -> None:
    identity = {"GIT_COMMITTER_NAME": IDENTITY_NAME, "GIT_COMMITTER_EMAIL": IDENTITY_EMAIL}
    try:
        # The old value of zeros means: only if the ref does not exist.
        git(repo, *_QUIET_REPO, "update-ref", "--no-deref", ref, commit,
            "0" * len(commit), env=quiet | identity)
    except WorkspaceError:
        existing = _ref_value(repo, ref)
        if existing is None:
            raise
        if existing != commit:
            raise BranchTaken(f"{ref} exists already with other content") from None


class Workspace:
    """The clone and the judge of one run."""

    def __init__(self, repo: Path, data: Path, run_id: str, base: str) -> None:
        """Only compute the paths. Use `create` or `reopen`."""
        if not _SAFE_ID.fullmatch(run_id):
            raise WorkspaceError(f"not a usable run ID: {run_id!r}")
        if not _FULL_ID.fullmatch(base):
            raise WorkspaceError(f"the base must be a full commit ID, not {base!r}")
        self.repo = Path(repo).resolve()
        data = Path(data).resolve()
        self.run_id, self.base = run_id, base
        self.clone = data / "clones" / run_id
        self.judge = data / "judges" / run_id

    @classmethod
    def create(cls, repo: Path, data: Path, run_id: str, base: str) -> Self:
        """Make the judge and then the clone of ``base``. On failure both are removed.

        Raises UnsuitableBase if the base commit cannot be worked on.
        """
        workspace = cls(repo, data, run_id, base)
        workspace._check_repo()
        for folder in (workspace.judge, workspace.clone):
            if os.path.lexists(folder):
                raise WorkspaceError(f"the folder exists already: {folder}")
        try:
            workspace._make_judge()
            workspace._check_base()
            workspace._make_clone()
        except BaseException:
            for folder in (workspace.clone, workspace.judge):
                if folder.exists():
                    shutil.rmtree(folder)
            raise
        return workspace

    @classmethod
    def reopen(cls, repo: Path, data: Path, run_id: str, base: str) -> Self:
        """Return the workspace that an earlier process created, for recovery.

        Lock files in the judge are removed: only the harness writes there, and the caller
        holds the harness's lock, so they are left over from a killed Git.
        """
        workspace = cls(repo, data, run_id, base)
        if not workspace.judge.is_dir():
            raise WorkspaceError(f"there is no judge folder {workspace.judge}")
        _remove_locks(workspace.judge)
        # Without a clone, `create` stopped early. With the mark, `remove` may have.
        if workspace.clone.exists() and not (workspace.judge / _SAVED_MARK).exists():
            found = git(workspace.judge, "--git-dir=.", "rev-parse", "refs/judge/base")
            if found.decode().strip() != base:
                raise WorkspaceError(f"the judge of run {run_id} was made for another base")
        return workspace

    def _check_repo(self) -> None:
        out = git(self.repo, "rev-parse", "--is-shallow-repository", "--show-object-format")
        shallow, object_format = out.decode().split()
        if shallow == "true":
            raise UnsuitableBase("the repository is shallow: fetch its full history first")
        if object_format != "sha1":
            raise UnsuitableBase(f"{object_format} repositories are not supported, only sha1")

    def _make_judge(self) -> None:
        self.judge.mkdir(parents=True)
        git(self.judge, "init", "--quiet", "--bare", "--template=")
        for name, value in _JUDGE_CONFIG.items():
            git(self.judge, "config", name, value)
        _write_attributes(self.judge)
        git(self.judge, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
            str(self.repo), self.base)
        git(self.judge, "update-ref", "refs/judge/base", self.base)

    def _check_base(self) -> None:
        listing = git(self.judge, "ls-tree", "-r", "-t", "-z", self.base)
        for entry in listing.split(b"\0")[:-1]:
            info, _, raw = entry.partition(b"\t")
            mode, path = info.split()[0], os.fsdecode(raw)
            if mode == _GITLINK:
                reason = "a submodule"
            elif mode in _REGULAR and _is_withheld(path):
                continue
            else:
                reason = _settings_reason(path, folder=mode == b"040000")
            if reason:
                raise UnsuitableBase(f"the base commit holds {reason}: {path!r}")

    def _withheld(self) -> list[tuple[bytes, str, str]]:
        """Return mode, object ID and path of the base's files that the clone does not get."""
        return [
            entry for entry in self._entries(self.base)
            if entry[0] in _REGULAR and _is_withheld(entry[2])
        ]

    def _absent(self, path: str) -> bool:
        """Say if nothing in the clone is at ``path`` or stands where its folder would."""
        place = self.clone
        try:
            for part in path.split("/"):
                place /= part
                try:
                    mode = os.lstat(place).st_mode
                except FileNotFoundError:
                    return True
                except PermissionError:
                    # A folder that may be listed but not entered. Empty, it holds nothing.
                    if os.listdir(place.parent):
                        raise
                    return True
                if not stat.S_ISDIR(mode):
                    return False
        except OSError as error:
            raise WorkspaceError(f"cannot read {path!r}: {error.strerror}") from error
        return False

    def _make_clone(self) -> None:
        self.clone.mkdir(parents=True)
        git(self.clone, "init", "--quiet", "--template=", "--initial-branch=work")
        git(self.clone, "config", "user.name", "Botbattery worker")
        git(self.clone, "config", "user.email", "worker@localhost")
        # As in the judge, so that a fresh checkout has exactly the bytes of the base.
        _write_attributes(self.clone / ".git")
        git(self.clone, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
            str(self.judge), "refs/judge/base")
        # `HEAD` names `work` already. Withheld files are marked before the checkout,
        # which then leaves them out, and `git status` does not miss them.
        git(self.clone, "update-ref", "refs/heads/work", self.base)
        git(self.clone, "read-tree", self.base)
        if withheld := [path for _, _, path in self._withheld()]:
            git(self.clone, "update-index", "--skip-worktree", "--", *withheld)
        git(self.clone, "-c", "core.attributesFile=/dev/null",
            "checkout-index", "--all", "--index")

    def _check_files(self) -> None:
        """Fail on anything Git would leave out without an error or wait on, and on excess."""
        entries = total = 0
        folders = [(str(self.clone), 0)]
        try:
            if not stat.S_ISDIR(os.lstat(self.clone).st_mode):
                raise WorkspaceError(f"the clone is not a folder: {self.clone}")
            while folders:
                folder, depth = folders.pop()
                with os.scandir(folder) as listing:
                    for entry in listing:
                        if depth == 0 and entry.name == ".git":
                            continue
                        if entry.name.casefold() == ".git":
                            raise WorkspaceError(f"nested Git repository: {entry.path!r}")
                        entries += 1
                        if entries > MAX_ENTRIES:
                            raise WorkspaceError(f"more than {MAX_ENTRIES} files and folders")
                        if depth >= MAX_DEPTH:
                            raise WorkspaceError(f"folders nested over {MAX_DEPTH} deep")
                        info = entry.stat(follow_symlinks=False)
                        if stat.S_ISDIR(info.st_mode):
                            folders.append((entry.path, depth + 1))
                        elif stat.S_ISREG(info.st_mode):
                            total += info.st_size
                            if total > MAX_TOTAL_BYTES:
                                raise WorkspaceError(f"files over {MAX_TOTAL_BYTES} bytes in total")
                            _check_readable(entry.path)
                        elif not stat.S_ISLNK(info.st_mode):
                            raise WorkspaceError(
                                f"special file (pipe, socket or device): {entry.path!r}"
                            )
        except OSError as error:
            raise WorkspaceError(f"cannot read {error.filename!r}: {error.strerror}") from error

    @contextlib.contextmanager
    def _index(self) -> Iterator[dict[str, str]]:
        """Give the environment for a temporary index that holds the base.

        Its folder is in the judge, so that what a killed harness leaves goes with the run.
        """
        with tempfile.TemporaryDirectory(prefix="botbattery-index-", dir=self.judge) as temp:
            # An index made from the base has no flags and no file times to trust.
            env = {"GIT_INDEX_FILE": str(Path(temp) / "index")}
            self._on_files(env, "read-tree", self.base)
            yield env

    def _on_files(self, env: dict[str, str], *args: str) -> bytes:
        """Run Git with the judge's settings on the clone's files."""
        return git(self.clone, f"--git-dir={self.judge}", f"--work-tree={self.clone}",
                   *args, env=env)

    def tree(self) -> str:
        """Return the Git tree of everything in the clone that is not ignored.

        Files of the base count even if an ignore rule matches them. The tree and its
        files are written to the judge. A withheld file that the clone lacks is in the tree
        as in the base. Raises WorkspaceError if the tree could not
        show everything.
        """
        self._check_files()
        with self._index() as env:
            self._on_files(env, "add", "-A")
            back = b"".join(
                mode + b" " + oid.encode() + b"\t" + os.fsencode(path) + b"\0"
                for mode, oid, path in self._withheld()
                if self._absent(path)
            )
            if back:
                git(self.clone, f"--git-dir={self.judge}", f"--work-tree={self.clone}",
                    "update-index", "-z", "--index-info", env=env, data=back)
            tree = self._on_files(env, "write-tree").decode().strip()
        for mode, _, path in self._entries(tree):
            if mode == _GITLINK:
                raise WorkspaceError(f"the tree holds a submodule: {path!r}")
        return tree

    def _entries(self, tree: str) -> Iterator[tuple[bytes, str, str]]:
        """Yield mode, object ID and path of every file of a tree."""
        return _tree_entries(self.judge, tree)

    def changed_files(self, tree: str) -> list[str]:
        """Return the paths that differ between the base and ``tree``; a rename gives two."""
        out = git(self.judge, "diff-tree", "-r", "-z", "--no-renames", "--name-only",
                  self.base, tree)
        return [os.fsdecode(path) for path in out.split(b"\0")[:-1]]

    def ignored_files(self) -> list[str]:
        """Return up to ``MAX_IGNORED`` ignored paths; a wholly ignored folder ends in ``/``."""
        self._check_files()
        with self._index() as env:
            out = self._on_files(env, "ls-files", "-z", "--others", "--ignored",
                                 "--exclude-standard", "--directory")
        return [os.fsdecode(path) for path in out.split(b"\0")[:-1][:MAX_IGNORED]]

    def export(self, tree: str, out: IO[bytes]) -> None:
        """Write the files of ``tree``, byte for byte, to ``out`` as a tar stream."""
        export_tree(self.judge, tree, out)

    def commit_plan(self, tree: str, message: str, run_id: str, task_id: str) -> dict[str, Any]:
        """Return all fields of the commit of ``tree``, ready to be stored as JSON.

        ``message`` may come from the worker: it cannot add or fake a trailer.
        """
        for value in (run_id, task_id):
            if not _SAFE_ID.fullmatch(value):
                raise WorkspaceError(f"not a usable ID: {value!r}")
        text = _clean_message(message) or f"Botbattery task {task_id}"
        return {
            "tree": tree,
            "parent": self.base,
            "message": f"{text}\n\nBotbattery-Task: {task_id}\nBotbattery-Run: {run_id}\n",
            "name": IDENTITY_NAME,
            "email": IDENTITY_EMAIL,
            "time": int(time.time()),
        }

    def commit(self, plan: dict[str, Any], branch: str) -> str:
        """Commit the plan and create ``branch`` in the user's repository. Return the commit.

        Repeating it gives the same commit. Raises BranchTaken, and changes nothing, if
        the branch exists with something else.
        """
        ref = f"refs/heads/{branch}"
        git(self.repo, "check-ref-format", ref)
        commit = self._commit_tree(plan)
        self._publish(commit, ref)
        return commit

    def _commit_tree(self, plan: dict[str, Any]) -> str:
        env = {}
        for role in ("AUTHOR", "COMMITTER"):
            env[f"GIT_{role}_NAME"] = plan["name"]
            env[f"GIT_{role}_EMAIL"] = plan["email"]
            env[f"GIT_{role}_DATE"] = f"@{plan['time']} +0000"
        out = git(self.judge, "commit-tree", plan["tree"], "-p", plan["parent"], "-F", "-",
                  env=env, data=plan["message"].encode())
        return out.decode().strip()

    def _ref_value(self, ref: str) -> str | None:
        return _ref_value(self.repo, ref)

    def _publish(self, commit: str, ref: str) -> None:
        """Bring ``commit`` into the user's repository and create ``ref`` for it."""
        existing = self._ref_value(ref)
        if existing == commit:
            return
        if existing is not None:
            raise BranchTaken(f"{ref} exists already with other content")
        if ref.startswith("refs/heads/"):
            check_branch_free(self.repo, ref.removeprefix("refs/heads/"))
        git(self.judge, "update-ref", "refs/judge/commit", commit)
        quiet = _disabled_hooks(self.repo)
        try:
            git(self.repo, *_QUIET_REPO, "fetch", "--quiet", "--no-tags",
                "--no-write-fetch-head", "--no-recurse-submodules", "--no-auto-maintenance",
                str(self.judge), "refs/judge/commit", env=quiet)
            _create_ref(self.repo, commit, ref, quiet)
        except BranchTaken:
            raise
        except WorkspaceError as error:
            found = _LOCK_NAMED.search(str(error))
            if not found or not os.path.lexists(found[1]):
                raise
            raise WorkspaceError(
                f"the lock file {found[1]} is in the way, probably left by a stopped Git: "
                "if no Git command is running in this repository, delete that file and run "
                "again"
            ) from error

    def salvage(self) -> str | None:
        """Save the clone's files under ``refs/harness/rejected/<run-id>`` and return the ref.

        Returns None if they equal the base. The commit takes its time from the base
        commit, so the same content gives the same commit. Raises WorkspaceError if the
        files cannot be read completely, BranchTaken if the ref holds other work.
        """
        tree = self.tree()
        if tree == git(self.judge, "rev-parse", f"{self.base}^{{tree}}").decode().strip():
            return None
        base_time = git(self.judge, "show", "-s", "--format=%ct", self.base).decode().strip()
        plan = {
            "tree": tree,
            "parent": self.base,
            "message": f"Botbattery: refused work\n\nBotbattery-Run: {self.run_id}\n",
            "name": IDENTITY_NAME,
            "email": IDENTITY_EMAIL,
            "time": int(base_time),
        }
        ref = rejected_ref(self.run_id)
        self._publish(self._commit_tree(plan), ref)
        return ref

    def review_commit(self, tree: str) -> str:
        """Commit ``tree`` on the base in the judge, for a reviewer's workspace.

        The judge then takes the place of the user's repository in `create`.
        """
        base_time = git(self.judge, "show", "-s", "--format=%ct", self.base).decode().strip()
        plan = {
            "tree": tree,
            "parent": self.base,
            "message": "Botbattery: work to review\n",
            "name": IDENTITY_NAME,
            "email": IDENTITY_EMAIL,
            "time": int(base_time),
        }
        commit = self._commit_tree(plan)
        git(self.judge, "update-ref", "refs/judge/review", commit)
        return commit

    def diff(self, old: str, new: str, limit: int) -> tuple[str, bool]:
        """Return the unified diff of two trees or commits, and whether it was cut.

        Of a line, ``MAX_DIFF_LINE`` bytes are kept and marked as cut. Whole lines are
        returned up to ``limit`` bytes; the flag says that lines were left out.
        """
        # A file, as the diff may be far larger than what is wanted of it.
        with tempfile.TemporaryFile(dir=self.judge) as out:
            git(self.judge, "diff-tree", "-r", "-p", "--no-renames", "--no-ext-diff",
                "--no-textconv", "--no-color", old, new, stdout=out)
            out.seek(0)
            kept, size, cut = [], 0, False
            for line in _short_lines(out, MAX_DIFF_LINE):
                size += len(line)
                if size > limit:
                    cut = True
                    break
                kept.append(line)
        return b"".join(kept).decode(errors="replace"), cut

    def copy_logs(
        self, source_parts: Sequence[str], dest: Path, secrets: Iterable[str]
    ) -> hostile.CopyReport:
        """Copy the ``.jsonl`` files below ``source_parts`` of the clone into ``dest``."""
        return hostile.copy_files(self.clone, source_parts, dest, ".jsonl", secrets)

    def mark_saved(self) -> None:
        """Record on disk that salvage and log copy are done, which allows `remove`."""
        with open(self.judge / _SAVED_MARK, "wb") as mark:
            os.fsync(mark.fileno())
        folder = os.open(self.judge, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)

    def remove(self) -> None:
        """Delete the clone and the judge. Raises NotSaved without `mark_saved`.

        It may be repeated after a crash. No link is followed.
        """
        for parent in (self.clone.parent, self.judge.parent):
            if parent.is_symlink():
                raise WorkspaceError(f"will not delete through a link: {parent}")
        saved = os.path.lexists(self.judge / _SAVED_MARK)
        untouched = os.path.lexists(self.clone) or (
            self.judge.is_dir() and any(self.judge.iterdir())
        )
        if not saved and untouched:
            raise NotSaved(f"the work of run {self.run_id} has not been marked as saved")
        try:
            _delete(self.clone)
            _delete(self.judge, last=_SAVED_MARK)  # the mark stays until the end
        except OSError as error:
            raise WorkspaceError(f"cannot delete {error.filename!r}: {error.strerror}") from error


def _short_lines(source: IO[bytes], most: int) -> Iterator[bytes]:
    """Yield the lines of ``source``, long ones shortened, without ever holding one whole."""
    while line := source.readline(most):
        rest, shortened = line, False
        while not rest.endswith(b"\n") and (rest := source.readline(most)):
            shortened = shortened or rest != b"\n"
        if shortened:  # said here too: removing secrets may make the line short again
            line += b" [line cut]\n"
        elif not line.endswith(b"\n") and rest == b"\n":
            line += rest
        yield line


def _settings_reason(path: str, *, folder: bool = False) -> str | None:
    """Say what makes a path of a tree part of the worker's settings, or None.

    `casefold` and not `lower`: some file systems take a long s for an s, and only
    `casefold` sees that.
    """
    top, _, rest = path.partition("/")
    folded = top.casefold()
    second = rest.partition("/")[0].casefold()
    for entry in known.SETTINGS_PATHS:
        if folded != entry.path.casefold():
            continue
        if entry.files is None:
            return entry.reason
        if top != entry.path or (not rest and not folder):
            return f"a {entry.path} entry that is not a plain folder of that name"
        if second and fnmatch.fnmatchcase(second, entry.files):
            return entry.reason
    return None


def is_settings_path(path: str) -> bool:
    """Say if a file at ``path`` is among the settings of an agent in the repository.

    That includes other letter cases, and a file or link in place of a settings folder.
    """
    return _settings_reason(path) is not None


def _is_withheld(path: str) -> bool:
    """Say if a regular file of the base at ``path`` is withheld from the clone."""
    folder, _, name = path.partition("/")
    for entry in known.SETTINGS_PATHS:
        if entry.files is None:
            if path == entry.path:
                return True
        elif (folder == entry.path and name and "/" not in name
              and fnmatch.fnmatchcase(name, entry.files)):
            return True
    return False


def _remove_locks(folder: Path) -> None:
    """Delete the ``*.lock`` files below ``folder``, without following links."""
    try:
        for parent, _, files in os.walk(folder):
            for name in files:
                if name.endswith(".lock"):
                    os.unlink(os.path.join(parent, name))
    except OSError as error:
        raise WorkspaceError(f"cannot delete {error.filename!r}: {error.strerror}") from error


def _write_attributes(git_dir: Path) -> None:
    (git_dir / "info").mkdir(exist_ok=True)
    (git_dir / "info" / "attributes").write_text(_ATTRIBUTES)


def _check_readable(path: str) -> None:
    # O_NONBLOCK: if the file has become a pipe, opening it must not wait for a writer.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise WorkspaceError(f"special file (pipe, socket or device): {path!r}")
    finally:
        os.close(fd)


def _clean_message(message: str) -> str:
    """Drop control and invisible characters and defuse lines that look like trailers."""
    text = message.encode("utf-8", "replace").decode().replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(
        char for char in text
        if char in "\n\t" or unicodedata.category(char) not in ("Cc", "Cf", "Zl", "Zp")
    )
    # A "scissors" line, whatever its comment character, makes Git ignore all below it.
    text = text.replace("- >8 -", "- > 8 -")
    lines = (f"> {line}" if _FORGED_LINE.match(line) else line for line in text.split("\n"))
    return "\n".join(lines).strip()


def _tar_info(name: str, kind: bytes, mode: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type, info.mode = kind, mode
    info.uid = info.gid = 1000
    info.mtime = 0
    return info


def _open_folder(name: str | Path, parent: int | None = None) -> int:
    """Open a folder, not a link to one, and give its owner all rights on it."""
    fd = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        # Through the descriptor: this works without read permission and cannot hit a link.
        os.chmod(f"/proc/self/fd/{fd}", 0o700)
        return os.open(f"/proc/self/fd/{fd}", os.O_RDONLY | os.O_DIRECTORY)
    finally:
        os.close(fd)


def _is_folder(name: str, parent: int) -> bool:
    return stat.S_ISDIR(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode)


def _delete(path: Path, last: str | None = None) -> None:
    """Delete ``path`` and all in it, without following links. ``last`` goes last.

    Deeper folders are first moved up into ``path``, so any depth needs neither
    recursion nor long paths.
    """
    if not os.path.lexists(path):
        return
    if not stat.S_ISDIR(os.lstat(path).st_mode):
        path.unlink()
        return
    top = _open_folder(path)
    try:
        while names := [name for name in os.listdir(top) if name != last]:
            for name in names:
                if not _is_folder(name, top):
                    os.unlink(name, dir_fd=top)
                    continue
                folder = _open_folder(name, top)
                try:
                    for child in os.listdir(folder):
                        if _is_folder(child, folder):
                            os.close(_open_folder(child, folder))  # moving needs write rights
                            os.rename(child, f".deleting-{uuid.uuid4().hex}",
                                      src_dir_fd=folder, dst_dir_fd=top)
                        else:
                            os.unlink(child, dir_fd=folder)
                finally:
                    os.close(folder)
                os.rmdir(name, dir_fd=top)
        if last is not None:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(last, dir_fd=top)
    finally:
        os.close(top)
    path.rmdir()
