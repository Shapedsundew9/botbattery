"""Spike 1: do the ACP token counts match Claude Code's log, and what survives a stop?

Run as ``.venv/bin/python spikes/spike1_tokens.py``. It starts real Haiku
workers. Logs, transcripts and ``results.json`` go to ``.botbattery/spikes/``.
"""

import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from acp_client import TOKEN_NAME, open_session, read_token
from botbattery.ledger import parse_time
from tools.usage_report import Request, Totals, load_session, total_of

REPO = Path(__file__).resolve().parent.parent
PROMPTS = (
    "Reply with exactly the word: hello",
    "Use the Read tool to read a.txt and reply with its content only.",
    "Use the Read tool to read a.txt, then b.txt, then list the files in the folder sub. "
    "Make one tool call at a time. Then reply with one short line.",
)
SLEEP_PROMPT = "Run the shell command `sleep 30` with the Bash tool, then reply: done"
FIELDS = ("input", "output", "cache_read", "cache_write")


def compare(usage: dict[str, int], totals: Totals) -> dict[str, dict[str, Any]]:
    """Compare one turn's ACP usage with the sums over the log, field by field.

    A count missing from the ACP usage never matches.
    """
    pairs = {
        "input": (usage.get("inputTokens"), totals.input),
        "output": (usage.get("outputTokens"), totals.output),
        "cache_read": (usage.get("cachedReadTokens"), totals.cache_read),
        "cache_write": (
            usage.get("cachedWriteTokens"),
            totals.cache_write_5m + totals.cache_write_1h,
        ),
    }
    return {
        name: {"acp": acp, "log": log, "match": acp == log} for name, (acp, log) in pairs.items()
    }


def allow_reading(call: dict[str, Any]) -> bool:
    """Allow reading, searching and ``ls``."""
    command = str(call.get("rawInput", {}).get("command", ""))
    return call.get("kind") in ("read", "search") or (
        command.startswith("ls") and not set(";&|<>$`\n") & set(command)
    )


def allow_sleep(call: dict[str, Any]) -> bool:
    """Allow only the one sleep command."""
    return call.get("rawInput", {}).get("command") == "sleep 30"


def make_run(root: Path, name: str) -> tuple[Path, Path]:
    """Make a throwaway Git workspace and an empty config directory."""
    workspace, config = root / name / "ws", root / name / "cfg"
    (workspace / "sub").mkdir(parents=True)
    config.mkdir()
    (workspace / "a.txt").write_text("apple\n")
    (workspace / "b.txt").write_text("banana\n")
    (workspace / "sub" / "c.txt").write_text("cherry\n")
    subprocess.run(["git", "init", "--quiet", str(workspace)], check=True)
    return workspace, config


def log_dir_of(config: Path, workspace: Path) -> Path:
    """Return where Claude Code keeps the logs of this workspace."""
    return config / "projects" / re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(workspace))


def requests_of(config: Path, workspace: Path, session: str) -> list[Request]:
    """Return every logged request of the session, subagents included."""
    agents, _ = load_session(log_dir_of(config, workspace), session)
    return [request for agent in agents for request in agent.requests]


def keep_transcripts(config: Path, out: Path, name: str) -> None:
    """Copy Claude Code's session logs, and nothing else, out of a config directory."""
    if (config / "projects").is_dir():
        shutil.copytree(config / "projects", out / "transcripts" / name, dirs_exist_ok=True)


def unparsable_lines(path: Path) -> dict[str, Any]:
    """Count lines of a JSONL file that do not parse, and say if only the last one."""
    lines = path.read_bytes().splitlines()
    bad = []
    for number, line in enumerate(lines):
        try:
            json.loads(line)
        except ValueError:
            bad.append(number)
    return {"lines": len(lines), "bad": len(bad), "only_last_cut": bad == [len(lines) - 1]}


def check_logs(out: Path, name: str, config: Path) -> dict[str, Any]:
    """Parse the message log and Claude's logs of a run line by line."""
    logs = {"messages": unparsable_lines(out / f"{name}.jsonl")}
    for path in sorted((config / "projects").rglob("*.jsonl")):
        logs[f"claude:{path.name[:8]}"] = unparsable_lines(path)
    return logs


def auth_report(log: Path) -> list[dict[str, Any]]:
    """Return the distinct login reports of the adapter."""
    seen: list[dict[str, Any]] = []
    for line in log.read_text().splitlines():
        message = json.loads(line).get("message", {})
        if message.get("method") == "_auth/status_update":
            status = message["params"]["authStatus"]
            if status not in seen:
                seen.append(status)
    return seen


def permission_requests(log: Path) -> list[str]:
    """Return the tool kind of every permission request in a message log."""
    messages = (json.loads(line).get("message", {}) for line in log.read_text().splitlines())
    return [
        message["params"]["toolCall"].get("kind", "?")
        for message in messages
        if message.get("method") == "session/request_permission"
    ]


def processes() -> dict[int, int]:
    """Map every running (not zombie) process to its parent."""
    found = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            state, parent = stat.read_text().rpartition(")")[2].split()[:2]
        except OSError:
            continue
        if state != "Z":
            found[int(stat.parent.name)] = int(parent)
    return found


def descendants(root: int) -> set[int]:
    """Return all running descendants of a process."""
    table = processes()
    found: set[int] = set()
    frontier = {root}
    while frontier:
        frontier = {pid for pid, parent in table.items() if parent in frontier} - found
        found |= frontier
    return found


def marked(marker: Path) -> set[int]:
    """Return processes naming the run's directory in their environment or command line."""
    needle = os.fsencode(marker) + b"/"
    found = set()
    for pid in processes():
        if pid == os.getpid():
            continue
        for part in ("environ", "cmdline"):
            try:
                if needle in Path(f"/proc/{pid}/{part}").read_bytes():
                    found.add(pid)
                    break
            except OSError:
                continue
    return found


def name_of(pid: int) -> str:
    """Return a short process name."""
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return "gone"


def names(pids: set[int]) -> list[str]:
    """Return the sorted names of some processes."""
    return sorted(name_of(pid) for pid in pids if pid in processes())


def claude_binaries(pid: int) -> list[str]:
    """Return the executables named claude below a process."""
    found = set()
    for child in descendants(pid):
        try:
            path = os.readlink(f"/proc/{child}/exe")
        except OSError:
            continue
        if "claude" in path:
            found.add(path.replace(str(REPO), "<repo>"))
    return sorted(found)


async def wait_for_sleep(marker: Path, timeout: float = 60) -> bool:
    """Wait until the worker's ``sleep`` command is running."""
    for _ in range(int(timeout / 0.25)):
        if any(name_of(pid) == "sleep" for pid in marked(marker)):
            return True
        await asyncio.sleep(0.25)
    return False


async def login_variants(root: Path, out: Path) -> list[dict[str, Any]]:
    """Experiment 1: what login is reported, and which variables are needed."""
    variants = {
        "full-allowlist": {},
        "only-token-config-home": dict.fromkeys(
            ("PATH", "LANG", "TERM", "CLAUDE_CODE_EXECUTABLE")
        ),
        "no-token": {TOKEN_NAME: None},
        "no-config-dir": {"CLAUDE_CONFIG_DIR": None},
    }
    results = []
    for name, extra in variants.items():
        workspace, config = make_run(root, name)
        row: dict[str, Any] = {"variant": name}
        try:
            async with open_session(
                workspace, config_dir=config, log_path=out / f"{name}.jsonl", extra_env=extra
            ) as session:
                try:
                    async with asyncio.timeout(60):
                        reply = await session.prompt(PROMPTS[0])
                    row |= {"stop": reply.stop_reason, "text": reply.text[:60]}
                    row["claude"] = claude_binaries(session.pid)
                finally:
                    await asyncio.sleep(2)  # the login report is sent asynchronously
        except Exception as error:
            row["error"] = f"{type(error).__name__}: {error}"[:200]
        row["auth"] = auth_report(out / f"{name}.jsonl")
        results.append(row)
    return results


def trap_counts(log_dir: Path, session: str, start: datetime, end: datetime) -> dict[str, int]:
    """Count log lines, messages and tool uses of one turn in the main log."""
    outputs: dict[str, list[int]] = {}
    tool_uses = 0
    for line in (log_dir / f"{session}.jsonl").read_text().splitlines():
        record = json.loads(line)
        time = parse_time(record.get("timestamp"))
        if record.get("type") != "assistant" or time is None or not start <= time < end:
            continue
        message = record["message"]
        outputs.setdefault(message["id"], []).append(message["usage"]["output_tokens"])
        tool_uses += sum(block.get("type") == "tool_use" for block in message["content"])
    return {
        "lines": sum(len(seen) for seen in outputs.values()),
        "messages": len(outputs),
        "messages_with_differing_output": sum(len(set(seen)) > 1 for seen in outputs.values()),
        "tool_uses": tool_uses,
    }


async def token_session(root: Path, out: Path, name: str) -> dict[str, Any]:
    """Experiment 2: three turns in one session, compared turn by turn."""
    workspace, config = make_run(root, name)
    turns = []
    async with open_session(
        workspace, config_dir=config, log_path=out / f"{name}.jsonl", decide=allow_reading
    ) as session:
        for prompt in PROMPTS:
            start = datetime.now(UTC)
            async with asyncio.timeout(120):
                reply = await session.prompt(prompt)
            at_reply = requests_of(config, workspace, session.session_id)
            turns.append((start, reply, datetime.now(UTC), at_reply))
            await asyncio.sleep(1)
        await asyncio.sleep(4)
        await session.close()
    final = requests_of(config, workspace, session.session_id)
    keep_transcripts(config, out, name)

    ends = [turn[0] for turn in turns[1:]] + [datetime.max.replace(tzinfo=UTC)]
    rows = []
    for (start, reply, replied, at_reply), end in zip(turns, ends):
        mine = [r for r in final if start <= r.time < end]
        early = total_of(r for r in at_reply if r.time >= start)
        totals = total_of(mine)
        rows.append(
            {
                "stop": reply.stop_reason,
                "compare": compare(reply.usage, totals),
                "requests": len(mine),
                "models": sorted({r.model for r in mine}),
                "log_complete_at_reply": early == totals,
                "requests_after_reply": sum(r.time > replied for r in mine),
                "quota_model_usage": reply.meta.get("quota", {}).get("model_usage"),
                **trap_counts(log_dir_of(config, workspace), session.session_id, start, end),
            }
        )
    return {
        "session": name,
        "turns": rows,
        "requests_total": len(final),
        "permission_requests": permission_requests(out / f"{name}.jsonl"),
        "requests_before_first_turn": sum(r.time < turns[0][0] for r in final),
    }


async def cancel_and_close(root: Path, out: Path, name: str) -> dict[str, Any]:
    """Experiment 3a: cancel a turn, prompt again, close the session."""
    workspace, config = make_run(root, name)
    marker = root / name
    result: dict[str, Any] = {}
    async with open_session(
        workspace, config_dir=config, log_path=out / f"{name}.jsonl", decide=allow_sleep
    ) as session:
        turn = asyncio.create_task(session.prompt(SLEEP_PROMPT))
        result["sleep_seen"] = await wait_for_sleep(marker)
        result["running"] = names(marked(marker))
        await session.cancel()
        async with asyncio.timeout(60):
            result["cancelled_stop"] = (await turn).stop_reason
        await asyncio.sleep(3)
        result["after_cancel"] = names(marked(marker))
        async with asyncio.timeout(60):
            again = await session.prompt(PROMPTS[0])
        result["next_prompt"] = {"stop": again.stop_reason, "text": again.text[:40]}
        await session.close()
        await asyncio.sleep(3)
        result["after_session_close"] = names(marked(marker))
    await asyncio.sleep(3)
    result["after_context_exit"] = names(marked(marker))
    result["permission_requests"] = permission_requests(out / f"{name}.jsonl")
    result["logs"] = check_logs(out, name, config)
    keep_transcripts(config, out, name)
    return result


async def child(run: Path, log: Path) -> None:
    """Run one long turn, to be killed from outside."""
    tempfile.tempdir = str(run)
    async with open_session(
        run / "ws", config_dir=run / "cfg", log_path=log, decide=allow_sleep
    ) as session:
        await session.prompt(SLEEP_PROMPT)


async def kill_client(root: Path, out: Path, name: str) -> dict[str, Any]:
    """Experiment 3b: SIGKILL the client process in the middle of a turn."""
    _, config = make_run(root, name)
    marker = root / name
    log = out / f"{name}.jsonl"
    client = subprocess.Popen([sys.executable, __file__, "--child", str(marker), str(log)])
    result: dict[str, Any] = {}
    try:
        result["sleep_seen"] = await wait_for_sleep(marker)
        tree = descendants(client.pid)
        result["running"] = names(tree)
    finally:
        client.kill()
        client.wait()
    elapsed = 0.0
    for after in (1, 5, 15, 45):
        await asyncio.sleep(after - elapsed)
        elapsed = after
        left = (marked(marker) | tree) & set(processes())
        result[f"left_after_{after}s"] = names(left)
        if not left:
            break
    for pid in (marked(marker) | tree) & set(processes()):
        os.kill(pid, signal.SIGKILL)
    result["logs"] = check_logs(out, name, config)
    keep_transcripts(config, out, name)
    return result


def token_hits() -> int:
    """Count files in the repository (run logs included) that contain the token."""
    token = read_token().encode()
    hits = 0
    for folder, subfolders, files in os.walk(REPO):
        subfolders[:] = [name for name in subfolders if name not in (".venv", ".git")]
        for name in files:
            path = Path(folder) / name
            if path.is_file() and token in path.read_bytes():
                hits += 1
    return hits


async def experiment() -> None:
    """Run all experiments and save the results."""
    out = REPO / ".botbattery" / "spikes" / f"spike1-{datetime.now(UTC):%Y%m%dT%H%M%S}"
    out.mkdir(parents=True)
    results: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="spike1-", ignore_cleanup_errors=True) as temp:
        root = Path(temp).resolve()
        tempfile.tempdir = str(root)
        try:
            results["login"] = await login_variants(root, out)
            results["tokens"] = [await token_session(root, out, f"tokens-{n}") for n in (1, 2)]
            results["cancel"] = [await cancel_and_close(root, out, f"cancel-{n}") for n in (1, 2)]
            results["kill"] = [await kill_client(root, out, f"kill-{n}") for n in (1, 2)]
        finally:
            for pid in marked(root):
                os.kill(pid, signal.SIGKILL)
            tempfile.tempdir = None
            (out / "results.json").write_text(json.dumps(results, indent=1))
    print(json.dumps(results, indent=1))
    matches = [
        value["match"]
        for session in results["tokens"]
        for turn in session["turns"]
        for value in turn["compare"].values()
    ]
    print(f"counts matching: {sum(matches)}/{len(matches)}")
    print(f"files containing the token: {token_hits()}")
    print(f"logs in {out}")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        asyncio.run(child(Path(sys.argv[2]), Path(sys.argv[3])))
    else:
        asyncio.run(experiment())
