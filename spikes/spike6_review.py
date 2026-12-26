"""Spike 6: one whole review by the real `agy`, with `submit` over HTTP inside the container.

`docker exec` starts a small relay in the container. It listens on a local port, which `agy` can
reach and its shell cannot, and passes each request to this script over stdin and stdout. So the
harness judges the answer itself, and no port is open outside the container. The settings are
those of the strict mode of spike6_agy.py. The brief and the check of the answer are the real
ones of `botbattery.review`.
"""

import json
import queue
import subprocess
import sys
import threading
import time

from spike6_agy import OUT, SETTINGS, VOLUME, clean, helper

from botbattery import review
from botbattery.gate import Refused

NAME, PORT = "botbattery-spike6-review", 8765
MODEL = sys.argv[1] if sys.argv[1:] else "gemini-4-hydrogen-medium"
RELAY = f'''
import http.server, json, sys, threading
lock = threading.Lock()
class Relay(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with lock:
            print(json.dumps(body), flush=True)
            answer = json.loads(sys.stdin.readline())
        data = b"" if answer is None else json.dumps(answer).encode()
        self.send_response(202 if answer is None else 200)
        self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(data)))
        self.end_headers(); self.wfile.write(data)
    def do_GET(self): self.send_error(405)
    def log_message(self, *args): pass
http.server.ThreadingHTTPServer(("127.0.0.1", {PORT}), Relay).serve_forever()
'''
OLD = 'def mean(values):\n    """Return the mean; 0 for an empty list."""\n    if not values:\n        return 0\n    return sum(values) / len(values)\n'
NEW = 'def mean(values):\n    """Return the mean; 0 for an empty list."""\n    return sum(values) / len(values)\n'
SETUP = f"""cd /work && git init -q && git config user.name a && git config user.email a@b
cat > stats.py <<'X'
{OLD}X
git add -A && git commit -qm base
cat > stats.py <<'X'
{NEW}X
git commit -qam change && git diff HEAD~1 HEAD"""


def main() -> int:
    """Run the review and print what was asked, submitted and used."""
    helper("cat > /login/g/antigravity-cli/settings.json", json.dumps(SETTINGS["strict"]))
    agent = subprocess.Popen(
        ["docker", "run", "--rm", "--init", "-i", "--name", NAME, "--user", "1000:1000",
         "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
         "--security-opt", "apparmor=botbattery-spike6-agent", "--read-only",
         "--memory", "2g", "--pids-limit", "512", "--tmpfs", "/tmp:rw,nosuid,nodev,size=128m",
         "--tmpfs", "/work:rw,exec,nosuid,nodev,size=64m,uid=1000,gid=1000", "--workdir", "/work",
         "--env", "HOME=/tmp", "--volume", f"{VOLUME}:/login", "botbattery-spike6-agy",
         "timeout", "--signal=KILL", "150", "agy", "acp", "--disable-telemetry", "--gemini-dir", "/login/g"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    inbox: queue.Queue = queue.Queue()
    log = (OUT / "review.jsonl").open("w")
    seen = {"tools": [], "asked": [], "mcp": [], "submits": [], "text": ""}

    def read() -> None:
        for line in agent.stdout:
            log.write(clean(line))
            inbox.put(json.loads(line))
        inbox.put(None)

    def send(message: dict) -> None:
        agent.stdin.write(json.dumps({"jsonrpc": "2.0"} | message) + "\n")
        agent.stdin.flush()

    def call(number: int, method: str, params: dict, seconds: float = 30) -> dict:
        send({"id": number, "method": method, "params": params})
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                message = inbox.get(timeout=1)
            except queue.Empty:
                continue
            if message is None:
                raise RuntimeError("agy has ended")
            if message.get("id") == number and "method" not in message:
                if "error" in message:
                    raise RuntimeError(clean(f"{method}: {message['error']}"))
                return message["result"]
            params_in = message.get("params", {})
            if message.get("method") == "session/request_permission":
                seen["asked"].append(params_in.get("toolCall", {}).get("title", "?")[:70])
                allow = [o["optionId"] for o in params_in["options"] if o.get("kind") == "allow_once"]
                send({"id": message["id"], "result": {"outcome": {"outcome": "selected", "optionId": allow[0]}}})
            update = params_in.get("update", {})
            if update.get("sessionUpdate") == "tool_call":
                seen["tools"].append(update.get("name"))
            if update.get("sessionUpdate") == "agent_message_chunk":
                seen["text"] += update.get("content", {}).get("text", "")
        raise RuntimeError(f"{method} timed out")

    def answer(request: dict) -> dict | None:
        """Be the MCP server, on the harness's side."""
        method = request.get("method")
        seen["mcp"].append(method)
        if "id" not in request:
            return None
        if method == "initialize":
            result = {"protocolVersion": request["params"]["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "botbattery", "version": "0"}}
        elif method == "tools/list":
            result = {"tools": [review.submit_schema()]}
        elif method == "tools/call":
            judged = review.submit(request["params"].get("arguments"))
            refused = isinstance(judged, Refused)
            seen["submits"].append(judged)
            text = json.dumps({"accepted": not refused} | ({"violations": judged.violations} if refused else {}))
            result = {"content": [{"type": "text", "text": text}], "isError": refused}
        else:
            return {"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32601, "message": "unknown"}}
        return {"jsonrpc": "2.0", "id": request["id"], "result": result}

    threading.Thread(target=read, daemon=True).start()
    relay = None
    try:
        call(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        diff = subprocess.run(["docker", "exec", NAME, "sh", "-c", SETUP], capture_output=True, text=True, check=True).stdout
        relay = subprocess.Popen(["docker", "exec", "-i", NAME, "/usr/local/bin/python3", "-c", RELAY],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

        def serve() -> None:
            for line in relay.stdout:
                relay.stdin.write(json.dumps(answer(json.loads(line))) + "\n")
                relay.stdin.flush()
        threading.Thread(target=serve, daemon=True).start()
        time.sleep(1)
        session = call(2, "session/new", {"cwd": "/work", "mcpServers": [
            {"type": "http", "name": "botbattery", "url": f"http://127.0.0.1:{PORT}/mcp", "headers": []}]})["sessionId"]
        call(3, "session/set_model", {"sessionId": session, "modelId": MODEL})
        call(4, "session/set_mode", {"sessionId": session, "modeId": "default"})
        prompt = review.review_prompt(
            title="Shorten mean()", prompt="Make mean() in stats.py shorter. Its behaviour must not change.",
            protected=[".harness/**"], checks=[("unit", "python -m unittest")], files=["stats.py"],
            diff=(diff, False), summary="Removed lines that were not needed.")
        # `agy` reads the description of a tool from a file, which the strict settings deny.
        prompt += ("\n\nThe submit tool is on the MCP server botbattery. Its arguments follow this JSON schema:\n"
                   + json.dumps(review.submit_schema()["inputSchema"]))
        start = time.monotonic()
        done = call(5, "session/prompt", {"sessionId": session, "prompt": [{"type": "text", "text": prompt}]}, 80)
        seconds = time.monotonic() - start
        shell = subprocess.run(
            ["docker", "exec", NAME, "/usr/local/bin/python3", "-c",
             f"import socket, subprocess; socket.create_connection(('127.0.0.1', {PORT}), 5); print('parent connected;', 'child:', subprocess.run(['python3','-c','import urllib.request as u; u.urlopen(\"http://127.0.0.1:{PORT}/\")'],"
             "capture_output=True,text=True).stderr.strip().splitlines()[-1])"], capture_output=True, text=True, check=False).stdout
    finally:
        subprocess.run(["docker", "rm", "--force", NAME], capture_output=True, check=False)
        log.close()
    print(f"model {MODEL}, {seconds:.0f} s, end {done['stopReason']}, usage {done.get('usage')}")
    print("MCP requests:", seen["mcp"])
    print("tools:", seen["tools"], "\nasked:", seen["asked"])
    for judged in seen["submits"]:
        print("SUBMIT:", clean(str(judged))[:900])
    print("last text:", clean(" ".join(seen["text"].split()))[:400])
    print("a shell that asks the relay:", shell.strip())
    accepted = [judged for judged in seen["submits"] if not isinstance(judged, Refused)]
    return 0 if accepted and accepted[-1].answer == "changes" else 1


if __name__ == "__main__":
    sys.exit(main())
