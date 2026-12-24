"""Reading a folder that a hostile process wrote.

Nothing here follows a link, waits on a pipe or trusts a name. Folders are opened relative to
their parent folder's descriptor, so no path is resolved twice.
"""

import hashlib
import itertools
import os
import re
import stat
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from tools.harness.recorder import redact

MAX_ENTRIES = 20_000  # folder entries looked at, copied or not
MAX_NAMED_SKIPS = 1000
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_PLAIN_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}")


@dataclass(frozen=True)
class Limits:
    """How much `copy_files` takes."""

    depth: int = 16  # folder levels below the start folder
    files: int = 1000
    file_bytes: int = 64 * 1024 * 1024
    total_bytes: int = 256 * 1024 * 1024


@dataclass
class CopyReport:
    """What `copy_files` did. Names are relative to the start folder, escaped and redacted."""

    copied: list[str] = field(default_factory=list)  # names as written below `dest`
    skipped: list[str] = field(default_factory=list)  # "name: reason"


def copy_files(
    top: Path,
    parts: Sequence[str],
    dest: Path,
    suffix: str,
    secrets: Iterable[str],
    limits: Limits = Limits(),
) -> CopyReport:
    """Copy the files ending in ``suffix`` below ``top``/``parts`` into ``dest``.

    Only regular files with one hard link are copied, with the secrets replaced. A name
    that is not plain is replaced by a safe one. Links are never followed, also not
    ``top`` itself. Whatever a hostile writer left there is reported, not raised.
    Raises OSError if ``dest`` cannot be written, ValueError for a part that is not a name.
    """
    if any(part in ("", ".", "..") or "/" in part for part in parts):
        raise ValueError(f"not plain folder names: {list(parts)}")
    copy = _Copy(suffix, tuple(secrets), limits)
    dest.mkdir(parents=True, exist_ok=True)
    try:
        folder = os.open(top, _DIR_FLAGS)
        try:
            for part in parts:
                parent, folder = folder, os.open(part, _DIR_FLAGS, dir_fd=folder)
                os.close(parent)
        except OSError:
            os.close(folder)
            raise
    except OSError as error:
        copy.skip("/".join(parts) or ".", f"cannot open the start folder: {error.strerror}")
        return copy.report
    try:
        copy.folder(folder, "", dest, 0)
    finally:
        os.close(folder)
    return copy.report


class _Copy:
    """The state of one `copy_files` call."""

    def __init__(self, suffix: str, secrets: tuple[str, ...], limits: Limits) -> None:
        self.suffix, self.secrets, self.limits = suffix, secrets, limits
        self.report = CopyReport()
        self.entries = 0
        self.total = 0

    def shown(self, name: str) -> str:
        return redact(name, self.secrets).encode("unicode_escape").decode("ascii")

    def skip(self, path: str, reason: str) -> None:
        if len(self.report.skipped) < MAX_NAMED_SKIPS:
            self.report.skipped.append(f"{self.shown(path)}: {reason}")
        elif len(self.report.skipped) == MAX_NAMED_SKIPS:
            self.report.skipped.append("...: more was skipped")

    def dest_name(self, name: str, suffix: str, used: set[str]) -> str:
        clean = redact(name, self.secrets)
        result = name
        if clean != name or not _PLAIN_NAME.fullmatch(name):
            digest = hashlib.sha256(clean.encode("utf-8", "surrogateescape")).hexdigest()
            result = f"name-{digest[:16]}{suffix}"
        candidate = result
        for number in itertools.count(2):
            if candidate not in used:
                break
            candidate = f"{number}-{result}"
        used.add(candidate)
        return candidate

    def folder(self, fd: int, path: str, dest: Path, depth: int) -> None:
        try:
            with os.scandir(fd) as entries:
                room = max(MAX_ENTRIES - self.entries, 0) + 1
                names = sorted(entry.name for entry in itertools.islice(entries, room))
        except OSError as error:
            self.skip(path or ".", f"cannot be listed: {error.strerror}")
            return
        used: set[str] = set()
        for name in names:
            self.entries += 1
            if self.entries > MAX_ENTRIES:
                self.skip(path or ".", "too many entries, the rest was not read")
                return
            below = f"{path}/{name}" if path else name
            try:
                mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
                if stat.S_ISDIR(mode):
                    if depth >= self.limits.depth:
                        self.skip(below, "too deep")
                        continue
                    child = os.open(name, _DIR_FLAGS, dir_fd=fd)
                elif not stat.S_ISREG(mode):
                    self.skip(below, "link or special file")
                    continue
                elif not name.endswith(self.suffix):
                    continue
                else:
                    data = self.read(fd, name, below)
            except OSError as error:
                self.skip(below, f"cannot be read: {error.strerror}")
                continue
            # From here on, errors come from `dest` and are raised.
            if stat.S_ISDIR(mode):
                try:
                    self.folder(child, below, dest / self.dest_name(name, "", used), depth + 1)
                finally:
                    os.close(child)
            elif data is not None:
                target = dest / self.dest_name(name, self.suffix, used)
                dest.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                written = f"{path}/{target.name}" if path else target.name
                self.report.copied.append(self.shown(written))

    def read(self, folder: int, name: str, path: str) -> bytes | None:
        """Return the redacted content of a file, or None after noting why it is skipped."""
        if len(self.report.copied) >= self.limits.files:
            self.skip(path, "too many files")
            return None
        fd = os.open(name, _FILE_FLAGS, dir_fd=folder)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                self.skip(path, "link or special file")
                return None
            if info.st_nlink != 1:
                self.skip(path, "has more than one hard link")
                return None
            with open(fd, "rb", closefd=False) as source:
                data = source.read(self.limits.file_bytes + 1)
        finally:
            os.close(fd)
        if len(data) > self.limits.file_bytes:
            self.skip(path, "file too large")
            return None
        if self.total + len(data) > self.limits.total_bytes:
            self.skip(path, "over the total size limit")
            return None
        self.total += len(data)
        text = data.decode("utf-8", "surrogateescape")
        return redact(text, self.secrets).encode("utf-8", "surrogateescape")
