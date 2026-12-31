#!/usr/bin/env bash
# gen-hooks: register
#   event: SessionStart
#   timeout: 5
#   order: 20
#   description: Let the session's Python tools keep their compiled files
# The desktop app starts its sessions with PYTHONDONTWRITEBYTECODE=1, so Python compiled every
# module again on each run. The app's value wins over the `env` block of settings.json, so only
# the file Claude Code sources before each Bash command can clear it. A job that wants no
# bytecode, such as bin/gate, still exports the variable for itself.
set -u

[ -n "${CLAUDE_ENV_FILE:-}" ] || exit 0
echo 'unset PYTHONDONTWRITEBYTECODE' >>"$CLAUDE_ENV_FILE"
