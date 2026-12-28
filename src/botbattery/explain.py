"""What the ledger of token use says: the cost of packages, what filled the context and what lost
caches cost. It only reads the store."""

from collections.abc import Sequence
from datetime import datetime, timedelta

from botbattery.adapters.prices import prices_of
from botbattery.review import visible
from botbattery.store import LedgerRequest, Source, Store, UnknownRun, Verdict

ROLES = ("lead", "coder", "reviewer", "other")
NO_PACKAGE = "(no package)"
PARTS = ("cache_write", "cache_read", "input", "output")
FIVE_MINUTES = timedelta(seconds=300)
ONE_HOUR = timedelta(seconds=3600)
SMALLEST_REWRITE = 1000  # fewer tokens written again are the uncached end of a request
FILES_SHOWN = 10


class ExplainError(Exception):
    """The question cannot be answered."""


def _input(request: LedgerRequest) -> int:
    """Return the input tokens of a request, cached ones included."""
    return request.input + request.cache_read + request.write_5m + request.write_1h


def _prices(request: LedgerRequest) -> tuple[float, ...] | None:
    """Return the prices per token of a request, or None if it has no price."""
    if request.cost is None:
        return None
    prices = prices_of(request.model, _input(request))
    if prices is None:
        return None
    ordered = (
        prices.input, prices.write_5m, prices.write_1h, prices.cache_read, prices.output
    )
    return tuple(price / 1_000_000 for price in ordered)


def _tally() -> dict:
    return {
        "cost": dict.fromkeys((*PARTS, "total"), 0.0),
        "requests": 0,
        "unpriced": 0,
        "failed": 0.0,
    }


def _add(tally: dict, request: LedgerRequest, share: int, failed: bool) -> None:
    """Add a request to a tally, with 1/share of its cost."""
    tally["requests"] += 1
    if request.cost is None:
        tally["unpriced"] += 1
        return
    cost = tally["cost"]
    if prices := _prices(request):
        input_, write_5m, write_1h, read, output = prices
        written = request.write_5m * write_5m + request.write_1h * write_1h
        cost["cache_write"] += written / share
        cost["cache_read"] += request.cache_read * read / share
        cost["input"] += request.input * input_ / share
        cost["output"] += request.output * output / share
    cost["total"] += request.cost / share
    if failed:
        tally["failed"] += request.cost / share


def empty(since: str | None) -> dict:
    """Return the document of a ledger with nothing to show."""
    return {
        "since": since,
        "packages": [],
        "total": _tally(),
        "context": {"sources": [], "tools": [], "files": [], "divided": 0, "without_file": 0},
        "cache": [],
        "scripts": [],
    }


def _cache_row(role: str) -> dict:
    return {
        "role": role,
        "waits": 0,
        "waits_rewritten": 0,
        "waits_cost": 0.0,
        "other_rewritten": 0,
        "other_cost": 0.0,
        "write_cost": 0.0,
        "read_cost": 0.0,
        "other_lifetime": {"write_cost": 0.0, "read_cost": 0.0},
    }


def _add_cache(
    row: dict, request: LedgerRequest, before: LedgerRequest | None, lifetime: timedelta
) -> None:
    """Add what the cache did for one request; ``before`` is the previous one of its model."""
    written = request.write_5m + request.write_1h
    again, gap = 0, None
    if before:
        gap = datetime.fromisoformat(request.time) - datetime.fromisoformat(before.time)
        again = min(max(_input(before) - request.cache_read, 0), written)
        if again < SMALLEST_REWRITE:
            again = 0
    waited = gap is not None and gap > lifetime
    row["waits"] += waited
    kind = "waits" if waited else "other"
    row[f"{kind}_rewritten"] += again
    prices = _prices(request)
    if not prices:
        return
    _, write_5m, write_1h, read, _ = prices
    write_cost = request.write_5m * write_5m + request.write_1h * write_1h
    read_cost = request.cache_read * read
    if again:
        row[f"{kind}_cost"] += again * (write_cost / written - read)
    row["write_cost"] += write_cost
    row["read_cost"] += read_cost
    if lifetime == ONE_HOUR:
        other_write, other_read = written * write_5m, read_cost
        if gap is not None and gap > FIVE_MINUTES:
            other_write += request.cache_read * write_5m
            other_read = 0.0
    else:
        other_write, other_read = written * write_1h, read_cost
        if gap is not None and FIVE_MINUTES < gap <= ONE_HOUR:
            other_write -= again * write_1h
            other_read += again * read
    row["other_lifetime"]["write_cost"] += other_write
    row["other_lifetime"]["read_cost"] += other_read


def _lifetimes(requests: Sequence[LedgerRequest]) -> dict[str, timedelta]:
    """Return the cache lifetime of each model of a source."""
    balance: dict[str, int] = {}
    for request in requests:
        difference = request.write_1h - request.write_5m
        balance[request.model] = balance.get(request.model, 0) + difference
    return {model: ONE_HOUR if more > 0 else FIVE_MINUTES for model, more in balance.items()}


def _verdict(store: Store, source: Source) -> str | None:
    if source.kind != "run":
        return None
    try:
        return store.run(source.id).verdict
    except UnknownRun:
        return None


def _scripts(store: Store, since: str | None) -> list[dict]:
    """Count the ended runs of each task and script, of those that started since then."""
    start = None if since is None else datetime.fromisoformat(since)
    rows: dict[tuple[str, str], dict] = {}
    for task in store.tasks():
        for run in store.runs(task.id):
            if run.script is None or run.ended_at is None:
                continue
            # As times: a text of the store ends in `+00:00`, one of ``since`` in `Z`.
            if start is not None and datetime.fromisoformat(run.started_at) < start:
                continue
            row = rows.setdefault(
                (task.id, run.script),
                {"package": task.id, "script": run.script, "runs": 0, "not_accepted": 0},
            )
            row["runs"] += 1
            row["not_accepted"] += run.verdict != Verdict.ACCEPTED
    return [rows[key] for key in sorted(rows)]


def explain(store: Store, packages: Sequence[str], since: str | None) -> dict:
    """Return the document for the packages, or for every request if none is named."""
    sources = store.sources()
    scripts = _scripts(store, None)
    if not sources and not scripts:
        return empty(since)
    shares: dict[str, list] = {}
    for share in store.shares():
        shares.setdefault(share.source_id, []).append(share)
    known = {share.package for part in shares.values() for share in part}
    known |= {row["package"] for row in scripts}
    for name in packages:
        if name not in known:
            raise ExplainError(f"no package {name} in the ledger")

    if since is not None:
        scripts = _scripts(store, since)
    document = empty(since)
    document["scripts"] = [
        row for row in scripts if not packages or row["package"] in packages
    ]
    by_package: dict[str | None, dict] = {}
    by_role: dict[tuple[str | None, str], dict] = {}
    cache: dict[str, dict] = {}
    tools: dict[str, dict] = {}
    files: dict[str, dict] = {}
    context = document["context"]

    for source in sources:
        role = source.role if source.role in ROLES else "other"
        verdict = _verdict(store, source)
        failed = source.kind == "run" and verdict != Verdict.ACCEPTED
        periods = shares.get(source.parent or source.id, [])
        requests = store.requests(source.id)
        lifetimes = _lifetimes(requests)
        previous: dict[str, LedgerRequest] = {}
        counted: list[LedgerRequest] = []
        for request in requests:
            before = previous.get(request.model)
            previous[request.model] = request
            if since is not None and request.time < since:
                continue
            owners = [s.package for s in periods if s.since <= request.time < s.until]
            chosen = [name for name in owners if not packages or name in packages]
            if not owners and not packages:
                chosen = [None]
            if not chosen:
                continue
            counted.append(request)
            for name in chosen:
                share = max(len(owners), 1)
                _add(by_package.setdefault(name, _tally()), request, share, failed)
                _add(by_role.setdefault((name, role), _tally()), request, share, failed)
            _add(document["total"], request, 1, failed)
            row = cache.setdefault(role, _cache_row(role))
            _add_cache(row, request, before, lifetimes[request.model])
        if not counted:
            continue
        context["sources"].append({
            "source": source.id,
            "kind": source.kind,
            "role": role,
            "verdict": verdict,
            "cost": sum((r.cost or 0.0 for r in counted), 0.0),
            "requests": len(counted),
            "first": _input(counted[0]),
            "largest": max(map(_input, counted)),
        })
        numbers = {request.number for request in counted}
        for output in store.outputs(source.id):
            if output.request not in numbers:
                continue
            whole = (source.id, output.number)
            tool = tools.setdefault(output.tool, {"outputs": set(), "characters": 0})
            tool["outputs"].add(whole)
            tool["characters"] += output.characters
            if output.files > 1:
                context["divided"] += output.characters
            elif not output.files:
                context["without_file"] += output.characters
            if output.path is not None:
                file = files.setdefault(
                    output.path, {"characters": 0, "outputs": set(), "sources": set()}
                )
                file["characters"] += output.characters
                file["outputs"].add(whole)
                file["sources"].add(source.id)

    for name in sorted(by_package, key=lambda name: (name is None, name or "")):
        roles = [{"role": r, **by_role[name, r]} for r in ROLES if (name, r) in by_role]
        document["packages"].append({"package": name, **by_package[name], "roles": roles})
    context["sources"].sort(key=lambda s: (-s["cost"], s["source"]))
    context["tools"] = sorted(
        (
            {"tool": name, "outputs": len(t["outputs"]), "characters": t["characters"]}
            for name, t in tools.items()
        ),
        key=lambda t: (-t["characters"], t["tool"]),
    )
    context["files"] = sorted(
        (
            {
                "path": path,
                "characters": f["characters"],
                "outputs": len(f["outputs"]),
                "sources": len(f["sources"]),
                "again": len(f["outputs"]) - len(f["sources"]),
            }
            for path, f in files.items()
        ),
        key=lambda f: (-f["characters"], f["path"]),
    )[:FILES_SHOWN]
    document["cache"] = [cache[role] for role in ROLES if role in cache]
    return document


def prices_changed(document: dict) -> bool:
    """Return whether today's prices give another total than the stored costs, by over 1%."""
    cost = document["total"]["cost"]
    return abs(sum(cost[part] for part in PARTS) - cost["total"]) > 0.01 * cost["total"]


def _name(text: str) -> str:
    """Return a name from the ledger on one line, without control characters."""
    return visible(text).replace("\n", "\\n").replace("\t", "\\t")


def _dollars(value: float) -> str:
    return f"{value:,.2f}"


def _table(head: Sequence[str], rows: Sequence[Sequence[str]], left: int = 1) -> list[str]:
    """Align the columns: the first ``left`` ones to the left, the others to the right."""
    widths = [max(map(len, column)) for column in zip(head, *rows)]
    return [
        "  ".join(
            cell.ljust(width) if i < left else cell.rjust(width)
            for i, (cell, width) in enumerate(zip(row, widths))
        ).rstrip()
        for row in (head, *rows)
    ]


def _cost_row(label: str, tally: dict) -> list[str]:
    cost = tally["cost"]
    return [
        label,
        f"{tally['requests']:,}",
        *(_dollars(cost[part]) for part in (*PARTS, "total")),
        _dollars(tally["failed"]),
    ]


def _script_lines(scripts: Sequence[dict]) -> list[str]:
    rows = [
        [_name(s["package"]), _name(s["script"]), f"{s['runs']:,}", f"{s['not_accepted']:,}"]
        for s in scripts
    ]
    return [
        "Scripts",
        *_table(["package", "script", "runs", "not accepted"], rows, left=2),
        "a script has no model, tokens or cost",
    ]


def render(document: dict) -> str:
    """Return the document as short tables."""
    scripts = document["scripts"]
    if scripts and not document["total"]["requests"]:
        return "\n".join(_script_lines(scripts))
    rows = []
    for package in document["packages"]:
        name = package["package"]
        rows.append(_cost_row(NO_PACKAGE if name is None else _name(name), package))
        rows += [_cost_row(f"  {role['role']}", role) for role in package["roles"]]
    total = document["total"]
    rows.append(_cost_row("total", total))
    head = ["package", "requests", "cache write $", "cache read $", "input $", "output $",
            "total $", "failed $"]
    lines = ["Cost", *_table(head, rows)]
    shared = sum(package["cost"]["total"] for package in document["packages"])
    if total["cost"]["total"] - shared > 1e-9:
        lines.append(
            "total is more than the sum of the packages: requests shared with packages"
            " that were not asked for count whole in it"
        )
    if total["unpriced"]:
        lines.append(f"requests without a price, which add no cost: {total['unpriced']:,}")

    context = document["context"]
    lines += ["", "Context"]
    lines += _table(
        ["source", "kind", "role", "verdict", "cost $", "requests", "first", "largest"],
        [
            [
                _name(s["source"]),
                _name(s["kind"]),
                s["role"],
                "" if s["kind"] != "run" or s["verdict"] == Verdict.ACCEPTED
                else _name(s["verdict"] or "no verdict"),
                _dollars(s["cost"]),
                *(f"{s[key]:,}" for key in ("requests", "first", "largest")),
            ]
            for s in context["sources"]
        ],
        left=4,
    )
    if context["tools"]:
        lines.append("")
        lines += _table(
            ["tool", "outputs", "characters"],
            [[_name(t["tool"]), f"{t['outputs']:,}", f"{t['characters']:,}"]
             for t in context["tools"]],
        )
    if context["files"]:
        keys = ("characters", "outputs", "sources", "again")
        lines.append("")
        lines += _table(
            ["file", *keys],
            [[_name(f["path"]), *(f"{f[key]:,}" for key in keys)] for f in context["files"]],
        )
    lines.append(
        f"characters divided equally among several files, not measured per file:"
        f" {context['divided']:,}"
    )
    lines.append(f"characters of outputs that name no file: {context['without_file']:,}")

    lines += ["", "Cache"]
    lines += _table(
        ["role", "waits", "rewritten after waits", "$", "rewritten otherwise", "$",
         "writes $", "reads $", "other lifetime: writes $", "reads $"],
        [
            [
                c["role"],
                f"{c['waits']:,}",
                f"{c['waits_rewritten']:,}",
                _dollars(c["waits_cost"]),
                f"{c['other_rewritten']:,}",
                _dollars(c["other_cost"]),
                _dollars(c["write_cost"]),
                _dollars(c["read_cost"]),
                _dollars(c["other_lifetime"]["write_cost"]),
                _dollars(c["other_lifetime"]["read_cost"]),
            ]
            for c in document["cache"]
        ],
    )
    if scripts:
        lines += ["", *_script_lines(scripts)]
    return "\n".join(lines)
