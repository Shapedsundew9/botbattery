"""The report of a phase: `report.json` and `report.md`.

It is built from the store, the transcripts and Git only, so writing it again gives the
same files. Much of the text in it comes from workers: secrets are removed from every
string, and Markdown gets each such text as one escaped line of bounded length.
"""

import json
import os
import re
from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from botbattery.checks import CheckStatus
from botbattery.containers import clean_output
from botbattery.contract import ContractError, load_contract, matching
from botbattery.phase import load_phase
from botbattery.recorder import RecorderError, Transcript, redact
from botbattery.review import MAX_FILE, MAX_TEXT, finding_line
from botbattery.store import FINAL_STATES, Role, Run, State, Store, Task
from botbattery.workspace import WorkspaceError, git, rejected_ref

_COUNTS = ("input_tokens", "output_tokens", "cache_read", "cache_write")
_ENDS = (*FINAL_STATES, State.READY, State.WAITING_HUMAN, State.WAITING_QUOTA)
_MAX_TEXT = 500  # characters of one text in the Markdown file
_MAX_FINDING = MAX_TEXT + MAX_FILE + 100  # a finding is shown whole
_STILL = "still waiting"


def write_report(
    store: Store, repo: Path, data: Path, phase_id: str, secrets: Sequence[str]
) -> Path:
    """Write both files to `<data>/phases/<id>/` and return the path of `report.md`."""
    report = _redacted(build_report(store, repo, data, phase_id), secrets)
    folder = data / "phases" / phase_id
    folder.mkdir(parents=True, exist_ok=True)
    _replace(folder / "report.json", json.dumps(report, indent=2) + "\n")
    _replace(folder / "report.md", _markdown(report, secrets))
    return folder / "report.md"


def _replace(path: Path, text: str) -> None:
    """Write the file next to ``path`` and move it into place."""
    partial = path.with_name(f"{path.name}.tmp")
    partial.write_text(text, encoding="utf-8", errors="backslashreplace")
    os.replace(partial, path)


def _redacted(value: Any, secrets: Sequence[str]) -> Any:
    if isinstance(value, str):
        return redact(value, secrets)
    if isinstance(value, dict):
        return {redact(key, secrets): _redacted(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_redacted(item, secrets) for item in value]
    return value


def build_report(store: Store, repo: Path, data: Path, phase_id: str) -> dict[str, Any]:
    """Return the report of a phase as data for JSON."""
    phase = store.phase(phase_id)
    loaded = load_phase(repo, phase.base_commit, phase.path)
    stored = {task.id: task for task in store.tasks()}
    packages, pauses, runs = [], [], []
    for task_id, asked in zip(store.phase_task_ids(phase_id), loaded.tasks, strict=True):
        task = stored.get(task_id)
        if task is None:
            packages.append(_not_started(task_id, asked.title))
            continue
        package = _package(store, repo, data, task, loaded.project.tests)
        packages.append(package)
        runs += package["runs"]
        pauses += _pauses(store, task_id)
    return {
        "id": phase.id,
        "title": phase.title,
        "state": phase.state,
        "reason": phase.reason,
        "base": phase.base_commit,
        "branch": phase.branch,
        "commit": phase.commit_id,
        "approval": phase.approval,
        "starts": phase.starts,
        "continues": phase.continues,
        "exit_checks": _exit_checks(store, repo, data, phase_id),
        "quota_pauses": pauses,
        **_sums(runs),
        "packages": packages,
    }


def _exit_checks(store: Store, repo: Path, data: Path, phase_id: str) -> list[dict[str, Any]]:
    """Return the exit checks of every round, each with the path of its output."""
    numbers: Counter[int] = Counter()  # of the checks of each round, as they ran
    entries = []
    for check in store.phase_checks(phase_id):
        numbers[check.round] += 1
        output = (
            data / "phases" / phase_id / f"exit-checks-{check.round}"
            / f"check-{numbers[check.round]}.log"
        )
        entries.append({
            "round": check.round, "commit": check.commit_id, "name": check.name,
            "status": check.status, "exit_code": check.exit_code, "seconds": check.seconds,
            "summary": check.summary, "output": _shown_path(output, repo), "time": check.time,
        })
    return entries


def _shown_path(path: Path, repo: Path) -> str:
    """Return a path as the report gives it: from the repository root if it is inside."""
    return str(path.relative_to(repo) if path.is_relative_to(repo) else path)


def _sums(runs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Return tokens and cost over the runs that are not a script's.

    A cost with an unknown part is None. If there are runs and all are a script's, there are
    no tokens and no cost, and all values are None.
    """
    others = [run for run in runs if run["script"] is None]
    if runs and not others:
        return dict.fromkeys(("tokens", "complete", "cost", "known_cost"))
    runs = others
    tokens = {name: sum(run[name] for run in runs) for name in _COUNTS}
    unknown = any(run["cost"] is None for run in runs)
    known = float(sum(run["known_cost"] for run in runs))
    return {
        "tokens": tokens | {"total": sum(tokens.values())},
        "complete": all(run["complete"] for run in runs),
        "cost": None if unknown else known,
        "known_cost": known,
    }


def _not_started(task_id: str, title: str) -> dict[str, Any]:
    return {
        "task": task_id, "title": title, "worker": None, "outcome": "not started", "reason": None,
        "base": None, "branch": None, "commit": None, "changed_tests": [], "decisions": [],
        "message": {}, "ai_review": None,
        "check_repairs": 0, "review_repairs": 0, "open_findings": [], "saved_work": None,
        **_sums([]), "runs": [],
    }


def _package(
    store: Store, repo: Path, data: Path, task: Task, tests: Sequence[str]
) -> dict[str, Any]:
    stored = store.runs(task.id)
    coders = [run for run in stored if run.role == Role.CODER]
    receipts = (store.latest_receipt(run.id) for run in reversed(coders))
    receipt = next((receipt for receipt in receipts if receipt), None)
    events = store.events(task.id)
    reason = events[-1].reason if events else ""
    runs = [_run(store, repo, data, run) for run in stored]
    findings, saved = [], None
    if coders and task.state != State.ACCEPTED:
        asked = store.last_answered_review(coders[-1].id)
        findings = asked.findings if asked else []
        saved = _saved_work(repo, coders[-1].id)
    return {
        "task": task.id,
        "title": task.title,
        "worker": task.worker,
        "outcome": task.state,
        "reason": None if task.state == State.ACCEPTED else reason,
        "base": task.base_commit,
        "branch": task.branch,
        "commit": task.commit_id,
        "changed_tests": _changed_tests(repo, task, tests),
        "decisions": receipt.decisions if receipt else [],
        "message": receipt.message if receipt else {},
        "ai_review": _ai_review(repo, task) if stored else None,
        "check_repairs": sum(run.check_repairs for run in coders),
        "review_repairs": sum(run.review_repairs for run in coders),
        "open_findings": findings,
        "saved_work": saved,
        **_sums(runs),
        "runs": runs,
    }


def _ai_review(repo: Path, task: Task) -> bool | None:
    """Say what the contract of the task asks; None if it cannot be read."""
    try:
        return load_contract(repo, task.base_commit, task.contract).ai_review
    except ContractError:
        return None


def _saved_work(repo: Path, run_id: str) -> str | None:
    """Return the ref of a run's refused work if Git has it."""
    ref = rejected_ref(run_id)
    try:
        return ref if git(repo, "for-each-ref", "--format=%(refname)", ref).strip() else None
    except WorkspaceError:
        return None


def _changed_tests(repo: Path, task: Task, tests: Sequence[str]) -> list[str] | None:
    """Return the tests that the task's commit changed; None if Git cannot tell."""
    if task.commit_id is None:
        return []
    try:
        out = git(repo, "diff-tree", "-r", "-z", "--no-renames", "--name-only",
                  task.base_commit, task.commit_id)
    except WorkspaceError:
        return None
    names = [name.decode(errors="backslashreplace") for name in out.split(b"\0")[:-1]]
    return matching(tests, names)


def _run(store: Store, repo: Path, data: Path, run: Run) -> dict[str, Any]:
    usage = store.usage_totals(run.id)
    path = data / "runs" / run.id / "transcript.jsonl"
    checks, problem = _read_transcript(path, run.role)
    review = None
    if run.role == Role.REVIEWER and (answer := store.latest_review(run.id)):
        found = Counter(finding["severity"] for finding in answer.findings)
        review = {"answer": answer.answer, "findings": dict(sorted(found.items()))}
    spent = {
        **{name: getattr(usage, name) for name in _COUNTS},
        "total_tokens": usage.total,
        "complete": usage.complete,
        "cost": usage.cost,
        "known_cost": store.known_cost(run.id),
    }
    if run.script is not None:
        spent = dict.fromkeys(spent)
    return {
        "id": run.id,
        "role": run.role,
        "model": run.model,
        "script": run.script,
        "verdict": run.verdict,
        "reason": run.reason,
        "turns": run.turns,
        **spent,
        "review": review,
        "checks": checks if run.role == Role.CODER else None,
        "transcript": {
            "path": _shown_path(path, repo),
            "readable": problem is None,
            "reason": problem,
        },
    }


def _read_transcript(path: Path, role: Role) -> tuple[list[list[dict[str, Any]]], str | None]:
    """Return the checks of each round, and why the transcript is not whole, or None.

    The checks of one round are recorded one after the other. It is read as a stream.
    """
    rounds: list[list[dict[str, Any]]] = []
    transcript = Transcript(path)
    number, gap, full, ended, in_round = 0, False, False, False, False
    try:
        for event in transcript:
            number += 1
            gap |= event["seq"] != number
            kind = event.get("kind")
            body = event["data"] if isinstance(event.get("data"), dict) else {}
            full |= kind == "transcript.full"
            if kind == "check":
                if not in_round:
                    rounds.append([])
                rounds[-1].append(
                    {name: body.get(name) for name in ("name", "status", "seconds")}
                )
            in_round = kind == "check"
            if kind != "cleanup.failed":
                ended = (
                    kind == "review.end" if role == Role.REVIEWER
                    else kind == "state" and body.get("to") in _ENDS
                )
    except (OSError, RecorderError) as error:
        missing = isinstance(error, FileNotFoundError)
        return rounds, "the file is missing" if missing else f"cannot be read: {error}"
    if transcript.unreadable:
        return rounds, f"{transcript.unreadable} unreadable lines"
    if gap:
        return rounds, "events are missing"
    if full:
        return rounds, "session updates were dropped: it was full"
    if not ended:
        return rounds, "it does not end with the end of the run"
    return rounds, None


def _pauses(store: Store, task_id: str) -> list[dict[str, str]]:
    pauses: list[dict[str, str]] = []
    for event in store.events(task_id):
        if event.from_state == State.WAITING_QUOTA and pauses:
            pauses[-1]["until"] = event.time
        if event.to_state == State.WAITING_QUOTA:
            pauses.append(
                {"package": task_id, "from": event.time, "until": _STILL,
                 "reason": event.reason}
            )
    return pauses


# Markdown.


def _markdown(report: dict[str, Any], secrets: Sequence[str]) -> str:
    def text(value: Any, limit: int = _MAX_TEXT) -> str:
        return _escaped(value, secrets, limit)

    lines = [
        f"# Phase {text(report['id'])}: {text(report['state'])}",
        "",
        f"- Title: {text(report['title'])}",
        f"- Reason: {text(report['reason'] or 'none')}",
        f"- Branch: {text(report['branch'])}",
        f"- Commit: {text(report['commit'] or 'none')}",
        f"- Base: {text(report['base'])}",
        f"- Approval: {text(report['approval'])}; starts: {report['starts']}; "
        f"continues: {report['continues']}",
        f"- Tokens: {_summed_tokens(report)}",
        f"- Cost: {_cost(report)}",
        "",
        "## Packages",
        "",
        "| # | Task | Title | Outcome | Commit | Tokens | Cost |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for number, package in enumerate(report["packages"], 1):
        lines.append(
            f"| {number} | {text(package['task'])} | {text(package['title'])} | "
            f"{text(package['outcome'])} | {text((package['commit'] or 'none')[:12])} | "
            f"{_summed_tokens(package)} | {_cost(package)} |"
        )
    lines += ["", "## Exit checks", ""]
    for check in report["exit_checks"]:
        lines.append(
            f"- Round {check['round']}: {text(check['name'])} {text(check['status'])} "
            f"({_seconds(check['seconds'])}, on {text(check['commit'][:12])})"
        )
        if check["status"] != CheckStatus.PASSED:
            lines += [
                f"  - Summary: {text(check['summary'])}",
                f"  - Output: {text(check['output'])}",
            ]
    if not report["exit_checks"]:
        lines.append("None ran.")
    lines += ["", "## Quota pauses", ""]
    lines += [
        f"- {text(pause['package'])}: from {text(pause['from'])} until "
        f"{text(pause['until'])}: {text(pause['reason'])}"
        for pause in report["quota_pauses"]
    ] or ["None."]
    for number, package in enumerate(report["packages"], 1):
        lines += _package_lines(number, package, text)
    return "\n".join(lines) + "\n"


def _package_lines(
    number: int, package: dict[str, Any], text: Callable[..., str]
) -> list[str]:
    tests = package["changed_tests"]
    lines = [
        "",
        f"## Package {number}: {text(package['task'])}",
        "",
        f"- Title: {text(package['title'])}",
        f"- Outcome: {text(package['outcome'])}",
    ]
    if package["worker"] is not None:
        lines.append(f"- Worker: {text(package['worker'])}")
    if package["reason"] is not None:
        lines.append(f"- Reason: {text(package['reason'])}")
    if package["open_findings"]:
        lines.append("- The last review asked for:")
        lines += [
            f"  - {text(finding_line(finding), _MAX_FINDING)}"
            for finding in package["open_findings"]
        ]
    if package["saved_work"]:
        lines.append(f"- See the saved work with `git show {package['saved_work']}`")
    if not package["runs"]:
        return lines
    lines += [
        f"- Base: {text(package['base'])}",
        f"- Branch: {text(package['branch'])}",
        f"- Commit: {text(package['commit'] or 'none')}",
        f"- Repairs: {package['check_repairs']} after checks, "
        f"{package['review_repairs']} after reviews",
        "- Changed tests: "
        + ("unknown" if tests is None else ", ".join(map(text, tests)) or "none"),
        "- Decisions:" + ("" if package["decisions"] else " none"),
        *(f"  - {text(decision)}" for decision in package["decisions"]),
        *_message_lines(package["message"], text),
        *(
            ["- AI review: none, as the contract says"]
            if package["ai_review"] is False else []
        ),
        "",
        "| Run | Role | Model | Verdict | Turns | Input | Output | Cache read | Cache write "
        "| Total | Cost | Review | Transcript | Reason |",
        "|" + " --- |" * 14,
    ]
    for run in package["runs"]:
        review = run["review"]
        answer = ""
        if review:
            found = ", ".join(
                f"{count} {text(kind)}" for kind, count in review["findings"].items()
            )
            answer = f"{text(review['answer'])} ({found or 'no findings'})"
        transcript = run["transcript"]
        readable = "whole" if transcript["readable"] else text(transcript["reason"])
        if run["script"] is None:
            model = run["model"] or "unknown"
            counts = [str(run[name]) for name in _COUNTS]
            total = _tokens(run["total_tokens"], run["complete"])
            cost = "unknown" if run["cost"] is None else f"${run['cost']:.4f}"
        else:
            model = f"script {run['script']}"
            counts = ["none"] * len(_COUNTS)
            total = cost = "none"
        cells = [
            text(run["id"]), text(run["role"]), text(model),
            text(run["verdict"] or "open"), str(run["turns"]),
            *counts, total, cost, answer,
            f"{text(transcript['path'])}: {readable}", text(run["reason"] or ""),
        ]
        lines.append(f"| {' | '.join(cells)} |")
    for run in package["runs"]:
        for round_number, checks in enumerate(run["checks"] or [], 1):
            said = "; ".join(
                f"{text(check['name'])} {text(check['status'])} ({_seconds(check['seconds'])})"
                for check in checks
            )
            lines += ["", f"Checks of {text(run['id'])}, round {round_number}: {said}"]
    return lines


def _message_lines(message: dict[str, Any], text: Callable[..., str]) -> list[str]:
    if not message:
        return []
    lines = ["- Message:"]
    for name, value in message.items():
        shown = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        lines.append(f"  - {text(name)}: {text(shown)}")
    return lines


def _seconds(value: Any) -> str:
    return f"{value:.1f} s" if isinstance(value, (int, float)) else "unknown time"


def _tokens(total: int, complete: bool) -> str:
    return str(total) if complete else f"at least {total} (incomplete)"


def _summed_tokens(sums: dict[str, Any]) -> str:
    if sums["tokens"] is None:
        return "none"
    return _tokens(sums["tokens"]["total"], sums["complete"])


def _cost(sums: dict[str, Any]) -> str:
    if sums["known_cost"] is None:
        return "none"
    if sums["cost"] is None:
        return f"unknown (at least ${sums['known_cost']:.4f})"
    return f"${sums['cost']:.4f}"


def _escaped(value: Any, secrets: Sequence[str], limit: int) -> str:
    """Return the value as one line of plain text that forms no Markdown or HTML."""
    line = " ".join(clean_output(str(value)).split())
    line = redact(line, secrets)  # again: what was removed may have split a secret
    if len(line) > limit:
        line = f"{line[:limit]}..."
    line = re.sub(r"([\\`*_{}\[\]<>#|~&!])", r"\\\1", line)
    # What would start a list or a heading where the text begins a line or an item.
    line = re.sub(r"^([-+=])", r"\\\1", line)
    return re.sub(r"^(\d+)([.)])", r"\1\\\2", line)
