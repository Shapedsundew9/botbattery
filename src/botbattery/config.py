"""The user's configuration file and the data folder of a repository."""

import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from botbattery.workspace import WorkspaceError, git

CONFIG_PATH = Path("~/.config/botbattery/config.toml")
_MOVED = ("model", "accept_token_risk")  # keys that are now in the project file
DATA_FOLDER = ".botbattery"
DATABASE = "harness.db"


class ConfigError(Exception):
    """The configuration or the repository's setup does not allow the harness to work."""


class Config(BaseModel):
    """What the user may set. All else is in the project's `.harness/project.toml`."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    image: str = "botbattery-worker"


def load_config(path: Path = CONFIG_PATH) -> Config:
    """Read the configuration file. Without a file, everything has its default."""
    path = Path(path).expanduser()
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return Config()
    except OSError as error:
        raise ConfigError(f"cannot read {path}: {error.strerror}") from error
    try:
        return Config.model_validate(tomllib.loads(data.decode()))
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(map(str, problem['loc']))}: {problem['msg']}"
            + (" (it moved to .harness/project.toml)" if problem["loc"][0] in _MOVED else "")
            for problem in error.errors()
        )
        raise ConfigError(f"{path}: {problems}") from error
    except ValueError as error:
        raise ConfigError(f"{path}: not valid TOML: {error}") from error


def data_folder(repo: Path) -> Path:
    """Return the data folder of ``repo``. It need not exist, but Git must ignore it.

    A linked worktree is refused: it would have a database and a lock of its own.
    """
    folders = git(repo, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir")
    own, common = folders.decode(errors="surrogateescape").splitlines()
    if Path(own).resolve() != Path(common).resolve():
        raise ConfigError(f"{repo} is a linked worktree: run it in the main checkout")
    try:
        git(repo, "check-ignore", "--quiet", f"{DATA_FOLDER}/probe")
    except WorkspaceError as error:
        raise ConfigError(
            f"Git does not ignore {DATA_FOLDER}/ in {repo}: add it to .gitignore"
        ) from error
    return Path(repo) / DATA_FOLDER
