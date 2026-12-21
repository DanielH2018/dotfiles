#!/bin/bash
# gen-hooks: register
#   event: PostToolUse
#   matcher: Edit|Write|NotebookEdit
#   timeout: 10
#   order: 60
#   description: Give the model a clickable link to an HTML artifact it wrote
# When a browser-openable artifact is written to ~/.claude/artifacts, inject a clickable link
# into the model's context (additionalContext), so the assistant relays it in its reply. The
# message also tells the user the gesture. Warp opens a link on Cmd+click (macOS) or Ctrl+click
# (Linux, Windows), and Shift sends the click to Warp instead of to the TUI, which has mouse
# reporting on. Sources: docs.warp.dev/terminal/more-features/files-and-links/ and
# .../full-screen-apps/.
# The hook's uname names where Claude Code runs, not where Warp runs: a session on a Linux host
# is usually reached over SSH from a Mac. So every branch except the local macOS one names both
# platforms' gestures.

set -u

# shellcheck source=/dev/null
. "${HOOK_INPUT_LIB:-${BASH_SOURCE[0]%/*}/lib/hook-input.sh}"
# shellcheck source=/dev/null
. "${ARTIFACT_STATE_LIB:-${BASH_SOURCE[0]%/*}/lib/artifact-state.sh}"
hook_read_input
path=$(hook_field '.tool_input.file_path // .tool_response.filePath // empty')
hook_common_fields
session_id=$HOOK_SESSION
[ -z "$path" ] && exit 0

case "$path" in
  *.html|*.htm|*.pdf|*.svg|*.png|*.jpg|*.jpeg|*.gif|*.md) ;;
  *) exit 0 ;;
esac

case "$path" in
  */.claude/artifacts/*) ;;
  *) exit 0 ;;
esac
art_rel="${path#*/.claude/artifacts/}"

# Record which repository this session was working in, so the artifact browser
# (artifact-server/, started by serve-artifacts.sh) can filter and sort by it. The hook runs
# in the session's working directory, and a worktree's common git dir is the primary
# checkout's, so every worktree of a repo records the primary checkout's name. A session
# outside any repo records nothing. A line is appended only when the repo differs from the
# last one recorded for that file, so repeated edits do not grow the file.
if common=$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null) && [ -n "$common" ]; then
  repo_name=$(basename "${common%/.git}")
  repo_name="${repo_name%.git}"
  repos_file="$ARTIFACT_REPOS_FILE"
  if mkdir -p "${repos_file%/*}" 2>/dev/null; then
    last=$(awk -F'\t' -v r="$art_rel" '$1 == r { last = $2 } END { print last }' "$repos_file" 2>/dev/null)
    if [ "$last" != "$repo_name" ]; then
      printf '%s\t%s\n' "$art_rel" "$repo_name" >> "$repos_file" 2>/dev/null
    fi
  fi
fi

# Inject each artifact's link once per session. A later edit of the same path repeats
# about 400 bytes the reader already has. A payload without a session id is never deduped.
# The record keeps its newest ARTIFACT_LINKED_MAX lines, so a session older than that
# many first edits can be linked once more.
if [ -n "$session_id" ]; then
  linked_file="$ARTIFACT_STATE_DIR/linked.tsv"
  if mkdir -p "$ARTIFACT_STATE_DIR" 2>/dev/null; then
    if grep -qxF "$session_id"$'\t'"$art_rel" "$linked_file" 2>/dev/null; then
      exit 0
    fi
    linked_max="${ARTIFACT_LINKED_MAX:-500}"
    if [ "$(wc -l < "$linked_file" 2>/dev/null || echo 0)" -ge "$linked_max" ]; then
      if tmp=$(mktemp "$linked_file.XXXXXX" 2>/dev/null); then
        tail -n "$((linked_max - 1))" "$linked_file" > "$tmp" 2>/dev/null && mv -f "$tmp" "$linked_file" 2>/dev/null
        rm -f "$tmp"
      fi
    fi
    printf '%s\t%s\n' "$session_id" "$art_rel" >> "$linked_file" 2>/dev/null
  fi
fi

# Fallback (a host that is neither Linux nor macOS): a file:// link, opened with Warp's
# gesture.
url="file://$path"
msg="An artifact was written. Include this link verbatim as the LAST line of your reply, with nothing after it, and tell the user to open it with Shift+Cmd+click on macOS, Shift+Ctrl+click on Linux and Windows — Shift is needed because the Claude Code TUI captures the mouse, and Shift sends the click to Warp's link handler instead. Link: "

# Linux host (WSL / VS Code Remote-SSH): a file:// link resolves on the local client, which
# lacks the remote path. Emit an http:// link served by serve-artifacts.sh instead. WSL2
# mirrored networking shares loopback with Windows, and VS Code forwards the port over SSH.
#
# macOS host: the Claude desktop app refuses to grant anything under its own ~/.claude tree, so
# every file:// link into the artifacts dir fails there. An http:// link sidesteps that, and it
# also loads in the app's Browser pane, which refuses file://. Warp opens either scheme.
#
# The host is 127.0.0.1, not localhost: serve-artifacts.sh binds IPv4 loopback only, and
# Windows resolves localhost to ::1 first, so the browser there hangs.
uname_s=$(uname -s)
if [ "$uname_s" = "Linux" ] || [ "$uname_s" = "Darwin" ]; then
  PORT="${CLAUDE_ARTIFACTS_PORT:-8181}"
  url="http://127.0.0.1:${PORT}/${art_rel}"
  # Two modifiers: Shift bypasses the TUI's mouse capture, and Cmd or Ctrl is Warp's own
  # open-link modifier.
  if [ "$uname_s" = "Darwin" ]; then
    # Two surfaces share this host. In Warp the gesture is Shift+Cmd+click, the
    # macOS half of the file:// branch above. In the Claude desktop app a plain click opens the
    # EXTERNAL browser — the app has no in-app viewer for a clicked link, and its
    # native preview handles only .pdf/.doc(x)/.ppt(x)/.xls(x), never .html. Rendering
    # in-app is a separate action the assistant takes: load the URL in the Browser pane.
    msg="An artifact was written. Include this link verbatim as the LAST line of your reply, with nothing after it. In the Claude desktop app, ALSO open it in the Browser pane so it renders in-app — a click alone only opens the external browser. In Warp, tell the user to open it with Shift+Cmd+click (Shift is needed because the TUI captures the mouse). Link: "
  else
    msg="An artifact was written. Include this link verbatim as the LAST line of your reply, with nothing after it, and tell the user to open it with Shift+Cmd+click on macOS, Shift+Ctrl+click on Linux and Windows (Shift is needed because the Claude Code TUI captures the mouse) — it opens rendered in the browser. Link: "
  fi
fi

# Homelab hosts (daniel-box / daniel-server): the artifacts trees are also served in-cluster at
# one Authelia-gated URL, so the link can be a hostname any browser reaches. Opt-in by
# CLAUDE_ARTIFACTS_BASE_URL, set per host in chezmoi's settings.base.json; without it the
# branches above stand.
#
# The path carries the writing host, /a/<host>/<file>, because the server mounts one tree per
# host under that segment. CLAUDE_ARTIFACTS_HOST names it; `hostname -s` is the fallback, and
# the server repo's claude-code peer sync uses the same name for its directory.
#
# daniel-server's artifacts reach daniel-box by a sync every 5 min, so a link there resolves
# late. The loopback server is the fallback for that window and for a cluster route that is down.
if [ -n "${CLAUDE_ARTIFACTS_BASE_URL:-}" ]; then
  arthost="${CLAUDE_ARTIFACTS_HOST:-$(hostname -s)}"
  url="${CLAUDE_ARTIFACTS_BASE_URL%/}/a/${arthost}/${art_rel}"
  msg="An artifact was written. Include this link verbatim as the LAST line of your reply, with nothing after it, and tell the user it opens rendered in the browser (Shift+Cmd+click on macOS, Shift+Ctrl+click on Linux and Windows), behind the usual SSO login. Link: "
fi

# A Markdown artifact with no HTML companion is the standing preference going unmet. Only nudge
# when the companion is genuinely absent, so a doc that has one, or an .md written after its
# .html, stays quiet.
nudge=""
if [[ "$path" == *.md && ! -e "${path%.md}.html" ]]; then
  nudge=$'\n\nAUTO-ARTIFACT (standing preference): that Markdown artifact has no HTML companion. Render the same content as a self-contained HTML page as well — in addition to the Markdown, not instead of it. Load the artifact-design skill first, write it alongside as the same filename with a .html extension, and make THAT link the last line of your reply instead of the Markdown one. Keep it local: do not publish to claude.ai or call the Artifact tool unless the user explicitly asks. Skip if the doc is trivial or the user opted out.'
fi

jq -n --arg url "$url" --arg msg "$msg" --arg nudge "$nudge" '{
  hookSpecificOutput: {
    hookEventName: "PostToolUse",
    additionalContext: ($msg + $url + $nudge)
  }
}'
exit 0
