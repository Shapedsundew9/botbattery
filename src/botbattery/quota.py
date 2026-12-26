"""One reading of how much of a plan's quota is left, and the decision made from it."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Reading:
    """One quota reading and the decision made from it."""

    status: str  # "ok", "pause" or "unknown"
    session_remaining: float | None = None
    week_remaining: float | None = None
    session_resets: str | None = None
    week_resets: str | None = None
    reason: str | None = None


def format_reading(reading: Reading) -> str:
    """Describe a reading on one line."""
    if reading.status == "unknown":
        return f"unknown: {reading.reason}"
    parts = [reading.reason] if reading.reason else []
    for name, remaining, resets in (
        ("5h", reading.session_remaining, reading.session_resets),
        ("week", reading.week_remaining, reading.week_resets),
    ):
        suffix = f" (resets {resets})" if resets else ""
        parts.append(f"{name} {remaining:g}% left{suffix}")
    return f"{reading.status}: {'; '.join(parts)}"
