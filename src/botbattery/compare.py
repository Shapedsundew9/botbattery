"""Set the results of tasks side by side. It reads only and names no winner."""

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from botbattery.contract import ContractError, read_committed
from botbattery.review import SEVERITIES, visible
from botbattery.store import Role, Run, State, Store, Task, Verdict

NOT_RECORDED = ("which version of a model its vendor ran",)
_MAX_REASON_SHOWN = 200
# An image ID with what is shown of it as the group.
_IMAGE_ID = re.compile(r"(sha256:[0-9a-f]{12})[0-9a-f]{52}")


def compare(store: Store, repo: Path, task_ids: Sequence[str]) -> dict[str, Any]:
    """Return the figures of the tasks in the order asked for, and how their inputs differ.

    Raises UnknownTask.
    """
    tasks = [store.task(task_id) for task_id in task_ids]
    sources = {source.id for source in store.sources()}
    figures = [_figures(store, task, sources) for task in tasks]
    inputs = [
        _inputs(repo, task, row, store.runs(task.id)) for task, row in zip(tasks, figures)
    ]
    _shorten_images(inputs)
    differences = [
        {"input": name, "values": {task.id: values[name] for task, values in zip(tasks, inputs)}}
        for name in inputs[0]
        if len({values[name] for values in inputs}) > 1
    ]
    return {"tasks": figures, "differences": differences, "not_recorded": list(NOT_RECORDED)}


def _figures(store: Store, task: Task, sources: set[str]) -> dict[str, Any]:
    runs = store.runs(task.id)
    coders = [run for run in runs if run.role == Role.CODER]
    reviewers = [run for run in runs if run.role == Role.REVIEWER]
    events = store.events(task.id)
    findings = dict.fromkeys(SEVERITIES, 0)
    for run in reviewers:
        if review := store.latest_review(run.id):
            for finding in review.findings:
                findings[finding["severity"]] += 1
    usage = {run.id: store.usage_totals(run.id) for run in runs}

    def total(chosen: list[Run], value: Callable[[Run], Any]) -> Any:
        """Sum over the runs that are not a script's; None if all of ``chosen`` are one."""
        others = [run for run in chosen if run.script is None]
        if chosen and not others:
            return None
        values = [value(run) for run in others]
        return None if None in values else sum(values)

    requests = None
    if all(run.id in sources for run in runs if run.script is None):
        requests = total(runs, lambda run: len(store.requests(run.id)))
    seconds = sum(
        (datetime.fromisoformat(run.ended_at) - datetime.fromisoformat(run.started_at))
        .total_seconds()
        for run in coders
        if run.ended_at
    )

    def total_cost(chosen: list[Run], value: Callable[[Run], float | None]) -> float | None:
        cost = total(chosen, value)
        return None if cost is None else float(cost)

    return {
        "task": task.id,
        "rerun_of": task.rerun_of,
        "coder": sorted(
            {run.model for run in coders if run.script is None and run.model}
            | {f"script {run.script}" for run in coders if run.script is not None}
        ),
        "reviewer": sorted({run.model for run in reviewers if run.model}),
        "outcome": str(task.state),
        "reason": events[-1].reason if events and task.state != State.ACCEPTED else None,
        "coder_runs": len(coders),
        "failed_runs": sum(run.verdict not in (None, Verdict.ACCEPTED) for run in coders),
        "reviews": len(reviewers),
        "check_repairs": sum(run.check_repairs for run in coders),
        "review_repairs": sum(run.review_repairs for run in coders),
        "findings": findings,
        "requests": requests,
        "minutes": round(seconds / 60, 2),
        "tokens": total(runs, lambda run: usage[run.id].total),
        "coder_tokens": total(coders, lambda run: usage[run.id].total),
        "cost": total_cost(runs, lambda run: usage[run.id].cost),
        "known_cost": total_cost(runs, lambda run: store.known_cost(run.id)),
        "coder_cost": total_cost(coders, lambda run: usage[run.id].cost),
    }


def _inputs(
    repo: Path, task: Task, figures: dict[str, Any], runs: Sequence[Run]
) -> dict[str, str]:
    """Return every recorded input of a task as text, in the order they are named."""
    return {
        "base commit": task.base_commit,
        "contract": task.contract,
        "contract file": _file_hash(repo, task, f".harness/contracts/{task.contract}.toml"),
        "project file": _file_hash(repo, task, ".harness/project.toml"),
        "prompt": _hash(task.prompt.encode("utf-8", "backslashreplace")),
        "limits": json.dumps(task.limits, sort_keys=True),
        "task's worker": task.worker or "(that of the role)",
        "coder": ", ".join(figures["coder"]) or "(none)",
        "reviewer": ", ".join(figures["reviewer"]) or "(none)",
        "worker kind": _ran_on(run.kind for run in runs),
        "worker image": _ran_on(run.image for run in runs),
        "botbattery": _ran_on(run.botbattery for run in runs),
    }


def _ran_on(values: Iterable[str | None]) -> str:
    """Return the distinct values of the runs of a task as one text."""
    distinct = {"(not recorded)" if value is None else value for value in values}
    return ", ".join(sorted(distinct)) or "(none)"


def _shorten_images(inputs: list[dict[str, str]]) -> None:
    """Shorten the image IDs, unless tasks would then seem to have the same images."""
    whole = [values["worker image"] for values in inputs]
    short = [_IMAGE_ID.sub(r"\1", value) for value in whole]
    seen: dict[frozenset[str], str] = {}
    for full, shown in zip(whole, short):
        if seen.setdefault(frozenset(shown.split(", ")), full) != full:
            return
    for values, shown in zip(inputs, short):
        values["worker image"] = shown


def _hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()[:12]


def _file_hash(repo: Path, task: Task, path: str) -> str:
    try:
        return _hash(read_committed(repo, task.base_commit, path, "input"))
    except ContractError:
        return "(missing)"


def _shown(text: str) -> str:
    """Return text from the database on one line, without control characters."""
    return visible(text).replace("\n", "\\n").replace("\t", "\\t")


def _cell(value: object, absent: str = "unknown") -> str:
    if value is None:
        return absent
    if isinstance(value, list):
        return _shown(", ".join(value)) or "-"
    return _shown(str(value))


def _money(value: float | None, absent: str) -> str:
    return absent if value is None else f"${value:.2f}"


def _absent(task: dict[str, Any], name: str) -> str:
    """Say why a figure of tokens, cost or requests of a task is None, if it is."""
    # Tokens are never unknown: without them, all runs that the figure counts are a script's.
    tokens = "coder_tokens" if name.startswith("coder_") else "tokens"
    return "none" if task[tokens] is None else "unknown"


def render(document: dict[str, Any]) -> str:
    """Return the document as text: a row for each figure and a column for each task."""
    tasks = document["tasks"]
    rows = [
        ["task", *(_cell(task["task"]) for task in tasks)],
        ["rerun of", *(_cell(task["rerun_of"] or "-") for task in tasks)],
        *(
            [name.replace("_", " "), *(_cell(task[name]) for task in tasks)]
            for name in ("coder", "reviewer", "outcome")
        ),
        ["reason", *(_shown(task["reason"] or "-")[:_MAX_REASON_SHOWN] for task in tasks)],
        *(
            [name.replace("_", " "), *(_cell(task[name]) for task in tasks)]
            for name in (
                "coder_runs", "failed_runs", "reviews", "check_repairs", "review_repairs",
            )
        ),
        *([name, *(_cell(task["findings"][name]) for task in tasks)] for name in SEVERITIES),
        *(
            [name.replace("_", " "),
             *(_cell(task[name], _absent(task, name)) for task in tasks)]
            for name in ("requests", "minutes", "tokens", "coder_tokens")
        ),
        *(
            [name.replace("_", " "),
             *(_money(task[name], _absent(task, name)) for task in tasks)]
            for name in ("cost", "known_cost", "coder_cost")
        ),
    ]
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    lines = [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip()
        for row in rows
    ]
    lines.append(
        "minutes: from the start to the end of each coder's run, with checks and reviews"
    )
    if any(task["requests"] is None and task["tokens"] is not None for task in tasks):
        lines.append("run botbattery import --runs first to see the requests")
    lines += ["", "Different inputs:"]
    for difference in document["differences"]:
        lines.append(f"  {difference['input']}:")
        lines += [
            f"    {_shown(task_id)}: {_shown(value)}"
            for task_id, value in difference["values"].items()
        ]
    if not document["differences"]:
        lines.append("  none")
    lines += ["", "Not recorded:", *(f"  {text}" for text in document["not_recorded"])]
    return "\n".join(lines)
