# Antigravity CLI (`agy`): a first look for phase 5

Date: 26 December 2026. Version: `agy` 1.6.4, signed in with the user's Google account (AI Pro). This prepares the spike of phase 5 and does not replace it.
Tried: help texts, `usage`, `models`, one ACP handshake, and one small turn on Gemini Hydrogen (Low), 26,180 tokens. All on the host side, in an empty folder, with an
environment of `HOME`, `PATH` and `LANG` only. The credential was not read, copied or put in a container.

**Verdict:** the vendor's terms and the protocol allow an adapter. Two things differ from Claude and shape it: how `submit` connects, and how the credential is protected.

## Findings

| Question | Finding | Source |
| :--- | :--- | :--- |
| Do the terms allow it? | Yes, for the unmodified program through its supported interfaces, ACP and headless use from another harness included | [Terms](https://antigravity.google/terms) §6 |
| What do they forbid? | Using its OAuth token directly in other software, bypassing the runtime, and using it as a raw model proxy | The same |
| ACP | `agy acp`, protocol version 1, over stdio. Model, effort and mode are set by the client | Tried |
| `submit` | The handshake offers MCP over HTTP, and the [documentation](https://antigravity.google/docs/cli/acp.md) stdio as well. The `acp` transport that `submit` uses today (D-9) is not offered | Tried, documentation |
| Tokens | Each model call and each turn report input, output, cache reads, cache writes and thinking. No cost in USD | Tried |
| Quota | `agy usage --json` gives, for each group of models, a five-hour and a weekly window with the fraction left and the reset time | Tried |
| Permissions | Rules `allow`, `ask` and `deny` in `~/.gemini/antigravity-cli/settings.json`; deny comes before ask, ask before allow | [Documentation](https://antigravity.google/docs/cli/permissions.md) |
| Signing in | A cached Google login, an API key, or Google Cloud credentials. No token with fewer rights or a shorter life is documented | [Documentation](https://antigravity.google/docs/cli/acp.md) |

**A saved rule skips the harness.** The turn was meant to have its command refused. `agy` ran `touch probe.txt` without asking, in mode `default`, because the user's own settings
allow `command(*)`. It made one empty file in the scratch folder. So a worker must have settings of its own, as with Claude (INV-6).

## Protecting the credential

The user requires it (26 December 2026). The risk accepted for Claude's token (Q-5) does not extend to Google's: this one is the user's own login and not a separate worker token.

| Way | Judgement |
| :--- | :--- |
| Mount or copy the login into the worker's container | **Ruled out.** The worker's shell could read it (spike 5) |
| A proxy that adds the token to the requests | **Not used.** The terms forbid the token outside the official program, and do not say that a proxy is fine |
| AppArmor: `agy` may read the login, all that it starts may not; its built-in file reading is denied | **First choice, proposed by the user, to be tested.** The shell of `agy` stays as it is, and the same way could protect Claude's token. Needs a profile on the host |
| `agy` with the login in one container, the work in another | **Fallback.** The built-in command and file tools of `agy` are denied. It gets tools from the harness over MCP, and they act in a second container without a credential |
| An API key with a spending limit | Last resort. It can be revoked, but the worker could still read it, and whether it uses the subscription is not documented |

## For the spike

1. With every built-in tool denied, can the model reach the login in any way: files, hooks, plugins, subagents, its browser? A planted fake login must stay unread.
2. Does `submit` over HTTP or stdio work? In the fallback: do harness tools work well enough for a review?
3. Do `.agents/hooks.json` or other files in the repository loosen the permissions? The documentation says that a hook can approve a call by itself.
4. Can `agy` run with a folder of its own for settings, and still refresh its login without a copy that goes stale?
5. Do the token counts agree with the quota that is used?

Start with Gemini as the reviewer: it only reads, and that is its role in the gate of phase 5.
