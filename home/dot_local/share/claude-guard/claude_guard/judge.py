"""The single-segment/compound decision, ported from allow-compound-bash.sh as it decides
TODAY, plus D2 (docs/specs/2026-09-06-claude-guard-design.md, Decisions — "a single segment
is judged like a chain").

A command is allowed when every segment is allow-listed or passes a check, and no segment
matches deny or ask. Everything that makes the bash defer makes this defer, in the same
order, with the bash line cited beside it. This is a PORT: PR #477's three rules — a
newline judged like `;`, a quoted-delimiter `cat > path` heredoc write (both the
scratch-root AND the session-cwd confinement arms), and `set -` stripping — are ported
here, plus D2's removal of the not-compound early return (see the marker at its old site).
`VAR=` stripping was the one #477 rule deliberately NOT ported; it came back narrowed to an
allowlist (claude_guard.assignments) — see the DECIDED marker in `judge()` below.

Fix round 1 (finding 3/6/7), F0: `remote.readonly_remote_safe`, `remote.trusted_host_safe`
and `git_reset.clean_reset_safe` are STANDALONE PermissionRequest hooks in the deployed
chain (allow-readonly-remote.sh, allow-daniel-server.sh, allow-clean-reset.sh) — they are never
delegated to from inside allow-compound-bash.sh's own segment loop, which only ever calls
out to curl and rm (:117-122, :130-135). So they are wired in `judge()` below as
whole-command arms tried against the untouched `command`, not inside `judge_segment` — the
faithful port is a union: the bash chain allows C when allow-compound-bash.sh allows C OR
any one of these standalone hooks allows C, regardless of what the segment loop on its own
concludes. curl and rm stay exactly where they were: they ARE delegated to from inside
allow-compound-bash.sh's own loop, so they stay a `judge_segment` arm alongside `scratch`.
"""

import os
import re
import shlex
import sys
from dataclasses import dataclass

from claude_guard.assignments import prefix_ok, split_assignments, standalone_name_ok
from claude_guard.checks import homelab_deploy
from claude_guard.checks.awk import segment_risk
from claude_guard.checks.curl import curl_safe
from claude_guard.checks.git_branch import checkout_branch_safe, merge_safe, rebase_safe
from claude_guard.checks.git_reset import clean_reset_safe
from claude_guard.checks.remote import readonly_remote_safe, trusted_host_safe
from claude_guard.checks.remote_guards import git_readonly
from claude_guard.checks.scratch import rm_confined, tokenize, write_confined
from claude_guard.checks.worktree_scratch import (
    session_root,
    worktree_clean_safe,
    worktree_git_rm_safe,
    worktree_restore_safe,
    worktree_rm_safe,
    worktree_stash_drop_safe,
)
from claude_guard.deny import python_reads_heredoc
from claude_guard.gitread import git_read
from claude_guard.readonly import guard_misreads
from claude_guard.rules import Rules
from claude_guard.segment import parse
from claude_guard.substitution import INERT_COMMANDS, PLACEHOLDER, mask
from claude_guard.tables import POSIX_SPACE, WS
from claude_guard.winpath import DRIVE_ROOT, is_drive_abs, opaque_component
from claude_guard.words import bash_words
from claude_guard.wrapped import TOOLS as WRAPPED_TOOLS
from claude_guard.wrapped import inner_as_typed as wrapped_inner

# :191. Wrapper commands take another command as an ARGUMENT and exec it.
WRAPPERS = frozenset({"timeout", "env", "nice", "nohup", "setsid", "stdbuf", "xargs"})

# The operand of `env -u`: a variable name, nothing a shell would expand.
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# H1 (task-8-fix-2-brief.md). A segment whose command word is one of these can move the
# shell's own working directory for every segment after it in the chain. Tracked only to
# gate the heredoc-write carve-out below — never resolved, see the DECIDED marker there.
_CD_LIKE = frozenset({"cd", "pushd", "popd"})

# K3 (task-8-fix-4-brief.md), the class fix. Bash's own word boundary — after a redirect
# target, a flag, a heredoc delimiter, an fd-dup operand, anywhere IFS field-splits two
# tokens apart — is space and tab. A literal newline is handled by the segmenter before
# any regex below ever runs: a `Segment.text` never carries one. Python's `\s` is wider:
# it also matches `\r`, `\f`, `\v`, and a run of Unicode whitespace, none of which is a
# bash word boundary in this position. `WS` is the one place that gets encoded, so every
# regex below that means "bash word boundary" reads off it instead of typing its own
# `\s`/`[ \t]`/`\S` — the alternative is N independently-typed character classes that can
# drift apart, which is the exact hazard the J1/J2 marker in `judge_segment` below names
# for a different pair of regexes. Round 3 (J5) found the drift once, in the two DEVNULL
# lookaheads' tails; round 4 (K1/K2) found it live twice more — a heredoc delimiter
# (segment.py's own copy of this fix sits beside the quoted-delimiter branch) and an
# fd-dup redirect target. `WS` itself lives in tables.py so judge.py and assignments.py
# read the same definition without a circular import. `_first_word` and `_OPTION_WORD` below port
# a POSIX `[[:space:]]` construct, not IFS splitting, so they read `POSIX_SPACE` instead —
# the wider class, and the one those two bash lines actually name.

# H4 (task-8-fix-2-brief.md): both DEVNULL patterns were unanchored at the tail, so a
# target that only STARTS WITH /dev/null (/dev/nullx, /dev/nullish) matched and was
# stripped as if it were the real sink. The tail lookahead (built from `WS`) requires
# the match end at a word boundary — the next char is whitespace or nothing — without
# consuming it, so a trailing character defeats the match instead of being silently
# absorbed into it.
# Segments are already split on `;`/`&&`/`|`/newline before either pattern runs, so
# nothing legitimate ever follows a real `/dev/null` target except whitespace or the end
# of the segment.
#
# J5 (task-8-fix-3-brief.md): the tail lookahead used to be Python's broad `\s`, which
# admits `\r`/`\f`/`\v` where bash's real word boundary after a redirect target is space
# or tab. `ls > /dev/null\r` measured ALLOW: the lookahead treated the trailing `\r` as a
# boundary and stripped "> /dev/null" as the harmless sink, while bash's actual filename
# is `/dev/nullCR` — a different, non-harmless target in principle. Not exploitable as
# measured: the path always sits directly under root-owned `/dev/`, so the sandbox write
# gets `Permission denied` as ubuntu regardless. Both patterns now read off `WS`
# throughout (K3), not only at the tail this round tightened.
_DEVNULL_REDIRECT = re.compile(rf"[0-9]*>>?[{WS}]*/dev/null(?=[{WS}]|$)")
# K2 (task-8-fix-4-brief.md): unanchored, so the fd-dup operand consumed only the digit
# after `>&`, leaving anything glued onto it (no separating whitespace) in the residue
# handed back to the caller. Bash reads `>&` followed by the WHOLE word: `>&1/../../x`
# is not purely digits, so bash treats it as `> 1/../../x 2>&1` — a real write target one
# level above cwd. The un-anchored regex stripped only `>&1`, leaving `/../../x` with no
# `>` in it, so `"> " in redir` never fired and the segment fell through to the plain
# allow list. Measured ALLOW, `ls >&1/../../canary.txt` from a cwd holding a directory
# named `1`; `mkdir 1 && ls >&1/../../canary.txt` supplies that directory in the same
# command. The `WS`-built lookahead closes it the same way H4 closed the DEVNULL case.
_FD_DUP = re.compile(rf"[0-9]*>&[0-9-](?=[{WS}]|$)")

# dotfiles #714. Claude Code matches an allow rule against the command with its
# redirections removed (`rve`), so `Bash(node --version)` allows `node --version 2>&1`.
# By the time the allow list is consulted, judge_segment has refused every redirect except
# these two harmless shapes, so removing them (and the blank before each) gives the text
# Claude Code compares, or text that still holds a `<` redirect and matches less.
_HARMLESS_REDIRECT_WORD = re.compile(
    rf"[{WS}]+(?:[0-9]*>>?[{WS}]*/dev/null|[0-9]*>&[0-9-])(?=[{WS}]|$)"
)


def _allow_listed(rules: Rules, s: str, *, unseen_arguments: bool = False) -> bool:
    return rules.allows(s, unseen_arguments=unseen_arguments) or rules.allows(
        _HARMLESS_REDIRECT_WORD.sub("", s).strip(), unseen_arguments=unseen_arguments
    )


# server #1898. The stderr redirects the remote-segment arm in judge_segment strips before
# handing an ssh/hl segment to readonly_remote_safe/trusted_host_safe, whose raw-text
# scans refuse any `>`. Narrower than the two patterns above on purpose: those feed a
# REFUSAL (a leftover `>` after stripping refuses), so a loose match only over-refuses;
# this one feeds an ALLOW, so it takes only a whole word — leading whitespace required,
# so `ping6>/dev/null` is never read as `ping` with a sink behind it — and only a sink
# with an fd digit in front (`2>/dev/null`, `2>&1`, `1>&2`): a bare `>/dev/null` discards
# the stage's stdout, which is not the inert stderr merge this arm vouches for.
_STDERR_SINK_WORD = re.compile(rf"[{WS}]+[0-9](?:>&[0-9-]|>>?[{WS}]*/dev/null)(?=[{WS}]|$)")
# allow-compound-bash.sh:309, `s@[[:space:]]+-[^[:space:]]+@@g`. Ports the POSIX class, not
# IFS. Fix round 4 wrote this as `[{WS}]+-[^{WS}]+`, which is the wrong direction at the
# complement: `[^{WS}]` is BROADER than sed's `[^[:space:]]`, so the strip consumed a
# `\r`-glued target as part of the option word and `tee -a\rfile` collapsed to bare `tee`
# (allow-listed) — the tee-write refusal below compares `teed != teecmd` and saw them equal.
# `POSIX_SPACE` on both sides is the exact port; the complement is now exactly as narrow as
# bash's.
_OPTION_WORD = re.compile(rf"[{POSIX_SPACE}]+-[^{POSIX_SPACE}]+")
# H4-adjacent (found while fixing H4, not named in the brief): unanchored the identical
# way, and live — `tee:*` IS allow-listed in settings.permissions.json:136. `tee
# /dev/nullx` stripped to `tee` (basename match) and fell through to the plain allow-list
# check, auto-approving an arbitrary write target. Measured end to end through the real
# entry point before this fix: `tee /dev/nullx` ALLOW, `tee /dev/null` ALLOW (unaffected,
# confirms the anchor doesn't touch the real case).
#
# J5's tail tightening is applied here too for parity, but — checked by mutation while
# writing the J5 fix above, see tests/test_judge.py's note beside the redirect-side
# red-proof — it has no independently observable effect on THIS pattern: the lookahead
# never consumes what follows the match, so any trailing character (`\r` included)
# survives into `judge_segment`'s `teed`, and the `teed != teecmd` comparison downstream
# refuses on that leftover regardless of which class the lookahead accepts. K3
# (task-8-fix-4-brief.md) tightens the LEADING `\s+` too, for the same reason it tightens
# every other boundary here — it only ever narrows what gets stripped, so it can only
# make `teed != teecmd` MORE likely to fire, never less.
_DEVNULL_WORD = re.compile(rf"[{WS}]+/dev/null(?=[{WS}]|$)")

# PR #477 (:150-158). A `cat > path`/`cat >> path` write whose heredoc delimiter is QUOTED
# has no expansion possible: a quoted delimiter suppresses parameter and command
# substitution in the body, and this line carries no expansion of its own either. The
# delimiter itself is confined to a bare identifier so a stray quote in the path can't be
# mistaken for the closing one.
#
# DECIDED (G3, task-8-fix-1-brief.md; amended H1, task-8-fix-2-brief.md): verified "no"
# for the same question G1 asks of VAR=/timeout — can what is not judged here change what
# IS judged? The regex is anchored `^...$` over the WHOLE segment, so nothing is discarded
# the way a wrapper's prefix tokens are: the one piece this carve-out never inspects, the
# heredoc BODY, is never executed either — `cat` writes it to `path` byte for byte, it
# does not `eval` it, and the quoted delimiter already rules out substitution inside it.
# `path` itself is read straight out of the match, not derived from anything stripped
# away. So the part THIS REGEX does not scrutinize (the body) has no path to changing the
# part it does (the write target) or to executing on its own.
#
# Scope of that "no", stated so the next reviewer does not stop here the way this sweep
# did: it covers the heredoc BODY only, never the chain PREFIX. This regex is matched
# against one already-segmented `part` in isolation — it has no visibility into, and
# makes no claim about, any segment that ran before it in the same chain. Whether an
# earlier segment can change what `path` resolves to (H1: a `cd`/`pushd`/`popd` moves the
# cwd the confinement arms measure against) is answered at the carve-out's CALL site in
# `judge_segment`/`judge`, by the `cwd_changed` gate, not by this regex.
#
# K1 (task-8-fix-4-brief.md): every boundary here now reads off `WS`, in both directions.
# The tail (`[{WS}]*$`) is the live half: with broad `\s`, `cat > note.txt <<'EOF'\r`
# (the segment text left behind once a `\r`-terminated delimiter line is in play) still
# matched — the `\r` read as a trailing boundary — so `heredoc_write_target()` returned
# `"note.txt"` for a segment whose REAL bash delimiter is `EOF\r`, not `EOF`, bypassing
# the `unjudgeable:heredoc` refusal below entirely. Tightening the tail alone closes it
# (both payloads then fail this match and fall through to `unjudgeable:heredoc`); the
# `path` capture (`[^{WS}"']+` in place of `[^\s"']+`) is the other half of the same
# widening — it now admits `\r`/`\f`/`\v`/Unicode whitespace INTO the captured path,
# matching bash's real word instead of truncating it at the first such character. That
# capture then goes to `scratch.tokenize()` (the `heredoc-write:special-char` gate a
# few hundred lines below), whose own `_SPECIAL` set already refuses a bare `\r`/`\n`
# outright — so a path that now correctly captures a literal CR reads as a refusal there
# instead of silently vetting a shorter, wrong path the way J1/J2 did for `>`/`$`.
_HEREDOC_CAT_WRITE = re.compile(
    rf"""^cat[{WS}]+>{{1,2}}[{WS}]*(?P<path>[^{WS}"']+)[{WS}]+<<-?[{WS}]*"""
    rf"""(?:'[A-Za-z_][A-Za-z0-9_]*'|"[A-Za-z_][A-Za-z0-9_]*")[{WS}]*$"""
)

# PR #477 (:415-421). `set -e`, `set -euo pipefail`, `set -o pipefail`: options to the
# CURRENT shell, not a command of their own. K3 (task-8-fix-4-brief.md): `WS`, not `\s` —
# narrowing this can only make MORE segments miss the "is this a bare `set -...`" test,
# which sends them to be judged as an ordinary command word instead of skipped; `set` is
# not itself allow-listed, so the worst case is an extra refusal, never a new approval.
_SET_OPTIONS = re.compile(rf"^set[{WS}]+-[A-Za-z]")
# An `a` anywhere in a short-option cluster: `set -a`, `set -ea`.
_SET_ALLEXPORT = re.compile(rf"[{WS}][-+][A-Za-z]*a")


def heredoc_write_target(text: str) -> str | None:
    """:150-158. The write path of a quoted-delimiter `cat > path`/`cat >> path`, or None."""
    m = _HEREDOC_CAT_WRITE.match(text)
    return m.group("path") if m else None


# An interpreter heredoc (dotfiles #967, slice 2a): plain words, then the heredoc operator and
# a bare-identifier delimiter, as `_HEREDOC_CAT_WRITE` confines its own, with nothing after.
_IDENT = "[A-Za-z_][A-Za-z0-9_]*"
_PLAIN_WORD = "[A-Za-z0-9_./-]+"
_PYTHON_HEREDOC = re.compile(
    rf"^(?P<prefix>{_PLAIN_WORD}(?:[{WS}]+{_PLAIN_WORD})*)[{WS}]+<<(?P<dash>-?)[{WS}]*"
    rf"""(?:'(?P<single>{_IDENT})'|"(?P<double>{_IDENT})"|(?P<bare>{_IDENT}))[{WS}]*$"""
)


def python_heredoc_prefix(text: str, heredocs: tuple[str, ...]) -> str | None:
    """The command before the heredoc of a segment that runs Python on its heredoc, or None.

    The judge admits such a segment by judging this prefix (`python3 -`, `uv run python -`)
    against the allow list and never reads the program: the deny layer has already scanned
    it, and its checks (`secret-read-interpreter`, pipe-to-shell, in-place edits) are the
    control. The shape is `deny.python_reads_heredoc`'s closed list. An unquoted delimiter
    is refused when the body holds `$`, a backtick or a backslash, since the shell would
    expand it before Python runs. A body line equal to the delimiter means the segmenter
    read the heredoc's end differently from bash, so that refuses too."""
    m = _PYTHON_HEREDOC.match(text)
    if m is None:
        return None
    prefix = m.group("prefix")
    delimiter = m.group("single") or m.group("double") or m.group("bare")
    operator = "<<" + m.group("dash")
    if not python_reads_heredoc([*prefix.split(), operator, delimiter], heredocs):
        return None
    body = heredocs[0]
    if m.group("bare") and re.search(r"[$`\\]", body):
        return None
    lines = body.split("\n")
    if m.group("dash"):
        lines = [line.lstrip("\t") for line in lines]
    return None if delimiter in lines else prefix


def _under_session_cwd_win(path: str, cwd: str | None) -> bool:
    """`_under_session_cwd` for Windows path forms; reached only on win32.

    The POSIX body compares `/`-joined strings against `os.path.realpath`, which on Windows
    returns `\\` paths, so it can never match there. This arm refuses every spelling it
    cannot judge. It considers a relative path, or a drive-letter absolute path with `/`
    separators (`C:/x`), and nothing else. These refuse: any backslash (bash reads an
    unquoted `\\` as an escape, so `C:\\x` is not the path it looks like), a rooted `/x`
    (the MSYS root, or the current drive's root), an MSYS `/c/x`, a UNC path, a drive-relative
    `C:x`, an alternate data stream `f:s`, `..`, and a leading `~` or `$`. A cwd that is a
    drive root, or resolves to one, refuses as POSIX refuses cwd `/`, because every path on
    the drive would sit under it. A path that resolves outside the cwd refuses, and so does
    one that passes through a component `winpath.opaque_component` cannot judge.
    """
    if cwd is None or not is_drive_abs(cwd) or ".." in path or path.startswith(("~", "$")):
        return False
    if "\\" in path or path[:1] == "/":
        return False
    absolute = is_drive_abs(path)
    if ":" in path[2:] or (":" in path[:2] and not absolute) or path[:2] == "//":
        return False
    base = cwd.replace("\\", "/").rstrip("/")
    real = os.path.realpath(path if absolute else f"{base}/{path}").replace("\\", "/")
    phys = os.path.realpath(base).replace("\\", "/").rstrip("/")
    if DRIVE_ROOT.match(base) or DRIVE_ROOT.match(phys) or phys.startswith("//"):
        return False
    for prefix in (base, phys):
        if real.startswith(prefix + "/"):
            return not opaque_component(prefix, real)
    return False


def _under_session_cwd(path: str, cwd: str | None) -> bool:
    """PR #477's heredoc_write_ok, the cwd arm (:169-194, cwd branch :183-191): the path a
    quoted-delimiter heredoc write targets is ALSO safe when it resolves under the
    session's own `cwd`, not only under a scratch root. `..`, a leading `~`, or a leading
    `$` refuse outright, before either confinement arm is tried in the bash — mirrored here
    even though rm_confined's own tokenizer already refuses `~` and `$` for the
    scratch-root arm, since this arm can be reached on its own when the scratch check fails.

    J1/J2 (task-8-fix-3-brief.md): the sole caller (`judge_segment`'s heredoc-write
    carve-out) now runs `scratch.tokenize(hw_target) is None` ahead of BOTH confinement
    arms, and `tokenize` refuses `$` and `~` unconditionally, not just as a leading
    character. So the `path.startswith("~")`/`path.startswith("$")` checks just below are
    now unreachable from that call site — `hw_target` can never carry either by the time
    it gets here — same idiom as the `cwd_changed` DECIDED marker above this function's
    call site: kept anyway, not resting on that fact, because this function's own contract
    ("`..`, a leading `~`, or a leading `$` refuse outright") should hold on its own if a
    future caller ever reaches it without that gate. `".." in path` is NOT covered by
    `tokenize` (`.` is not a shell metacharacter) and stays the one check still doing
    independent work against the current caller.

    Fix round 1, F2: unlike `under_scratch` (scratch.py), which judges purely lexically,
    this function resolves the TARGET with `os.path.realpath` (default `strict=False`,
    same as bash's `realpath -m --`) and compares it against the RAW `cwd` string,
    unresolved. That asymmetry is the bash's own (:183-191: `real=$(realpath -m -- "$p")`
    compared against the literal `"$CWD"`/`"$CWD"/*`), and it is deliberate, not an
    oversight to "fix" by resolving both sides against the bash of the time. (The bash
    since moved — 8f91344 compares against the cwd raw AND resolved, see the body — and
    the port follows it for the cwd side while keeping the target resolved.) Lexical
    comparison on the target alone is a fail-open — with cwd `/tmp/proj` holding a symlink
    `escape -> /home/ubuntu`, the lexical form of `escape/.bashrc` starts with
    `/tmp/proj/escape`, so it read as confined, while bash resolves it to
    `/home/ubuntu/.bashrc`, which matches neither `"$CWD"` nor `"$CWD"/*`, and refuses. A
    quoted-delimiter heredoc write to `escape/.bashrc` auto-approved a write outside the
    session under the old lexical check; it does not under this one.

    Finding 7 (no live defect, stated for the record): `os.path.realpath` always returns
    an absolute path, so it can never equal or start with a relative `base` — a relative
    `cwd` already measures False here without this guard. But that refusal was incidental
    rather than stated, and a future edit that made the comparison lexical again (as
    `under_scratch` already is) would silently reopen it. DECIDED: require an absolute
    `cwd` explicitly, the same contract `git_reset.py:88` states for its own cwd consumer,
    so the two cwd consumers in this package agree on what a valid cwd is.
    """
    if sys.platform == "win32":
        return _under_session_cwd_win(path, cwd)
    if (
        cwd is None
        or not cwd.startswith("/")
        or ".." in path
        or path.startswith("~")
        or path.startswith("$")
    ):
        return False
    candidate = path if path.startswith("/") else f"{cwd.rstrip('/')}/{path}"
    real = os.path.realpath(candidate)
    base = cwd.rstrip("/") or "/"
    # Ports 8f91344 (2026-09-16): compare against the cwd both as given AND resolved, with
    # `/?*` so the cwd itself is never a write target. The harness hands `.cwd` through as
    # written, which on macOS is a `/var/...` path whose physical form is `/private/var/...`
    # — so a resolved target can never prefix-match the raw cwd there, and this arm refused
    # every legitimate write on that platform. Resolving the target (F2 above) stays: it is
    # what refuses a symlink escape, and the new bash keeps the target lexical only because
    # it cannot resolve a path that does not exist yet. A target that resolves under EITHER
    # form of the cwd is under the cwd; one that resolves elsewhere is not, whichever form
    # is used.
    phys = os.path.realpath(base)
    return real.startswith(base + "/") or real.startswith(phys + "/")


def _is_set_options(part: str) -> bool:
    """:415-421. True for `set -e`/`set -euo pipefail`/`set -o pipefail`.

    False for allexport (`set -a`, `-o allexport`), which is then judged as an unlisted
    command: it exports every later standalone assignment, and the standalone policy in
    `claude_guard.assignments` rests on those staying out of child environments.
    """
    if not _SET_OPTIONS.match(part):
        return False
    return not (_SET_ALLEXPORT.search(part) or "allexport" in part)


def _changes_cwd(part: str) -> bool:
    """H1 (task-8-fix-2-brief.md). True when the segment's OWN command word, OR the word
    it resolves to once a leading wrapper is stripped, is `cd`, `pushd` or `popd` — the
    three builtins that can move the shell's working directory for every segment after
    this one in the chain. No attempt at tracking WHERE it moves to: the brief's own
    instruction is not to, since resolving a `cd` target means resolving variables,
    `cd -`, and a directory-stack, and every gap in that resolution is its own fail-open.
    `judge()` exempts two targets that need none of that resolving: a bare `cd` to the
    session's own cwd (`_cd_stays`, dotfiles #864), and one to the root of the session's
    worktree (`_cd_to_session_worktree`, dotfiles #987), which becomes the cwd the later
    segments of an `&&` run are judged in. This is a pure detector, consulted by
    `judge()` to gate the heredoc-write carve-out (see the `cwd_changed` DECIDED marker in
    `judge_segment`).

    The wrapper re-check (found via review after the brief's own text, not named in it):
    `timeout 5 cd /tmp && cat > note.txt <<'EOF'` measured ALLOW end to end through the
    real entry point before this re-check existed — `judge_segment` resolves `timeout 5
    cd /tmp` through `unwrap_wrapper` to the allow-listed `cd /tmp` and judges it "ok" on
    that path, but this function was checking only the RAW segment's first word
    (`timeout`), so the flag never set and the write behind it rode through exactly the
    way a bare `cd` used to before the rest of this fix. `unwrap_wrapper` already peels
    every wrapper layer in one call (its own internal loop), so one re-resolution here
    closes it without re-implementing that loop.

    Still out of scope, deliberately: a `cd` buried inside a pipeline stage that
    subshells (`ls | (cd /x && cat)`) — the shape H1 measured and fixed is a `cd` in an
    earlier CHAIN segment, not one hidden inside a parenthesised subshell, and `(` is not
    among the wrappers `unwrap_wrapper` understands. A `cd` inside `$(...)` or `` `...` ``
    never reaches here at all — `judge()` refuses the whole command at
    `unjudgeable:substitution` before the segment loop runs."""
    if _basename(_first_word(part)) in _CD_LIKE:
        return True
    target = unwrap_wrapper(part)
    return target is not None and target != part and _basename(_first_word(target)) in _CD_LIKE


def _cd_stays(part: str, cwd: str | None) -> bool:
    """True when `part` is a bare `cd` to one literal absolute path that resolves to `cwd`.

    `_changes_cwd` does not ask where a `cd` goes, and that stays its rule. This is the one
    target that needs no resolving of variables, `cd -` or the directory stack: a session
    that runs `cd <its own worktree> && rm <relative>` has not moved, and 6 of the 35
    cleanup denials sampled in dotfiles #864 were that shape. A wrapper, `pushd`, an option
    or any second word keeps the flag.
    """
    words = tokenize(part)
    if not words or len(words) != 2 or words[0] != "cd":
        return False
    target = words[1]
    if cwd is None or not target.startswith("/") or not cwd.startswith("/"):
        return False
    return os.path.realpath(target) == os.path.realpath(cwd)


def _cd_to_session_worktree(part: str, project_dir: str, agent_id: str = "") -> str | None:
    """The worktree root a bare `cd <literal absolute path>` lands in, when that path is
    the root of the session worktree holding `project_dir`, else None.

    `_cd_stays` needs the hook's cwd to be the worktree root. The cwd is a subdirectory
    when the session's shell stayed in one, and it is "" when the prompt server finds no
    recorded context, so `cd <worktree> && rm <relative>` was refused (dotfiles #987).
    The target needs no resolving: it is literal, and it exists, so the `cd` cannot fail
    on a missing directory. A `..` component is refused, because bash's `cd` drops it
    lexically while realpath follows a symlink first. Only the root is accepted, which is
    the shape the denials show; a subdirectory keeps the flag.
    """
    words = tokenize(part)
    if words is None or len(words) != 2 or words[0] != "cd":
        return None
    target = words[1]
    if not target.startswith("/") or ".." in target.split("/"):
        return None
    real = os.path.realpath(target)
    if not os.path.isdir(real):
        return None
    return real if session_root(real, project_dir, agent_id) == real else None


def _mask_quotes(s: str) -> str:
    """`s` with every quoted character replaced by `_`, the quotes themselves kept.

    The redirect gate below asks where the shell sees `>`, and a `>` inside quotes is an
    argument (`grep -E 'a->b'`, `--jq 'select(.a > 1)'`). The mask keeps the length and
    keeps a quoted span a non-empty, non-blank word, so nothing that was glued stays
    unglued: `ls >&1'/../../x'` masks to `ls >&1'________'`, which `_FD_DUP` still refuses
    to strip, because bash reads that word as the write target `1/../../x`. A backslash
    outside quotes keeps the character after it unmasked, so `\\>` still reads as a
    redirect — a refusal of a literal `>`, never an approval of a real one.
    """
    out: list[str] = []
    quote = ""
    i = 0
    n = len(s)
    while i < n:
        c = s[i]
        if quote:
            if c == quote:
                quote = ""
                out.append(c)
            elif quote == '"' and c == "\\" and i + 1 < n:
                out.append("__")
                i += 2
                continue
            else:
                out.append("_")
        elif c in "'\"":
            quote = c
            out.append(c)
        elif c == "\\" and i + 1 < n:
            out.append(s[i : i + 2])
            i += 2
            continue
        else:
            out.append(c)
        i += 1
    return "".join(out)


# A write redirect the scratch arm can vet: `>` or `>>`, an optional fd digit, and the word
# after it. Not `&>`, `<>`, `>|` or `>&word`: the lookbehind and lookahead leave each of them
# unmatched, so its `>` survives and refuses.
_WRITE_REDIRECT = re.compile(rf"(?<![&<>])[0-9]*>>?(?![>&|(])[{WS}]*(?P<target>[^{WS}]+)")

# Commands the allow list grants that can put a symlink or a hard link at a path they are
# handed: `ln` makes one, `cp`/`mv`/`rsync`/`ditto` copy or move one, the archivers extract
# one, and a git checkout writes a tracked symlink. A scratch redirect is vetted when the
# command is judged, so a link one of these places at the target later in the same chain
# (or concurrently, in another pipeline stage) would carry the write wherever it points.
# `git` counts only outside `remote_guards.git_readonly`, the read-only subcommands. A
# command the allow list already lets run arbitrary code (`uv run`) can write
# anywhere without this race, so it is not listed.
_JOB_DIR_NAMED_BARE = re.compile(r"(?<!\$)(?<!\$\{)\bCLAUDE_JOB_DIR\b")

LINK_MAKERS = frozenset(
    {"ln", "cp", "mv", "install", "rsync", "ditto", "tar", "bsdtar", "unzip", "cpio", "pax"}
)


def _makes_links(part: str) -> bool:
    """True when the command a segment runs is a `LINK_MAKERS` entry or a git mutation."""
    target = unwrap_wrapper(part) or part
    word = _basename(_first_word(target))
    if word in LINK_MAKERS:
        return True
    if word != "git":
        return False
    try:
        return not git_readonly(shlex.split(target))
    except ValueError:
        return True


def _redirects_ok(part: str, roots: tuple[str, ...], scratch_ok: bool) -> tuple[bool, str]:
    """:293-300, widened. Whether every write redirect in `part` is harmless, and the
    masked text with the vetted redirects removed.

    Harmless is `/dev/null`, an fd dup, or — when `scratch_ok` — a `>`/`>>` into a scratch
    root that `write_confined` vets. Every write redirect in the segment is checked, since
    bash opens (and truncates) each one, not only the last.
    """
    rest = _FD_DUP.sub("", _DEVNULL_REDIRECT.sub("", _mask_quotes(part)))
    if ">" not in rest:
        return True, rest
    if not scratch_ok:
        return False, rest
    for m in _WRITE_REDIRECT.finditer(rest):
        if not write_confined(m.group("target"), roots):
            return False, rest
    rest = _WRITE_REDIRECT.sub("", rest)
    return ">" not in rest, rest


# :402-428's loop keywords. bash runs a loop's body as ordinary commands, so the judge reads
# past the keyword and judges what follows it. `for ((` is refused: the `;` inside it is
# split by the segmenter as if it ended a command.
_LOOP_FOR = re.compile(rf"^for[{WS}]+(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?P<tail>[{WS}].*)?$")
_LOOP_IN = re.compile(rf"^[{WS}]+in(?:[{WS}].*)?$")
_LOOP_COND = re.compile(rf"^(?:while|until)[{WS}]+(?P<cond>.+)$")
_LOOP_DO = re.compile(rf"^do(?:[{WS}]+(?P<body>.*))?$")
_LOOP_DONE = re.compile(rf"^done(?P<tail>[{WS}].*)?$")
# What may follow `done`: redirects of the whole loop, input or output.
_INPUT_REDIRECT = re.compile(rf"(?<![<])[0-9]*<(?![<(&])[{WS}]*[^{WS}]+")


def _loop_command(part: str, roots: tuple[str, ...], scratch_ok: bool) -> tuple[str | None, str]:
    """The command a loop-keyword segment runs, "" for none, or None to refuse.

    Returns:
        (command, reason). `command` is `part` itself when the segment opens with no loop
        keyword. `reason` names the keyword the judge read past, for the census.
    """
    m = _LOOP_FOR.match(part)
    if m:
        tail = m.group("tail") or ""
        if not standalone_name_ok(m.group("name")):
            return None, "loop:for-name"
        if tail.strip(WS) and not _LOOP_IN.match(tail):
            return None, "loop:for-shape"
        # The word list runs nothing — a substitution in it was refused before the segment
        # loop — but a redirect there would write.
        if not _redirects_ok(tail, roots, scratch_ok=False)[0]:
            return None, "loop:for-redirect"
        return "", "loop:for"
    if part == "for" or part.startswith(("for((", "for ((")):
        return None, "loop:for-shape"
    m = _LOOP_COND.match(part)
    if m:
        return m.group("cond"), "loop:cond"
    m = _LOOP_DO.match(part)
    if m:
        return (m.group("body") or "").strip(WS), "loop:do"
    m = _LOOP_DONE.match(part)
    if m:
        ok, rest = _redirects_ok(m.group("tail") or "", roots, scratch_ok)
        if not ok or _INPUT_REDIRECT.sub("", rest).strip(WS):
            return None, "loop:done-tail"
        return "", "loop:done"
    return part, ""


def _bare_command(part: str) -> str:
    """`part` with a loop keyword and any leading assignments removed: the command it runs,
    for the `LINK_MAKERS` scan, which must see `ln` behind `do` or `X=1` too."""
    for pattern, group in ((_LOOP_COND, "cond"), (_LOOP_DO, "body")):
        m = pattern.match(part)
        if m:
            part = (m.group(group) or "").strip(WS)
            break
    words = split_assignments(part)
    return words.rest if words else part


# Any word `stash`, `stash@{n}` included: a segment that can read or change the stash stack.
_STASH_WORD = re.compile(r"(?<![\w-])stash(?![\w-])")

# Any word `lock`, `unlock` or `locked`: a command that can write a worktree's git lock,
# through `git worktree lock` or straight to `.git/worktrees/<name>/locked`.
_LOCK_WORD = re.compile(r"(?<![\w-])(?:un)?lock(?:ed)?(?![\w-])")
_WORKTREE_GRANTS = frozenset(
    {
        "worktree-rm-check",
        "worktree-restore-check",
        "worktree-git-rm-check",
        "worktree-clean-check",
        "worktree-stash-drop-check",
        "git-checkout-check",
        "git-merge-check",
        "git-rebase-check",
    }
)

# `git -C <path> <rest>`: git runs `<rest>` as if started in `<path>`.
_GIT_DASH_C = re.compile(rf"^git[{WS}]+-C[{WS}]+(?P<path>[^{WS}]+)[{WS}]+(?P<rest>.+)$")

# `kubectl -n <ns> <verb> <tail>`: kubectl reads a flag anywhere before `--`, so this is
# `kubectl <verb> -n <ns> <tail>`. The namespace is a plain DNS label.
_KUBECTL_NAMESPACE = re.compile(
    rf"^kubectl[{WS}]+(?:-n|--namespace)(?:[{WS}]+|=)(?P<ns>[a-z0-9][a-z0-9.-]*)"
    rf"[{WS}]+(?P<verb>[a-z][a-z-]*)(?P<tail>(?:[{WS}].*)?)$"
)

# One double-quoted word of literal text and `$NAME` references: no `${`, which reaches
# arithmetic, no backslash, no substitution.
_QUOTED_PATH = re.compile(r'"(?:[^"\\`$]|\$[A-Za-z_][A-Za-z0-9_]*)*"')


def _strip_harmless(part: str) -> str:
    """`part` without its `/dev/null` redirects and fd dups, which change no argument."""
    return _FD_DUP.sub("", _DEVNULL_REDIRECT.sub("", part))


def _carries_substitution(text: str, carriers: set[str]) -> bool:
    """True when `text` holds `PLACEHOLDER` or a `$NAME`/`${NAME` reference to a carrier.

    A reference inside single quotes counts too, which only ever refuses more.
    """
    if PLACEHOLDER in text:
        return True
    return any(re.search(rf"\$\{{?{re.escape(n)}(?![A-Za-z0-9_])", text) for n in carriers)


def _placeholder_refusal(
    part: str, raw: str, heredocs: tuple[str, ...], rules: Rules, roots: tuple[str, ...]
) -> str:
    """Why a masked segment holding `PLACEHOLDER` refuses, or "" when it may proceed.

    The placeholder stands for text the judge never sees, so it may be a standalone
    assignment's value, or an argument to an `INERT_COMMANDS` command that writes nothing
    and has no heredoc. A write redirect target is refused because the placeholder would
    pass the scratch-confinement checks as a literal path component. A prefix assignment
    is refused because its value reaches the command's environment. Deny and ask also run
    on the raw segment, since a rule can span the outer text and the substitution.
    """
    if rules.denies(_trim(raw)) or rules.asks(_trim(raw)):
        return "substitution:deny-or-ask"
    words = split_assignments(part)
    if words is None:
        return "substitution:assignment"
    if words.assignments:
        return "" if not words.rest else "substitution:prefix-assignment"
    word = _first_word(part)
    if word == "printf":
        # Inert once its first argument is a literal format: only a first argument can
        # be `-v NAME`, which assigns a variable later segments run under.
        try:
            args = shlex.split(part)[1:]
        except ValueError:
            return "substitution:consumer"
        if not args or args[0].startswith("-") or PLACEHOLDER in args[0]:
            return "substitution:consumer"
    elif word not in INERT_COMMANDS:
        return "substitution:consumer"
    if heredocs or not _redirects_ok(part, roots, scratch_ok=False)[0]:
        return "substitution:redirect"
    return ""


def _git_reads(part: str) -> bool:
    """True when `part` is a git read by `git_readonly` or `gitread.git_read`."""
    try:
        argv = shlex.split(part)
    except ValueError:
        return False
    return git_readonly(argv) or git_read(argv)


@dataclass(frozen=True, slots=True)
class Decision:
    allow: bool
    rule: str
    reasons: tuple[str, ...]


def _trim(s: str) -> str:
    """:137-142. Spaces and tabs only."""
    return s.strip(" \t")


def _first_word(s: str) -> str:
    """`${s%%[[:space:]]*}` (allow-compound-bash.sh:310): the command word.

    Ports a POSIX `[[:space:]]` glob-class match, not IFS splitting, so it reads
    `POSIX_SPACE` rather than `WS`. Fix round 4 kept this on Python's `\\s` as a deliberate
    exception, reasoning that `\\s` ⊇ POSIX space so the port could only split earlier,
    never later. That was true, but it left two classes in play for one bash construct
    (`_OPTION_WORD` ports the sibling line, :309) and the round-4 review found the
    complement inverted there. One constant for the construct is the fix that survives
    the next sweep; the exception did not need to exist.
    """
    return re.split(rf"[{POSIX_SPACE}]", s, maxsplit=1)[0]


def _basename(word: str) -> str:
    return word.rsplit("/", 1)[-1]


def _passed_as_typed(token: str) -> bool:
    """Whether bash passes the whitespace-free `token` as that one word, unchanged."""
    words = bash_words(token) or []
    return len(words) == 1 and words[0].literal and words[0].text == token


_LEAD_IN = re.compile(
    r"(?:(?:time|command|builtin|exec|if|then|elif|else|while|until|do|!|\{)(?:\s+-p)?(?=\s|$)"
    r"|\()\s*"
)
_COMMENTS = re.compile(r"\A(?:\s*#[^\n]*(?:\n|\Z))+")
# A program typed as a plain word, or held in a variable. No allow rule names the second.
_NAMED_PROGRAM = re.compile(
    r"(?!(?:for|select|case|fi|done|esac|function)\b)[\w./~][^\s'\"\\$`()<>{}=]*(?!\S)|\"?[$`]"
)


def commands_in(segment: str) -> set[str]:
    """Each text of `segment` that an allow rule may name: as typed, then with the keywords,
    assignments and wrappers such as `timeout 5` taken off its front one by one. Empty when it
    runs no command, or in a shape this cannot read."""
    text = _COMMENTS.sub("", segment.replace("\\\n", " ")).strip()
    found, before = {text}, None
    while text != before:
        before = text
        bare = _bare_command(text[lead.end() :] if (lead := _LEAD_IN.match(text)) else text)
        text = (unwrap_wrapper(bare) or "").strip()
        found |= {bare, text}
    if not _NAMED_PROGRAM.match(text):
        return set()
    return found | {each.rstrip(" )}") for each in found}


def unwrap_wrapper(segment: str) -> str | None:
    """:181-270. Resolve a segment to the command that will actually execute.

    A segment that is not a wrapper comes back unchanged. None means the argument shape
    could not be read with confidence; the caller MUST defer, never fall back to the
    wrapper's own allow entry. The flag tables are closed: an unknown option is a refusal.
    """
    s = segment
    depth = 0
    while depth < 4:  # `timeout 5 nohup nice cmd` nests; a bound stops a cycle
        depth += 1
        # split() also splits on an embedded newline and Unicode whitespace, where bash
        # `read -a` (the wrapper's tokenizer) reads only the first line. On such a segment
        # the port may unwrap where the bash defers (e.g. `timeout\n5 ls`: bash `read -a`
        # sees one token and defers, split() sees three and can unwrap to `ls`). The
        # segment executes as separate commands either way; slice 3 decides whether the
        # port must match the bash exactly on inputs like this.
        t = s.split()
        n = len(t)
        if n == 0:
            return None
        w = _basename(t[0])
        if w not in WRAPPERS:
            return s
        i = 1
        if w in ("nohup", "setsid"):
            pass
        elif w == "nice":
            while i < n:
                tok = t[i]
                if tok == "-n":
                    i += 2
                    continue
                numeric = len(tok) > 1 and tok[0] == "-" and tok[1].isdigit()
                if numeric or tok.startswith("--adjustment="):
                    i += 1
                    continue
                if tok == "--":
                    i += 1
                    break
                if tok.startswith("-"):
                    return None
                break
        elif w == "timeout":
            # DECIDED (G3, task-8-fix-1-brief.md): verified "no" for can-the-stripped-part-
            # change-what-the-surviving-part-executes, the G1 question applied to this
            # wrapper. `--preserve-status`/`--foreground`/`-v`/`--verbose` take no value at
            # all; `-s`/`--signal=` name a signal to send TIMEOUT's own kill, never a
            # command to exec; `-k`/`--kill-after=` is a duration for the same kill timer.
            # None of timeout(1)'s own flags take a command as an argument or can cause one
            # to execute — only the duration and the command word that follow do, and both
            # stay in the unstripped remainder `unwrap_wrapper` returns for the caller to
            # judge. Unlike VAR=, nothing stripped here can change the surviving command.
            while i < n:
                tok = t[i]
                if tok in ("--preserve-status", "--foreground", "-v", "--verbose"):
                    i += 1
                    continue
                if tok in ("-s", "-k"):
                    i += 2
                    continue
                if tok.startswith("--signal=") or tok.startswith("--kill-after="):
                    i += 1
                    continue
                if tok == "--":
                    i += 1
                    break
                if tok.startswith("-"):
                    return None
                break
            # :218-224. The duration is positional and mandatory.
            if i >= n or not t[i][:1].isdigit():
                return None
            i += 1
        elif w == "env":
            # :225-235 let `env VAR=VALUE... cmd` consume its assignment tokens and hand
            # the bare `cmd` on to be judged alone — origin/main:225-235 (the hook THIS
            # commit retires) has this exact shape TODAY, so it is not a #477-prototype
            # regression the way G1's bare `VAR=value cmd` stripping was.
            #
            # DECIDED (G1's own reasoning, extended — found by testing this fix round,
            # not named in task-8-fix-1-brief.md's text): it is the identical hazard G1
            # exists to close, reached through `env` instead of bare assignment syntax.
            # `env PATH=/tmp ls -la` consumed `PATH=/tmp` and handed `ls -la` to the allow
            # list exactly the way bare `PATH=/tmp ls -la` used to — confirmed against the
            # real pre-cutover snapshot, which also allows `echo hi && env PATH=/tmp ls
            # -la` today. G1's own rationale ("`env` is deliberately absent from the allow
            # list for exactly this reason... this rule reintroduced the same capability
            # through the shell's own assignment syntax") describes this branch word for
            # word. Refusing to unwrap when env carries ANY assignment is a strict
            # NARROWING relative to the bash (python refuses where bash would have
            # allowed), never a widening, so it cannot move G2's ALLOW floor the wrong way
            # — the opposite of G1's own direction, which is why it is safe to fix here
            # rather than file as a separate finding. A bare `env cmd` (no VAR=) carries no
            # assignment and still unwraps normally below. (The loop this replaced could
            # consume several VAR= tokens in a row; refusing on the first means it can
            # never loop more than once, so there is nothing left here to iterate.)
            #
            # `-u NAME`, `-uNAME` and `--unset=NAME` are read past: removing a variable from
            # the environment can only take a setting away, never add a program to run.
            # Every other option still refuses — `-i` (empty environment), `-S` (splits a
            # string into a command), `-C` (changes directory) among them.
            while i < n:
                tok = t[i]
                if tok == "-u" and i + 1 < n and _ENV_NAME.fullmatch(t[i + 1]):
                    i += 2
                elif (tok.startswith("-u") and _ENV_NAME.fullmatch(tok[2:])) or (
                    tok.startswith("--unset=") and _ENV_NAME.fullmatch(tok[8:])
                ):
                    i += 1
                else:
                    break
            if i < n and (t[i].startswith("-") or "=" in t[i]):
                return None
        elif w == "stdbuf":
            while i < n:
                tok = t[i]
                if (len(tok) > 2 and tok[0] == "-" and tok[1] in "ioe") or tok.startswith(
                    ("--input=", "--output=", "--error=")
                ):
                    i += 1
                    continue
                if tok == "--":
                    i += 1
                    break
                if tok.startswith("-"):
                    return None  # includes the separated `-o L` form
                break
        elif w == "xargs":
            while i < n:
                tok = t[i]
                if tok in (
                    "-0",
                    "-r",
                    "-t",
                    "-x",
                    "-p",
                    "--null",
                    "--no-run-if-empty",
                    "--verbose",
                    "--interactive",
                ):
                    i += 1
                    continue
                if tok in ("-n", "-I", "-P", "-d", "-a", "-L", "-s", "-E"):
                    i += 2
                    continue
                if len(tok) > 2 and tok[0] == "-" and tok[1] in "nIPdaLsE":
                    i += 1
                    continue
                if tok.startswith(
                    (
                        "--max-args=",
                        "--replace=",
                        "--max-procs=",
                        "--delimiter=",
                        "--arg-file=",
                        "--max-lines=",
                        "--max-chars=",
                        "--eof=",
                    )
                ):
                    i += 1
                    continue
                if tok == "--":
                    i += 1
                    break
                if tok.startswith("-"):
                    return None  # -e and -l carry OPTIONAL arguments; arity is unknowable
                break
            if i >= n:
                return None  # bare xargs runs echo; there is no command word to judge
        if i >= n:
            return None
        # :262-266. Word splitting above is naive, so a quote among the consumed tokens
        # means the real boundaries are not where they appear. Refuse rather than guess.
        # An expansion among them refuses too: `timeout 5$x ls` can run
        # `timeout 5 sh -c … ls`.
        if not all(_passed_as_typed(tok) for tok in t[:i]):
            return None
        s = " ".join(t[i:])
    return None


def judge_segment(
    part: str,
    rules: Rules,
    roots: tuple[str, ...],
    cwd: str | None,
    cwd_changed: bool,
    project_dir: str = "",
    scratch_ok: bool = False,
    job_dir: str = "",
    agent_id: str = "",
) -> tuple[bool, str]:
    """:286-395, one iteration of the loop. (ok, reason).

    `scratch_ok` admits a `>`/`>>` redirect into a scratch root (`_redirects_ok`) and a
    glob in a scratch rm operand. `judge()` sets it only when no segment of the chain is a
    `LINK_MAKERS` command. `job_dir` is the
    session's $CLAUDE_JOB_DIR, which an rm operand may name (`scratch.rm_confined`).

    `cwd_changed` is H1's gate (task-8-fix-2-brief.md): True when an EARLIER segment in
    the same chain was `cd`/`pushd`/`popd` (`judge()`'s own loop sets it, via
    `_changes_cwd`, after judging each segment in turn). Its consumers below are the
    heredoc-write carve-out and the two worktree cleanup checks (#861), which refuse a
    relative operand once it is set. `project_dir` is the session's CLAUDE_PROJECT_DIR,
    which those two checks require to sit in the same worktree as `cwd`. `agent_id` is the
    hook payload's, set only for a subagent's call; it names the isolation worktree the
    subagent owns (`worktree_scratch.session_root`). Every other check
    in this function judges the segment's own text and is unaffected by where the shell
    happens to be.
    """
    # H2 (task-8-fix-2-brief.md): deny hoisted to the top of this function, ahead of the
    # heredoc-write carve-out below. The carve-out used to return an early `True` before
    # this ran at all, silently bypassing a deny rule that matched the very segment it
    # was vouching for — exactly the exception ":315-319"'s own comment ("no exception
    # below reaches past this") said could not happen. This hoist is allow-set-neutral
    # for every OTHER segment shape: deny already ran ahead of ff-only/curl-rm/ask
    # (:393-430 below), so moving it here only changes its position relative to the
    # redirect and tee checks, and both of those return False unconditionally — so the
    # only possible effect of the hoist is relabelling a `False, "redirect"` or `False,
    # "tee"` as `False, "deny"` when a segment happens to match both; the ALLOW/DEFER
    # boundary itself cannot move. `rules.asks(part)` is deliberately NOT hoisted here:
    # curl_safe/rm_confined are placed "after deny, before ask" on purpose (see the
    # comment at that check below), and hoisting ask would run it ahead of curl/rm too,
    # inverting that documented precedence. The reviewer confirmed no ask rule matches a
    # `cat > path <<'EOF'` segment today, so the heredoc carve-out bypassing ask remains
    # exactly as unreachable as it was before this fix — unlike the deny bypass, it is
    # not being newly closed, only left where it already was.
    if rules.denies(part):
        return False, "deny"

    # dotfiles #702. The allow list grants `awk:*`, and an awk program can run a command
    # (`| getline`, `print | "sh"`, `system()`). The PreToolUse hook denies or asks on
    # those, and an ask reaches this judge as a dialog, so refusing only on its deny would
    # auto-approve the ask. Either kind refuses here. segment_risk finds awk behind a
    # wrapper word too, so the unwrapped target below needs no second call.
    if segment_risk(part):
        return False, "awk-exec"

    # PR #477 (:432-436). A quoted-delimiter heredoc write vetted by heredoc_write_target:
    # allow it here rather than letting it fall into the blanket redirect refusal just
    # below. Confined to a scratch root (delegated to rm_confined on a synthetic
    # `rm <path>`, same reasoning as the curl and rm delegation further down — one
    # scratch-confinement list, one place it can drift) OR to the session's own cwd
    # (_under_session_cwd, PR #477's heredoc_write_ok cwd arm). Any OTHER segment in the
    # chain still has to clear every check on its own; this vouches for the write, not for
    # the rest of the command.
    hw_target = heredoc_write_target(part)
    if hw_target is not None:
        # DECIDED (H1, task-8-fix-2-brief.md): refuse the carve-out outright — for BOTH
        # confinement arms, not only `_under_session_cwd` — once an earlier segment in
        # this chain could have moved the shell's cwd. `_under_session_cwd` compares the
        # write target against the `cwd` the PermissionRequest hook was invoked with,
        # which goes stale the moment an earlier segment runs `cd`; `cd /home/ubuntu/.config
        # && cat > note.txt <<'EOF'` vetted `note.txt` against the SESSION cwd while the
        # shell wrote it relative to `/home/ubuntu/.config` — the guard vetted a path the
        # shell never wrote to. `rm_confined`'s scratch arm has the same shape in kind: it
        # is handed a synthetic `rm <hw_target>`, and a relative target there resolves
        # against a cwd this guard never measured either. (`under_scratch`,
        # checks/scratch.py:79, already refuses a relative path outright today, so that
        # arm is not independently exploitable right now — this gate is not resting on
        # that fact: the two arms are tied to ONE flag on purpose, so a later change that
        # made `under_scratch` lexical-relative-aware, the way F2's docstring warns
        # `_under_session_cwd` itself not to become, would not silently reopen this.)
        #
        # Not resolving `cd` itself — no variable expansion, no `cd -`, no directory
        # stack for `pushd`/`popd` — is deliberate, per the brief: every one of those
        # resolutions is its own fail-open surface, so the whole carve-out fails closed
        # instead once ANY `cd`-like segment has run, full stop. Cost: a prompt on a
        # confined heredoc write that happens to follow an unrelated `cd` in the same
        # chain, even a `cd` back to the original directory — overbroad by construction,
        # never narrowed to "did the net effect move it".
        #
        # DECIDED (dotfiles #513): ONE exemption from that refusal, the shape H1's brief
        # recorded for it — an ABSOLUTE target, judged by the SCRATCH arm only. An
        # absolute path does not depend on cwd, so nothing a `cd` did can move it, and
        # `rm_confined`/`under_scratch` refuse a relative operand outright, so this branch
        # cannot be reached by the target the `cwd_changed` gate exists to protect. The
        # cwd arm (`_under_session_cwd`) stays behind the gate: it compares against the
        # session cwd the hook was invoked with, which is exactly the value a `cd` makes
        # stale. H1 declined this branch as "not clever" at zero gate headroom; it is a
        # widening, which the one-sided replay gate CAN see, and it measured ALLOW 88/1058
        # against the 84 floor — the four recovered rows are the worktree PR/commit-body
        # pattern `cd <worktree> && cat > /tmp/<body> <<'EOF' … rm -f /tmp/<body>`, all
        # under /tmp, and nothing else moved. The distinct rule label keeps the census
        # able to attribute a row to this branch rather than to the plain carve-out.
        #
        # A `cd` that runs inside a PIPELINE stage (`ls | (cd /x; cat) `) executes in a
        # subshell and never relocates the parent shell `cat` runs in — this flag cannot
        # tell the two apart and refuses both, which is the fail-closed direction and is
        # intentional, not a bug to later "fix" by trying to tell them apart.
        if cwd_changed:
            if hw_target.startswith("/") and rm_confined(f"rm {hw_target}", roots):
                return True, "heredoc-write:absolute-after-cd"
            return False, "heredoc-write:cwd-changed"

        # DECIDED (J1/J2, task-8-fix-3-brief.md): refuse the carve-out for BOTH
        # confinement arms when the write target itself carries a shell metacharacter,
        # via the exact tokenizer the scratch arm already runs on it (`scratch.tokenize`)
        # rather than a second, independently-typed character class — so the two arms
        # are provably testing the same "plain path" contract, not two copies that
        # could drift apart later. Measured ALLOW before this gate existed, cwd
        # `/home/ubuntu/server`: `cat > a>/etc/x <<'EOF'` (J1 — the capture
        # `[^\s"']+` in `_HEREDOC_CAT_WRITE` admits `>`; bash tokenizes `a>/etc/x` as
        # `>a` then `>/etc/x`, and the LAST redirect wins, so the guard vets `a>/etc/x`
        # while the shell writes `/etc/x`) and `cat > .${X:-.}/x <<'EOF'` (J2 —
        # `_under_session_cwd` refused a leading `$` only; bash expands `${X:-.}`
        # wherever it sits in the word, turning the target into `../x`). `tokenize`
        # refuses `$` unconditionally, at any position, plus every other shell
        # metacharacter (`;&|<>(){}` backtick `\*?[]`), so both measured inputs now
        # refuse here, before either arm runs. `rm_confined`'s own tokenization of
        # `f"rm {hw_target}"` already refused both on the scratch arm (the same
        # characters are in its `_SPECIAL` set); this closes the identical gap in
        # `_under_session_cwd`, which had no metacharacter check of its own. Floor-
        # neutral, on two different kinds of evidence for two different claims: the brief
        # verified all 17 corpus rows riding this carve-out are free of `>`, `<`, `$`, `\`
        # and backtick specifically (task-8-fix-3-brief.md); `tokenize` refuses a larger
        # set than that (also `;&|(){}*?[]~` and bare CR/LF), which the brief's own
        # evidence does not cover — that wider claim rests instead on re-running the
        # replay gate after this change and reading ALLOW 84/1058 unchanged, not on an
        # inspection of the 17 targets against the full `_SPECIAL` set.
        if tokenize(hw_target) is None:
            return False, "heredoc-write:special-char"

        if rm_confined(f"rm {hw_target}", roots) or _under_session_cwd(hw_target, cwd):
            return True, "heredoc-write"
        return False, "heredoc-write:unconfined"

    # :293-300. Redirection turns an allow-listed reader into a writer. /dev/null and fd
    # dups are the harmless cases and are everywhere in diagnostics; a write into a scratch
    # root is the third (`_redirects_ok`). The gate reads the quote-masked text, so a `>`
    # inside quotes is an argument, not a redirect.
    if not _redirects_ok(part, roots, scratch_ok)[0]:
        return False, "redirect"
    # The ff-only arm below reads its ref off the unmasked text, as it always has.
    redir = _FD_DUP.sub("", _DEVNULL_REDIRECT.sub("", part))

    # :302-313. tee writes every path it is handed. Judge the command WORD, not a glob
    # over the segment: `tee /usr/bin/tee` must not look harmless.
    teed = _DEVNULL_WORD.sub("", _OPTION_WORD.sub("", part))
    teecmd = _first_word(teed)
    if _basename(teecmd) == "tee" and teed != teecmd:
        return False, "tee"

    # :321-341. The one ask-listed segment named as safe here: `git merge --ff-only <ref>`
    # with exactly one ref that does not look like an option, read off the
    # redirect-stripped form because nearly every real call carries `2>&1`.
    #
    # K3 (task-8-fix-4-brief.md): considered for the `WS` sweep and decided KEEP `\s`
    # here — this is a PRESENCE check gating a REFUSAL ("approve only if NO whitespace
    # character is found anywhere in ffref"), not a boundary a match gets stripped
    # across. Every regex `WS` replaces elsewhere on this path is the opposite shape: a
    # boundary that gets CONSUMED so the matched span is treated as harmless and
    # approved — broadening `\s` there widens what gets silently stripped, which is the
    # K1/K2 fail-open. Here broadening `\s` only WIDENS the set of characters that
    # trigger a refusal, which is strictly the safe direction; narrowing it to `WS` would
    # do the opposite — a ref carrying a literal `\r`/`\f`/`\v`/Unicode space no longer
    # trips `re.search`, so it would newly qualify as "no whitespace" and get approved.
    # That ref cannot smuggle a second command the way K1's heredoc delimiter did (this
    # segment is already fully isolated by `segment.py` before `judge_segment` ever sees
    # it, and `git`'s own ref-name validation forbids the ASCII control characters this
    # would admit), so the failure mode if it slipped through would be git refusing an
    # unresolvable ref name, not a hidden command — but there is no correctness reason to
    # take even that on, so this one keeps the wider, more-conservative `\s`.
    #
    # The ref is read as bash expands it: `$r`, `"$r"`, `{a,-sx}` and `*` can each put an
    # option where the one ref stands, and `-s<strategy>` runs `git-merge-<strategy>`.
    if part.startswith("git merge --ff-only "):
        ffref = _trim(redir.removeprefix("git merge --ff-only "))
        ref = bash_words(ffref) or []
        one_ref = len(ref) == 1 and ref[0].single and not ref[0].dash
        if one_ref and not re.search(r"\s", ffref):
            return True, "ff-only"

    # :343-348,:353. A provably-safe curl or a confined rm each resolve their own ask
    # rule. These two, and only these two, are delegated to from inside
    # allow-compound-bash.sh's own per-segment loop (safe_curl_ok/safe_rm_ok), so they stay
    # a judge_segment arm. The other standalone-hook ports (remote/git-reset)
    # moved to whole-command arms in judge() (fix round 1, F0) — they were never delegated
    # to from inside this loop in the bash either, so wiring them here let a segment inside
    # a chain (e.g. `cd /tmp && git reset --hard origin/master`) earn a grace the bash
    # standalone hook only ever gives a command that is its own entire, single-segment
    # local invocation. After deny, before ask: where allow-safe-curl.sh/allow-safe-rm.sh
    # sit relative to this hook.
    word = _basename(_first_word(part))

    # `runlog NAME -- COMMAND` and `redproof REF PATH -- COMMAND` run COMMAND and add one
    # bounded side effect of their own, so each is judged as exactly COMMAND, the way `git -C`
    # is judged as `git` (claude_guard.wrapped). A call that does not parse gets no opinion,
    # and neither does one whose own words bash may change.
    if word in WRAPPED_TOOLS:
        inner = wrapped_inner(part)
        if inner is None:
            return False, f"{word}-unreadable"
        return judge_segment(
            inner, rules, roots, cwd, cwd_changed, project_dir, scratch_ok, job_dir, agent_id
        )

    # `git -C <path> <rest>` is `git <rest>` run in `<path>`, so it is judged as exactly
    # that: every check below, the deny and ask rules included, sees `git <rest>`, and the
    # cwd-sensitive worktree checks see `<path>` as the cwd. The path must be a plain word.
    # A relative one after a `cd` resolves against a directory this judge never measured,
    # so the checks get no cwd at all and refuse what depends on one.
    dash_c = _GIT_DASH_C.match(part) if word == "git" else None
    if dash_c:
        path = dash_c.group("path")
        rest = f"git {dash_c.group('rest')}"
        if tokenize(path) != [path]:
            # A double-quoted word holding only literal text and `$NAME` references names
            # one directory this judge cannot resolve: quoted, it neither word-splits into
            # more global options nor globs. That is enough for a read, which does the same
            # thing in any directory, so the rest must pass a read check rather than the
            # allow list (`Bash(git log:*)` also grants `--output=`). The cwd-sensitive
            # checks get no cwd and refuse.
            if not (_QUOTED_PATH.fullmatch(path) and _git_reads(_strip_harmless(rest))):
                return False, "git-C-unreadable"
            return judge_segment(
                rest, rules, roots, None, cwd_changed, project_dir, scratch_ok, job_dir, agent_id
            )
        if path.startswith("/"):
            git_cwd = path
        elif cwd is not None and not cwd_changed:
            git_cwd = os.path.join(cwd, path)
        else:
            git_cwd = None
        return judge_segment(
            rest, rules, roots, git_cwd, cwd_changed, project_dir, scratch_ok, job_dir, agent_id
        )

    # The allow, deny and ask rules name kubectl's verb first (`kubectl logs:*`,
    # `kubectl delete:*`), so a namespace flag ahead of the verb is moved behind it.
    namespaced = _KUBECTL_NAMESPACE.match(part) if word == "kubectl" else None
    if namespaced:
        verb, ns, tail = namespaced.group("verb", "ns", "tail")
        return judge_segment(
            f"kubectl {verb} -n {ns}{tail}",
            rules,
            roots,
            cwd,
            cwd_changed,
            project_dir,
            scratch_ok,
            job_dir,
            agent_id,
        )

    if word == "curl" and curl_safe(part):
        return True, "curl-check"
    if word == "rm" and rm_confined(part, roots, job_dir, globs=scratch_ok, links=not scratch_ok):
        return True, "rm-check"

    # dotfiles #861, #864 and #1023. The same ask rules (`rm:*`, `git restore:*`,
    # `git clean:*`, `git stash drop:*`) resolved for cleanup inside the session's own
    # worktree, which a headless session otherwise cannot run.
    if word == "rm" and worktree_rm_safe(part, cwd, cwd_changed, project_dir, agent_id):
        return True, "worktree-rm-check"
    if word == "git" and worktree_restore_safe(part, cwd, cwd_changed, project_dir, agent_id):
        return True, "worktree-restore-check"
    if word == "git" and worktree_git_rm_safe(part, cwd, cwd_changed, project_dir, agent_id):
        return True, "worktree-git-rm-check"
    if word == "git" and worktree_clean_safe(part, cwd, cwd_changed, project_dir, agent_id):
        return True, "worktree-clean-check"
    if word == "git" and worktree_stash_drop_safe(part, cwd, cwd_changed, project_dir, agent_id):
        return True, "worktree-stash-drop-check"

    # server #1898. The per-segment twin of judge()'s two whole-command remote arms, so an
    # ssh/hl stage can sit in a LOCAL pipeline — `ssh host docker ps | head -3` — with every
    # other stage judged on its own (an allow-list `head`, here). The whole-command arms
    # self-refuse that shape (readonly_remote_safe by segment count, trusted_host_safe by
    # its `|` scan), which is what kept a destructive `&& …` tail from riding in on a
    # read-only first segment; a segment reaches this line only after `rules.denies` above
    # and the separator/heredoc refusals in judge(), and the tail is judged as its own
    # segment, so the same protection holds here. This arm is what let the server repo
    # retire its own PermissionRequest shim (`auto-approve-remote-ssh.sh`), which walked
    # the pipeline itself. A `2>&1` / `2>/dev/null` word is stripped first: the LOCAL shell
    # consumes it, it merges or drops stderr and nothing more, and both checks refuse a raw
    # `>` otherwise.
    if word in ("ssh", "hl"):
        remote_part = _STDERR_SINK_WORD.sub("", part)
        if readonly_remote_safe(remote_part):
            return True, "remote-readonly-check"
        # A trusted host's payload can still be a homelab write that must reach the user.
        if trusted_host_safe(remote_part) and homelab_deploy.route(remote_part) is None:
            return True, "trusted-host-check"

    # :359-363.
    if rules.asks(part):
        return False, "ask"

    # :365-372. Honour the allow list as written before unwrapping, or a narrowed rule
    # such as `/usr/bin/env bash --version` becomes unreachable.
    if _allow_listed(rules, part):
        return True, "allow-list"

    # A git read the allow list cannot express as a prefix: `git grep` executes a pager
    # command under `-O`, so `Bash(git grep:*)` would approve that too. The read-only
    # classifier's git guard refuses `-O`, `--open-files-in-pager`, `--output` and `-c`,
    # and admits only its read-only subcommands.
    if word == "git":
        try:
            if git_readonly(shlex.split(part)) and not guard_misreads(part):
                return True, "git-readonly-check"
        except ValueError:
            pass
        # A read whose subcommand writes under other arguments (gitread.READ_SUBCOMMANDS).
        # Its argv is read off the redirect-stripped text, so a trailing `2>&1` is not
        # counted as an argument.
        try:
            if git_read(shlex.split(redir)) and not guard_misreads(redir):
                return True, "git-read-check"
        except ValueError:
            pass
        # Branch switching, merging and rebasing that the reflog recovers, in a checkout this
        # caller owns, which no prefix rule can separate from the pathspec, discard and
        # strategy forms (git_branch.py).
        try:
            argv = shlex.split(redir)
        except ValueError:
            argv = []
        if checkout_branch_safe(argv, cwd, cwd_changed, project_dir, agent_id):
            return True, "git-checkout-check"
        if merge_safe(argv, cwd, cwd_changed, project_dir, agent_id):
            return True, "git-merge-check"
        if rebase_safe(argv, cwd, cwd_changed, project_dir, agent_id):
            return True, "git-rebase-check"

    # :374-378.
    target = unwrap_wrapper(part)
    if target is None:
        return False, "wrapper-unreadable"
    if target == part:
        return False, "unlisted"

    # :380-387. The unwrapped command earns the same deny/ask scrutiny.
    if rules.denies(target) or rules.asks(target):
        return False, "wrapper-target-deny-or-ask"
    wrappers = part.split()[: len(part.split()) - len(target.split())]
    via_xargs = any(_basename(w) == "xargs" for w in wrappers)
    if not _allow_listed(rules, target, unseen_arguments=via_xargs):
        return False, "wrapper-target-unlisted"
    return True, f"wrapper:{target}"


def judge(
    command: str,
    rules: Rules,
    roots: tuple[str, ...],
    cwd: str | None,
    project_dir: str = "",
    job_dir: str = "",
    agent_id: str = "",
) -> Decision:
    # DECIDED: D2 (docs/specs/2026-09-06-claude-guard-design.md, Decisions — "a single
    # segment is judged like a chain"). This used to be a literal-substring eligibility
    # gate — `if "&&" not in command and ";" not in command and "|" not in command: return
    # Decision(False, "not-compound", ())` — a faithful port of
    # allow-compound-bash.sh:51-59. Removed: a bare `rm -f /tmp/x` now reaches the same
    # checks a chained one does, and the segmenter already treats a bare newline as a
    # separator on its own, so this one deletion also admits a newline-only chain — both
    # were the standing `not-compound` bash_only row in the slice's shadow census (PR
    # #487). A command matching no check and no allow/deny/ask entry still returns "no
    # opinion" (segment:N:unlisted, below) — nothing here ever returns "deny".
    #
    # The reviewer enumerated what D2 newly allows that no bash hook allows, all measured
    # (fix round 1, finding 7) — an expected widening, not a regression, for the
    # post-cutover census to tell apart. The last entry is NOT a D2 widening — it has
    # nothing to do with single-segment judging — but an absent bash oracle; it is
    # recorded in the same place because it produces the same symptom, a python_only row
    # the census must not chase as a disagreement:
    #   git merge --ff-only origin/main   the compound hook's ask-list carve-out (:324-328
    #                                      below), now reachable bare
    #   timeout 5 ls                      bare wrapper unwrapping (unwrap_wrapper)
    #   git status / ls -la               a bare allow-list match
    #   a quoted-delimiter heredoc write   PR #477's own eligibility widening admits it too
    #   a clean `git reset --hard <ref>`   clean_reset_safe has NO deployed bash oracle at
    #                                      all — allow-clean-reset.sh is absent from the
    #                                      hooks dir because PR #474 is unmerged, so every
    #                                      `rule=git-reset-check` row in the post-cutover
    #                                      census reads `python_only` by construction, not
    #                                      as a disagreement to chase
    # The dangerous populations stay closed: deny, ask, the whole-glob deny/ask check
    # below, substitution, and the bare `&` separator all still run for a single segment,
    # and a bare unlisted command still returns Decision(False, "segment:0:unlisted", …) —
    # nothing here ever returns "deny".

    # F0 (fix round 1, findings 3/6/7). readonly_remote_safe, trusted_host_safe and clean_reset_safe
    # port THREE STANDALONE PermissionRequest hooks (allow-readonly-remote.sh,
    # allow-daniel-server.sh, allow-clean-reset.sh) — none of them is delegated to from inside
    # allow-compound-bash.sh's own segment loop (only curl and rm are, :117-122, :130-135), so they
    # belong here, tried against the WHOLE, unsegmented `command` — the harness invokes each of the
    # real standalone hooks against the full raw command the same way, independent of what
    # allow-compound-bash.sh's own loop concludes. No `word == …` prefilter guards these calls: each
    # check parses the whole command itself and is the one place that gets to decide whether it
    # applies — a prefilter keyed on the chain's first segment (a segment-loop optimisation that
    # does not transfer here) would skip e.g. clean_reset_safe on a command carrying an unrelated
    # prefix. Each of the three already self-refuses a compound shape on its own terms —
    # readonly_remote_safe and clean_reset_safe via segment.parse's own segment count,
    # trusted_host_safe via its own local-split-risk character scan — so e.g. `ssh daniel-server
    # uptime && rm -rf /` cannot ride in on the first segment being provably read-only. curl and rm
    # need no equivalent arm here: confirmed directly against the bash oracles, not just their
    # Python ports — allow-safe-curl.sh:107/allow-safe-rm.sh:88 each refuse an unquoted
    # `;`/`&`/`|`/`(`/`$`/backtick/etc. inside their own tokenizer's unquoted- state case, before
    # any curl/rm-specific logic runs, so neither bash hook can ever say "allow" for a chained
    # command in the first place — curl_safe/rm_confined carry the identical refusal
    # (checks/curl.py, checks/scratch.py's tokenize). So for a bare, one-segment command the
    # existing per-segment delegation in judge_segment below reaches the identical verdict a
    # whole-command arm would — adding one would be a no-op.
    # Fix round 1, finding 6: two distinct rule labels, not one shared `remote-check`.
    # D1 ruled readonly_remote_safe/trusted_host_safe are two separate checks (no host
    # filter in allow-readonly-remote.sh, no verb table in allow-daniel-server.sh,
    # different outer parsers); summarize() buckets python_only_rules by `rule` while the
    # bash side records `bash_hook` distinctly, so a shared label re-collapses exactly the
    # pair the census needs apart — a disagreement could not be attributed to either check
    # without re-running the command.
    if readonly_remote_safe(command):
        return Decision(True, "remote-readonly-check", ())
    if trusted_host_safe(command) and homelab_deploy.route(command) is None:
        return Decision(True, "trusted-host-check", ())
    if clean_reset_safe(command, cwd):
        return Decision(True, "git-reset-check", ())

    # DECIDED: the three whole-command arms above run BEFORE whole_glob_defer, deliberately
    # — a real PermissionRequest hook is a separate, independent registration from
    # allow-compound-bash.sh and never consults its deny/ask glob list at all, so a
    # command one of the three would allow is not filtered through that list in the
    # deployed chain either. Placing them after whole_glob_defer would be stricter than
    # the bash, not a faithful port.

    # :277-281.
    if rules.whole_glob_defer(command):
        return Decision(False, "whole-glob", ())

    # :402-403. The segmenter's refusal is a refusal, never a skip.
    parsed = parse(command)
    if not parsed.ok:
        return Decision(False, parsed.status, ())

    # :404-428. Three things stay conservative on purpose: a substitution is judged only
    # through `substitution.mask` (below); a heredoc body is never scanned for one, so any
    # heredoc stays unjudgeable UNLESS it is one of two carve-outs vetted on their own
    # terms — PR #477's quoted-delimiter `cat > path`/`cat >> path` write
    # (heredoc_write_target, judged for real in judge_segment below), or a Python program
    # read from the heredoc (python_heredoc_prefix, whose prefix the segment loop judges in
    # the segment's place); and a bare `&` still never reached judge()
    # under the old splitter, backgrounding glued the next command onto the previous
    # one's approval and judge() cannot tell whether it finishes first. A newline is no
    # longer in that population (PR #477): outside a heredoc body it is exactly `;` to the
    # shell.
    #
    # A substitution's inner command is judged as a command of its own, with no cwd: it
    # runs wherever an earlier `cd` in the chain left the shell, which this judge does not
    # track, so every cwd-sensitive check refuses inside it. The outer command is then
    # judged with each substitution replaced by `PLACEHOLDER`, and the segment loop below
    # limits where the placeholder may sit (see `substitution`'s module docstring).
    raw_segments = parsed.segments
    if parsed.substitutions:
        masked = mask(command)
        if masked is None:
            return Decision(False, "unjudgeable:substitution", ())
        for k, inner in enumerate(masked.inner):
            d = judge(inner, rules, roots, None, project_dir, job_dir)
            if not d.allow:
                return Decision(False, f"substitution:{k}:{d.rule}", d.reasons)
        parsed = parse(masked.command)
    last = len(parsed.segments) - 1
    for i, seg in enumerate(parsed.segments):
        # DECIDED (K1, task-8-fix-4-brief.md): this refusal's soundness rests on
        # `parse()`'s heredoc delimiter and `heredoc_write_target()`'s regex AGREEING on
        # where a quoted delimiter's word ends — if the segmenter computes a SHORTER
        # delimiter than the one `_HEREDOC_CAT_WRITE` (and bash) would read off the same
        # text, the segmenter absorbs everything up to end-of-input (including a later,
        # unjudged segment) into `seg.heredocs` and never surfaces it as a segment of its
        # own, while the regex below still matches the now-truncated `seg.text` and
        # returns a `path`, so this `is None` check never fires and the hidden segment
        # rides through unjudged. Measured: `cat > note.txt <<'EOF'\r\nhi\nEOF\r\nmkdir
        # pwned\n` — bash closes the heredoc at the literal `EOF\r` line; before this
        # round, `parse()` computed delim `"EOF"` (no line matches it, so it swallowed
        # `mkdir pwned` into the body) while `_HEREDOC_CAT_WRITE`'s `\s*$` matched the
        # trailing `\r` and returned `path="note.txt"` anyway. Fixed on BOTH sides this
        # round precisely so this check does not depend on a single regex being strict
        # enough — see the K1 comment beside `_HEREDOC_CAT_WRITE` and the one beside the
        # quoted-delimiter branch in `segment.py` for the two independent fixes this
        # relies on now, per the two-copies-drift hazard the J1/J2 marker above names.
        if (
            seg.heredocs
            and (not all(seg.heredoc_quoted) or heredoc_write_target(_trim(seg.text)) is None)
            and python_heredoc_prefix(_trim(seg.text), seg.heredocs) is None
        ):
            return Decision(False, "unjudgeable:heredoc", ())
        if i < last and seg.sep == "&":
            return Decision(False, "unjudgeable:separator", ())

    # The hook's $CLAUDE_JOB_DIR stands for the shell's only while nothing in the command
    # can set it: an assignment, `export`, `read`, `for` or `unset` all name it bare.
    if _JOB_DIR_NAMED_BARE.search(command):
        job_dir = ""

    reasons: list[str] = []
    # H1 (task-8-fix-2-brief.md). True once a `cd`/`pushd`/`popd` segment has been judged
    # `ok` earlier in THIS chain — set after judging each segment, never before, so a
    # `cd` segment itself is still judged against its own cwd. Threaded into
    # `judge_segment` to gate the heredoc-write carve-out; see the DECIDED marker there.
    cwd_changed = False
    moved = False
    # A scratch redirect is vetted against the filesystem as it is now, so it is admitted
    # only when no segment of the chain can put a link at its target first (LINK_MAKERS).
    scratch_ok = not any(_makes_links(_bare_command(_trim(seg.text))) for seg in parsed.segments)
    # `worktree_stash_drop_safe` judges a drop against the stash stack as it is now, so its
    # grant holds only when nothing else in the command can change that stack first: no
    # other segment names `stash`, and no loop can run the drop twice (dotfiles #1023).
    stash_segments = sum(_STASH_WORD.search(seg.text) is not None for seg in parsed.segments)
    looped = any(_loop_command(_trim(seg.text), roots, scratch_ok)[1] for seg in parsed.segments)
    # `session_root` can take ownership from the worktree's git lock, which the agent can
    # write, so no worktree cleanup grant holds in a command that can write it first.
    names_lock = _LOCK_WORD.search(command) is not None

    # Names a standalone assignment or a `for` loop set from a substitution. A later `$NAME`
    # carries the substitution's output as surely as the placeholder does, so it is held
    # to the same placeholder rules. Without this, `A=$(cat f); git push $A` would put
    # unseen text where only literal text could reach before.
    carriers: set[str] = set()

    def refuse(i: int, reason: str) -> Decision:
        reasons.append(reason)
        return Decision(False, f"segment:{i}:{reason}", tuple(reasons))

    for i, seg in enumerate(parsed.segments):
        # After a `cd` into the session worktree (`_cd_to_session_worktree`), a segment
        # behind any separator but `&&` runs even when the `cd` failed, in a directory this
        # judge never measured.
        if moved and parsed.segments[i - 1].sep != "&&":
            cwd_changed = True
        part = _trim(seg.text)
        if not part:
            continue
        if seg.heredocs:
            part = python_heredoc_prefix(part, seg.heredocs) or part
        loop_for = _LOOP_FOR.match(part)
        if loop_for and _carries_substitution(loop_for.group("tail") or "", carriers):
            carriers.add(loop_for.group("name"))
        command, loop_reason = _loop_command(part, roots, scratch_ok)
        if command is None:
            return refuse(i, loop_reason)
        if not command:
            reasons.append(loop_reason)
            continue
        part = command
        # PR #477. A `set -...`/`set -o ...` segment is an option to the CURRENT shell, not
        # a command of its own — it takes no action and earns no allow entry, so it is
        # skipped rather than judged.
        if _is_set_options(part):
            continue
        if _carries_substitution(part, carriers):
            reason = _placeholder_refusal(part, raw_segments[i].text, seg.heredocs, rules, roots)
            if reason:
                return refuse(i, reason)
            words = split_assignments(part)
            if words is not None and words.assignments and not words.rest:
                carriers.update(a.name for a in words.assignments)
        # DECIDED (G1, task-8-fix-1-brief.md; narrowed 2026-10-20): a leading `VAR=value`
        # used to refuse outright, because an assignment can change what the REST of the
        # segment executes (`PATH=/tmp ls -la` resolves `ls` from the attacker path;
        # `LD_PRELOAD=/tmp/x.so git status` loads an arbitrary `.so`;
        # `GIT_SSH_COMMAND=/tmp/x git fetch origin` execs `/tmp/x`), and no denylist of
        # dangerous names is complete. That reasoning stands, and G1 named the way out: a
        # narrow, evidence-based ALLOWLIST, designed from the census its own rule label made
        # possible. `claude_guard.assignments` is that allowlist, built from a 14-day
        # transcript census; its docstring has the two policies (prefix and standalone)
        # and why each is safe. A literal value is required either way. Anything off the
        # allowlist still refuses here under the same `assignment` label.
        words = split_assignments(part)
        if words is None:
            return refuse(i, "assignment")
        if words.assignments:
            if not words.rest:
                if not all(standalone_name_ok(a.name) for a in words.assignments):
                    return refuse(i, "assignment")
                reasons.append("assignment:standalone")
                continue
            if not prefix_ok(words.assignments):
                return refuse(i, "assignment")
            if rules.denies(part) or rules.asks(part):
                return refuse(i, "assignment:deny-or-ask")
            part = words.rest
        ok, reason = judge_segment(
            part, rules, roots, cwd, cwd_changed, project_dir, scratch_ok, job_dir, agent_id
        )
        if reason == "worktree-stash-drop-check" and (stash_segments > 1 or looped):
            ok, reason = False, "worktree-stash-drop:stack-changes"
        if reason in _WORKTREE_GRANTS and names_lock:
            ok, reason = False, "worktree:lock-named"
        reasons.append(reason)
        if not ok:
            return Decision(False, f"segment:{i}:{reason}", tuple(reasons))
        if _changes_cwd(part) and not _cd_stays(part, cwd):
            target = _cd_to_session_worktree(part, project_dir, agent_id)
            # Behind `||` the `cd` may be skipped while the rest still runs, and behind `|`
            # it runs in a subshell, so either way the shell may never reach `target`.
            reached = i == 0 or parsed.segments[i - 1].sep in ("&&", ";", "newline")
            if target and reached and not cwd_changed:
                cwd = target
                moved = True
            else:
                cwd_changed = True
    return Decision(True, "allow", tuple(reasons))
