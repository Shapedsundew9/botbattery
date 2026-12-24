#!/bin/bash

# This script runs after the container is created.
# The 'set -e' command ensures that the script will exit immediately if a command fails.
set -e

configure_git_identity() {
    local key="$1" value="$2"
    if [[ -n "$value" ]] && ! git config --global --get "$key" >/dev/null 2>&1; then
        git config --global "$key" "$value"
        echo "Set git $key from host environment."
    fi
}

if command -v git >/dev/null 2>&1; then
    configure_git_identity user.name "${GIT_USER_NAME:-}"
    configure_git_identity user.email "${GIT_USER_EMAIL:-}"
fi

# Named volumes are created root-owned; hand the CLI config dirs to the dev user.
for dir in "$HOME/.claude" "$HOME/.gemini" "$HOME/.config/antigravity"; do
    sudo mkdir -p "$dir"
    if [[ "$(stat -c %U "$dir")" != "$(id -un)" ]]; then
        sudo chown -R "$(id -un):$(id -gn)" "$dir"
    fi
done

if [[ -d .githooks ]]; then
    git config core.hooksPath .githooks
fi

# Activating the virtual environment
echo "Creating virtual environment..."
if [ ! -d ".venv" ]; then
    python3 -m venv .venv
else
    python3 -m venv --upgrade-deps .venv
    .venv/bin/pip install --upgrade pip
fi

if [[ -f requirements.txt ]]; then
    .venv/bin/python -m pip install -r requirements.txt
fi

if [[ -f pyproject.toml ]]; then
    .venv/bin/python -m pip install --editable .
fi

if [[ -x .shared/tools/scripts/configure-subtree.sh ]]; then
    .shared/tools/scripts/configure-subtree.sh
fi

if [[ -x .shared/devcontainer/post-create.sh ]]; then
    .shared/devcontainer/post-create.sh
fi