#!/bin/bash
# gen-hooks: register
#   event: SessionEnd
#   timeout: 5
#   order: 10
#   async: true
#   description: Scan the finished transcript for leaked credentials
# Output is informational only (not shown to Claude).

set -u

# shellcheck source=/dev/null
. "${HOOK_INPUT_LIB:-${BASH_SOURCE[0]%/*}/lib/hook-input.sh}"
hook_read_input

# The Bash guard cannot cover a `grep` that happens to print a line carrying a key, because that
# command names no secret path. No hook rewrites a tool result either, so the transcript is
# scanned and the answer is a rotation, not a redaction.
#
# Detached because extracting and scanning a long transcript outlasts this hook's 5s timeout. The
# daily claude-transcript-scan.timer covers every session this never completed for.
leak_scan() {
  SCANNER="$HOME/.local/bin/claude-transcript-scan"
  [ -x "$SCANNER" ] || return 0
  hook_common_fields
  [ -n "$HOOK_TRANSCRIPT" ] && [ -f "$HOOK_TRANSCRIPT" ] || return 0
  # Not /dev/null. Findings survive in the scanner's pending marker, but the could-not-evaluate
  # path (exit 3: no gitleaks, no jq) announces itself only on stderr, and discarding that makes a
  # detector that never ran look like one that ran clean. Truncated, not appended, so an
  # unattended file cannot grow without bound.
  RUNLOG="$HOME/.claude/logs/transcript-scan-last.log"
  mkdir -p "${RUNLOG%/*}"
  nohup "$SCANNER" --session "$HOOK_TRANSCRIPT" >"$RUNLOG" 2>&1 &
  disown 2>/dev/null || true
}

leak_scan

exit 0
