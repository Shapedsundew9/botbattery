"""Which code of botbattery runs."""

import hashlib
import importlib.metadata
import os
from pathlib import Path

DISTRIBUTION = "botbattery"  # the name of the distribution in pyproject.toml
_HASH_CHARACTERS = 12


def code_version() -> str:
    """Return ``<version>+<hash>`` of the installed distribution and the package's sources."""
    return version_of(Path(__file__).parent)


def version_of(package: Path) -> str:
    """Return ``<version>+<hash>``, with the hash of the sources in the folder ``package``."""
    try:
        version = importlib.metadata.version(DISTRIBUTION)
    except importlib.metadata.PackageNotFoundError:
        version = "unknown"
    return f"{version}+{_source_hash(package)}"


def _fail(error: OSError) -> None:
    raise error


def _source_hash(package: Path) -> str:
    """Return the start of a SHA-256 over all Python sources, or ``unreadable``."""
    digest = hashlib.sha256()
    try:
        sources = {
            path.relative_to(package).as_posix(): path
            # Not `rglob`, which passes over a folder that it cannot read.
            for folder, _, names in os.walk(package, onerror=_fail)
            for path in (Path(folder, name) for name in names)
            if path.suffix == ".py" and "__pycache__" not in path.relative_to(package).parts
        }
        for name in sorted(sources):
            # Each part is followed by its length, so no text can move to another part.
            for part in (os.fsencode(name), sources[name].read_bytes()):
                digest.update(part)
                digest.update(len(part).to_bytes(8, "big"))
    except OSError:
        return "unreadable"
    return digest.hexdigest()[:_HASH_CHARACTERS]
