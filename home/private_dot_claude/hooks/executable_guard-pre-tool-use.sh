#!/usr/bin/env bash
# gen-hooks: register
#   event: PreToolUse
#   matcher: Bash
#   timeout: 10
#   order: 20
#   description: Deny or rewrite a Bash command through claude-guard's rules
# gen-hooks: register
#   event: PreToolUse
#   matcher: Edit|Write|NotebookEdit
#   timeout: 10
#   order: 21
#   description: Deny a file-tool write to a path claude-guard protects
# The second registration hands an Edit, Write or NotebookEdit call to the same judge, which
# reads the call's path against claude_guard.protected_paths, the list the Bash rule reads.
# The failure contract below holds for it unchanged: a judge that cannot run asks.
# DECIDED: claude-guard slice 4 cutover (docs/specs/2026-09-06-claude-guard-design.md,
# Rollout row 4). This is the sole decision for Bash PreToolUse -- deny.py
# ports, rule for rule, the block-dangerous-bash.sh that was registered beside it
# until the cutover and deleted in slice 6 (the DECIDED comment in the env block
# of settings.base.json has the exit-gate numbers). Contract when it cannot run: the shim
# prints `ask` itself -- the same posture the bash took on a missing jq -- never
# silence, because this is the deny side. Registered at the same 10 s timeout the
# bash carried.
# guard-pre-tool-use.sh — PreToolUse/Bash shim for the claude-guard package.
#
# The one Python process before a Bash call. Besides the deny rules it runs the chezmoi
# apply guard (claude_guard.apply_guard, formerly chezmoi-apply-guard.sh) and the tq rewrite
# (claude_guard.tq_wrap, formerly tq-wrap-tests.py), each under its own failure contract
# inside claude_guard.hook. Before the fold a Bash call started up to three interpreters
# here, plus a `uv python find` for each of two of them.
#
# Failure contract (spec docs/specs/2026-09-06-claude-guard-design.md, "Failure contracts",
# claude-guard deny path): cannot run → this shim emits `ask` ITSELF, without Python. That was
# the posture block-dangerous-bash.sh took on a missing jq, and the rule it encodes survives
# the bash: a deny list that cannot be evaluated must not fail open, and denying every Bash
# call would be indistinguishable from a hang. So a missing uv, a missing managed 3.15, a
# missing package, or a Python process that exits non-zero all print the ask line below and
# exit 0. hook.py owns the other half: an exception INSIDE Python prints the same ask from
# there.
#
# One failure blocks instead of asking: a judge that runs out of time while the rewritten core
# decides (claude_guard/decider.py). The lookup of the interpreter still asks when it is slow,
# because that says nothing about the call.
#
# Live, always (spec "Rollout" rows 4 and 6): the Python side's verdict decides -- ask, deny,
# a read-only allow, or silence, per the failure contract above. It never rewrites the
# command: the `--force`→`--force-with-lease` upgrade became a deny in dotfiles #701.
# Slice 4 shipped this shim with a CLAUDE_GUARD_DENY_SHADOW switch that computed the verdict,
# logged it against the deployed block-dangerous-bash.sh and decided nothing; slice 6 deleted
# that bash hook and the switch with it, so there is no bash left to compare against and no
# value here to get wrong.
#
# The interpreter is lib/guard-python.sh's: uv's managed 3.15, its lookup flags, and the
# cache that saves a `uv python find` per call. `-S` skips site-packages;
# the package is stdlib-only. `-P` stops Python prepending cwd (as `''`) to sys.path for `-m`
# — measured `sys.path[:3] == ['', PYTHONPATH-dir, ...]` without it, so a Claude session
# working in a directory that happens to hold its own claude_guard.py (or, unset -S, any
# stdlib-named module) would shadow this package ahead of PYTHONPATH in the very process
# that decides whether to deny a command. Python's stdout is captured rather than passed
# through so a non-zero exit can replace whatever partial output preceded it with the ask
# line. Its stderr is discarded too — an uncaught Python traceback would otherwise reach the
# harness's hook-stderr channel verbatim, and a traceback can quote the command text this
# hook exists to avoid ever printing.
#
# Both children run through run_bounded (#581, #660); guard_python bounds the lookup. They
# used to run bare, so a uv or a Python that hung instead of failing never reached `fail`. The
# harness killed the hook at its timeout, and a killed PreToolUse hook is a non-blocking
# error: the call ran with no deny check.
# The bounds are 2s for the lookup and 7s for the judge, inside the 10s. The judge's share
# holds the apply guard's own chezmoi bounds, 2s for source-path and 4s for status, so a slow
# status reaches its own named ask rather than this shim's generic one. A hook the harness
# kills at its timeout lets the call run unchecked, so the 10s is a ceiling.
# CLAUDE_GUARD_TIMEOUT_S sets both, for the tests. Any RB_STATUS other than `ok` is could-not-evaluate and takes `fail`, and so does a
# non-zero exit from either child. A missing run-bounded.sh is `fail` too: the judge cannot
# run bounded, so it does not run. A missing guard-python.sh is `fail` the same way.
set -u
ASK='{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"ask","permissionDecisionReason":"claude-guard: the dangerous-command rules could not be evaluated (interpreter or package unavailable). Review this command yourself."}}'
BLOCK='{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"claude-guard: checking this call took too long, so it did not run. Try it once more. If it is blocked again, split the command or write a script file and run that."}}'
fail() {
  local decider=''
  if [ "${GUARD_PY_STATUS:-}" = ok ] && [ "${RB_STATUS:-}" = timeout ]; then
    read -r decider 2>/dev/null \
      < "${CLAUDE_GUARD_HOME:-$HOME/.local/share/claude-guard}/claude_guard/decider"
  fi
  if [ "$decider" = core ]; then printf '%s\n' "$BLOCK"; else printf '%s\n' "$ASK"; fi
  exit 0
}
# stdin comes through hook-input.sh like every other bash hook's (#565), but only
# hook_read_input: this shim parses nothing itself, so it never calls hook_require_jq or
# hook_field and does not depend on jq. The payload is handed to Python byte-for-byte as
# read. A missing library is the same "cannot run" case as a missing interpreter, so it
# takes the fail path above rather than letting the Python side read an empty stdin.
# shellcheck source=/dev/null
. "${HOOK_INPUT_LIB:-${BASH_SOURCE[0]%/*}/lib/hook-input.sh}" 2>/dev/null || fail
hook_read_input
# shellcheck source=/dev/null
. "${BASH_SOURCE[0]%/*}/lib/claude-guard-call.sh" 2>/dev/null || fail
claude_guard_call pre-tool-use "${CLAUDE_GUARD_TIMEOUT_S:-7}" 65536 || fail
[ -n "$RB_OUT" ] && printf '%s\n' "$RB_OUT"
exit 0
