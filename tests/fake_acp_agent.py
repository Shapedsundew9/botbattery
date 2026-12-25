"""A small ACP agent for tests. Needs nothing but Python 3.11.

The text of each prompt is a JSON list of steps; each step is an object with one of the keys
that `run_step` knows. What the steps find out is sent as the last message, as a JSON list.
"""

import json
import os
import select
import signal
import subprocess
import sys
import time

state = {
    "buffer": b"", "cancelled": False, "ignore_cancel": False, "history": [], "next_id": 0,
    "notes": [], "usage": {}, "server": "", "session": "fake-session", "messages": 0,
}


def send(message):
    write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")


def write(data):
    while data:
        data = data[os.write(1, data):]


def receive(seconds=None):
    """Return the next message, or None after ``seconds``. Exit at the end of the input."""
    deadline = None if seconds is None else time.monotonic() + seconds
    while b"\n" not in state["buffer"]:
        left = None if deadline is None else max(deadline - time.monotonic(), 0)
        if not select.select([0], [], [], left)[0]:
            return None
        chunk = os.read(0, 65536)
        if not chunk:
            sys.exit(0)
        state["buffer"] += chunk
    line, state["buffer"] = state["buffer"].split(b"\n", 1)
    message = json.loads(line)
    state["history"].append(message)
    if message.get("method") == "session/cancel":
        state["cancelled"] = True
    return message


def pause(seconds):
    deadline = time.monotonic() + seconds
    while (left := deadline - time.monotonic()) > 0:
        receive(left)
        if state["cancelled"] and not state["ignore_cancel"]:
            return


def ask(method, params, request_id=None):
    """Send a request and return the response."""
    state["next_id"] += 1
    request_id = state["next_id"] if request_id is None else request_id
    send({"id": request_id, "method": method, "params": params})
    while True:
        message = receive()
        if "method" not in message and message.get("id") == request_id:
            return message


def mcp(method, params):
    outer = {"serverId": state["server"], "method": method, "params": params}
    response = ask("mcp/message", outer)["result"]
    return response.get("result", response)


def update(kind, **fields):
    params = {"sessionId": state["session"], "update": {"sessionUpdate": kind, **fields}}
    send({"method": "session/update", "params": params})


def say(text, message_id=None):
    state["messages"] += 1
    update("agent_message_chunk", content={"type": "text", "text": text},
           messageId=message_id or f"msg-{state['messages']}")


def permission(step):
    call = {"toolCallId": "tool-1", "rawInput": step.get("input", {})}
    if "name" in step:
        call["name"] = step["name"]
    if "meta_name" in step:
        call["_meta"] = {"claudeCode": {"toolName": step["meta_name"]}}
    default = [{"optionId": f"id-{kind}", "kind": kind}
               for kind in ("allow_always", "allow_once", "reject_once")]
    params = {"sessionId": step.get("session", state["session"]), "toolCall": call,
              "options": step.get("options", default)}
    state["notes"].append(ask("session/request_permission", params)["result"]["outcome"])


def run_step(step):
    notes = state["notes"]
    if "write" in step:
        os.makedirs(os.path.dirname(step["write"]) or ".", exist_ok=True)
        with open(step["write"], "w") as out:
            out.write(step.get("content", ""))
    elif "delete" in step:
        os.remove(step["delete"])
    elif "permission" in step:
        permission(step["permission"])
    elif "submit" in step:
        notes.append(mcp("server/discover", {}))
        notes.append([tool["name"] for tool in mcp("tools/list", {})["tools"]])
        answer = mcp("tools/call", {"name": "submit", "arguments": step["submit"]})
        notes.append(answer)
        if '"accepted": false' in answer["content"][0]["text"]:
            for other in step.get("if_refused", []):
                run_step(other)
    elif "tools" in step:  # the tools as the server describes them
        notes.append(mcp("tools/list", {})["tools"])
    elif "request" in step:
        notes.append(ask(step["request"], step.get("params", {})))
    elif "text" in step:
        say(step["text"], step.get("id"))
    elif "tool_call" in step:
        update("tool_call", toolCallId=step["tool_call"], rawInput={})
    elif "usage" in step:
        state["usage"] = step["usage"]
    elif "meta" in step:  # the `_meta` of this prompt's result
        state["meta"] = step["meta"]
    elif "fail" in step:  # answer this prompt with this error
        state["error"] = step["fail"]
    elif "notify" in step:
        for _ in range(step.get("times", 1)):
            send({"method": step["notify"], "params": step.get("params", {})})
    elif "stream" in step:  # an event of the model's stream, as the adapter passes it on
        message = {"type": "stream_event", "parent_tool_use_id": step.get("parent"),
                   "event": step["stream"]}
        send({"method": "_claude/sdkMessage", "params": {
            "sessionId": step.get("session", state["session"]), "message": message}})
    elif "sleep" in step:
        pause(step["sleep"])
    elif "exit" in step:
        os._exit(step["exit"])
    elif "raw" in step:
        for _ in range(step.get("times", 1)):
            write(step["raw"].encode() + b"\n")
    elif "huge" in step:
        write(b'{"x":"' + b"a" * step["huge"] + b'"}\n')
    elif "deep" in step:
        write(b"[" * step["deep"] + b"]" * step["deep"] + b"\n")
    elif "flood" in step:
        for _ in range(step["flood"]):
            update("usage_update", used=1)
    elif "bytes" in step:  # a line given as Latin-1 text, one character per byte
        write(step["bytes"].encode("latin-1") + b"\n")
    elif "answer" in step:  # answer the prompt that is running, more than once
        for _ in range(step.get("times", 1)):
            send({"id": state["prompt"], "result": step["answer"]})
    elif "after" in step:  # lines to write once this prompt has been answered
        state["after"] = step["after"]
    elif "ignore_cancel" in step:
        state["ignore_cancel"] = step["ignore_cancel"]
    elif "ignore_sigterm" in step:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    elif "child" in step:
        child = subprocess.Popen(["sleep", str(step["child"])])
        notes.append(child.pid)
    elif "linger" in step:  # stay after the input has ended
        time.sleep(step["linger"])
    elif "deaf" in step:  # ask for something and never read the answer
        params = {"serverId": state["server"], "method": "tools/call",
                  "params": {"name": "submit", "arguments": {}}}
        for number in range(step.get("times", 1)):
            send({"id": number, "method": "mcp/message", "params": params})
        time.sleep(step["deaf"])
    elif "env" in step:
        with open("/proc/self/environ", "rb") as source:
            notes.append(sorted(e.split(b"=")[0].decode() for e in source.read().split(b"\0") if e))
    elif "history" in step:
        notes.append(state["history"])


def main():
    stop = "end_turn"
    while True:
        message = receive()
        method, params = message.get("method"), message.get("params", {})
        result = {}
        if method == "initialize":
            result = {"protocolVersion": 1, "agentCapabilities": {}}
        elif method == "session/new":
            if line := os.environ.get("FAKE_STARTUP_LINE"):  # sent during the start-up
                write(line.encode() + b"\n")
            state["server"] = params["mcpServers"][0]["serverId"]
            os.chdir(params["cwd"])
            result = {"sessionId": state["session"]}
        elif method == "session/prompt":
            state["cancelled"], state["notes"], state["prompt"] = False, [], message["id"]
            state["meta"] = state["error"] = None
            for step in json.loads(params["prompt"][0]["text"]):
                if state["cancelled"] and not state["ignore_cancel"]:
                    break
                run_step(step)
            if state["notes"]:
                say(json.dumps(state["notes"]))
            while state["ignore_cancel"] and state["cancelled"]:
                receive()
            stop = "cancelled" if state["cancelled"] else "end_turn"
            result = {"stopReason": stop, "usage": state["usage"]}
            if state["meta"] is not None:
                result["_meta"] = state["meta"]
        if "id" in message and method:
            if method == "session/prompt" and state["error"] is not None:
                send({"id": message["id"], "error": state["error"]})
            else:
                send({"id": message["id"], "result": result})
        for line in state.pop("after", []):
            write(line.encode() + b"\n")


if __name__ == "__main__":
    main()
