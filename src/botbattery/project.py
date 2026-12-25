"""The project's settings, `.harness/project.toml`, which the base commit holds."""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from botbattery.contract import ContractError, Line, Pattern, parse_toml, read_committed

PROJECT_PATH = ".harness/project.toml"


class ProjectError(Exception):
    """The project file is missing or wrong."""


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


_Repairs = Annotated[int, Field(ge=0, le=5)]
_Threshold = Annotated[float, Field(ge=0, lt=100, allow_inf_nan=False)]


class Models(_Strict):
    """The model of each role."""

    coder: Line
    reviewer: Line


class Repairs(_Strict):
    """How often work may be repaired, after the checks and after a review."""

    checks: _Repairs = 1
    review: _Repairs = 1


class Quota(_Strict):
    """No run starts at or below these percentages left; then wait and read again.

    After ``plan_limit_rounds`` runs in a row ended at the plan limit, a human must look.
    """

    five_hour: _Threshold = 20
    week: _Threshold = 10
    interval_seconds: Annotated[int, Field(ge=60, le=86400)] = 600
    plan_limit_rounds: Annotated[int, Field(ge=1, le=100)] = 3


class Project(_Strict):
    """What a project decides. ``accept_token_risk`` allows a Claude worker."""

    models: Models
    repairs: Repairs = Repairs()
    quota: Quota = Quota()
    approval: Literal["phase", "package"] = "phase"
    accept_token_risk: str | None = None
    tests: Annotated[list[Pattern], Field(min_length=1)] = ["tests/**"]


def load_project(git_dir: Path, base: str) -> Project:
    """Read the project file from the commit ``base``, never from files.

    ``git_dir`` is the judge or the user's repository. Raises ProjectError.
    """
    try:
        data = read_committed(git_dir, base, PROJECT_PATH, "project")
        return parse_toml(Project, data, PROJECT_PATH)
    except ContractError as error:
        raise ProjectError(str(error)) from error
