"""The transcript of a run: one append-only JSONL file.

Much of what is recorded comes from the worker, so `Recorder.write` accepts any value:
it replaces what JSON cannot hold, bounds depth and size, and writes each event as one
line with one call.

Secrets are removed from the strings of an event before it is serialised, so the escaping
of the line itself cannot hide them. Strings that already hold JSON text are covered too:
the escaped forms of each secret are removed as well (one level of escaping).
"""

import json
import math
import os
import re
import time
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

MAX_EVENT_BYTES = 8 * 1024 * 1024
_MAX_DEPTH = 100
_MAX_INT_BITS = 1000
_REDACTED = "[redacted]"
# Ends a half-written line. It has no quote or bracket, so it cannot complete any JSON.
_CUT_MARK = b" #cut\n"


class RecorderError(Exception):
    """The transcript could not be opened or written."""


def _variants(secrets: Iterable[str]) -> list[str]:
    """Return every form of the secrets to remove, longest first."""
    forms = set()
    for secret in secrets:
        if secret:
            forms.add(secret)
            forms.add(json.dumps(secret)[1:-1])
            forms.add(json.dumps(secret, ensure_ascii=False)[1:-1])
    return sorted(forms, key=len, reverse=True)


def redact(text: str, secrets: Iterable[str]) -> str:
    """Return the text without the secrets, plain or JSON-escaped."""
    for form in _variants(secrets):
        text = text.replace(form, _REDACTED)
    return text


class _Cleaner:
    """Turn any value into bounded, redacted, JSON-serialisable data."""

    def __init__(self, secrets: list[str]) -> None:
        self.secrets = secrets
        self.budget = MAX_EVENT_BYTES  # roughly the characters the event may still take
        self.cut = False

    def text(self, value: str) -> str:
        # Redact before cutting, so that a cut cannot leave part of a secret.
        value = redact(value, self.secrets)
        if len(value) > self.budget:
            value = value[: max(self.budget, 0)]
            self.cut = True
        self.budget -= len(value) + 4
        return value

    def clean(self, value: Any, depth: int = 0) -> Any:
        if isinstance(value, str):
            return self.text(value)
        self.budget -= 8
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, int):
            if value.bit_length() > _MAX_INT_BITS:
                return "<integer too large>"
            return value
        if isinstance(value, float):
            return value if math.isfinite(value) else f"<float {float(value)}>"
        if not isinstance(value, (dict, list, tuple)):
            return self.text(f"<not serialisable: {type(value).__name__}>")
        if depth >= _MAX_DEPTH:
            self.cut = True
            return "<nested too deeply>"
        is_dict = isinstance(value, dict)
        items = value.items() if is_dict else enumerate(value)
        result: dict[str, Any] = {}
        suffixes: dict[str, int] = {}
        for key, item in items:
            if self.budget <= 0:
                self.cut = True
                break
            if is_dict:
                key = self.clean(key, depth + 1)
            name = unique = str(key)
            while unique in result:  # keys can become equal by redaction or cutting
                suffixes[name] = suffixes.get(name, 1) + 1
                unique = f"{name} ({suffixes[name]})"
            result[unique] = self.clean(item, depth + 1)
        return result if is_dict else list(result.values())


def _line(sequence: int, kind: str, data: Any, secrets: list[str]) -> bytes:
    """Serialise one event as a line of at most about `MAX_EVENT_BYTES`."""
    cleaner = _Cleaner(secrets)
    event = {
        "seq": sequence,
        "time": datetime.now(UTC).isoformat(),
        "monotonic": time.monotonic(),
        "kind": redact(kind, secrets),
        "data": cleaner.clean(data),
    }
    if cleaner.cut:
        event["cut"] = True
    text = json.dumps(event)  # ASCII only, so characters are bytes
    if len(text) >= MAX_EVENT_BYTES:
        # Escaping at most doubles this start of the data when it is quoted again.
        event["data"] = json.dumps(event["data"])[: MAX_EVENT_BYTES // 4]
        event["cut"] = True
        text = json.dumps(event)
    return f"{text}\n".encode("ascii")


class Transcript:
    """The events of a transcript file, read one line at a time.

    After iterating, `unreadable` is the number of lines that were not events.
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.unreadable = 0

    def __iter__(self) -> Iterator[dict[str, Any]]:
        self.unreadable = 0
        with self.path.open("rb") as file:
            for line in file:
                event = None
                if line.endswith(b"\n"):
                    try:
                        event = json.loads(line)
                    except (ValueError, RecursionError):
                        pass
                if isinstance(event, dict) and isinstance(event.get("seq"), int):
                    yield event
                else:
                    self.unreadable += 1


def read_transcript(path: Path | str) -> Transcript:
    """Return the events of a transcript, counting the unreadable lines."""
    return Transcript(path)


class Recorder:
    """Appends events to `<runs folder>/<run-id>/transcript.jsonl`."""

    def __init__(
        self, runs_folder: Path | str, run_id: str, secrets: Iterable[str] = ()
    ) -> None:
        """Create the transcript, or reopen it and continue its sequence."""
        if not re.fullmatch(r"[a-z0-9-]+", run_id):
            raise RecorderError(f"not a run ID: {run_id!r}")
        folder = Path(runs_folder) / run_id
        self.path = folder / "transcript.jsonl"
        self._secrets = [secret for secret in secrets if secret]
        self._failed = False
        self._file: int | None = None
        try:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            folder.chmod(0o700)
            self._file = os.open(
                self.path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600
            )
            os.fchmod(self._file, 0o600)
            size = os.fstat(self._file).st_size
            if size and os.pread(self._file, 1, size - 1) != b"\n":
                self._append(_CUT_MARK)
            last = max((event["seq"] for event in Transcript(self.path)), default=0)
        except OSError as error:
            self._release()
            raise RecorderError(f"cannot open {self.path}: {error}") from error
        self._sequence = last

    def write(self, kind: str, data: Any) -> None:
        """Append one event. Raise `RecorderError` if it cannot be written."""
        self._check_usable()
        line = _line(self._sequence + 1, kind, data, self._secrets)
        try:
            self._append(line)
        except OSError as error:
            # Part of the line may be on disk: nothing may be appended after it.
            self._failed = True
            raise RecorderError(f"cannot write {self.path}: {error}") from error
        self._sequence += 1

    def sync(self) -> None:
        """Make sure all written events are on disk."""
        self._check_usable()
        try:
            os.fsync(self._file)
        except OSError as error:
            self._failed = True
            raise RecorderError(f"cannot sync {self.path}: {error}") from error

    def close(self) -> None:
        """Sync and close the transcript. Safe to call twice."""
        if self._file is None:
            return
        try:
            if not self._failed:
                self.sync()
        finally:
            self._release()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _check_usable(self) -> None:
        if self._file is None:
            raise RecorderError(f"{self.path} is closed")
        if self._failed:
            raise RecorderError(f"an earlier write to {self.path} failed")

    def _append(self, line: bytes) -> None:
        written = os.write(self._file, line)
        if written != len(line):
            raise OSError(f"only {written} of {len(line)} bytes were written")

    def _release(self) -> None:
        if self._file is not None:
            os.close(self._file)
            self._file = None
