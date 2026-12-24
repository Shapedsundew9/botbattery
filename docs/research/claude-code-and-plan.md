# Claude Code features and plan rules for unattended work

Date: 2026-12-24, Claude Code 2.1.358. From Anthropic's documentation unless marked. Links are at the end.

## What this changes for us

- **Run interactively, not with `claude -p`.** Background commands have no time limit in a local interactive session. In
  `-p` they stop after 10 minutes by default and 2 hours at most, which would kill a quota sleep.
- **Use auto mode with `permissions.denyInsteadOfPrompting`.** Auto mode pauses to ask after 3 blocked actions in a row or
  20 in total, and nobody would answer. With the setting, calls are denied instead.
- **Auto mode allows an ordinary `git push`.** It must be blocked separately. A deny rule misses `git -C . push`,
  `/usr/bin/git push`, `sh -c 'git push'` and scripts, so we also need a hook and a disabled push address.
- **Set `CLAUDE_CODE_GOAL_CHECKIN_MINUTES`.** `/goal` checks in after 30 minutes of waiting by default, and each wait doubles
  up to four times the first. A long quota pause would wake Opus for nothing.
- **Set `CLAUDE_CODE_DISABLE_BG_SHELL_PRESSURE_REAP=1`.** Otherwise a background command idle for 30 minutes can be killed
  when memory is short, which is exactly what our sleeping guard looks like.
- **Pin workers in `.claude/agents/`.** Frontmatter takes a full model ID, tools, effort, `maxTurns`, `omitClaudeMd` and
  `experimental.cacheTtl`. New files load within seconds, with no restart.
- **Haiku can be held under 100,000 tokens** with `autoCompactWindow: 100000`, the lowest value allowed.
- **Background tasks do not survive a restart.** After a crash, `claude --continue` restores the conversation and goal, but the
  sleeping guard must be started again.

## Plan rules

- `claude -p`, the Agent SDK and third-party apps still draw on subscription limits: "nothing has changed".
- Max, Ultra and Team plans get monthly API credits for the SDK and `-p`, only with an API key. Pro is not named.
- Opus on Pro: the model page gives Opus 5.6 as the Pro default, while the errors page still lists "not available with the
  Claude Pro plan". Observed here: Opus 5.6 runs on this plan.
- Not documented: ACP clients by name, and the size of the five-hour and weekly limits.

## Permission modes when nobody is there

| Mode | A call that needs approval | Fit for us |
| :--- | :--- | :--- |
| default | Prompts, and waits for ever | No |
| acceptEdits | Edits pass, other commands prompt | No |
| dontAsk | Denied unless allowed in advance | Safe, but every command must be listed first |
| auto | A classifier decides; blocked calls give a reason | Yes, with `denyInsteadOfPrompting` |
| bypassPermissions | Runs, except for deny rules | No: this container can reach the host's Docker |

## Hooks

- A `PreToolUse` hook receives JSON on stdin with `tool_name`, `tool_input` and `cwd`. Exit code 2 with a reason on stderr
  blocks the call. It fires for subagents too.
- A hook that crashes or times out does **not** block unless `"onFailure": "block"` is set.

## Prompt cache

- Main session on a subscription: 1 hour, dropping to 5 minutes once usage credits are being spent.
- Subagents: 5 minutes unless `experimental: {cacheTtl: 1h}` or a setting says otherwise.

## When the five-hour limit is really reached

- An interactive session waits and continues after the reset, at most three times in a row. The guard should make this rare.

## Not verified

- That a finished background command wakes an idle session with no `/goal` set. The rehearsal tests it.
- That deny rules hold in auto mode and in subagents. The rehearsal tests it.
- What `-p` does when it reaches a usage limit.

## Sources

[Plan rules](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan) ·
[Goal](https://code.claude.com/docs/en/goal) ·
[Permission modes](https://code.claude.com/docs/en/permission-modes) ·
[Permissions](https://code.claude.com/docs/en/permissions) ·
[Hooks](https://code.claude.com/docs/en/hooks) ·
[Subagents](https://code.claude.com/docs/en/sub-agents) ·
[Prompt caching](https://code.claude.com/docs/en/prompt-caching) ·
[Tools](https://code.claude.com/docs/en/tools-reference) ·
[Headless](https://code.claude.com/docs/en/headless) ·
[Sessions](https://code.claude.com/docs/en/sessions)
