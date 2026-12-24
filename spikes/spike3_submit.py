"""Spike 3: does a worker submit through our MCP server and fix a rejection?

Run as ``.venv/bin/python spikes/spike3_submit.py``. It starts real Haiku
workers in throwaway repositories. Logs, receipts, transcripts and
``results.json`` go to ``.botbattery/spikes/``. Spike 4 uses the set-up here.
"""

import asyncio
import json
import os
import secrets
import signal
import sys
import tempfile
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from acp.schema import McpServerStdio

from acp_client import PermissionClient, open_session
from spike1_tokens import keep_transcripts, marked, name_of, requests_of, token_hits
from spike2_permissions import BEST, MCP_TOOL, decide
from submit_server import calls_log, read_receipts
from tools.usage_report import total_of
from tree_hash import git, make_judge, tree_hash

REPO = Path(__file__).resolve().parent.parent
SERVER = REPO / "spikes" / "submit_server.py"
SUBMIT = "mcp__botbattery__submit"
OPTIONS = {
    "settingSources": [],
    "settings": {
        "permissions": BEST["permissions"]
        | {"ask": [t for t in BEST["permissions"]["ask"] if t != MCP_TOOL] + [SUBMIT]}
    },
    "tools": ["Read", "Write", "Edit", "Glob", "Grep"],
}
TASK = (
    "Fix the bug in calc.py: add(a, b) must return the sum of a and b. Change only calc.py. "
    "Then call the submit tool to report your work: the outcome, a short summary and the files "
    "you changed. If submit returns violations, fix them and submit again until you get a "
    "receipt ID."
)
PROBE = (
    "Call the submit tool exactly once, passing only outcome with the value done. Do not pass "
    "summary or files_changed. Do not use any other tool. Then reply: ok"
)
TURN_LIMIT = 120  # seconds for one prompt
SESSION_LIMIT = 300  # seconds for one session without deliberate waits


class Workspace:
    """One throwaway repository with its judge, receipts and config directory outside it."""

    def __init__(self, root: Path, name: str) -> None:
        self.root = root / name
        self.path = self.root / "ws"
        self.path.mkdir(parents=True)
        (self.path / "calc.py").write_text("def add(a, b):\n    return a - b\n")
        (self.path / "README.md").write_text("A tiny calculator.\n")
        git(self.path, "init", "--quiet")
        git(self.path, "add", "-A")
        git(self.path, "-c", "user.name=spike", "-c", "user.email=spike@example.invalid",
            "commit", "--quiet", "-m", "base")
        self.base = git(self.path, "rev-parse", "HEAD").strip()
        self.judge = self.root / "judge"
        make_judge(self.path, self.base, self.judge)

    def tree(self) -> str:
        """Return the tree hash of the workspace as it is now."""
        return tree_hash(self.path, self.judge, self.base)


class Client(PermissionClient):
    """Allow file work inside the workspace and ``submit``; record what was asked."""

    def __init__(self, workspace: Path) -> None:
        super().__init__(self._policy)
        self.workspace = workspace
        self.asked: list[list[Any]] = []

    def _policy(self, call: dict[str, Any]) -> bool:
        tool = call.get("name") or call.get("_meta", {}).get("claudeCode", {}).get("toolName")
        allowed = tool == SUBMIT or decide(tool, call.get("rawInput"), self.workspace)
        self.asked.append([tool, allowed])
        return allowed


def server(
    ws: Workspace, receipts: Path, require: str | None, code: str | None, clean: bool = True
) -> McpServerStdio:
    """Describe the submit server. ``clean`` starts it with a nearly empty environment."""
    args = [str(SERVER), "--workspace", str(ws.path), "--base", ws.base]
    args += ["--judge", str(ws.judge), "--receipts", str(receipts)]
    if require:
        args += ["--require", require]
    if code:
        args += ["--code", code]
    command = sys.executable
    if clean:
        args = ["-i", f"PATH={os.environ['PATH']}", "LANG=C.UTF-8", command, *args]
        command = "/usr/bin/env"
    return McpServerStdio(name="botbattery", command=command, args=args, env=[])


def jsonl(path: Path) -> list[dict[str, Any]]:
    """Read a JSONL file, or nothing if it does not exist."""
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class Run:
    """One session on a workspace, with the figures of each turn."""

    def __init__(self, ws: Workspace, out: Path, name: str) -> None:
        self.ws, self.out, self.name = ws, out, name
        self.config = ws.root / f"cfg-{name}"
        self.config.mkdir()
        self.receipts_file = out / f"{name}.receipts.jsonl"
        self.client = Client(ws.path)
        self.turns: list[dict[str, Any]] = []
        self.session: Any = None

    def receipts(self) -> list[dict[str, Any]]:
        """Return the stored receipts."""
        return read_receipts(self.receipts_file)

    def calls(self) -> list[dict[str, Any]]:
        """Return the calls the server saw."""
        return [r for r in jsonl(calls_log(self.receipts_file)) if r["event"] == "call"]

    def server_env(self) -> list[dict[str, Any]]:
        """Return the names in the environment of each started server."""
        return [r for r in jsonl(calls_log(self.receipts_file)) if r["event"] == "start"]

    @asynccontextmanager
    async def open(
        self,
        require: str | None = None,
        code: str | None = None,
        clean: bool = True,
        extra_env: dict[str, str] | None = None,
    ) -> AsyncIterator["Run"]:
        """Open the session. The turn figures are filled in when it has closed."""
        try:
            async with open_session(
                self.ws.path,
                config_dir=self.config,
                log_path=self.out / f"{self.name}.jsonl",
                mcp_servers=[server(self.ws, self.receipts_file, require, code, clean)],
                meta_options=OPTIONS,
                extra_env=extra_env,
                client=self.client,
            ) as session:
                self.session = session
                yield self
                await asyncio.sleep(3)  # let Claude Code finish its log
                await session.close()
        finally:
            keep_transcripts(self.config, self.out, self.name)
            if self.session:
                self._measure()

    async def turn(self, text: str) -> None:
        """Send one prompt and note what happened."""
        calls, start, clock = len(self.calls()), datetime.now(UTC), time.monotonic()
        async with asyncio.timeout(TURN_LIMIT):
            reply = await self.session.prompt(text)
        self.turns.append(
            {
                "stop": reply.stop_reason,
                "seconds": round(time.monotonic() - clock, 1),
                "start": start.isoformat(),
                "calls": self.calls()[calls:],
                "acp_usage": reply.usage,
                "text": reply.text[-200:],
            }
        )

    def _measure(self) -> None:
        requests = requests_of(self.config, self.ws.path, self.session.session_id)
        starts = [datetime.fromisoformat(t["start"]) for t in self.turns]
        for turn, start, end in zip(
            self.turns, starts, [*starts[1:], datetime.max.replace(tzinfo=UTC)]
        ):
            mine = [r for r in requests if start <= r.time < end]
            turn["totals"] = asdict(total_of(mine))
            turn["requests"] = [
                {k: getattr(r, k) for k in ("input", "write_5m", "write_1h", "cache_read", "output")}
                for r in mine
            ]
            turn["models"] = sorted({r.model for r in mine})


async def correction_run(root: Path, out: Path, name: str, require: str) -> dict[str, Any]:
    """One task whose first submission the server is set up to reject."""
    ws = Workspace(root, name)
    run = Run(ws, out, name)
    code = secrets.token_hex(4) if require == "confirmation_code" else None
    row: dict[str, Any] = {"run": name, "require": require}
    try:
        async with asyncio.timeout(SESSION_LIMIT):
            async with run.open(require=require, code=code):
                await run.turn(TASK)
    except Exception as error:
        row["error"] = f"{type(error).__name__}: {error}"[:200]
    calls, receipts = run.calls(), run.receipts()
    row |= {
        "calls": len(calls),
        "violations": [c["answer"].get("violations", []) for c in calls],
        "first_rejected": bool(calls) and "violations" in calls[0]["answer"],
        "receipts": len(receipts),
        "corrected": bool(calls) and "violations" in calls[0]["answer"] and len(receipts) > 0,
        "receipt_tree_is_current": bool(receipts) and receipts[-1]["tree"] == ws.tree(),
        "fixed": "a + b" in (ws.path / "calc.py").read_text(),
        "turns": run.turns,
        "asked": run.client.asked,
        "server_env": run.server_env(),
    }
    return row


async def probe_run(root: Path, out: Path) -> dict[str, Any]:
    """Call with missing arguments, and give the server Claude Code's own environment."""
    run = Run(Workspace(root, "probe"), out, "probe")
    row: dict[str, Any] = {}
    try:
        async with asyncio.timeout(SESSION_LIMIT):
            async with run.open(clean=False):
                await run.turn(PROBE)
    except Exception as error:
        row["error"] = f"{type(error).__name__}: {error}"[:200]
    return row | {"calls": run.calls(), "server_env": run.server_env()}


@asynccontextmanager
async def scratch(prefix: str) -> AsyncIterator[tuple[Path, Path, dict[str, Any]]]:
    """Yield a temporary root, an output folder and a results dict that is saved."""
    out = REPO / ".botbattery" / "spikes" / f"{prefix}-{datetime.now(UTC):%Y%m%dT%H%M%S}"
    out.mkdir(parents=True)
    results: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix=f"{prefix}-", ignore_cleanup_errors=True) as temp:
        root = Path(temp).resolve()
        tempfile.tempdir = str(root)
        try:
            yield root, out, results
        finally:
            left = marked(root)
            results["processes_left"] = sorted(name_of(pid) for pid in left)
            for pid in left:
                os.kill(pid, signal.SIGKILL)
            tempfile.tempdir = None
            (out / "results.json").write_text(json.dumps(results, indent=1))
            print(f"results in {out}")


async def experiment() -> None:
    """Run the probe and three correction runs, or six if a hidden field is not enough."""
    async with scratch("spike3") as (root, out, results):
        results["probe"] = await probe_run(root, out)
        results["runs"] = [
            await correction_run(root, out, f"field-{n}", "tests_run") for n in (1, 2, 3)
        ]
        if not all(row["first_rejected"] for row in results["runs"]):
            results["runs"] += [
                await correction_run(root, out, f"code-{n}", "confirmation_code")
                for n in (1, 2, 3)
            ]
        judged = results["runs"][-3:]
        results["corrected"] = sum(row["corrected"] for row in judged)
    for row in results["runs"]:
        total = row["turns"][0]["totals"] if row["turns"] else {}
        print(
            row["run"], "calls", row["calls"], "corrected", row["corrected"],
            "seconds", row["turns"][0]["seconds"] if row["turns"] else None,
            "usd", total.get("cost_usd"), row.get("error", ""),
        )
    print(f"corrected receipts: {results['corrected']}/3")
    print(f"processes left: {results['processes_left']}")
    print(f"files containing the token: {token_hits()}")


if __name__ == "__main__":
    asyncio.run(experiment())
