"""Report what each agent in a Claude Code session cost in tokens and cache use.

Run as ``python -m tools.usage_report``. Parsing (``load_session``,
``summarise``, ``total_of``) is kept apart from printing (``format_table``,
``format_json``). Only usage figures and agent names are ever taken from the
logs, never message content.
"""

import argparse
import json
import os
import re
import sys
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

# US dollars per million tokens at API list price:
# (input, 5-minute write, 1-hour write, cache read, output).
# https://platform.claude.com/docs/en/about-claude/pricing on 2026-12-24.
PRICES = {
    "claude-opus-5-6": (4.0, 5.0, 8.0, 0.20, 20.0),
    "claude-sonnet-5-6": (2.0, 2.50, 4.0, 0.10, 10.0),
    "claude-haiku-5-5": (0.10, 0.125, 0.20, 0.01, 0.50),
}
# Haiku costs more for a request whose input is larger than this.
HAIKU_LONG_LIMIT = 100_000
HAIKU_LONG_PRICES = (0.50, 0.625, 1.0, 0.05, 2.50)


@dataclass
class Request:
    """Usage of one API message."""

    model: str
    effort: str | None
    time: datetime | None
    input: int
    cache_read: int
    write_5m: int
    write_1h: int
    output: int

    @property
    def total_input(self) -> int:
        """All input tokens of the request, cached or not."""
        return self.input + self.cache_read + self.write_5m + self.write_1h


@dataclass
class Agent:
    """One agent's log: the main session or a subagent."""

    label: str
    agent_type: str
    requests: list[Request]


@dataclass
class Totals:
    """Token and cost figures summed over some requests.

    ``cost_usd`` is None when no request had a known price. ``cost_partial``
    is True when at least one request had none.
    """

    requests: int
    input: int
    cache_read: int
    cache_write_5m: int
    cache_write_1h: int
    output: int
    cache_hit_share: float | None
    largest_input: int
    cost_usd: float | None
    cost_partial: bool


@dataclass
class Row:
    """The report line for one agent and model."""

    label: str
    agent_type: str
    model: str
    effort: str | None
    first: datetime | None
    last: datetime | None
    first_input: int
    totals: Totals


def request_cost(request: Request) -> float | None:
    """Return the API-equivalent cost in dollars, or None for an unknown model."""
    for prefix, prices in PRICES.items():
        if request.model.startswith(prefix):
            break
    else:
        return None
    if prefix == "claude-haiku-5-5" and request.total_input > HAIKU_LONG_LIMIT:
        prices = HAIKU_LONG_PRICES
    tokens = (
        request.input,
        request.write_5m,
        request.write_1h,
        request.cache_read,
        request.output,
    )
    return sum(count * price for count, price in zip(tokens, prices)) / 1_000_000


def parse_time(text: object) -> datetime | None:
    """Parse an ISO-8601 timestamp (UTC if it names no zone), or return None."""
    if not isinstance(text, str):
        return None
    try:
        time = datetime.fromisoformat(text)
    except ValueError:
        return None
    return time if time.tzinfo else time.replace(tzinfo=UTC)


def _clean(text: object) -> str | None:
    """Return a non-empty string made safe to print on one line, or None."""
    if not isinstance(text, str) or not text:
        return None
    return "".join(c if c.isprintable() else " " for c in text)


def _count(mapping: dict, key: str) -> int:
    value = mapping.get(key)
    return value if isinstance(value, int) else 0


def _to_request(record: dict) -> Request:
    message = record["message"]
    usage = message.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    split = usage.get("cache_creation")
    split = split if isinstance(split, dict) else {}
    write_1h = _count(split, "ephemeral_1h_input_tokens")
    # Writes that the split does not account for count as 5-minute writes.
    write_5m = max(
        _count(split, "ephemeral_5m_input_tokens"),
        _count(usage, "cache_creation_input_tokens") - write_1h,
    )
    return Request(
        model=_clean(message.get("model")) or "unknown",
        effort=_clean(record.get("effort")),
        time=parse_time(record.get("timestamp")),
        input=_count(usage, "input_tokens"),
        cache_read=_count(usage, "cache_read_input_tokens"),
        write_5m=write_5m,
        write_1h=write_1h,
        output=_count(usage, "output_tokens"),
    )


def read_log(path: Path) -> tuple[dict[object, Request], int]:
    """Read one log file.

    Returns the requests keyed by message ID, in order of first appearance and
    holding the last line seen for each, and the number of unreadable lines.
    """
    requests: dict[object, Request] = {}
    unreadable = 0
    with path.open("rb") as lines:
        for number, line in enumerate(lines):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
                unreadable += 1
                continue
            if not isinstance(record, dict):
                unreadable += 1
                continue
            if record.get("type") != "assistant":
                continue
            message = record.get("message")
            if not isinstance(message, dict):
                unreadable += 1
                continue
            if message.get("model") == "<synthetic>":
                continue
            key = message.get("id")
            if not isinstance(key, str):
                key = (path, number)
            requests[key] = _to_request(record)
    return requests, unreadable


def project_log_dir(project_dir: str) -> Path:
    """Return where Claude Code keeps the logs for a working directory."""
    config = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(config) if config else Path.home() / ".claude"
    name = re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(project_dir))
    return base / "projects" / name


def find_session(log_dir: Path, session: str | None) -> str | None:
    """Return the ID of the session to report, or None if it is not there.

    Without ``session``, use CLAUDE_CODE_SESSION_ID if set, else the session
    whose main log changed last.
    """
    session = session or os.environ.get("CLAUDE_CODE_SESSION_ID")
    if session:
        found = (log_dir / f"{session}.jsonl").is_file() or (log_dir / session / "subagents").is_dir()
        return session if found else None
    logs = [path for path in log_dir.glob("*.jsonl") if path.is_file()]
    if not logs:
        return None
    return max(logs, key=lambda path: path.stat().st_mtime).stem


def _read_meta(log: Path) -> dict:
    try:
        meta = json.loads(log.with_suffix(".meta.json").read_bytes())
    except (OSError, ValueError, RecursionError):
        return {}
    return meta if isinstance(meta, dict) else {}


def load_session(log_dir: Path, session: str) -> tuple[list[Agent], int]:
    """Load the main session and its subagents, with the unreadable line count.

    A message ID found in more than one log is counted only for the first.
    """
    sources = []
    main_log = log_dir / f"{session}.jsonl"
    if main_log.is_file():
        sources.append((main_log, "main", "main"))
    for log in sorted((log_dir / session / "subagents").glob("agent-*.jsonl")):
        meta = _read_meta(log)
        label = _clean(meta.get("description")) or log.stem
        sources.append((log, label, _clean(meta.get("agentType")) or "?"))

    agents = []
    unreadable = 0
    seen: set[object] = set()
    for log, label, agent_type in sources:
        requests, bad = read_log(log)
        unreadable += bad
        agents.append(Agent(label, agent_type, [r for key, r in requests.items() if key not in seen]))
        seen.update(requests)
    return agents, unreadable


def total_of(requests: Iterable[Request]) -> Totals:
    """Sum the tokens and cost of some requests."""
    requests = list(requests)
    costs = [request_cost(r) for r in requests]
    known = [cost for cost in costs if cost is not None]
    all_input = sum(r.total_input for r in requests)
    cache_read = sum(r.cache_read for r in requests)
    return Totals(
        requests=len(requests),
        input=sum(r.input for r in requests),
        cache_read=cache_read,
        cache_write_5m=sum(r.write_5m for r in requests),
        cache_write_1h=sum(r.write_1h for r in requests),
        output=sum(r.output for r in requests),
        cache_hit_share=cache_read / all_input if all_input else None,
        largest_input=max((r.total_input for r in requests), default=0),
        cost_usd=sum(known) if known or not costs else None,
        cost_partial=len(known) < len(costs),
    )


def summarise(
    agents: Sequence[Agent],
    since: datetime | None = None,
    until: datetime | None = None,
    match: str | None = None,
) -> tuple[list[Row], Totals]:
    """Build one row per agent and model, and the total over all rows.

    Requests count if ``since <= time < until``. ``first_input`` is that of the
    agent's first request with the model, even if it is outside that window.
    """
    rows = []
    counted: list[Request] = []
    for agent in agents:
        if match is not None and match.casefold() not in agent.label.casefold():
            continue
        by_model: dict[str, list[Request]] = {}
        for request in agent.requests:
            by_model.setdefault(request.model, []).append(request)
        for model, requests in by_model.items():
            chosen = [
                r
                for r in requests
                if (since is None or (r.time is not None and r.time >= since))
                and (until is None or (r.time is not None and r.time < until))
            ]
            if not chosen:
                continue
            counted += chosen
            times = [r.time for r in chosen if r.time is not None]
            efforts = dict.fromkeys(r.effort for r in chosen if r.effort)
            rows.append(
                Row(
                    label=agent.label,
                    agent_type=agent.agent_type,
                    model=model,
                    effort=",".join(efforts) or None,
                    first=min(times, default=None),
                    last=max(times, default=None),
                    first_input=requests[0].total_input,
                    totals=total_of(chosen),
                )
            )
    latest = datetime.max.replace(tzinfo=UTC)
    rows.sort(key=lambda row: (row.agent_type != "main", row.first or latest))
    return rows, total_of(counted)


def format_json(rows: Sequence[Row], total: Totals, unreadable: int) -> str:
    """Render the report as one JSON object."""
    agents = []
    for row in rows:
        fields = asdict(row)
        fields.update(fields.pop("totals"))
        for key in ("first", "last"):
            fields[key] = fields[key] and fields[key].isoformat()
        agents.append(fields)
    return json.dumps({"agents": agents, "total": asdict(total), "unreadable_lines": unreadable}, indent=2)


def _cells(totals: Totals) -> list[str]:
    share = totals.cache_hit_share
    cost = "?" if totals.cost_usd is None else f"{totals.cost_usd:.4f}"
    if totals.cost_partial and totals.cost_usd is not None:
        cost += " partial"
    return [
        f"{totals.requests:,}",
        f"{totals.input:,}",
        f"{totals.cache_read:,}",
        f"{totals.cache_write_5m:,}",
        f"{totals.cache_write_1h:,}",
        f"{totals.output:,}",
        "-" if share is None else f"{share:.1%}",
        f"{totals.largest_input:,}",
        cost,
    ]


def format_table(rows: Sequence[Row], total: Totals, unreadable: int) -> str:
    """Render the report as an aligned table ending with a total row."""

    def clock(time: datetime | None) -> str:
        return "-" if time is None else f"{time.astimezone(UTC):%m-%d %H:%M:%S}"

    table = [
        ["agent", "type", "model", "effort", "first (UTC)", "last (UTC)", "req", "input",
         "cache read", "write 5m", "write 1h", "output", "hit", "max input",
         "first input", "US$"]
    ]
    for row in rows:
        cells = _cells(row.totals)
        label = row.label if len(row.label) <= 40 else row.label[:37] + "..."
        table.append(
            [label, row.agent_type, row.model.removeprefix("claude-"), row.effort or "-",
             clock(row.first), clock(row.last), *cells[:-1], f"{row.first_input:,}", cells[-1]]
        )
    cells = _cells(total)
    table.append(["total", "", "", "", "", "", *cells[:-1], "", cells[-1]])
    widths = [max(len(line[i]) for line in table) for i in range(len(table[0]))]
    lines = [
        "  ".join(
            cell.ljust(width) if i < 6 else cell.rjust(width)
            for i, (cell, width) in enumerate(zip(line, widths))
        ).rstrip()
        for line in table
    ]
    lines.append("US$ is API-equivalent at list price, not money spent; '?' means no known price.")
    if unreadable:
        lines.append(f"Unreadable lines skipped: {unreadable}")
    return "\n".join(lines)


def _time_argument(text: str) -> datetime:
    time = parse_time(text)
    if time is None:
        raise argparse.ArgumentTypeError(f"not an ISO-8601 timestamp: {text!r}")
    return time


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line and return the exit status."""
    parser = argparse.ArgumentParser(
        prog="python -m tools.usage_report",
        description="Show tokens, cache use and API-equivalent cost per agent.",
    )
    parser.add_argument("--session", help="session ID")
    parser.add_argument("--project-dir", default=".", help="working directory whose logs to read")
    parser.add_argument("--since", type=_time_argument, help="count requests from this ISO-8601 time")
    parser.add_argument("--until", type=_time_argument, help="count requests before this ISO-8601 time")
    parser.add_argument("--match", help="only agents whose label contains this text")
    parser.add_argument("--json", action="store_true", help="print JSON")
    args = parser.parse_args(argv)

    log_dir = project_log_dir(args.project_dir)
    try:
        session = find_session(log_dir, args.session)
        if session is None:
            print(f"usage_report: session not found in {log_dir}", file=sys.stderr)
            return 1
        agents, unreadable = load_session(log_dir, session)
    except OSError as error:
        print(f"usage_report: cannot read logs: {error}", file=sys.stderr)
        return 1
    rows, total = summarise(agents, args.since, args.until, args.match)
    if not rows:
        print(f"usage_report: nothing matches ({unreadable} unreadable lines)", file=sys.stderr)
        return 1
    render = format_json if args.json else format_table
    print(render(rows, total, unreadable))
    return 0


if __name__ == "__main__":
    sys.exit(main())
