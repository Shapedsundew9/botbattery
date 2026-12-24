# ACP and the Claude adapter: source facts

Date: 2026-12-24

Versions (as of this date):

- Adapter: `@agentclientprotocol/claude-agent-acp` **0.120.0** (GitHub release 2026-12-24 11:52 UTC). npm `latest` tag still shows **0.119.2** (2026-12-22); npm `preview` is 0.119.3-preview.15. Source: <https://github.com/agentclientprotocol/claude-agent-acp/blob/main/package.json> (from docs, npm registry JSON, and GitHub releases).
- The old package `@zed-industries/claude-agent-acp` is **0.23.1** (npm, 2026-03-26). It is stale. Do not use it.
- Python SDK: `agent-client-protocol` **1.1.0** (PyPI and GitHub, 2026-11-26). Pre-release 1.2.0rc1 (2026-11-30). Requires Python `>=3.10,<3.16`. Source: <https://pypi.org/pypi/agent-client-protocol/json> (from docs).
- ACP spec repo: release v1.26.1 (2026-12-22), with schema v1 and a v2 beta (`schema-v2.0.0-beta.9`). Source: <https://github.com/agentclientprotocol/agent-client-protocol> (from source).
- Adapter needs Node.js >=22 and Claude Code >= 2.1.327 when you point it at your own CLI (`package.json` `minimumClaudeCodeVersion`).

## What this changes for us

- Use the scoped package `@agentclientprotocol/claude-agent-acp`, not the `zed-industries` one. Pin the exact version.
- Protocol: the Python SDK 1.1.0 and the adapter's default both speak **v1**. Adapter v2 only starts when a client asks for it in `initialize` (`src/v1/acp-agent.ts:1977`, `src/v2/agent.ts:538`).
- The adapter always loads `user`, `project` and `local` settings (`src/v1/acp-agent.ts:11164`). Our spike must confirm whether CLAUDE.md, hooks and plugins can be turned off. I found no ACP parameter that does this.
- Permission prompts are not guaranteed for every tool. Settings allow rules and the `bypassPermissions` mode skip the client. We must set the mode and check settings in the spike.
- OpenHands auto-approves every permission request by picking the first option (`openhands-sdk/openhands/sdk/agent/acp_agent.py:1904-1920`). Do not copy that. We need a real decision.
- Usage: the adapter sends a `usage` object on the prompt response with per-turn counts (`src/v1/acp-agent.ts:12077-12090`). Stable schema v1 does not define this field, so treat it as an adapter extension.
- Our `--hide-claude-auth` flag can stop subscription use, so check it before we rely on a claude.ai login.

## 1. Versions, requirements, protocol match

- Adapter `package.json` (v0.120.0) depends on `@agentclientprotocol/sdk` 2.16.0 and `@anthropic-ai/claude-agent-sdk` 0.3.355. It runs on Node >=22. Source: <https://github.com/agentclientprotocol/claude-agent-acp/blob/main/package.json> (from source).
- The Python SDK's `src/acp/meta.py` sets `PROTOCOL_VERSION = 1`; `src/acp/experimental/v2/meta.py` sets 2 (from source, `main`). The `main` `pyproject.toml` says 0.12.1, which does not match PyPI 1.1.0. The tag or branch we read may be out of date. Check the 1.1.0 tag before pinning.
- The adapter's README says a client asking for v2 gets v2, and `CLAUDE_AGENT_ACP_PROTOCOL` pins one version (from docs).
- Match: both default to v1. Not yet tested against each other.

## 2. Authentication and which Claude Code runs

- The adapter advertises login methods (`src/auth-methods.ts`, about lines 50-77): `claude-login` (runs `claude /login`), `claude-ai-login` (`claude --cli auth login --claudeai`) and `console-login` (`--console`). These are terminal auth methods. The client has to run them (from source).
- Credential sources it reports (`src/auth-status.ts:159-160, 206`): `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, and `CLAUDE_CODE_OAUTH_TOKEN` (and its file-descriptor form). From source.
- Not verified: whether an existing `~/.claude` subscription login is used when no env var is set. The `claude` CLI should do this. The spike must test it. Also not verified: the precedence when several sources are set.
- `--hide-claude-auth` (`src/hide-claude-auth.ts:1-12, 40`): with this flag, the adapter refuses sessions and turns billed to a Free, Pro, Max or Team claude.ai plan. It hides that login method and recreates the query if the account changes. From source.
- Which CLI runs (`src/claude-cli.ts:24-28, 161`): `CLAUDE_CODE_EXECUTABLE` if set; else the CLI shipped next to the adapter binary; else the SDK's platform package. An old CLI named by `CLAUDE_CODE_EXECUTABLE` fails the session at startup. From source and README.

## 3. session/new

- Standard fields (ACP schema v1, `NewSessionRequest`): `_meta`, `additionalDirectories`, `configOptions`, `cwd`, `mcpServers`, `systemPrompt`. From source: <https://github.com/agentclientprotocol/agent-client-protocol/blob/v1.26.1/schema/v1/schema.json>
- MCP servers: standard `mcpServers`. The adapter accepts client MCP servers, including `"type": "acp"` (MCP over ACP) (README). Not verified: the stdio and http shapes.
- Model, effort and permission mode are not in `NewSessionRequest`. They go through `configOptions` (`src/session-config-options.ts`, `session-model.ts`, `session-effort.ts`, `session-mode.ts`). Not verified in detail.
- `_meta.claudeCode.options` (`src/new-session-meta.ts`): passes SDK options through. It ignores `cwd`, `permissionMode`, `canUseTool` and `executable`. It merges `hooks`, `mcpServers` and `disallowedTools`. From source.
- `systemPrompt`: standard field, with `mode` and text content (`src/client-system-prompt.ts`). CLAUDE.md still loads (line 9 of that file).
- Hard-coded: `settingSources: ["user","project","local"]` (`src/v1/acp-agent.ts:11164`). `AskUserQuestion` is always disallowed unless elicitation is supported (line 11046).
- Not verified: switching off CLAUDE.md, user settings, hooks and plugins. Plugins can be managed by the `/plugin` command in chat (README). Test it.

## 4. Permissions

- The adapter calls `client.requestPermission` from its `canUseTool` callback (`src/v1/acp-agent.ts:9629`). Before it asks, it emits the tool call (`ensureToolCallEmitted`). From source.
- Modes (`src/permissions/modes.ts:11-26`): `default` (alias `manual`), `acceptEdits`, `plan`, `auto`, `bypassPermissions`. `bypassPermissions` falls back to `default` unless the session allows it (line 54). From source.
- Not verified: which tools run without asking in `default` mode (read-only tools, allow rules in user, project or local settings). The SDK decides. Because user and project settings always load, an allow rule there can bypass the client. The spike must prove this.
- A client can be bypassed in two ways: `bypassPermissions`, and allow rules in the settings files above.

## 5. Tokens

- Prompt response: the adapter builds `usage` from `session.accumulatedUsage` plus `totalTokens`, and `_meta.quota` (`src/v1/acp-agent.ts:12077-12090`). Fields: `inputTokens`, `outputTokens`, `cachedReadTokens`, `cachedWriteTokens`, `totalTokens`. From source.
- Per turn: the accumulator is reset on `end_turn` (`src/v1/acp-agent.ts:4140`). It sums each assistant message's usage (lines 6493-6496). From source.
- Stable schema v1: `PromptResponse` has only `stopReason` and `_meta`. `usage_update` has `used`, `size`, `cost` (context, not tokens). From source.
- Unstable schema (draft): `Usage` (adds `thoughtTokens`), `CumulativeUsage`, `UsageUpdate.cumulativeUsage`, `TokenUsage` with `model`. The unstable text says "UNSTABLE, may change". From source: `schema/v1/schema.unstable.json`.
- OpenHands reads `response.usage` (`acp_agent.py:1091-1103`). From source.

## 6. Second prompt, cancel, close, resume, child processes

- Second `session/prompt` after `end_turn`: Not verified. The spike must test it.
- `session/cancel` (`src/v1/acp-agent.ts:7955-7960`): cancels turns and waits for the interrupt. Cancelling a child session is allowed. From source.
- `session/close` (`src/v1/acp-agent.ts:8527-8530, 8518-8523`): idempotent. It tears down the session and forgets MCP servers. From source.
- `session/resume` (line 2359) and `session/load`: exist. `session/status` returns `open` or `saved`. From source.
- Process end: the adapter disposes and exits when the ACP connection closes, which covers stdin EOF (`src/index.ts`, `acp.closed.then(shutdown)`). It also exits on SIGTERM and SIGINT. It forwards signals to the Claude child process. From source.
- Not verified: that the Claude child process is always killed on EOF or on client death. The spike must check for orphans.

## 7. Open issues (from the adapter repo, first 30 open)

- #1856: autonomous-turn async task stays open when Claude Code goes `running` but never sends `result`. <https://github.com/agentclientprotocol/claude-agent-acp/issues/1856>
- #1870 (PR): end the autonomous turn task on `session/cancel`. <https://github.com/agentclientprotocol/claude-agent-acp/pull/1870>
- #1842: `session/load` after restart loses a `session/set_mode` downgrade. <https://github.com/agentclientprotocol/claude-agent-acp/issues/1842>
- #1868 (PR): persist session permission mode across restarts. <https://github.com/agentclientprotocol/claude-agent-acp/pull/1868>
- #1843: macOS binary is ad-hoc signed and not notarized. <https://github.com/agentclientprotocol/claude-agent-acp/issues/1843>
- #1869: AskUserQuestion "Other" field loses its question. <https://github.com/agentclientprotocol/claude-agent-acp/issues/1869>

## Orchestrator's note

Checked against the npm registry on 2026-12-24: 0.120.0 is not published there, so M1 pins **0.119.2**. Line numbers above are
from the 0.120.0 source and may differ slightly. PyPI confirms the Python SDK 1.1.0, which requires Pydantic 2.7 or later.

## Not verified

- Stdio and http shapes of `mcpServers` entries.
- Whether subscription login works with no env vars, and env precedence.
- Default-mode auto-allow list and settings-rule bypass.
- Switching off CLAUDE.md, hooks and plugins.
- Second prompt after `end_turn`; child-process cleanup on client death.
- Python SDK 1.1.0 tag contents (only `main` read).
