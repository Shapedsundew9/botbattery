"""An MCP server with one tool, ``submit``, which checks a worker's report.

Run over stdio by the harness:
``submit_server.py --workspace DIR --base COMMIT --judge DIR --receipts FILE``.
The judge is made with ``tree_hash.make_judge``. Every accepted receipt is
appended to FILE. Both must be outside the workspace. Every call is appended to FILE plus ``.calls.jsonl``.

It uses the low-level MCP server, which does not check arguments against the
tool's schema. So a call with a missing or wrong argument reaches our checks
and is answered with violations. ``--require`` adds one field that the schema
shows as optional, to force a first rejection.
"""

import argparse
import asyncio
import json
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from tree_hash import TreeHashError, git, tree_hash

OUTCOMES = ("done", "blocked")
REQUIRABLE = ("tests_run", "confirmation_code")
TOKEN_NAME = "CLAUDE_CODE_OAUTH_TOKEN"


@dataclass
class Settings:
    """What the harness tells the server."""

    workspace: Path
    base: str
    judge: Path
    receipts: Path
    require: str | None = None
    code: str | None = None

    def __post_init__(self) -> None:
        for name, path in (("receipts file", self.receipts), ("judge", self.judge)):
            if path.resolve().is_relative_to(self.workspace.resolve()):
                raise ValueError(f"the {name} must be outside the workspace")
        if self.require == "confirmation_code" and not self.code:
            raise ValueError("requiring confirmation_code needs a code")


def changed_files(judge: Path, base: str, tree: str) -> list[str]:
    """Return the paths that differ between the base commit and a tree.

    A renamed file counts as two paths: the old one and the new one.
    """
    out = git(judge, "diff-tree", "-r", "-z", "--no-renames", "--name-only", base, tree)
    return sorted(path for path in out.split("\0") if path)


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def check_submission(
    arguments: Mapping[str, Any], settings: Settings
) -> tuple[list[str], str | None]:
    """Return the violations of one call, and the tree hash it was checked against.

    The hash is None if the workspace cannot be hashed.
    """
    violations = []
    outcome = arguments.get("outcome")
    if not _is_text(outcome):
        violations.append("outcome is missing or empty")
    elif outcome not in OUTCOMES:
        violations.append(f"unknown outcome {outcome!r}; use one of: {', '.join(OUTCOMES)}")
    if not _is_text(arguments.get("summary")):
        violations.append("summary is missing or empty")

    tree, changed = None, None
    try:
        tree = tree_hash(settings.workspace, settings.judge, settings.base)
        changed = changed_files(settings.judge, settings.base, tree)
    except TreeHashError as error:
        violations.append(f"the workspace cannot be hashed: {error}")
    if changed == []:
        violations.append("nothing has changed since the base commit")
    files = arguments.get("files_changed")
    if not isinstance(files, list) or not files or not all(_is_text(f) for f in files):
        violations.append("files_changed is missing, empty or not a list of paths")
    elif changed is not None and sorted(set(files)) != changed:
        violations.append(
            f"files_changed does not match Git: it shows {changed}, you gave {files}"
        )

    if settings.require == "tests_run" and not _is_text(arguments.get("tests_run")):
        violations.append("tests_run is required: say which tests you ran, or why none")
    if settings.require == "confirmation_code" and arguments.get("confirmation_code") != settings.code:
        violations.append(f"confirmation_code is required: pass {settings.code!r}")
    return violations, tree


def _append(path: Path, record: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as out:
        out.write(json.dumps(record) + "\n")


def store_receipt(path: Path, receipt: dict[str, Any]) -> None:
    """Append a receipt as one line, with a single write, and wait for the disk.

    A last line without a newline is a receipt that was never stored. It is
    removed first, even if it is whole JSON.
    """
    line = (json.dumps(receipt) + "\n").encode()
    with path.open("ab+", buffering=0) as out:
        out.seek(0)
        out.truncate(out.read().rfind(b"\n") + 1)
        if out.write(line) != len(line):
            raise OSError(f"the receipt was not written completely to {path}")
        os.fsync(out.fileno())


def read_receipts(path: Path) -> list[dict[str, Any]]:
    """Return the whole receipts of a file. A cut line is not a receipt."""
    if not path.exists():
        return []
    receipts = []
    for line in path.read_bytes().split(b"\n")[:-1]:  # the last part has no newline
        try:
            receipts.append(json.loads(line))
        except ValueError:
            continue
    return receipts


def calls_log(receipts: Path) -> Path:
    """Return where the calls are logged for a receipts file."""
    return receipts.with_name(receipts.name + ".calls.jsonl")


def submit(arguments: Mapping[str, Any], settings: Settings) -> dict[str, Any]:
    """Check one call, store a receipt if it is good, and return the answer."""
    violations, tree = check_submission(arguments, settings)
    if violations:
        answer: dict[str, Any] = {"violations": violations}
    else:
        receipt = {
            "receipt_id": uuid.uuid4().hex,
            "tree": tree,
            "base": settings.base,
            "outcome": arguments["outcome"],
            "summary": arguments["summary"],
            "files_changed": sorted(set(arguments["files_changed"])),
        }
        store_receipt(settings.receipts, receipt)
        answer = {"receipt_id": receipt["receipt_id"]}
    _append(
        calls_log(settings.receipts),
        {"event": "call", "arguments": dict(arguments), "answer": answer},
    )
    return answer


def input_schema(require: str | None) -> dict[str, Any]:
    """Return the schema of ``submit`` as the worker sees it."""
    properties: dict[str, Any] = {
        "outcome": {"type": "string", "enum": list(OUTCOMES)},
        "summary": {"type": "string", "description": "What you did, in a sentence or two."},
        "files_changed": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Every file that differs from the base commit, "
            "relative to the repository root.",
        },
    }
    if require:
        properties[require] = {"type": "string"}
    return {
        "type": "object",
        "properties": properties,
        "required": ["outcome", "summary", "files_changed"],
    }


def build_server(settings: Settings) -> Server:
    """Build the MCP server that offers ``submit``."""

    async def list_tools(context: Any, params: Any) -> types.ListToolsResult:
        tool = types.Tool(
            name="submit",
            description="Submit your work. Returns a receipt ID, or violations to fix "
            "before you submit again.",
            input_schema=input_schema(settings.require),
        )
        return types.ListToolsResult(tools=[tool])

    async def call_tool(context: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        if params.name != "submit":
            content = types.TextContent(type="text", text=f"unknown tool {params.name!r}")
            return types.CallToolResult(content=[content], is_error=True)
        answer = submit(params.arguments or {}, settings)
        content = types.TextContent(type="text", text=json.dumps(answer))
        return types.CallToolResult(content=[content])

    return Server("botbattery", on_list_tools=list_tools, on_call_tool=call_tool)


async def serve(settings: Settings) -> None:
    """Serve over stdio until the client closes it."""
    server = build_server(settings)
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def main() -> None:
    """Read the command line, log the environment's names and serve."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--judge", type=Path, required=True)
    parser.add_argument("--receipts", type=Path, required=True)
    parser.add_argument("--require", choices=REQUIRABLE)
    parser.add_argument("--code")
    settings = Settings(**vars(parser.parse_args()))
    # Names only, never values.
    _append(
        calls_log(settings.receipts),
        {"event": "start", "env": sorted(os.environ), "has_token": TOKEN_NAME in os.environ},
    )
    asyncio.run(serve(settings))


if __name__ == "__main__":
    main()
