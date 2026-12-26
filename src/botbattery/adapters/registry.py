"""The kinds of worker that botbattery knows."""

from collections.abc import Mapping

from botbattery.adapters import claude, claude_quota
from botbattery.worker import Kind

KINDS: Mapping[str, Kind] = {
    "claude": Kind(claude.claude_worker, claude_quota.take_reading, claude.decide, claude.LOG_PARTS)
}
