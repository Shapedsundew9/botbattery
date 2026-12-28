"""The kinds of worker that botbattery knows."""

from collections.abc import Mapping

from botbattery.adapters import claude, claude_logs, claude_quota, script
from botbattery.ledger import SessionReader
from botbattery.worker import Kind

KINDS: Mapping[str, Kind] = {
    "claude": Kind(
        claude.claude_worker, claude_quota.take_reading, claude.decide, claude.LOG_PARTS,
        claude_logs.read_run,
    ),
    "python": Kind(script.script_worker, None, runs_scripts=True),
}
# Of Claude Code, with which this work is led.
LEAD = SessionReader(
    claude_logs.project_log_dir, claude_logs.session_logs, claude_logs.read_session
)
