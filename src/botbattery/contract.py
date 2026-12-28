"""The task file, which the user gives, and the contract, which the base commit holds.

A protected pattern is matched against the whole path from the repository root, ignoring
case: `*` and `?` stay within one path segment and a `**` segment stands for any number of
segments, so `folder/**` protects what is in a folder and `**/name` a name at any depth.
"""

import re
import tomllib
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)

from botbattery.workspace import WorkspaceError, git

MAX_CONTRACT_BYTES = 64 * 1024
_NAME = r"[a-z0-9-]{1,40}"
_ALWAYS_PROTECTED = (".harness", ".harness/**")


class ContractError(Exception):
    """A task or contract file is missing or wrong."""


def _no_control_characters(value: str) -> str:
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("control characters are not allowed")
    return value


def _no_nul(value: str) -> str:
    if "\0" in value:
        raise ValueError("NUL is not allowed")
    return value


def _pattern(value: str) -> str:
    segments = value.split("/")
    if (
        "\\" in value
        or any(segment in ("", ".", "..") for segment in segments)
        or any("**" in segment and segment != "**" for segment in segments)
    ):
        raise ValueError(f"bad path pattern {value!r}")
    return _no_control_characters(value)


def _regex(value: str) -> str:
    try:
        re.compile(value)
    except (re.error, OverflowError, RecursionError) as error:
        raise ValueError(f"not a Python regular expression: {error}") from error
    return value


Name = Annotated[str, Field(pattern=f"^{_NAME}$")]
Pattern = Annotated[str, AfterValidator(_pattern)]
Line = Annotated[str, Field(min_length=1), AfterValidator(_no_control_characters)]
EnvName = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
Text = Annotated[str, Field(min_length=1), AfterValidator(_no_nul)]
Minutes = Annotated[int, Field(ge=1, le=60)]
Turns = Annotated[int, Field(ge=1, le=60)]
Tokens = Annotated[int, Field(ge=1, le=10**12)]


class Strict(BaseModel):
    """A model of a TOML file: no other keys, no conversion of types."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class Limits(Strict):
    """What one run may use."""

    minutes: Minutes
    turns: Turns
    tokens: Tokens


class TaskLimits(Strict):
    """Limits of a task file, which may only lower those of the contract."""

    minutes: Minutes | None = None
    turns: Turns | None = None
    tokens: Tokens | None = None


class TaskFile(Strict):
    """A task as the user wrote it. ``base`` None means ``HEAD``."""

    id: Name
    title: Text
    contract: Name
    prompt: Text
    base: Text | None = None
    limits: TaskLimits = TaskLimits()
    worker: Name | None = None  # None: that of `roles.coder`


class Check(Strict):
    """One command the harness runs to judge the work."""

    name: Text
    command: Annotated[list[Annotated[str, AfterValidator(_no_nul)]], Field(min_length=1)]
    timeout_seconds: Annotated[int, Field(ge=1, le=1800)]
    env: dict[EnvName, Annotated[str, AfterValidator(_no_control_characters)]] = {}


def _unique_names(checks: list[Check]) -> list[Check]:
    names = [check.name for check in checks]
    if len(set(names)) != len(names):
        raise ValueError(f"duplicate check name in {names}")
    return checks


Checks = Annotated[list[Check], Field(min_length=1), AfterValidator(_unique_names)]

FieldName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")]
Regex = Annotated[str, Field(min_length=1, max_length=500), AfterValidator(_regex)]


class MessageField(Strict):
    """One field of the message that a coder hands in."""

    type: Literal["text", "integer", "number", "boolean", "texts"]
    description: Annotated[Line, Field(max_length=500)]
    required: bool = True
    pattern: Regex | None = None
    max_length: Annotated[int, Field(ge=1, le=20_000)] = 1000  # characters of one text
    max_items: Annotated[int, Field(ge=1, le=100)] = 20

    @model_validator(mode="after")
    def _only_for_its_types(self) -> Self:
        for key, types in (
            ("pattern", ("text", "texts")),
            ("max_length", ("text", "texts")),
            ("max_items", ("texts",)),
        ):
            if key in self.model_fields_set and self.type not in types:
                raise ValueError(f"{key} is only for {' and '.join(types)}")
        return self


class Contract(Strict):
    """The rules of a repository for one kind of task."""

    version: Annotated[int, Field(ge=1, le=1)]
    limits: Limits
    checks: Checks
    protected: list[Pattern] = []
    message: Annotated[dict[FieldName, MessageField], Field(max_length=20)] = {}
    files_must_change: bool = True  # else the result of a task may be its message
    ai_review: bool = True  # else passed checks are enough to commit


def parse_toml[Model: BaseModel](model: type[Model], data: bytes, source: str) -> Model:
    """Read TOML into ``model``; ``source`` names it in the ContractError."""
    try:
        values: dict[str, Any] = tomllib.loads(data.decode())
    except (ValueError, RecursionError) as error:  # ValueError also for a huge integer
        raise ContractError(f"{source}: not valid TOML: {error}") from error
    try:
        return model.model_validate(values)
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(map(str, problem['loc']))}: {problem['msg']}"
            for problem in error.errors()
        )
        raise ContractError(f"{source}: {problems}") from error


def load_task(path: Path) -> TaskFile:
    """Read and check a task file."""
    try:
        data = Path(path).read_bytes()
    except OSError as error:
        raise ContractError(f"cannot read the task file {path}: {error.strerror}") from error
    return parse_toml(TaskFile, data, f"task file {path}")


def load_contract(git_dir: Path, base: str, name: str) -> Contract:
    """Read ``.harness/contracts/<name>.toml`` from the commit ``base``, never from files.

    ``git_dir`` is the judge or the user's repository.
    """
    if not re.fullmatch(_NAME, name):
        raise ContractError(f"not a contract name: {name!r}")
    path = f".harness/contracts/{name}.toml"
    return parse_toml(Contract, read_committed(git_dir, base, path, "contract"), path)


def read_committed(
    git_dir: Path, base: str, path: str, kind: str, *, limit: int = MAX_CONTRACT_BYTES
) -> bytes:
    """Return the bytes of the file ``path`` of the commit ``base``. Raises ContractError."""
    try:
        entry = git(git_dir, "ls-tree", "-l", "--full-tree", "--end-of-options", base, "--", path)
        fields = entry.split(maxsplit=4)
        if not fields or fields[0] not in (b"100644", b"100755"):
            raise ContractError(f"the base commit has no {kind} file {path}")
        if int(fields[3]) > limit:
            raise ContractError(f"{path} is over {limit} bytes")
        data = git(git_dir, "cat-file", "blob", fields[2].decode())
    except WorkspaceError as error:
        raise ContractError(f"cannot read {path}: {error}") from error
    return data


def run_limits(task: TaskFile, contract: Contract) -> Limits:
    """Return the contract's limits as lowered by the task. A higher value is an error."""
    values = contract.limits.model_dump()
    for key, value in task.limits.model_dump(exclude_none=True).items():
        if value > values[key]:
            raise ContractError(f"limits.{key}: the task may only lower {values[key]}")
        values[key] = value
    return Limits(**values)


def protected_changes(contract: Contract, changed_files: Iterable[str]) -> list[str]:
    """Return the changed files the worker was not allowed to change."""
    return matching((*_ALWAYS_PROTECTED, *contract.protected), changed_files)


def matching(patterns: Iterable[str], paths: Iterable[str]) -> list[str]:
    """Return the paths that match one of the patterns."""
    patterns = tuple(patterns)
    return [
        path for path in paths
        if any(PurePosixPath(path).full_match(p, case_sensitive=False) for p in patterns)
    ]
