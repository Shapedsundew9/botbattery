"""What the harness knows of all vendors before it runs any. Imports nothing of botbattery."""

from dataclasses import dataclass


@dataclass(frozen=True)
class SettingsPath:
    """Files of a repository that an agent would take as its settings."""

    path: str  # at the top of the repository, one component
    reason: str  # as in "the base commit holds <reason>"
    files: str | None = None  # None: `path` is a file. Else a folder, and this pattern names the files directly in it, case-folded


# Those of all vendors count, whichever worker runs: a coder of one vendor could otherwise
# plant settings for a reviewer of another.
SETTINGS_PATHS = (
    SettingsPath(".mcp.json", "an MCP configuration"),
    SettingsPath(".claude", "Claude settings", files="settings*.json"),
)
OLD_FORM_KIND = "claude"  # of the workers in a project file with [models]
