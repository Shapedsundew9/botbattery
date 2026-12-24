# Phase 0 Decision Record: Research and Reframe

Choices the orchestrator made during M0, beyond the approved [plan](plan.md). All can be reversed. Design decisions are in
[architecture.md](architecture.md) §9.

| ID | Decision | Why | Undo |
| :--- | :--- | :--- | :--- |
| DEC-0.1 | `M<N>` maps to `Phase <N>` in file names | The shared prompts expect `phase<N>-plan.md` | Rename files |
| DEC-0.2 | The v0.3 draft moved to `docs/history/` with a "superseded" note | Agents read `docs/instructions/` and could follow it by mistake | Move it back |
| DEC-0.3 | The guard, usage report and command guard live in `src/tools/`, run as `python -m tools.<name>` | Repository rule for reusable code | Move files |
| DEC-0.4 | An unreadable quota is "unknown" and stops new work; six in a row wake the session | Reading it as "ok" could use up the plan | Option `--max-unknown` |
| DEC-0.5 | The unattended session is interactive, not `claude -p` | In `-p`, background commands stop after 2 hours at most, which would kill a quota sleep | Launcher |
| DEC-0.6 | Auto permission mode, with denial in place of prompts; not `bypassPermissions` | The dev container can control the host through its Docker socket | Launcher |
| DEC-0.7 | Pushing is blocked in three layers: a deny rule, a hook, and disabled push addresses in the session's environment | Each misses cases the others catch. `shared-dev` has its own push address, so every remote is covered | Remove the files |
| DEC-0.8 | The unattended session gets an allowlisted environment: no GitHub, PyPI, Docker Hub or model keys | It needs none of them | Launcher |
| DEC-0.9 | No MCP servers, plugins or user settings in the unattended session | A smaller and unchanging prompt prefix, and nothing personal is reachable | Launcher |
| DEC-0.10 | Haiku workers compact at 100,000 tokens | Two of the first four researchers went over, where the price is five times higher | `.claude/agents/` |
| DEC-0.11 | The Claude adapter is pinned to 0.119.2 | 0.120.0 has a GitHub release but is not on npm | `spikes/package.json` in M1 |
| DEC-0.12 | Worker containers use a separate `claude setup-token` token | **User decision**, 24 December 2026 | Delete the token file |
| DEC-0.13 | The same token also serves M1's spike workers that run outside a container | They need a clean settings directory, which hides the normal login. This goes slightly beyond DEC-0.12, so it needs the user's agreement | `phase1-plan.md` §1 |
| DEC-0.14 | The launcher gives each run its own session ID, and `--resume` reopens that one | `--continue` would open whichever session was used last | Launcher |

The names `Python-Base` and `protoproject`, and the template README, are left as they are. Renaming is a proposal for the user.
