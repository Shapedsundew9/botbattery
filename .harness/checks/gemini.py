"""The exit check `gemini` of .harness/phases/gemini.toml, in a file of its own for its size.

No worker can change it: .harness/** is protected.
"""

import contextlib, functools, io, json, os, re, subprocess, sys, tempfile, time
from pathlib import Path

sys.path.append(os.getcwd() + "/src")
from botbattery import cli
from botbattery.adapters import agy
from botbattery.adapters.registry import KINDS
from botbattery.checks import CheckResult, CheckStatus
from botbattery.quota import Reading
from botbattery.recorder import redact
from botbattery.store import Role, Store
from botbattery.worker import StopReason, TurnResult, Usage

now = [0.0]  # a wait takes no time
cli.Engine = functools.partial(cli.Engine, clock=lambda: time.monotonic() + now[0])
wrong = []

def expect(name, good, output=""):
    print("right:" if good else "WRONG:", name)
    if not good:
        wrong.append(name)
        print(str(output)[:3000])

# In place of Docker and of agy. What is run with the login gets a folder of this test for /login.
DOCKER = r"""#!PYTHON
import json, os, subprocess, sys, urllib.request
root, args = "ROOT", sys.argv[1:]
mode = json.load(open(root + "/mode"))
def note(*what):
    with open(root + "/log", "a") as log:
        log.write(json.dumps(what) + "\n")
def program(rest):
    at = next(i for i, part in enumerate(rest) if part in ("agy", "python3"))
    return [sys.executable if part == "python3" else part.replace("/login", root + "/login") for part in rest[at:]]
note("docker", args)
if args[0] == "image":
    print("sha256:" + "a" * 64)
elif args[0] == "exec":
    command = program(args)
    os.execv(command[0], command)
elif args[0] == "run":
    text = " ".join(args)
    if "--tmpfs /login" in text:
        if mode["protection"] == "none":
            sys.exit("docker: Error response from daemon: unable to apply apparmor profile")
        print(mode["protection"])
    elif "usage" in args:
        answers = mode["quota"]
        print(json.dumps(answers.pop(0) if len(answers) > 1 else answers[0]))
        json.dump(mode, open(root + "/mode", "w"))
    elif "acp" in args:
        import time
        for part in ("a token ya29." + "s" * 30, "s" * 60 + " and more\n"):  # the first piece looks whole
            sys.stderr.write(part)
            sys.stderr.flush()
            time.sleep(0.3)
        exec(open(root + "/agent.py").read())
    else:
        command = program(args)
        os.execv(command[0], command)
"""
AGENT = r"""
number = [0]
def send(message):
    print(json.dumps({"jsonrpc": "2.0"} | message), flush=True)
def update(**fields):
    send({"method": "session/update", "params": {"sessionId": "s1", "update": fields}})
def used(i, o, r):
    update(sessionUpdate="usage_update", used=i, size=1000, _meta={"antigravity": {"turnUsage": {
        "inputTokens": i, "outputTokens": o, "cachedReadTokens": r, "cachedWriteTokens": 0, "thoughtTokens": 1, "totalTokens": i + o + r}}})
def mcp(url, method, params, request=True):
    number[0] += 1
    body = {"jsonrpc": "2.0", "method": method, "params": params} | ({"id": number[0]} if request else {})
    with urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"}), timeout=20) as reply:
        data = reply.read()
        return reply.status, json.loads(data) if data else None
def ask(tool, given):
    number[0] += 1
    call = {"sessionUpdate": "tool_call", "toolCallId": f"c{number[0]}", "name": tool, "status": "pending", "title": "t", "rawInput": given}
    update(**call | {"status": "in_progress"})
    send({"id": str(number[0]), "method": "session/request_permission", "params": {"sessionId": "s1", "toolCall": call,
          "options": [{"optionId": "allow", "name": "a", "kind": "allow_once"}, {"optionId": "deny", "name": "d", "kind": "reject_once"}]}})
    allowed = json.loads(sys.stdin.readline())["result"]["outcome"].get("optionId") == "allow"
    note("asked", tool, given, allowed)
    return f"c{number[0]}", allowed
def done(call, tool, given, text):
    update(sessionUpdate="tool_call_update", toolCallId=call, name=tool, status="completed", rawInput=given,
           content=[{"type": "content", "content": {"type": "text", "text": text}}])
for line in sys.stdin:
    message = json.loads(line)
    method, params = message.get("method"), message.get("params")
    note("told", method, params)
    result = {}
    if method == "initialize":
        result = {"protocolVersion": 1}
    elif method == "session/new":
        url = params["mcpServers"][0].get("url")
        result = {"sessionId": "s1", "modes": {"currentModeId": "default", "availableModes": []}}
    elif method == "session/set_config_option" and params["value"] not in ("gemini-x-low", "gemini-y"):
        send({"id": message["id"], "error": {"code": -32602, "message": "Unknown model ID"}})
        continue
    elif method == "session/prompt":
        note("mcp", mcp(url, "initialize", {"protocolVersion": "2025-06-18"}), mcp(url, "notifications/initialized", {}, False), mcp(url, "tools/list", {}))
        used(100, 10, 0)
        command = {"CommandLine": "cat /work/work.txt"}
        call, allowed = ask("run_command", command)
        done(call, "run_command", command, "x" * 50)
        for tool, given in (("read_file", {"Path": "/work/a"}), ("write_file", {"Path": "/work/a", "CommandLine": "x"}), ("run_command", {"CommandLine": 3}),
                            ("call_mcp_tool", {"ServerName": "other", "ToolName": "submit", "Arguments": {}}),
                            ("call_mcp_tool", {"ServerName": "botbattery", "ToolName": "else", "Arguments": {}})):
            ask(tool, given)
        used(150, 20, 100)
        for answer in mode["answers"]:
            given = {"ServerName": "botbattery", "ToolName": "submit", "Arguments": answer}
            call, allowed = ask("call_mcp_tool", given)
            if allowed:
                note("submitted", mcp(url, "tools/call", {"name": "submit", "arguments": answer}))
        update(sessionUpdate="agent_message_chunk", messageId="step-1", content={"type": "text", "text": "a token 1//0" + "s" * 60})
        used(200, 30, 250)
        result = {"stopReason": "end_turn", "usage": {"inputTokens": 200, "outputTokens": 30, "cachedReadTokens": 250, "cachedWriteTokens": 0, "thoughtTokens": 1, "totalTokens": 480}}
    if "id" in message:
        send({"id": message["id"], "result": result})
"""

def quota(five, week):
    def bucket(name, left):
        return {"id": name, "name": "n", "window": "w", "reset_time": "2027-01-01T00:00:00Z"} | ({"remaining_fraction": left} if left is not None else {})
    return {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "buckets": [bucket("gemini-weekly", week), bucket("gemini-5h", five)]},
        {"name": "Others", "buckets": [bucket("3p-weekly", 0), bucket("3p-5h", 0)]}]}}}

class Session:
    def __init__(self, seen, spec, handlers):
        self.seen, self.spec, self.handlers = seen, spec, handlers

    def prompt(self, text, *, seconds, turns, tokens=None):
        clone = self.spec.clone
        self.seen.append(sorted(str(path.relative_to(clone)) for path in clone.rglob("*") if ".git/" not in f"{path.relative_to(clone)}/"))
        (clone / self.seen[0]).parent.mkdir(exist_ok=True)
        (clone / self.seen[0]).write_text("by an agent")
        answer = self.handlers.submit({"outcome": "done", "summary": "s", "files_changed": [self.seen[0]], "contract_version": 1})
        self.seen.append(answer)
        return TurnResult(StopReason.FINISHED, Usage(10, 5), turns=1, cost=0.5)

    def close(self):
        pass

class Coder:
    def __init__(self, seen):
        self.seen = seen

    def start(self, spec, handlers):
        return Session(self.seen, spec, handlers)

class Checks:
    def run(self, check, tree_tar, output_path):
        output_path.write_text("fine")
        return CheckResult(check.name, CheckStatus.PASSED, 0, 0.0, "fine", output_path)

def git(repo, *args):
    done = subprocess.run(["git", "-C", str(repo), "-c", "user.name=u", "-c", "user.email=u@example.invalid", *args], capture_output=True, text=True)
    if done.returncode:
        sys.exit(f"git {args} failed: {done.stderr}")
    return done.stdout.strip()

PROJECT = '[workers.one]\nkind = "alpha"\nmodel = "a"\n[workers.gemini]\nkind = "agy"\nmodel = "gemini-x-low"\nfive_hour = 20\nweek = 10\n[roles]\ncoder = "one"\nreviewer = "gemini"\n'
GOOD = "botbattery-agy//&botbattery-agy-tool True True True"
APPROVE = {"answer": "approve", "findings": []}
CHANGES = {"answer": "changes", "findings": [{"severity": "must_fix", "file": None, "line": None, "text": "it is wrong"}]}

def repository(project=PROJECT, login=True, task="", **mode):
    root = Path(tempfile.mkdtemp()).resolve()
    repo = root / "repo"
    for folder in (repo / ".harness/contracts", repo / ".agents/skills/x", root / "login/.gemini/antigravity-cli"):
        folder.mkdir(parents=True)
    if login:
        (root / "login/.gemini/antigravity-cli/antigravity-oauth-token").write_text("made up")
    (root / "mode").write_text(json.dumps({"protection": GOOD, "quota": [quota(1, 0.5)], "answers": [APPROVE]} | mode))
    (root / "agent.py").write_text(AGENT)
    (root / "docker").write_text(DOCKER.replace("PYTHON", sys.executable).replace("ROOT", str(root)))
    (root / "docker").chmod(0o755)
    (root / "mountinfo").write_text(f"1 0 0:1 / / rw - overlay overlay rw\n2 1 252:1 /var/lib/docker/volumes/botbattery/_data {root} rw - ext4 /dev/x rw\n")
    (repo / ".agents/hooks.json").write_text("{}")
    (repo / ".agents/skills/x/SKILL.md").write_text("s")
    (repo / ".agents/skills/link").symlink_to("x")
    (repo / "AGENTS.md").write_text("rules")
    (repo / ".harness/project.toml").write_text(project)
    (repo / ".harness/contracts/code.toml").write_text(
        'version = 1\n[limits]\nminutes = 5\nturns = 20\ntokens = 10000\n[[checks]]\nname = "unit"\ncommand = ["true"]\ntimeout_seconds = 5\n')
    (repo / ".gitignore").write_text(".botbattery/\n")
    (repo / "t.toml").write_text(f'id = "t"\ntitle = "T"\ncontract = "code"\nprompt = "Do it."\n{task}')
    git(repo, "init", "--quiet", "--initial-branch=main")
    git(repo, "add", "-A")
    git(repo, "commit", "--quiet", "-m", "x")
    return repo

Worker = agy.AgyWorker

def command(repo, *argv, changes="work.txt"):
    root, seen, waits, out = repo.parent, [changes], [], io.StringIO()
    os.environ["PATH"] = f"{root}:{PATH}"
    agy.AgyWorker = functools.partial(Worker, mountinfo=root / "mountinfo")
    def sleep(seconds):
        now[0] += seconds
        waits.append(seconds)
    with contextlib.chdir(repo), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = cli.main(
            list(argv), build_check_runner=lambda config, run_id: Checks(), stop_containers=lambda run_id: None, sleep=sleep, config_path=root / "none.toml",
            kinds={"alpha": cli.Kind(lambda *args: Coder(seen), lambda five, week: Reading("ok", 50, 50)), "agy": KINDS["agy"]})
    log = [json.loads(line) for line in (root / "log").read_text().splitlines()] if (root / "log").exists() else []
    return code, out.getvalue(), seen[1:], waits, log

PATH = os.environ["PATH"]
os.environ["MADE_UP_VARIABLE"] = os.environ["BOTBATTERY_WORKER_TOKEN"] = "made-up-value"

# A whole task: the first answer of the reviewer has a fault, the second is right.
repo = repository(answers=[{"answer": "maybe"}, APPROVE])
code, out, seen, waits, log = command(repo, "run", "t.toml")
expect("a task with agy as reviewer is accepted", code == 0, (out, log[-3:]))
if code == 0:
    runs = [args for what, *rest in log if what == "docker" for args in rest if args[0] == "run"]
    told = [(rest[0], rest[1]) for what, *rest in log if what == "told"]
    names = [name for name, _ in told]
    flags = [list(zip(args, args[1:])) for args in runs]
    has = lambda pairs, start: any(b.startswith(start) for a, b in pairs if a in ("--mount", "--volume", "-v")) or any("botbattery-agy-login" in b for a, b in pairs)
    login = [(args, pairs) for args, pairs in zip(runs, flags) if has(pairs, "type=volume,src=botbattery-agy-login")]
    expect("the first container has no login and the profile", runs and runs[0] not in [args for args, _ in login] and ("--security-opt", "apparmor=botbattery-agy") in flags[0], runs[:1])
    expect("the login is only with the profile or without a network", login and all(("--security-opt", "apparmor=botbattery-agy") in pairs or ("--network", "none") in pairs for _, pairs in login), login)
    expect("every program of the vendor has the profile", all(("--security-opt", "apparmor=botbattery-agy") in pairs for args, pairs in zip(runs, flags) if "agy" in args), runs)
    expect("every container is locked down", all(("--cap-drop", "ALL") in pairs and ("--security-opt", "no-new-privileges") in pairs and "--read-only" in args and ("--user", "1000:1000") in pairs for args, pairs in zip(runs, flags)), runs)
    expect("the login is asked for before the coder works", bool(login) and seen and log.index(["docker", login[0][0]]) < next(i for i, entry in enumerate(log) if entry[0] == "told"), "")
    [agent] = [args for args in runs if "acp" in args]
    expect("the command of the agent", agent[agent.index("agy"):] == ["agy", "acp", "--disable-telemetry", "--gemini-dir", "/login/.gemini"]
           and "AGY_CLI_DISABLE_AUTO_UPDATE=true" in agent, agent)
    expect("no variable of ours gets in", not any("MADE_UP" in part or "made-up" in part for args in runs for part in args), runs)
    server = dict(told)["session/new"]["mcpServers"]
    expect("submit is offered over HTTP on a local port", len(server) == 1 and server[0]["type"] == "http" and re.fullmatch(r"http://127\.0\.0\.1:\d+/mcp", server[0]["url"]), server)
    expect("mode and model are set before the prompt", names.count("session/prompt") == 1 and set(names[:names.index("session/prompt")]) >= {"session/set_mode", "session/set_config_option"}
           and dict(told)["session/set_mode"]["modeId"] == "default" and dict(told)["session/set_config_option"]["configId"] == "model" and dict(told)["session/set_config_option"]["value"] == "gemini-x-low", names)
    prompt = dict(told)["session/prompt"]["prompt"][0]["text"]
    expect("the prompt has the format of the answer", '"must_fix"' in prompt and '"findings"' in prompt and '"required"' in prompt and "botbattery" in prompt, prompt)
    asked = [(tool, given, allowed) for what, *rest in log if what == "asked" for tool, given, allowed in [rest]]
    expect("only commands and submit are allowed", [allowed for *_, allowed in asked] == [True, False, False, False, False, False, True, True], asked)
    first, second = [rest[0][1]["result"] for what, *rest in log if what == "submitted"]
    expect("a wrong answer is refused with its faults, the next one taken", "violations" in first["content"][0]["text"] and '"accepted": true' in second["content"][0]["text"], (first, second))
    settings = json.loads((repo.parent / "login/.gemini/antigravity-cli/settings.json").read_text())
    expect("the settings", settings == {"permissions": {"deny": ["read_file(*)", "write_file(/login)", "read_url(*)", "execute_url(*)"], "ask": ["command(*)", "write_file(*)", "mcp(*)"]}}, settings)
    expect("the clone lacks .agents and the commit has it", "AGENTS.md" in seen[0] and not any(name.startswith(".agents/") for name in seen[0])
           and git(repo, "diff", "--name-only", "main", "botbattery/t") == "work.txt" and "120000" in git(repo, "ls-tree", "-r", "botbattery/t", ".agents"), seen[0])
    with Store.open_readonly(repo / ".botbattery/harness.db") as store:
        run = store.runs("t")[1]
        use = store.usage_totals(run.id)
        expect("the record has kind, model and tokens", (run.role, run.kind, run.model) == (Role.REVIEWER, "agy", "gemini-x-low") and (use.input_tokens, use.output_tokens, use.cache_read, use.cache_write) == (200, 30, 250, 0), (run, use))
    kept = b"".join(path.read_bytes() for path in (repo / ".botbattery").rglob("*") if path.is_file())
    expect("nothing that looks like a login is kept", b"s" * 20 not in kept and b"a token" in kept and b" and more" in kept, "")
    code, out, *_ = command(repo, "import", "--runs")
    expect("its token use is imported", code == 0 and "3 requests" in out and "imported 1 runs" in out and "tokens in the ledger" not in out and out.count("no transcript") + out.count("no log reader") == 1, out)
    code, out, *_ = command(repo, "explain", "--json")
    expect("explain has it", code == 0 and "run_command" in out and json.loads(out)["total"]["requests"] == 3, out)

repo = repository(answers=[CHANGES])
code, out, *_ = command(repo, "run", "t.toml")
expect("a review that asks for changes gets the coder to work again", "it is wrong" in out, out)
repo = repository(answers=[])
code, out, *_ = command(repo, "run", "t.toml")
expect("a reviewer that says nothing approves nothing", code != 0 and git(repo, "for-each-ref", "refs/heads", "--format=%(refname:short)") == "main", out)
repo = repository()
code, out, seen, *_ = command(repo, "run", "t.toml", changes=".agents/hooks.json")
expect("a coder may not write such settings", code == 3 and seen[-1]["accepted"] is False and ".agents/hooks.json" in str(seen[-1]), (out, seen[-1:]))

# Nothing starts without the protection, the login or a fitting project.
for name, project, options, text in (
    ("no profile on this host", PROJECT, {"protection": "none"}, "apparmor"),
    ("a host without AppArmor", PROJECT, {"protection": "unconfined False False False"}, "botbattery-agy"),
    ("a profile that lets a program read the login", PROJECT, {"protection": GOOD.replace("True", "False", 1)}, "botbattery-agy"),
    ("a profile that lets a program have a network", PROJECT, {"protection": GOOD[:-4] + "False"}, "botbattery-agy"),
    ("only the outer profile", PROJECT, {"protection": GOOD.replace("//&botbattery-agy-tool", "")}, "botbattery-agy"),
    ("no login", PROJECT, {"login": False}, "not logged in"),
    ("agy as coder", PROJECT.replace('coder = "one"', 'coder = "gemini"'), {}, "can only review"),
    ("agy as coder of one task", PROJECT, {"task": 'worker = "gemini"\n'}, "can only review"),
    ("a model of another vendor", PROJECT.replace("gemini-x-low", "claude-opus-5-5-low"), {}, "'gemini-'"),
):
    repo = repository(project, **options)
    code, out, seen, waits, log = command(repo, "run", "t.toml")
    started = [entry for entry in log if entry[0] == "told"]
    expect(f"{name}: refused before anything starts", code == 2 and text in out and not seen and not started and not (repo / ".botbattery").exists(), (code, out, seen))

repo = repository(PROJECT.replace("gemini-x-low", "gemini-unknown"))
code, out, seen, *_ = command(repo, "run", "t.toml")
expect("a model that agy does not know", code != 0 and "gemini-unknown" in out, out)

# Quota: the lower of two windows, a number that is left out is zero, and what cannot be read waits.
for name, first in (("five hours", quota(0.2, 1)), ("a week", quota(1, 0.1)), ("a number left out", quota(None, 1)), ("nonsense", {"status": "ERROR"}), ("a wrong number", quota(7, 1)), ("text", quota("1", 1))):
    repo = repository(quota=[first, quota(0.9, 0.9)])
    code, out, seen, waits, log = command(repo, "run", "t.toml")
    expect(f"it waits for quota: {name}", code == 0 and waits and "agy: " in out, out)

start = time.monotonic()
for part in ("eyJ", "eyJaaaaaaaaaa.", "ya29.", "1//0"):
    redact(part * (100000 // len(part)), [])
expect("a hostile text does not stop the harness", time.monotonic() - start < 5, time.monotonic() - start)

# What cannot be tried here: the profile and the image.
def rules(path):
    lines = (line.split("#")[0].strip() if not line.startswith("include") else line.strip() for line in Path(path).read_text().splitlines())
    return [line for line in lines if line]
spike = [line.replace("botbattery-spike6-agent", "botbattery-agy").replace("botbattery-spike6-tool", "botbattery-agy-tool") for line in rules("spikes/apparmor/botbattery-spike6") if "spike-agent" not in line]
expect("the profile has the rules of the spike", rules("docker/apparmor/botbattery-agy") == spike, "")
image = Path("docker/worker.Dockerfile").read_text()
expect("the image has the tested agy", "1.6.4-4620199824064512/linux-x64/cli_linux_x64.tar.gz" in image and "sha256:67034c90fbd89a50bf474a1031c2aef8a4af9233ee9bab085a103636cd417ff0" in image and "/login" in image, "")

named = [path.name for path in Path("src/botbattery").glob("*.py") if re.search(r"antigravity|gemini|\bagy\b", path.read_text(), re.IGNORECASE)]
expect("no vendor outside the adapters", not named, named)

sys.exit(f"{len(wrong)} wrong: {wrong}" if wrong else 0)
