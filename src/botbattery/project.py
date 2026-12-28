"""The project's settings, `.harness/project.toml`, which the base commit holds."""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from botbattery.adapters import known
from botbattery.contract import (
    ContractError,
    Line,
    Name,
    Pattern,
    parse_toml,
    read_committed,
)
from botbattery.store import Role

PROJECT_PATH = ".harness/project.toml"


class ProjectError(Exception):
    """The project file is missing or wrong."""


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


_Repairs = Annotated[int, Field(ge=0, le=5)]
_Threshold = Annotated[float, Field(ge=0, lt=100, allow_inf_nan=False)]


class Models(_Strict):
    """The model of each role, in the old form."""

    coder: Line
    reviewer: Line


class WorkerSettings(_Strict):
    """One worker; the thresholds are those of `Quota`, for the plan of this worker.

    It has either a ``model`` or a ``script``, a path from the repository root.
    """

    kind: Name
    model: Line | None = None
    script: Pattern | None = None
    five_hour: _Threshold = 20
    week: _Threshold = 10

    @model_validator(mode="after")
    def _model_or_script(self) -> "WorkerSettings":
        if (self.model is None) == (self.script is None):
            raise ValueError("give either model or script")
        if self.script is not None:
            for key in ("five_hour", "week"):
                if key in self.model_fields_set:
                    raise ValueError(f"{key}: a script has no quota")
        return self


class Roles(_Strict):
    """The name of the worker of each role."""

    coder: Name
    reviewer: Name


class Repairs(_Strict):
    """How often work may be repaired, after the checks and after a review."""

    checks: _Repairs = 1
    review: _Repairs = 1


class Quota(_Strict):
    """No run starts at or below these percentages left; then wait and read again.

    After ``plan_limit_rounds`` runs in a row ended at the plan limit, a human must look.
    The percentages belong to the old form; the new one has them in each worker.
    """

    five_hour: _Threshold = 20
    week: _Threshold = 10
    interval_seconds: Annotated[int, Field(ge=60, le=86400)] = 600
    plan_limit_rounds: Annotated[int, Field(ge=1, le=100)] = 3


class Project(_Strict):
    """What a project decides. A worker may ask for ``accept_token_risk``.

    It has either ``models``, the old form, or ``workers`` and ``roles``. Ask `worker`.
    """

    models: Models | None = None
    workers: dict[Name, WorkerSettings] = {}
    roles: Roles | None = None
    repairs: Repairs = Repairs()
    quota: Quota = Quota()
    approval: Literal["phase", "package"] = "phase"
    accept_token_risk: str | None = None
    tests: Annotated[list[Pattern], Field(min_length=1)] = ["tests/**"]

    @model_validator(mode="after")
    def _one_form(self) -> "Project":
        if self.models:
            if {"workers", "roles"} & self.model_fields_set:
                raise ValueError("models: cannot stand beside workers and roles")
            return self
        if not self.roles:
            raise ValueError("roles: missing")
        for role, name in self.roles:
            if name not in self.workers:
                raise ValueError(f"roles.{role}: there is no worker {name!r}")
        if self.workers[self.roles.reviewer].script is not None:
            raise ValueError("roles.reviewer: a script cannot review")
        for key in ("five_hour", "week"):
            if key in self.quota.model_fields_set:
                raise ValueError(f"quota.{key}: belongs to a worker, in [workers.<name>]")
        return self

    def for_task(self, worker: str | None) -> "Project":
        """Return this project with ``worker`` as its coder; itself for None.

        Raises ProjectError for a name that no worker has.
        """
        if worker is None:
            return self
        if worker not in self.workers:  # the old form has none
            raise ProjectError(
                f"the task names the worker {worker!r}, but {PROJECT_PATH} has none of that name"
            )
        roles = self.roles.model_copy(update={"coder": worker})
        return self.model_copy(update={"roles": roles})

    def declared(self) -> dict[str, WorkerSettings]:
        """Return all workers by name, also those without a role.

        The old form names none: its two are called like their roles.
        """
        if self.models:
            return {str(role): self.worker(role) for role in (Role.CODER, Role.REVIEWER)}
        return dict(self.workers)

    def worker(self, role: Role) -> WorkerSettings:
        """Return the settings of the worker that fills ``role``."""
        if self.models:
            return WorkerSettings(
                kind=known.OLD_FORM_KIND,
                model=getattr(self.models, role),
                five_hour=self.quota.five_hour,
                week=self.quota.week,
            )
        return self.workers[getattr(self.roles, role)]

    def kinds(self) -> list[str]:
        """Return the kinds of the workers that fill a role, each once, the coder's first."""
        return list(dict.fromkeys(self.worker(r).kind for r in (Role.CODER, Role.REVIEWER)))


def load_project(git_dir: Path, base: str) -> Project:
    """Read the project file from the commit ``base``, never from files.

    ``git_dir`` is the judge or the user's repository. Raises ProjectError.
    """
    try:
        data = read_committed(git_dir, base, PROJECT_PATH, "project")
        return parse_toml(Project, data, PROJECT_PATH)
    except ContractError as error:
        raise ProjectError(str(error)) from error
