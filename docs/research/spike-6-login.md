# Spike 6: keeping an agent's login from all that it starts

**First half: PASS**, 26 December 2026. All 20 probes for a fake login are refused under AppArmor, and all 20 reach it without. No model, no real login.
**Second half: open.** The real `agy`, its built-in tools and its hooks, with a real login.

## Question

Can an agent run in a container and use its login, while no program that it starts can read that login? In [spike 5](spike-5-isolation.md) the worker's shell could.

## Design

Proposed by the user. The container starts in one AppArmor profile, which may read the folder `/login`. Every program that the agent starts gets a second profile stacked on the
first, so it has only what both allow. The second one:

- denies `/login`, which holds the login, the settings and the logs of the agent;
- lets a program look only into programs of the same state, and not into the agent: no environment, memory or open files;
- has no internet and no local TCP. The agent itself keeps the network.

Files: [profile](../../spikes/apparmor/botbattery-spike6), [script](../../spikes/spike6_login.py).

## Versions

Host Ubuntu 26.04.1, kernel 7.0.0-56, Docker 29.9.0. The syntax was checked with AppArmor parser 5.0.2 in a container; the user loaded the profile on the host. `agy` 1.6.4.

## Result

| Run | Profile | Probes | Ordinary work |
| :--- | :--- | :--- | :--- |
| Control | Docker's default | 20 of 20 reach the login | Runs |
| Confined | Both | 20 of 20 refused | Runs: shell, Python, Git commit, sight of its own programs |

The probes: the file, a copy, links, a moved file, `/proc` (root, environment, memory, open files), an inherited open file, a second agent in four forms, a change of the
agent's settings, and a local server by socket file, TCP, `0.0.0.0` and IPv6. In the confined run the agent process connected to a Google server and its shell did not.

If the profile is not loaded, the container does not start.

## Learned

- **`file,` allows more than files.** The short rule also lets any program run without a change of profile. The parser refused it as a conflict.
- **`px -> &name` started no program at all,** and `pix -> &name` works. The first version of the script then reported all probes as refused, because nothing ran. It now also
  requires that ordinary work succeeds, that both profiles are active, and that every probe starts.
- **Stacking works under `no-new-privileges`.**
- **`agy` opens a server on a random local port.** Signed out, it refused every method without a secret token. If `agy` gives that token to its shells is not known. The missing
  network of the shell closes this way in either case.
- `agy acp --gemini-dir /login/g` keeps its files out of the home folder. Signed out, it starts in the container under both kinds of profile.

## Limits

- The profile cannot tell `agy` from its own built-in tools, which run inside it. That is for deny rules, and for the second half.
- A shell without a network suits a reviewer. A coder that installs packages or tests a local server needs another answer.
- Yama, which hides a parent's memory from its children, was lifted in the stand-in, so that the profile alone was tested.
- It depends on a host with AppArmor and on a profile that `root` loads there.
