# Worker isolation options

Date: 2026-12-24

## What this changes for us

- The orchestrator container holds the host Docker socket. A worker that can reach it can mount the host filesystem. The socket must never reach a worker.
- A git worktree is not a boundary. Workers share the main `.git` (config, hooks, refs, objects).
- Claude Code's Bash sandbox cannot start here (user namespaces are blocked), and Anthropic says it is not a security boundary.
- A worker should not inherit `GITHUB_TOKEN`, the other secrets, or the `docker` group.
- Option A (sibling container per worker, no socket inside) is the strongest boundary we can reach without host changes.
- Option C (clean environment, full clone, separate Unix user) is a cheap fallback with no OS boundary.
- Option B needs host AppArmor or sysctl changes and a weaker nested mode. Do not pursue it first.

## 1. Local facts (read-only)

### Socket and user

- `ls -l /var/run/docker-host.sock` → `srw-rw---- 1 root docker`. `/var/run/docker.sock` is a symlink to it.
- `getent group docker` → `docker:x:984:vscode`. So `vscode` has root-equivalent control of the host daemon.

**Our container (`docker inspect`, selected fields only)**

- `privileged=false capadd=[] capdrop=[] secopt=[label=disable] user=root`. We run as `vscode`.
- Mounts include `bind /var/run/docker.sock -> /var/run/docker-host.sock rw=true`, and `bind /workspaces/botbattery -> /workspace rw=true`. `/workspaces` is the named volume `botbattery`. The host path of our repo under that volume is not verified.
- Our `/proc/self/status`: `CapEff: 0`, `NoNewPrivs: 0`, `Seccomp: 2` (filter mode).

### Why namespaces fail

- `sysctl kernel.apparmor_restrict_unprivileged_userns` → `1`. Anthropic's troubleshooting page lists the symptom `unshare: unshare failed: Operation not permitted` and points to this sysctl: <https://code.claude.com/docs/en/sandbox-troubleshooting>.
- `kernel.unprivileged_userns_clone` → `1`; `user.max_user_namespaces` → `122576`. Not the blockers. The default seccomp filter may also block `unshare`; not isolated.

### Devcontainer configuration

- `.devcontainer/devcontainer.json` includes the feature `ghcr.io/devcontainers/features/docker-outside-of-docker:1`. It is the most likely source of the socket mount and the `docker` group. Inferred, not fetched.
- `.devcontainer/` says nothing about user namespaces. That is set by the host kernel and AppArmor.

## 2. Option A: sibling container per worker

Source: <https://docs.docker.com/engine/security/#docker-daemon-attack-surface> says "only trusted users should be allowed to control your Docker daemon." Only the orchestrator should hold the socket.

- **Mounts.** The host daemon resolves bind paths, so each mount needs a host path, not a path inside our container. Mount only the worker's clone and a per-run credential. Never mount the main `.git`, the socket, `~/.ssh`, or other secrets.
- **Claude login.** Either (a) a copy of `~/.claude/.credentials.json` (mode 0600 on Linux) in a fresh dir set by `CLAUDE_CONFIG_DIR`, or (b) `CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token`, passed by environment to that one container. Source: <https://code.claude.com/docs/en/authentication>. Option (b) avoids a file mount but the token is still a secret.
- **Network.** Docker has no domain allowlist. Claude needs `api.anthropic.com`, `claude.ai`, `platform.claude.com` and a few others: <https://code.claude.com/docs/en/network-config>. A proxy with an allowlist is the other route. Not verified here.
- **stdin/stdout.** `docker run -i` keeps stdin open. Without `-t` there is no TTY. ACP was not researched because its definition is not in this repo.
- **Ownership.** Use `--user <uid>:<gid>` matching the host owner of the directory (not checked).

## 3. Option B: Claude Code's Bash sandbox

Source: <https://code.claude.com/docs/en/sandboxing> and <https://code.claude.com/docs/en/sandbox-setup>.

- On Linux it uses bubblewrap and socat, with a proxy-based network allowlist.
- For an unprivileged container, the documented setting is `sandbox.enableWeakerNestedSandbox`, which "exposes process information that the sandbox would otherwise hide." For the `unshare` error, `sandbox.allowNestedUserNamespaces` "can let code escape the sandbox." Source: <https://code.claude.com/docs/en/sandbox-troubleshooting>.
- **Not covered:**
  - Read, Edit, Write, WebFetch run inside the Claude Code process, outside the sandbox.
  - MCP servers, command hooks and plugin monitors run unconstrained.
  - Git commands Claude Code runs itself (for example for worktrees) run outside it: <https://code.claude.com/docs/en/sandbox-reference>.
    - Environment variables such as `GITHUB_TOKEN` are readable.
  - Anthropic: "Bash sandboxing isn't a security boundary."

## 4. Option C: no container

- **Environment allowlist.** Start the worker with `env -i` and pass only `PATH`, a fresh `HOME`, `LANG`, and the Claude login. Names to drop: `env | cut -d= -f1`. Not tested against Claude Code's real needs.
- **Clone instead of worktree.**
  - `git clone --shared` uses alternates. `man git-clone` (local) warns: "If you clone your repository using this option and then delete branches ... in the source repository, some objects may become unreferenced ... then the cloned repository will become corrupt."
  - `--reference` has the same risk. `--dissociate` copies objects and removes the link.
  - A full `git clone` has its own `.git`. Costs disk, but it is the only option with no shared state.
- **Separate Unix user.** Needs root to create. The worker must not be in group `docker` (984), or it reaches the socket.
- **Still open.** The worker can read `~/.claude` and other home-directory credentials, and the network is not limited.

## 5. Shared `.git` risks with a worktree

`man git-worktree` (local): "By default, the repository config file is shared across all worktrees." and "all refs starting with `refs/` are shared." githooks(5) (local): "By default the hooks directory is `$GIT_DIR/hooks`, but that can be changed via the `core.hooksPath` configuration variable."

A worker in a worktree can therefore:

- Change `.git/config` (`core.hooksPath`, `core.fsmonitor`, `core.sshCommand`, `core.pager`). These run the next time the main checkout runs git.
- Write `.git/hooks/*` if hooks are read from the shared directory. Today there are none beyond samples.
- Move refs under `refs/heads/` and `refs/tags/`, which the main checkout sees at once.
- Add unchecked objects to the shared object store.

Anthropic: "A sandboxed command can write to parts of your repository's `.git` folder. If it plants malicious files there, git may write files or run programs outside the sandbox the next time you, Claude Code, or CI runs git. ... In a linked worktree, block the main repository's `.git` folder." <https://code.claude.com/docs/en/sandbox-reference>

## 6. Anthropic's documentation

- Dev containers: <https://code.claude.com/docs/en/devcontainer>. "When executed with `--dangerously-skip-permissions`, dev containers do not prevent a malicious project from exfiltrating anything accessible inside the container, including the Claude Code credentials stored in `~/.claude`." Also: "Avoid mounting host secrets such as `~/.ssh`."
- Sandbox environments: <https://code.claude.com/docs/en/sandbox-environments>. "Anyone who can choose the commands Claude runs, for example through a malicious repository, can get around the sandboxed Bash tool."
- Headless: <https://code.claude.com/docs/en/headless>. Without `--bare`, `claude -p` runs hooks and MCP servers from the project, "even in a folder you've never trusted."

## Recommendation

For a solo developer, rank **A first, C second, B last.**

- **A.** Strongest boundary, uses only Docker features, needs no kernel change. Risk: the orchestrator holds the host socket, so a bug there is a host compromise. A wrong bind mount can expose the host. Keep the socket out of every worker.
- **C.** Quick. Risk: no OS boundary. Works only with a separate user outside `docker`, and that user can read whatever it can read.
- **B.** Blocked here, and Anthropic says it is not a boundary. Needs a host AppArmor or sysctl change or a weaker nested mode. Risk: silent fallback to unsandboxed commands.

## Orchestrator's note

`docker inspect` of our own container shows that `/workspaces` is the named volume `botbattery`. A sibling container can
therefore mount one workspace with `--mount type=volume,src=botbattery,dst=/work,volume-subpath=<cell>` and needs no host
path. We run as uid 1000. This is a proposal for spike 5 to test, not a tested result.

## Not verified

- Whether AppArmor or seccomp blocks user namespaces here.
- How ACP behaves over `docker run -i`. Spike 5 tests it.
- A working network allowlist for a sibling container.
- Whether `CLAUDE_CODE_OAUTH_TOKEN` alone is enough for a fresh container.
