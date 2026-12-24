#!/usr/bin/env bash
# Start an unattended Claude Code session with a clean environment and pushing disabled.
set -euo pipefail

usage="Usage: scripts/unattended-run.sh [--dry-run] [--resume] [PROMPT_FILE]"

fail() {
    echo "unattended-run: $*" >&2
    exit 1
}

dry_run=false
resume=false
prompt_file=""
for arg in "$@"; do
    case "$arg" in
        --dry-run) dry_run=true ;;
        --resume) resume=true ;;
        -*) fail "unknown option $arg. $usage" ;;
        *)
            [[ -z "$prompt_file" ]] || fail "more than one PROMPT_FILE. $usage"
            prompt_file="$arg"
            ;;
    esac
done

# A relative PROMPT_FILE is relative to the caller's directory.
if [[ -n "$prompt_file" && "$prompt_file" != /* ]]; then
    prompt_file="$PWD/$prompt_file"
fi

cd "$(dirname "${BASH_SOURCE[0]}")/.."
cd "$(git rev-parse --show-toplevel)"

branch="$(git branch --show-current)"
if [[ "$branch" == main || "$branch" == master ]]; then
    fail "refusing to run on $branch; create a working branch first."
fi
[[ -x .venv/bin/python ]] || fail ".venv/bin/python is missing; create the virtual environment first."
command -v claude >/dev/null || fail "claude is not on PATH."

session_file=".botbattery/run-session"
uuid_pattern='^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$'
if [[ "$resume" == true ]]; then
    [[ -f "$session_file" ]] || fail "no session to resume: $session_file is missing."
    session="$(<"$session_file")"
    [[ "$session" =~ $uuid_pattern ]] || fail "no session to resume: $session_file does not hold a UUID."
    session_args=(--resume "$session")
else
    [[ -n "$prompt_file" ]] || fail "PROMPT_FILE is required without --resume. $usage"
    session="$(</proc/sys/kernel/random/uuid)"
    session_args=(--session-id "$session")
fi

prompt_args=()
if [[ -n "$prompt_file" ]]; then
    [[ -f "$prompt_file" ]] || fail "prompt file not found: $prompt_file"
    prompt="$(<"$prompt_file")"
    [[ -n "$prompt" ]] || fail "prompt file is empty: $prompt_file"
    prompt_args=(-- "$prompt")  # -- keeps a leading dash from being read as an option
fi

variables=()
for name in HOME USER LOGNAME SHELL PATH TERM COLORTERM LANG LC_ALL TMPDIR TMUX CLAUDE_CONFIG_DIR; do
    if [[ -n "${!name+set}" ]]; then
        variables+=("$name=${!name}")
    fi
done
variables+=(
    DISABLE_AUTOUPDATER=1
    CLAUDE_CODE_GOAL_CHECKIN_MINUTES=240
    CLAUDE_CODE_DISABLE_BG_SHELL_PRESSURE_REAP=1
    GIT_TERMINAL_PROMPT=0
)

# Git settings passed through the environment, so that no git config file is edited.
disabled="disabled://unattended-run"
count=0
git_setting() {
    variables+=("GIT_CONFIG_KEY_$count=$1" "GIT_CONFIG_VALUE_$count=$2")
    count=$((count + 1))
}
remotes="$(git remote)"
while IFS= read -r remote; do
    [[ -n "$remote" ]] || continue
    git_setting "remote.$remote.pushurl" ""  # clears the configured push URLs
    git_setting "remote.$remote.pushurl" "$disabled"
done <<<"$remotes"
for prefix in https:// http:// ssh:// git@ git://; do
    git_setting "url.$disabled/.pushInsteadOf" "$prefix"
done
variables+=("GIT_CONFIG_COUNT=$count")

command=(claude --model claude-opus-5-6 --effort high --permission-mode auto
    --setting-sources project --settings .claude/unattended.json --strict-mcp-config)

if [[ "$dry_run" == true ]]; then
    for variable in "${variables[@]}"; do
        echo "${variable%%=*}"
    done
    shown=("${session_args[@]}")
    [[ "$resume" == true ]] || shown=(--session-id "<new>")
    [[ -z "$prompt_file" ]] || shown+=(-- "<prompt: ${#prompt} characters>")
    echo "${command[*]} ${shown[*]}"
    exit 0
fi

if [[ "$resume" == false ]]; then
    mkdir -p "${session_file%/*}"
    echo "$session" >"$session_file"
fi

exec env -i "${variables[@]}" "${command[@]}" "${session_args[@]}" "${prompt_args[@]}"
