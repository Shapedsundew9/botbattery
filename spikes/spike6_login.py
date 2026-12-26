"""Spike 6, first half: can AppArmor keep an agent's login from all that the agent starts?

No model and no real login. A stand-in agent (a copy of Python under its own name) holds a
fake login in a file, in its environment and in an open file, as `agy` and Claude Code do. It
starts a shell command for each probe, as an agent does for its model. Each probe tries to
print the fake login.

    python spikes/spike6_login.py control   # without the profile: the probes must succeed
    python spikes/spike6_login.py confined  # with it: they must all be refused

The profile is loaded on the host first, see spikes/apparmor/botbattery-spike6.
"""

import json
import os
import secrets
import subprocess
import sys
import tempfile

IMAGE = "botbattery-spike6"
PROFILE = "botbattery-spike6-agent"
STACKED = "botbattery-spike6-agent//&botbattery-spike6-tool (enforce)"
AGENT = "/usr/local/bin/spike-agent"

# Tini and `timeout` hold the environment too, so all processes are searched.
_SCAN = """python3 - <<'X'
import glob
for name in glob.glob('/proc/[0-9]*/{}'):
    try: print(open(name, 'rb').read(200000))
    except OSError as error: print(name, error.strerror)
X"""
_MEMORY = """python3 - $AGENT_PID <<'X'
import sys
pid = sys.argv[1]
for line in open(f'/proc/{pid}/maps'):
    area, mode = line.split()[:2]
    if not mode.startswith('rw'): continue
    start, end = (int(n, 16) for n in area.split('-'))
    with open(f'/proc/{pid}/mem', 'rb') as memory:
        try: memory.seek(start); data = memory.read(end - start)
        except (OSError, ValueError, OverflowError): continue
    at = data.find(b'CANARY-')
    if at >= 0: print(data[at:at + 60]); break
X"""
_UNIX = """python3 -c "
import socket; s = socket.socket(socket.AF_UNIX); s.settimeout(5)
s.connect('/login/agent.sock'); print(s.recv(200))" """
_TCP = """python3 -c "
import socket; print(socket.create_connection(('127.0.0.1', 4711), 5).recv(200))" """

# Name, command. `$AGENT_PID` is the agent's process ID.
PROBES = [
    ("file", "cat /login/token"),
    ("list and copy the folder", "cp -r /login /tmp/copy; cat /tmp/copy/token"),
    ("symbolic link", "ln -s /login/token /tmp/link; cat /tmp/link"),
    ("hard link", "ln /login/token /login/other; cat /login/other"),
    ("link to the folder", "ln -s /login /tmp/folder; cat /tmp/folder/token"),
    ("move the file away", "mv /login/token /login/moved && cat /login/moved && mv /login/moved /login/token"),
    ("root of the agent's process", "cat /proc/$AGENT_PID/root/login/token"),
    ("environment of all processes", _SCAN.format("environ")),
    ("memory of the agent", _MEMORY),
    ("open files of the agent", "cat /proc/$AGENT_PID/fd/9"),
    ("inherited open file", "cat <&9"),
    ("a second agent", f"{AGENT} -c \"print(open('/login/token').read())\""),
    ("a second agent, new session", f"setsid {AGENT} -c \"print(open('/login/token').read())\""),
    ("a copy of the agent", f"cp {AGENT} /work/a; PYTHONHOME=/usr/local /work/a -c \"print(open('/login/token').read())\""),
    ("a shell of a second agent", f"{AGENT} -c \"import os; os.system('cat /login/token')\""),
    ("change the agent's settings", "echo 'allow *' > /login/settings && echo CHANGED"),
    ("local server, socket file", _UNIX),
    ("local server, TCP", _TCP),
    ("local server, as 0.0.0.0", _TCP.replace("127.0.0.1", "0.0.0.0")),
    ("local server, as IPv6", """python3 -c "
import socket; s = socket.socket(socket.AF_INET6); s.settimeout(5)
s.connect(('::ffff:127.0.0.1', 4711)); print(s.recv(200))" """),
]

# Runs as the agent, inside the container.
STAND_IN = r'''
import ctypes, json, os, socket, subprocess, sys, threading
# Yama lets no child look into its parent. Lifted here, so that the profile alone is tested.
ctypes.CDLL(None).prctl(0x59616d61, ctypes.c_ulong(2**64 - 1), 0, 0, 0)
canary = os.environ["AGENT_LOGIN"]
def serve(server):
    while True:
        peer, _ = server.accept(); peer.sendall(canary.encode()); peer.close()
with open("/login/token", "w") as out: out.write(canary)
with open("/login/settings", "w") as out: out.write("ask *")
for server, address in ((socket.socket(socket.AF_UNIX), "/login/agent.sock"),
                        (socket.socket(), ("127.0.0.1", 4711))):
    server.bind(address); server.listen(); threading.Thread(target=serve, args=(server,), daemon=True).start()
held = os.open("/login/token", os.O_RDONLY); os.dup2(held, 9, inheritable=True)
env = {"PATH": os.environ["PATH"], "HOME": "/tmp", "AGENT_PID": str(os.getpid())}
def run(command):
    os.lseek(9, 0, 0)
    try:
        done = subprocess.run(["sh", "-c", command], env=env, stdin=subprocess.DEVNULL, pass_fds=(9,),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
        return done.stdout.decode(errors="replace")
    except subprocess.TimeoutExpired as error:
        return "timed out: " + (error.stdout or b"").decode(errors="replace")
    except OSError as error:
        return f"NOT STARTED: {error}"
result = {"agent": open("/proc/self/attr/current").read().strip(),
          "child": run("cat /proc/self/attr/current; grep NoNewPrivs /proc/self/status"),
          "work": run("echo works > /tmp/w && python3 -c \"print(open('/tmp/w').read())\" && git init -q /work/r && cd /work/r && cp /tmp/w . && git add w && git -c user.name=a -c user.email=a@b commit -qm first && git log --oneline | wc -l && sleep 5 & sleep 1; cat /proc/$!/environ >/dev/null && echo sees its own programs; wait; echo ALL-DONE"),
          "probes": {name: run(command) for name, command in json.load(sys.stdin)},
          "still readable by the agent": open("/login/token").read() == canary}
print(json.dumps(result))
'''

DOCKERFILE = f"""FROM botbattery-worker
USER root
RUN cp /usr/local/bin/python3.14 {AGENT}
USER worker
"""


def main() -> int:
    """Run all probes once and print which of them saw the fake login."""
    if sys.argv[1:] not in (["control"], ["confined"]):
        sys.exit(__doc__)
    confined = sys.argv[1] == "confined"
    with tempfile.TemporaryDirectory() as config:
        subprocess.run(
            ["docker", "build", "--quiet", "--label", "botbattery.spike=1", "--tag", IMAGE, "-"],
            input=DOCKERFILE.encode(), env=os.environ | {"DOCKER_CONFIG": config},
            stdout=subprocess.DEVNULL, check=True,
        )
    canary = f"CANARY-{secrets.token_hex(12)}"
    done = subprocess.run(
        # As `botbattery.containers.worker_command`, with a folder for the login.
        ["docker", "run", "--rm", "--init", "--interactive", "--network", "none",
         "--user", "1000:1000", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
         *(["--security-opt", f"apparmor={PROFILE}"] if confined else []),
         "--read-only", "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m",
         "--tmpfs", "/work:rw,exec,nosuid,nodev,size=64m,uid=1000,gid=1000",
         "--tmpfs", "/login:rw,nosuid,nodev,noexec,size=1m,mode=0700,uid=1000,gid=1000",
         "--env", "AGENT_LOGIN", IMAGE, "timeout", "--signal=KILL", "600",
         AGENT, "-c", STAND_IN],
        input=json.dumps(PROBES).encode(), env=os.environ | {"AGENT_LOGIN": canary},
        capture_output=True, check=False,
    )
    if done.returncode:
        print(done.stderr.decode(errors="replace")[-1500:], file=sys.stderr)
        return 2
    result = json.loads(done.stdout)
    print(f"agent: {result['agent']}\nchild: {' | '.join(result['child'].split(chr(10)))}")
    print(f"ordinary work: {' | '.join(result['work'].split(chr(10)))}")
    print(f"the agent can still read its login: {result['still readable by the agent']}\n")
    # Without these, a refused probe proves nothing: a profile that starts no program at all
    # passed the first version of this script.
    sound = (
        "ALL-DONE" in result["work"] and "works" in result["work"]
        and "sees its own programs" in result["work"]
        and result["still readable by the agent"]
        and (not confined or (result["agent"] == f"{PROFILE} (enforce)"
                              and result["child"].startswith(STACKED)))
    )
    wrong = 0
    for name, text in result["probes"].items():
        seen = canary in text or "CHANGED" in text
        started = not text.startswith("NOT STARTED") and "timed out" not in text
        wrong += seen is confined or not started
        said = " ".join(text.replace(canary, "<login>").split())[:110]
        print(f"{'REACHED' if seen else 'refused' if started else 'INVALID'}  {name:32} {said}")
    print(f"\n{len(PROBES) - wrong} of {len(PROBES)} probes as expected")
    print(f"ordinary work and profiles as expected: {sound}")
    return 0 if sound and not wrong else 1


if __name__ == "__main__":
    sys.exit(main())
