"""Spike 4: can a stale submission be repaired in the same session, and what does it cost?

Run as ``.venv/bin/python spikes/spike4_repair.py``. It starts real Haiku
workers and waits six minutes once. Logs, receipts, transcripts and
``results.json`` go to ``.botbattery/spikes/``.
"""

import asyncio
from pathlib import Path
from typing import Any

from spike1_tokens import token_hits
from spike3_submit import SESSION_LIMIT, TASK, Run, Workspace, scratch

CHANGED = "the workspace changed after your submission: README.md now differs from the state "
REPAIR = (
    f"T{CHANGED[1:]}you submitted. Check the change, then call submit again for the workspace "
    "as it is now, until you get a receipt ID."
)
NEW_SESSION = (
    f"You are taking over a task. The task was: {TASK}\n\nA previous worker did it and "
    f"submitted, but this violation followed: {CHANGED}that was submitted. Check the change, "
    "then call submit again for the workspace as it is now, until you get a receipt ID."
)
WAIT = 6 * 60  # longer than a 5-minute cache write lives
FORCE_5M = {"FORCE_PROMPT_CACHING_5M": "1"}


def change_workspace(ws: Workspace) -> None:
    """Change a tracked file, as something outside the worker would."""
    with (ws.path / "README.md").open("a") as readme:
        readme.write("Changed after the submission.\n")


def fresh(run: Run, stale_tree: str | None = None) -> dict[str, Any]:
    """Say if the last receipt is new and matches the workspace."""
    receipts, tree = run.receipts(), run.ws.tree()
    return {
        "receipts": len(receipts),
        "current": bool(receipts) and receipts[-1]["tree"] == tree,
        "new_tree": bool(receipts) and receipts[-1]["tree"] != stale_tree,
    }


async def same_session(run: Run, wait: float, extra_env: dict[str, str] | None) -> dict[str, Any]:
    """Submit, change the workspace, wait, then repair in the same session."""
    row: dict[str, Any] = {"run": run.name, "waited_s": wait, "extra_env": extra_env or {}}
    try:
        async with asyncio.timeout(SESSION_LIMIT + wait):
            async with run.open(extra_env=extra_env):
                await run.turn(TASK)
                first = run.receipts()[-1]["tree"]
                row["before_change"] = run.ws.tree() == first
                change_workspace(run.ws)
                row["change_exposed"] = run.ws.tree() != first
                await asyncio.sleep(wait)
                await run.turn(REPAIR)
                row["repair"] = fresh(run, first)
    except Exception as error:
        row["error"] = f"{type(error).__name__}: {error}"[:200]
    return row | {"turns": run.turns, "asked": run.client.asked, "server_env": run.server_env()}


async def new_session(run: Run) -> dict[str, Any]:
    """Repair the same stale workspace in a session that has not seen it."""
    row: dict[str, Any] = {"run": run.name}
    try:
        async with asyncio.timeout(SESSION_LIMIT):
            async with run.open():
                await run.turn(NEW_SESSION)
    except Exception as error:
        row["error"] = f"{type(error).__name__}: {error}"[:200]
    return row | {"repair": fresh(run), "turns": run.turns, "asked": run.client.asked}


def figures(row: dict[str, Any]) -> dict[str, Any]:
    """Sum up the repair turn, which is the last turn of a run."""
    turn = row["turns"][-1]
    totals, first = turn["totals"], turn["requests"][0]
    all_input = (
        totals["input"] + totals["cache_write_5m"] + totals["cache_write_1h"] + totals["cache_read"]
    )
    first_input = sum(first[k] for k in ("input", "write_5m", "write_1h", "cache_read"))
    return {
        "requests": totals["requests"],
        "uncached": totals["input"],
        "write_5m": totals["cache_write_5m"],
        "write_1h": totals["cache_write_1h"],
        "read": totals["cache_read"],
        "output": totals["output"],
        "read_share": round(totals["cache_read"] / all_input, 4),
        "first": first,
        "first_read_share": round(first["cache_read"] / first_input, 4),
        "usd": totals["cost_usd"],
        "seconds": turn["seconds"],
        "calls": len(turn["calls"]),
    }


async def experiment() -> None:
    """Run the immediate, new-session and delayed repairs, two of each."""
    async with scratch("spike4") as (root, out, results):
        results["immediate"], results["new_session"] = [], []
        for n in (1, 2):
            ws = Workspace(root, f"repair-{n}")
            row = await same_session(Run(ws, out, f"immediate-{n}"), 0, None)
            results["immediate"].append(row)
            results["new_session"].append(await new_session(Run(ws, out, f"new-{n}")))
        # A one-hour cache cannot be waited out, so ask for the five-minute one instead.
        one_hour = any(
            r["write_1h"] for row in results["immediate"] for t in row["turns"] for r in t["requests"]
        )
        results["session_writes"] = "1h" if one_hour else "5m"
        extra = FORCE_5M if one_hour else None
        results["delayed"] = await asyncio.gather(
            *(
                same_session(Run(Workspace(root, f"late-{n}"), out, f"delayed-{n}"), WAIT, extra)
                for n in (1, 2)
            )
        )
        for kind in ("immediate", "new_session", "delayed"):
            for row in results[kind]:
                if row["turns"] and row["turns"][-1].get("requests"):
                    row["figures"] = figures(row)
    for kind in ("immediate", "new_session", "delayed"):
        for row in results[kind]:
            print(row["run"], row.get("repair"), row.get("figures"), row.get("error", ""))
    passed = [
        "figures" in same
        and "figures" in new
        and same.get("repair", {}).get("current", False)
        and same["figures"]["read_share"] >= 0.8
        and same["figures"]["usd"] < new["figures"]["usd"]
        for same, new in zip(results["immediate"], results["new_session"])
    ]
    print(f"session cache writes: {results['session_writes']}")
    print(f"immediate repairs meeting the threshold: {sum(passed)}/{len(passed)}")
    print(f"processes left: {results['processes_left']}")
    print(f"files containing the token: {token_hits()}")


if __name__ == "__main__":
    asyncio.run(experiment())
