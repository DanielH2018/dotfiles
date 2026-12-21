"""block-dangerous-bash.sh, ported rule for rule.

Every function below cites the line range of home/private_dot_claude/hooks/
executable_block-dangerous-bash.sh it reproduces (`:NNN`), and every message is the bash's,
verbatim: the harness shows the deny reason to the model, so a changed message is a changed
behaviour.

Three subjects, as the bash has them (:238-317):

    scan     SCAN — the whole command normalised: escaped separators dropped, quoted
             separators dropped unless a re-parse vector is present, newline/tab/backslash
             collapsed to a space, quote characters removed. Heredoc bodies are IN it, except
             a body `deny` strips because it is only stored (`_without_stored_heredocs`).
    scanset  BDB_SCANSET — SCAN, then one normalised line per segment.parse segment and per
             substitution body. The command-position-anchored families read this, so a
             command after a newline is in command position. Not the bash's: one more line
             per line of a heredoc body that a shell, make, a scheduler or an interpreter
             may run as commands (`_heredocs_run_as_lines`). A body fed to anything else
             is data, and so is a Python program that starts no process.
    segset   BDB_SEGSET — the same set without SCAN, for the pair rules that need both halves
             from ONE command. When the parse refuses, both collapse to SCAN alone, which is
             the bash's degradation path: a refusal lands on the whole-string rules, never on
             nothing (:313-317). This is the ONE place the package's "a refusal is never a
             skip" contract reads differently, and it is deliberate: the bash does not ask on
             an unbalanced quote (tests/hooks/block-dangerous-bash-normalization.test.js,
             "a command cmd_parse refuses still gets the whole-string rules"), and this slice
             is a port.

Rules that read the raw command (`sc.command`) rather than SCAN do so because the bash does
(`bdb_re "$COMMAND"`): the substitution-download, fork-bomb, kill-by-substitution, disk-wipe
and protected-file-write arms.

The regexes are the bash's EREs with two textual substitutions (`_ere`): `[:space:]` → `\\s`
and `[:alnum:]` → `a-zA-Z0-9`, both inside bracket expressions where Python has no POSIX
classes. `\\b` and `\\s` are the same GNU extensions in both engines. ERE's leftmost-longest
rule and Python's leftmost-first differ only in WHICH match is chosen, never in whether one
exists, and every use here is a boolean search. SECRET_PATHS is the one exception: its
`.env` branch carries a Python lookahead that has no ERE form (#861).

Two rules are not the bash's. `sudo_boundary` is new (dotfiles #863): it refuses sudo at any
command position except one wrapper line, on every host. The other: the bash upgraded a
`--force`/`-f` push to a feature branch into `--force-with-lease` and allowed it;
`force_push_flag` denies it instead (dotfiles #701), so this hook and the settings deny
rules state one intent.

Two rules have changed since the bash in ways that reach their messages. `pipe_to_shell`
judges each pipeline stage rather than the whole string, so a `|sh` quoted in an argument
that no stage runs as shell is allowed, and its message names an alternative (dotfiles
#801). `secret_readers` drops exclude arguments before it matches, and both secret-read
denials name the words that matched, with the exclude arguments for a recursive search
(dotfiles #802).
"""

import fnmatch
import functools
import io
import itertools
import os
import posixpath
import re
import shlex
import shutil
import tokenize
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import NamedTuple

from claude_guard import secret_table
from claude_guard.checks import cli_verbs, program_options, sed
from claude_guard.checks.cli_verbs import cli_verb
from claude_guard.checks.program_options import program_option
from claude_guard.checks.sed import sed_risk
from claude_guard.gitargv import (
    GLOBALS_RE,
    PUSH_SUBCOMMANDS,
    Invocation,
    canonical_lines,
    config_writes,
    invocations,
    remote_add_mirrors_push,
    subcommand_at,
)
from claude_guard.gitread import config_read
from claude_guard.inert_python import (
    SHELL_STARTUP_FILES,
    call_arguments,
    calls_are_all_literal,
    inert,
    literal_words,
    names_data_file,
    read_only,
)
from claude_guard.inert_shell import (
    printed,
    runs_none_of_its_words,
    segment_reads_or_prints,
    segment_runs_no_word,
)
from claude_guard.rules import load_rules
from claude_guard.segment import (
    Parsed,
    Segment,
    Span,
    mask_substitutions,
    parse,
    substitution_spans,
)


@dataclass(frozen=True, slots=True)
class Verdict:
    kind: str  # "deny" | "ask" | "allow" | "none"
    rule: str  # a fixed literal, never text from the command
    reason: str  # the message the bash prints; "" for allow and none


NONE = Verdict("none", "", "")


# --- the matchers (:74-106, :326-335) --------------------------------------------------------


def _ere(pattern: str) -> str:
    return pattern.replace("[:space:]", r"\s").replace("[:alnum:]", "a-zA-Z0-9")


_compiled: dict[tuple[str, bool], re.Pattern[str]] = {}


def _pattern(pattern: str, icase: bool) -> re.Pattern[str]:
    key = (pattern, icase)
    p = _compiled.get(key)
    if p is None:
        p = re.compile(_ere(pattern), re.IGNORECASE if icase else 0)
        _compiled[key] = p
    return p


def bdb_re(subject: str, pattern: str, icase: bool = False) -> bool:
    """:74-94. grep is LINE-oriented: `^`/`$` anchor at every line and no match crosses a
    newline. The bash loop splits on newlines to reproduce that; so does this."""
    p = _pattern(pattern, icase)
    return any(p.search(line) for line in subject.split("\n"))


def bdb_rei(subject: str, pattern: str) -> bool:
    """:98-106, the `grep -qiE` arm."""
    return bdb_re(subject, pattern, icase=True)


def bdb_re_pair(lines: str, re1: str, re2: str) -> bool:
    """:326-335. Both patterns must match the SAME member of the set."""
    return any(bdb_re(line, re1) and bdb_re(line, re2) for line in lines.split("\n"))


# --- normalisation (:108-236) ----------------------------------------------------------------

# :211. Whole-string, not per line — the bash tests it with a bare [[ =~ ]].
_REPARSE = re.compile(
    _ere(
        r"(\$\(|`|<\(|>\(|<<|(^|[^[:alnum:]_])(eval|exec|source|xargs|env|sudo|doas|nohup|"
        r"timeout|watch|nice|parallel|make|find|ssh|hl|scp|sh|bash|zsh|ksh|dash|csh|tcsh|fish|"
        r"ash|mksh|pdksh|yash|osh|xonsh|elvish|nu|python|python2|python3|perl|ruby|node|deno|"
        r"bun|lua|php|tclsh|Rscript|julia|expect|osascript|awk|gawk|mawk|busybox)"
        r"([^[:alnum:]_]|$))"
    )
)


def _drop_quoted_separators(s: str) -> str | None:
    """:155-177. Delete `;` `&` `|` that sit inside a quoted region. Returns None when a quote
    is unbalanced — nothing can be proven, so the caller keeps the string untouched. A
    backslash outside single quotes escapes the next character; inside them it escapes
    nothing."""
    out: list[str] = []
    last = 0
    q = ""
    i = 0
    n = len(s)
    while i < n:
        c = s[i]
        if c == "\\":
            i += 1 if q == "'" else 2
            continue
        if c in "\"'":
            if q == "":
                q = c
            elif q == c:
                q = ""
            i += 1
            continue
        if c in ";&|" and q != "":
            out.append(s[last:i])
            last = i + 1
        i += 1
    if q:
        return None
    out.append(s[last:])
    return "".join(out)


def normalize(s: str) -> str:
    """:216-236. `\\\\` becomes two spaces FIRST so an escaped backslash cannot pair with the
    separator after it (:124-130); then the escaped separators go; then, when the string has
    a quote and names no re-parse vector, the quoted separators go; then newline, tab and
    backslash collapse to a space and the quote characters are deleted."""
    s = s.replace("\\\\", "  ")
    s = s.replace("\\|", "").replace("\\;", "").replace("\\&", "")
    if ('"' in s or "'" in s) and not _REPARSE.search(s):
        dropped = _drop_quoted_separators(s)
        if dropped is not None:
            s = dropped
    s = s.replace("\n", " ").replace("\t", " ").replace("\\", " ")
    return s.replace('"', "").replace("'", "")


# --- the scan set (:238-317) -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Scan:
    command: str
    scan: str
    scanset: str
    segset: str
    parsed: bool
    # Every git invocation the parsed segments run, read by claude_guard.gitargv (#709).
    gits: tuple[Invocation, ...] = ()
    # Each physical line of the command, normalized on its own. `normalize` joins lines with
    # a space, which hides a command that starts a line: a heredoc body that runs
    # `sops -d …`, or one that follows a newline. The decrypt rules read this too (#861).
    lines: str = ""


# The gap between two string literals of an argument list: `'git', 'push'`, and the
# `'git', ['push'` of node's `execFileSync`. A quote may be escaped for the shell (`\"`),
# the next literal may carry a prefix (`b'push'`), and whitespace or a `#` or `//` comment
# may sit anywhere in the gap. A comment ends at a real newline, and may hold the text
# `\n` and quotes. Failing that, it ends at the two characters `\n`, as a line does in a
# `$'…'` program, where `\\` is an escaped backslash.
_GAP_FILL = r"(?:\s|\\[nrt]|(?:#|//)(?:[^\n]*\n|(?:\\\\|(?!\\n)[^\n])*\\n))*"
_LIST_GAP = re.compile(
    rf"""(\\?["']){_GAP_FILL},{_GAP_FILL}[\[(]?{_GAP_FILL}[bBfFrRtTuU]{{0,2}}(\\?["'])"""
)


def _with_joined_lists(text: str) -> list[str]:
    """`text`, then `text` with each argument list read as the command line it starts.

    `normalize` deletes quotes and keeps commas, so `subprocess.run(['git', 'push', '-f'])`
    holds no `git push` for a rule to match. The second text closes one literal, puts a
    space in the gap and opens the next. It is left out when `text` holds no such gap."""
    joined = _LIST_GAP.sub(r"\1 \2", text)
    return [text] if joined == text else [text, joined]


def build_scan(command: str) -> Scan:
    scan = normalize(command)
    lines = "\n".join(normalize(line) for line in command.split("\n"))
    p = parse(command)
    if not p.ok:
        unparsed = "\n".join(normalize(t) for t in _with_joined_lists(command))
        return Scan(command, scan, unparsed, unparsed, False, lines=lines)
    segments = [seg.text for seg in p.segments] + list(p.substitutions)
    texts = [t for text in segments for t in _with_joined_lists(text)]
    members = [normalize(text) for text in texts]
    # Not the bash's (#709): one more member per git push a segment runs, spelled
    # `git push <args>` with git's global options dropped and an inline alias expanded, so the
    # push rules' `git push` anchor matches `git -C "<dir with a space>" push -f` too.
    members += [
        normalize(line) for text in texts for line in canonical_lines(text, PUSH_SUBCOMMANDS)
    ]
    for body in _heredocs_run_as_lines(p):
        # Joined before the split, so a list written one literal per line is one line.
        for text in _with_joined_lists(body):
            for line in text.replace("\\\n", " ").split("\n"):
                members += [normalize(t) for t in (line, *canonical_lines(line, PUSH_SUBCOMMANDS))]
    gits = tuple(inv for text in segments for inv in invocations(text))
    scanset = "\n".join([scan, *members])
    segset = "\n".join(members) if members else scan
    return Scan(command, scan, scanset, segset, True, gits, lines)


# --- shared anchors (:368, :383-384, :591-599) ------------------------------------------------

SSH_AT_RE = (
    r"(^|[;&|(`])[[:space:]]*([A-Za-z_][A-Za-z0-9_]*=[^[:space:]]+[[:space:]]+|"
    r"(command|env|exec|sudo|nohup|nice)[[:space:]]+)*([^[:space:];&|()]*/)?(ssh|hl)([[:space:]]|$)"
)
TF_BIN = r"(terraform|tofu|terragrunt)"
TF_AT = r"(^|[;&|(`])[[:space:]]*([A-Za-z_][A-Za-z0-9_]*=[^[:space:]]+[[:space:]]+)*"
HOME_TAIL = r"/?(\s|\*|\)|`|$)"


def rm_target(home: str) -> str:
    """:591-599. Root, root-with-glob, `~`, `$HOME`, and the home path written out."""
    parts = [rf"\s/{HOME_TAIL}", rf"\s~{HOME_TAIL}", rf"\s\$HOME{HOME_TAIL}"]
    if home:
        parts.append(rf"\s{re.escape(home)}{HOME_TAIL}")
    return "(" + "|".join(parts) + ")"


Rule = Callable[[Scan, str], "Verdict | None"]


# --- remote re-scan (:613-659) ------------------------------------------------------------------

SSH_HINT = (
    "Run privileged or destructive remote commands in a direct session on the server, "
    "not from an agent session."
)
_RM_RF_FLAGS = r"\brm\s+(-[a-zA-Z]*r[a-zA-Z]*f|-rf|-fr)\b.*"


def remote(sc: Scan, target: str) -> Verdict | None:
    """:625-659. The gate reads the scan set; the payload scan stays WHOLE-STRING (:629-642,
    measured: narrowing it removes denies and gains nothing). All six arms fold case."""
    if not bdb_rei(sc.scanset, SSH_AT_RE):
        return None
    arms = (
        ("remote-sudo", r"\bsudo\b", "Blocked: sudo inside a remote (ssh/hl) command."),
        (
            "remote-su",
            r"(^|[;&|(`]|[[:space:]])[[:space:]]*su[[:space:]]+(-|root|[a-z_])",
            "Blocked: su inside a remote (ssh/hl) command.",
        ),
        (
            "remote-rm-root",
            _RM_RF_FLAGS + target,
            "Blocked: rm -rf of home/root on the remote host.",
        ),
        ("remote-chown", r"\bchown\b", "Blocked: chown inside a remote (ssh/hl) command."),
        (
            "remote-chmod-777",
            r"\bchmod\s+(-[a-zA-Z]*\s+)*0?777\b",
            "Blocked: chmod 777 inside a remote (ssh/hl) command.",
        ),
        (
            "remote-power",
            r"\b(reboot|poweroff|halt|shutdown)\b|\binit\s+[06]\b",
            "Blocked: power-state change (reboot/shutdown/halt) on the remote host.",
        ),
    )
    for rule, pattern, message in arms:
        if bdb_rei(sc.scan, pattern):
            return Verdict("deny", rule, f"{message} {SSH_HINT}")
    return None


# --- rm -rf on home or root (:661-667) -----------------------------------------------------

RM_MSG = "Blocked: rm -rf targeting home or root directory. Use a specific path instead."


# Commands whose quoted arguments are a pattern or a message that nothing runs.
_INERT_QUOTE_HEADS = frozenset({"grep", "egrep", "fgrep", "rg", "echo", "printf"})


def _inert_source(
    words: list[str], heredocs: tuple[str, ...], quoted: tuple[bool, ...] = ()
) -> str | None:
    """The Python program of a segment when it provably starts no process, else None.

    The segment must be one of the closed shapes (`_python_program`), and `inert` must pass
    its program. When the shell expands the program first, a `$` or a backtick in it can
    run a command before Python reads a word, so such a program is never inert. The shell
    expands a `-c` argument, and a heredoc unless its delimiter is quoted. A segment that
    redirects its output into a file `names_data_file` refuses is not inert either: the
    program could print a module there and import it.

    Args:
        words: The segment's words.
        heredocs: The segment's heredoc bodies.
        quoted: Whether each heredoc's delimiter is quoted (`<<'EOF'`).
    """
    program = _python_program(words, heredocs)
    if program is None:
        return None
    expands = not (program.from_heredoc and quoted[:1] == (True,))
    if expands and ("$" in program.source or "`" in program.source):
        return None
    if not all(_output_is_data(op, to) for op, to in zip(words, [*words[1:], ""], strict=True)):
        return None
    return program.source if inert(program.source) else None


def _output_is_data(operator: str, destination: str) -> bool:
    """Whether `operator`, when it is an output redirect, sends to a descriptor, to
    /dev/null or to a data file. Any other word passes."""
    if ">" not in operator or not set(operator) <= set("<>&|"):
        return True
    if operator == ">&" and (destination.isdigit() or destination == "-"):
        return True
    return destination == "/dev/null" or names_data_file(destination)


def _only_changes_directory(seg: Segment) -> bool:
    words = _words(seg.text) or []
    return (
        words[:1] == ["cd"]
        and not seg.heredocs
        and all(re.fullmatch(r"[\w./~-]+", w) for w in words[1:])
    )


def _contained_inert_sources(p: Parsed) -> list[str | None] | None:
    """Per segment of `p`, its inert Python program (`_inert_source`), else None. The whole
    result is None unless one segment at most is such a program and every other one is a
    `cd` or a reader or printer `segment_reads_or_prints` proves, with no substitution.
    Anything else, a second Python program included, may run a file the inert program
    writes."""
    if p.substitutions:
        return None
    sources = [
        _inert_source(_words(s.text) or [], s.heredocs, s.heredoc_quoted) for s in p.segments
    ]
    if sum(source is not None for source in sources) > 1:
        return None
    contained = all(
        source is not None or segment_reads_or_prints(seg) or _only_changes_directory(seg)
        for source, seg in zip(sources, p.segments, strict=True)
    )
    return sources if contained else None


def _rm_members(sc: Scan) -> list[str]:
    """The texts `rm_root` matches: each segment, substitution and heredoc body on its own.

    Matching the joined SCAN paired `rm -rf /tmp/x` in one segment with the ` / ` of a later
    `sed 's/^/--role /'`. Three things are left out. A heredoc body that is only stored
    (`_without_stored_heredocs`). The program of a closed-shape Python segment that starts no
    process (`_inert_source`). And a grep, echo or printf segment whose `rm` sits only
    inside quotes. The last two are dropped only when the command is contained
    (`_contained_inert_sources`), since `echo 'rm -rf ~' | at now` runs what the first
    segment only names. A command the parser refuses is matched whole, as before."""
    sc = _without_stored_heredocs(sc)
    p = parse(sc.command)
    if not p.ok:
        return [sc.scan]
    inert_sources = _contained_inert_sources(p)
    contained = inert_sources is not None
    members: list[str] = []
    for seg, source in zip(p.segments, inert_sources or itertools.repeat(None), strict=False):
        argv = _argv(_words(seg.text) or [])
        bare = _unquoted(seg.text)
        quoted_only = (
            contained
            and bool(argv)
            and posixpath.basename(argv[0]) in _INERT_QUOTE_HEADS
            and bare is not None
            and not re.search(r"\brm\b", bare)
        )
        if not quoted_only and not (source is not None and source in seg.text):
            members.append(normalize(seg.text))
        members += [normalize(b) for b in seg.heredocs if b != source]
    members += [normalize(s) for s in p.substitutions]
    return members


def rm_root(sc: Scan, target: str) -> Verdict | None:
    """:662-667. Joined flags first, then the separated spelling (rm -r -f, --recursive
    --force); the target check on the second arm is case-SENSITIVE (bdb_re), as the bash.
    Both arms read one member at a time (`_rm_members`)."""
    members = _rm_members(sc)
    if any(bdb_rei(m, _RM_RF_FLAGS + target) for m in members):
        return Verdict("deny", "rm-root", RM_MSG)
    if any(
        bdb_rei(m, r"\brm\s")
        and bdb_rei(m, r"(\s-[a-zA-Z]*r|\s--recursive)")
        and bdb_rei(m, r"(\s-[a-zA-Z]*f|\s--force)")
        and bdb_re(m, target)
        for m in members
    ):
        return Verdict("deny", "rm-root-split-flags", RM_MSG)
    return None


# --- git push (:669-728) ---------------------------------------------------------------------

# What ends a flag: anything that cannot continue the word. `normalize` deletes quote
# characters, so a flag closing a quoted program is followed by `)` or `;`, not a space.
_FLAG_END = r"([^[:alnum:]_-]|$)"
_FORCE_WORD = rf"(--force{_FLAG_END}|[ ]-f{_FLAG_END})"
_FORCE_FLAG = rf"git\s+push.*{_FORCE_WORD}"
_LEASE = r"\-\-force-with-lease"
_MAIN_DEST_F = r"(^|[[:space:]]|:)(main|master)([[:space:]]|:|\)|\]|,|`|$)"

# Not the bash's (#709): git, any run of git's global options, then a push, for text the
# canonical `git push` lines do not cover (a refused parse, `bash -c '...'`). An inline alias
# whose value pushes counts as the push. Each rule below matches its flag or destination
# AFTER this anchor in one regex, never as a pair over the whole member, so a global option's
# value (`git -C main push origin feat`) is not read as a destination.
GIT_PUSH_AT = (
    rf"(?:{subcommand_at(PUSH_SUBCOMMANDS)}|"
    r"git\s[^;&|]*?\s-c\s+alias\.[^\s=]+=!?[^;&|]*?\b(?:push|send-pack|http-push)\b)"
)
_FORCE_MAIN_AT = rf"{GIT_PUSH_AT}(?=.*{_FORCE_WORD})(?=.*{_MAIN_DEST_F})"
_REFSPEC_MAIN = r".*\+\s*(main|master|refs/heads/(main|master))\b"


def force_push(sc: Scan, target: str) -> Verdict | None:
    """:687-693. The push and its destination must share a segment (bdb_re_pair); the
    --force-with-lease exemption stays whole-string."""
    if not bdb_re(sc.scan, _LEASE) and (
        bdb_re_pair(sc.segset, _FORCE_FLAG, _MAIN_DEST_F) or bdb_re(sc.segset, _FORCE_MAIN_AT)
    ):
        return Verdict(
            "deny", "force-push-main", "Blocked: force-push to main/master. Use a feature branch."
        )
    if bdb_re(sc.scan, rf"git\s+push{_REFSPEC_MAIN}") or bdb_re(
        sc.segset, rf"{GIT_PUSH_AT}{_REFSPEC_MAIN}"
    ):
        return Verdict(
            "deny",
            "force-push-refspec",
            "Blocked: force-push via +refspec to main/master. Use a feature branch.",
        )
    return None


_MAIN_DEST = r"([[:space:]]|:)(refs/heads/)?(main|master)([[:space:]]|\)|\]|,|`|$)"


def _pushes_to_main(sc: Scan) -> bool:
    return bdb_re_pair(sc.segset, r"git[[:space:]]+push\b", _MAIN_DEST) or bdb_re(
        sc.segset, rf"{GIT_PUSH_AT}.*{_MAIN_DEST}"
    )


def push_main(sc: Scan, target: str) -> Verdict | None:
    """:725-728. Any push whose DESTINATION is main/master; `:` is deliberately not a
    terminator here so `main:feature` stays a push to feature. A Python program is read
    one call at a time (`_in_text_or_python_call`), so a fetch of main in one call and a
    push of a feature branch in the next is no push to main."""
    if _in_text_or_python_call(sc, _pushes_to_main):
        return Verdict(
            "deny",
            "push-main",
            "Blocked: push targeting main/master. Push a feature branch and open a PR.",
        )
    return None


# --- gh api (:730-766) -------------------------------------------------------------------------

_GH_API_WORDS = (
    r"[[:space:]]*([A-Za-z_][A-Za-z0-9_]*=[^[:space:]]+[[:space:]]+|"
    r"(command|env|exec|sudo|nohup|nice)[[:space:]]+)*([^[:space:];&|()]*/)?gh[[:space:]]+api\b"
)
GH_API_AT = rf"(^|[;&|(`]){_GH_API_WORDS}"
GH_HINT = "Read-only requests need no prompt; approve this if the mutation is intended."
# Most graphql calls carry `-f query=`, so the field arm fires on them before the graphql arm
# does. The route is named wherever the endpoint is graphql, whichever arm fires.
GH_GRAPHQL_HINT = (
    " For a query, run `ghread graphql -f query='...'` instead; it refuses a document "
    "containing `mutation` and needs no prompt."
)
GH_SECRET_HINT = (
    "It also names a secrets path, so it is denied rather than offered: `gh` is absent "
    "from READERS, which leaves this rule the only gate on that path."
)


def gh_api(sc: Scan, target: str) -> Verdict | None:
    """:745-766. Gate on the scan set or a heredoc a shell runs; the arms read only the
    texts that run gh api (`_gh_api_texts`), or SCAN when the parser refuses the command.
    The method arm folds case.

    A possible mutation is an ask rather than a deny: the caller is usually posting a review
    reply or editing a PR, and a prompt is the right gate for that. A command naming a
    secrets path stays a deny. `gh` is absent from READERS and this rule runs ahead of
    secret_readers, so first-match-wins leaves it the only gate on a request body read out
    of `~/.ssh/id_rsa`; an ask there would downgrade a hard stop to one approval."""
    texts = _gh_api_texts(sc)
    runs_gh = texts is not None and any(bdb_re(normalize(t), GH_API_AT) for t in texts)
    if not (bdb_re(sc.scanset, GH_API_AT) or runs_gh):
        return None
    secret = bdb_re(sc.scan, SECRET_PATHS)
    subject = sc.scan if texts is None else "\n".join(map(normalize, texts))
    graphql = (
        bdb_re(subject, r"(^|[[:space:]]|/)graphql\b")
        if texts is None
        else any(_GH_GRAPHQL.fullmatch(e) for t in texts for e in _gh_api_endpoints(t))
    )

    def gate(rule: str, message: str) -> Verdict:
        if secret:
            return Verdict("deny", rule + "-secret", message + " " + GH_SECRET_HINT)
        hint = GH_HINT + (GH_GRAPHQL_HINT if graphql else "")
        return Verdict("ask", rule, message + " " + hint)

    if bdb_rei(
        subject,
        r"(^|[[:space:]])(-X|--method)[[:space:]]*=?[[:space:]]*(POST|PUT|PATCH|DELETE)\b",
    ):
        return gate(
            "gh-api-method",
            "Mutating request (POST/PUT/PATCH/DELETE).",
        )
    # A field on an explicit GET is a query parameter, not a body: `wrapper_route` routes it.
    if not secret and _only_ghread_gets(sc.command):
        return None
    arms = (
        (
            "gh-api-field-long",
            r"(^|[[:space:]])(--field|--raw-field)([[:space:]]|=)",
            "Field parameter, which makes the request a POST.",
        ),
        (
            "gh-api-field-short",
            r"(^|[[:space:]])-[a-zA-Z]*[fF]",
            "Field parameter (-f/-F), which makes the request a POST.",
        ),
        (
            "gh-api-input",
            r"(^|[[:space:]])--input([[:space:]]|=)",
            "Request body read from a file.",
        ),
    )
    for rule, pattern, message in arms:
        if bdb_re(subject, pattern):
            return gate(rule, message)
    if graphql:
        return gate("gh-api-graphql", "A graphql request, which can mutate.")
    return None


# gh api's options that take the next word as their value: a jq filter or template can name
# `graphql` as a field, and a header or field value is not the endpoint either.
_GH_VALUE_OPTS = frozenset(
    {
        "-X", "--method", "-H", "--header", "-f", "--raw-field", "-F", "--field", "-q", "--jq",
        "-t", "--template", "--hostname", "--input", "-p", "--preview", "--cache",
    }
)  # fmt: skip
_GH_GRAPHQL = re.compile(r"(.*/)?graphql")


def _gh_api_texts(sc: Scan) -> list[str] | None:
    """The texts the gh api arms read, or None when the parser refuses the command and the
    arms read SCAN whole. The texts are each segment and substitution that runs `gh api`,
    every heredoc body except one a data sink only stores (`_is_data_sink`), and each piece
    of SCAN, split on `;&|`, that starts with `gh api`. The SCAN pieces keep the whole-string
    arm: when a shell or interpreter sits anywhere in the command, SCAN keeps every quoted
    separator, so `python3 -c x; echo "c; gh api -XPOST …"` still asks. Another command's
    `-F` (`awk -F'\\t'`) and a commit message's `(gh api` are left out, since gh receives
    neither."""
    p = parse(sc.command)
    if not p.ok:
        return None
    start = _pattern(rf"^{_GH_API_WORDS}", False)
    found = [x for x in re.split(r"[;&|]", sc.scan) if start.search(x)]
    for seg in p.segments:
        runs_gh = bdb_re(normalize(seg.text), GH_API_AT)
        if runs_gh:
            found.append(seg.text)
        if runs_gh or not _is_data_sink(seg.text, seg.sep):
            found += [b for b in seg.heredocs if runs_gh or bdb_re(normalize(b), GH_API_AT)]
    found += [s for s in p.substitutions if bdb_re(normalize(s), GH_API_AT)]
    return found


def _gh_api_endpoints(text: str) -> list[str]:
    """The endpoint word of each `gh api` in `text`: the first word after `api` that is
    neither an option nor an option's value (`_GH_VALUE_OPTS`). `--jq '{core, graphql}'` on
    a REST call names no graphql endpoint. Text the word splitter refuses is split on
    whitespace instead."""
    words = _words(text) or text.split()
    found = []
    for i in range(len(words) - 1):
        if posixpath.basename(words[i]) != "gh" or words[i + 1] != "api":
            continue
        j = i + 2
        while j < len(words):
            if words[j] in _GH_VALUE_OPTS:
                j += 2
            elif words[j].startswith("-"):
                j += 1
            else:
                found.append(words[j])
                break
    return found


# --- pipes into an interpreter (:768-786, :849-852) -------------------------------------------

PIPE_WRAPPERS = (
    r"((sudo|env|command|exec|nohup|nice|stdbuf|xargs)[[:space:]]+(-[^[:space:]]+[[:space:]]+)*)*"
)
PIPE_TO_SHELL = (
    rf"\|[[:space:]]*{PIPE_WRAPPERS}([^[:space:]|;&]*/)?(sh|bash|zsh|dash|fish|ksh|ash|at|batch)\b"
)
# :776-781: only a BARE interpreter — no script, no -c/-m — so stdin is the program.
PIPE_TO_INTERPRETER = (
    rf"\|[[:space:]]*{PIPE_WRAPPERS}([^[:space:]|;&]*/)?"
    r"(python[0-9.]*|node|deno|bun|perl|ruby|php)([[:space:]]+(-|/dev/stdin))?[[:space:]]*([;&|)]|$)"
)
DOWNLOAD_MSG = "Download, inspect, then run."


def curl_pipe(sc: Scan, target: str) -> Verdict | None:
    """:783-786."""
    if bdb_re(sc.scan, rf"(curl|wget)[^|]*({PIPE_TO_SHELL}|{PIPE_TO_INTERPRETER})"):
        return Verdict(
            "deny",
            "curl-pipe-interpreter",
            f"Blocked: piping remote content to an interpreter. {DOWNLOAD_MSG}",
        )
    return None


def substitution_download(sc: Scan, target: str) -> Verdict | None:
    """:788-806. Read on the RAW command: `bash <(curl …)`, `sh -c "$(wget …)"`, a backticked
    download, and the dot-source branch with its own backtick-safe anchor."""
    if bdb_re(
        sc.command,
        r"(\b(sh|bash|zsh|dash|fish|eval|source|python[0-9.]*|node|deno|bun|perl|ruby|php)\b|"
        r"(^|[;&|(`])[[:space:]]*\.[[:space:]])[^;&]*([<$]\(|`)[[:space:]]*([^[:space:]]*/)?"
        r"(curl|wget)\b",
    ):
        return Verdict(
            "deny",
            "substitution-download",
            "Blocked: executing downloaded content via process/command substitution. "
            f"{DOWNLOAD_MSG}",
        )
    return None


# Words that make a segment run its own quoted text as shell: `bash -c '… | sh'`,
# `ssh host '… | sh'`, awk's `print | "sh"`. `_REPARSE` is wider (python, xargs, `<<`), and
# reading it here denied `grep -E '(foo|sh)' f | xargs ls` (dotfiles #801). A word after a
# `.` is a file extension (`--include=*.sh`, `x.awk`), never a command, so it is left out.
_SHELL_REPARSE = re.compile(
    _ere(
        r"(^|[^[:alnum:]_.])(sh|bash|zsh|ksh|dash|csh|tcsh|fish|ash|mksh|pdksh|yash|osh|eval|"
        r"ssh|hl|su|watch|parallel|awk|gawk|mawk|busybox)([^[:alnum:]_]|$)"
    )
)


def _unquoted(s: str) -> str | None:
    """`s` with every quoted character blanked to a space, or None on an unbalanced quote.
    Escapes follow `_drop_quoted_separators`."""
    out: list[str] = []
    q = ""
    i = 0
    n = len(s)
    while i < n:
        c = s[i]
        step = (1 if q == "'" else 2) if c == "\\" else 1
        if c in "\"'":
            if q == "":
                q = c
            elif q == c:
                q = ""
            out.append(" ")
        else:
            out.append(" " * len(s[i : i + step]) if q else s[i : i + step])
        i += step
    return None if q else "".join(out)


def _holds_substitution(text: str) -> bool:
    """Whether the segment `text` holds a substitution the shell runs. `segment.parse` returns a
    substitution body cut at its pipes, so such a segment is matched whole, as before #801. A
    `$(` in single quotes is text, and text the parser refuses counts."""
    spans = substitution_spans(text)
    return spans is None or bool(spans)


_SCRIPT_PATH = re.compile(r"[\w.~/+-]*[\w~]")


def _runs_script_file(text: str) -> bool:
    """Whether the stage `text` is a bare shell running a script file it names, so the piped
    stdin is that script's data: `| bash /tmp/sz.sh`. Only `-e`, `-u`, `-x` and `-v` may come
    first, since `-c`, `-s`, `-i` and an option with a value (`-o pipefail`) leave stdin as
    the program. A script named by an expansion, `-` or `/dev/stdin` does not count, and
    neither does a shell behind a wrapper."""
    words = _words(text)
    argv = _argv(words) if words else []
    if not argv or posixpath.basename(argv[0]) not in _SHELLS:
        return False
    i = 1
    while i < len(argv) and re.fullmatch(r"-[euxv]+", argv[i]):
        i += 1
    return (
        i < len(argv)
        and _SCRIPT_PATH.fullmatch(argv[i]) is not None
        and not argv[i].startswith("-")
        and argv[i] != "/dev/stdin"
    )


def _pipes_to_shell(command: str) -> bool:
    """Whether some pipeline stage of `command` is a shell. A stage is matched on its own
    normalised text, so a `|sh` quoted inside another stage's argument is not a pipe. A
    segment that re-parses its quoted text (`_SHELL_REPARSE`) or holds a substitution is
    matched whole, with its heredoc bodies; a heredoc fed to anything else is data. A command
    the parse refuses falls back to the whole-string match.

    A stage after a pipe is a shell only when its command word is one, so the match is
    anchored at the stage's start: `| grep -E '\\.(py|sh|md)'` names `sh` in a pattern. A
    stage that may run code keeps the unanchored match, since a quoted `| sh` in
    `python3 -c "os.system('x | sh')"` runs. An escaped backtick is a literal character, not
    a substitution. When any segment runs code, a body a data sink stores is read too, as
    `_without_stored_heredocs` keeps it: `cat > x.sh <<'EOF' … EOF; bash x.sh` runs the body
    it stored."""
    p = parse(command)
    if not p.ok:
        return bdb_re(normalize(command), PIPE_TO_SHELL)
    runs_code = any(_runs_code(s.text) for s in p.segments)
    after_pipe = False
    for seg in p.segments:
        text = normalize(seg.text)
        stage = PIPE_TO_SHELL if _runs_code(seg.text) else "^" + PIPE_TO_SHELL
        if after_pipe and bdb_re("|" + text, stage) and not _runs_script_file(seg.text):
            return True
        bare = _unquoted(seg.text)
        whole = bare is None or _SHELL_REPARSE.search(bare) or _holds_substitution(seg.text)
        if whole and bdb_re(text, PIPE_TO_SHELL):
            return True
        stored_then_run = runs_code and _is_data_sink(seg.text, seg.sep)
        if (whole or stored_then_run) and any(map(_pipes_to_shell, seg.heredocs)):
            return True
        after_pipe = seg.sep == "|"
    return False


def pipe_to_shell(sc: Scan, target: str) -> Verdict | None:
    """:849-852. The generic arm, after the kill rules, as in the bash. The whole-string match
    is a cheap gate; `_pipes_to_shell` then drops a quoted `|sh` that no stage runs (#801)."""
    if bdb_re(sc.scan, PIPE_TO_SHELL) and _pipes_to_shell(sc.command):
        return Verdict(
            "deny",
            "pipe-to-shell",
            f"Blocked: piping output to a shell interpreter. {DOWNLOAD_MSG} If the `|` and "
            "the shell name are only text inside a shell -c, ssh or awk argument, run the "
            "search with the Grep or Read tool, or from a tracked script, instead."
            + (
                " To run a command once per input line, read the lines in a loop, as in "
                '`… | while IFS= read -r x; do cmd "$x"; done`, rather than through '
                "`xargs sh -c`."
                if re.search(r"\bxargs\b", sc.command)
                else ""
            ),
        )
    return None


# --- protected writes, the fork bomb (:808-816) ----------------------------------------------


def write_secrets_file(sc: Scan, target: str) -> Verdict | None:
    """:809-811, raw command."""
    if bdb_re(sc.command, r">\s*(\.env|~?/\.ssh/|~?/\.aws/credentials)"):
        return Verdict(
            "deny",
            "write-secrets-file",
            "Blocked: writing to a secrets file. Ask the user to do this manually.",
        )
    return None


def fork_bomb(sc: Scan, target: str) -> Verdict | None:
    """:814-816, raw command."""
    if bdb_re(sc.command, r":\(\)\{.*\};:"):
        return Verdict("deny", "fork-bomb", "Blocked: fork bomb detected.")
    return None


# --- kill by pattern (:818-847) ------------------------------------------------------------------

# killown signals only processes carrying this session's id, read from the shell Claude
# started, so it is safe to name on a true match: another session's processes are out of reach.
KILL_HINT = (
    "Kill a PID you captured at spawn, or resolve one and confirm it first "
    "(ss -H -ltnp for a port owner, then check /proc/<pid>/cwd). To kill this session's "
    "own processes by pattern, detached ones included, run `killown [--dry-run] PATTERN`."
)
KILL_AT = (
    r"(^|[;&|(`])[[:space:]]*([A-Za-z_][A-Za-z0-9_]*=[^[:space:]]+[[:space:]]+|"
    r"(command|env|exec|sudo|nohup|nice)[[:space:]]+)*([^[:space:];&|()]*/)?"
)
KILL_TAIL = r"([[:space:]]|\)|`|$)"


_PIPE_KILL = (
    r"\|[[:space:]]*([^[:space:]|;&]*/)?(xargs[[:space:]]+(-[^[:space:]]+[[:space:]]+)*)?"
    rf"kill{KILL_TAIL}"
)


def _pipes_to_kill(command: str, depth: int = 0) -> bool:
    """Whether a pipeline stage of `command` is kill, alone or behind xargs, as
    `_pipes_to_shell` reads a stage: `grep -E 'rollback|kill switch'` names `kill` inside a
    pattern. A segment that runs code or holds a substitution keeps the whole-string match on
    its own text, since `parse` cuts a substitution body at its pipes, and so does a heredoc
    body anything but a data sink takes. A command the parser refuses counts."""
    p = parse(command)
    if not p.ok or depth > 4:
        return True
    after_pipe = False
    for seg in p.segments:
        text = normalize(seg.text)
        if after_pipe and bdb_re("|" + text, "^" + _PIPE_KILL):
            return True
        whole = _runs_code(seg.text) or _holds_substitution(seg.text)
        if whole and bdb_re(text, _PIPE_KILL):
            return True
        if not _is_data_sink(seg.text, seg.sep) and any(
            _pipes_to_kill(b, depth + 1) for b in seg.heredocs if bdb_re(normalize(b), _PIPE_KILL)
        ):
            return True
        after_pipe = seg.sep == "|"
    return any(bdb_re(normalize(s), _PIPE_KILL) for s in p.substitutions)


def kill_by_pattern(sc: Scan, target: str) -> Verdict | None:
    """:836-847. pkill/killall on the scan set; a pipe into kill on SCAN; kill of a
    substitution naming pgrep/ps on the raw command."""
    if bdb_re(sc.scanset, rf"{KILL_AT}(pkill|killall){KILL_TAIL}"):
        return Verdict(
            "deny",
            "pkill",
            "Blocked: pkill/killall selects processes by name or command line, which can "
            f"include this agent session. {KILL_HINT}",
        )
    if bdb_re(sc.scan, _PIPE_KILL) and _pipes_to_kill(sc.command):
        return Verdict("deny", "pipe-kill", f"Blocked: piping matched PIDs into kill. {KILL_HINT}")
    if bdb_re(sc.command, r"\bkill\b[^;&|]*([<$]\(|`)[^)`]*\b(pgrep|ps)\b"):
        return Verdict(
            "deny",
            "kill-pgrep",
            f"Blocked: kill of a PID found by pattern matching (pgrep/ps). {KILL_HINT}",
        )
    return None


# --- disk wipes (:854-857) -------------------------------------------------------------------


_DISK_WIPE = r"\b(mkfs|dd\s+if=.*of=/dev/|fdisk|parted)\b"


def disk_wipe(sc: Scan, target: str) -> Verdict | None:
    """:855-857, raw command, confirmed against the parse (`_runs_disk_tool`)."""
    if bdb_re(sc.command, _DISK_WIPE) and _runs_disk_tool(sc.command):
        return Verdict("deny", "disk-wipe", "Blocked: low-level disk operation.")
    return None


def _runs_disk_tool(command: str) -> bool:
    """Whether a match of `_DISK_WIPE` in `command` can run. A segment that only stores text
    or commits a message cannot: `git commit -m "… the two parted."` names `parted` as a
    word. Every other segment, substitution and heredoc body that matches counts, as does a
    command the parser refuses."""
    p = parse(command)
    if not p.ok:
        return True
    for seg in p.segments:
        words = _words(seg.text)
        argv = _argv(words) if words else []
        name = posixpath.basename(argv[0]) if argv else ""
        quiet = (
            name in ("echo", "printf")
            or _is_data_sink(seg.text, seg.sep)
            or (name == "git" and "commit" in argv)
        )
        if not quiet and bdb_re(seg.text, _DISK_WIPE):
            return True
        if not _is_data_sink(seg.text, seg.sep) and any(
            bdb_re(b, _DISK_WIPE) for b in seg.heredocs
        ):
            return True
    return any(bdb_re(s, _DISK_WIPE) for s in p.substitutions)


# --- secret reads (:859-949) -------------------------------------------------------------------

# :881. The four key/cert suffixes are anchored on BOTH sides so `.keys()` and a jq
# `\(.key)` do not read as a file (:866-880). DECIDED: the `.env` branch refuses the
# Python and Node environment accessors by name (#861): `os.environ`, `.environ.get` and
# `.environment` are code that names a process's environment, not a dotenv file, and they
# were most of 72 denials in three days of fan-out batches. The lookahead exempts only the
# exact words `environ`, `environment`, `environments` and `environb`, so `.env_production`,
# `.env2`, `.envfile`, `.envrc`, `.envs/` and `.environment_prod` are still refused. A jq
# filter's `.environments[]` (a GitHub API field) is why the plural is there. Node's
# `process.env` is the same accessor, exempted by the lookbehind. A JavaScript spread,
# `...env`, is a variable, not a path, so a `.env` after two more dots is exempt too; a
# path to a dotenv file puts `/` before the dot (`../.env`). A heredoc body is scanned
# unless `_without_stored_heredocs` finds it only stored, and a variable that names a
# credential is `secret_env`'s, since this branch no longer sees either accessor.
# DECIDED (2026-10-20, approved): the committed templates `.env.example`, `.env.sample` and
# `.env.template` hold placeholder keys, so the second lookahead exempts exactly those
# words. It applies only when no further path character follows, so `.env.example.local`,
# `.env.examples` and `.env.example/x` are still refused. The exemption is exact-case, as in
# protect-secrets.sh, so `.env.EXAMPLE` is refused like any other `.env.*`. A symlink
# named like a template is not resolved here; the sandbox resolves it and refuses a read that
# lands on a `.env`.
# DECIDED (2026-10-24, approved): a Jinja template named `<name>.env.j2` is tracked source
# that renders to an env file at deploy, so the third lookahead exempts it. The Read tool
# already allows it, since its globs only match a basename that starts with `.env`. A bare
# `.env.j2` keeps that rule's refusal, and so does the rendered `<name>.env`.
# The fragments come from the secret table (secret_paths.json, one entry per secret), which
# also feeds protect-secrets.sh and the settings Read()/Edit() denies. The `.env` fragment
# is the `dotenv` entry's. A missing or unreadable table raises here at import, and the
# PreToolUse shim answers a guard that cannot run with an ask, never an allow.
SECRET_PATHS = secret_table.deny_pattern()
# :884.
READERS = (
    r"(cat|tac|nl|head|tail|less|more|most|bat|batcat|strings|xxd|hexdump|hd|od|base32|base64|"
    r"uuencode|view|vi|vim|nvim|nano|emacs|ex|pico|grep|egrep|fgrep|rg|ag|ack|awk|gawk|mawk|sed|"
    r"gpg|openssl|shasum|md5|md5sum|sha1sum|sha256sum|cp|install|rsync|scp|truncate|dd|tar|jq|"
    r"yq|gojq|jaq)"
)
# :922.
ENV_DUMP = r"(^|[[:space:]])(env|printenv)([[:space:]]+-[^[:space:]]+)*[[:space:]]*$"
_DOC_LEADERS = frozenset(
    {"man", "which", "whereis", "type", "command", "echo", "printf", "apropos"}
)
_FILTERS = frozenset({"grep", "egrep", "fgrep", "rg", "ag", "ack", "jq", "yq", "gojq", "jaq"})
# Readers that print or hash their operands and can write no file. `xxd -r`, BSD `base64 -o`,
# the copiers, sed and the editors can, so they are left out and a write to a `.pub` file
# stays a match.
_PRINTERS = frozenset(
    {
        "cat",
        "tac",
        "nl",
        "head",
        "tail",
        "bat",
        "batcat",
        "strings",
        "hexdump",
        "hd",
        "od",
        "shasum",
        "md5sum",
        "sha1sum",
        "sha256sum",
    }
)
# A public key spelled out as a plain path: no expansion, glob, brace or `..`, and a name
# before the suffix. It holds no secret, though SECRET_PATHS matches it under `.ssh/` and by
# the private key's name.
_PUBLIC_KEY = re.compile(r"(?!.*(^|/)\.\.(/|$))[A-Za-z0-9_~./+-]*[A-Za-z0-9_-]\.pub")
# A route in a deny message is followed on a true match as on a false one, so it must be
# safe either way. The Read tool is refused every path SECRET_PATHS names, and the Edit and
# Write tools never print what a file holds, so the route discloses nothing.
EDIT_TOOL_HINT = (
    " If the path is only text in a file you are changing, make the change with the Edit "
    "or Write tool instead."
)
# secretq prints key names, an exit status, a SOPS-ciphertext hash, kubeconfig servers or
# ssh-config host lines, and never a value, so it is safe to name on a true match too.
SECRETQ_HINT = (
    " To check that a key exists, list a SOPS file's key names, confirm every value is "
    "ciphertext, or read a kubeconfig's servers or an ssh config's hosts, run `secretq` "
    "(`secretq --help`); it never prints a value."
)
SECRET_READ_MSG = (
    "Blocked: reading a secrets file via bash. Use a non-sensitive path or ask the user to "
    "share the specific value needed." + SECRETQ_HINT + EDIT_TOOL_HINT
)
# envq prints a value only for a non-credential name with a plain-shaped value, so it is safe
# to name on a true match.
ENV_DUMP_MSG = (
    "Blocked: a bare environment dump prints every exported credential. Name the variable "
    "you need, e.g. `printenv PATH`, or run `envq NAME…` for values and `envq --names "
    "[REGEX]` for names; envq prints `set` in place of any credential."
)
# An argument that keeps a path OUT of a search or copy reads nothing, so a secret path
# named in one is not a read (dotfiles #802): `--exclude=`, `--exclude-dir=`, rg's
# `--glob '!…'`, git's `:!…`, `:^…` and `:(exclude)…` pathspecs. Quotes are gone by now.
_EXCLUDE_WORD = re.compile(r"^(--exclude(-dir)?=|--i?glob=!|:(!|\^|\([^)]*exclude))")
_EXCLUDE_OPTS = frozenset({"--exclude", "--exclude-dir"})
_GLOB_OPTS = frozenset({"-g", "--glob", "--iglob"})
_RECURSIVE_GREP = re.compile(r"^(-[A-Za-z]*[rR][A-Za-z]*|--recursive|--dereference-recursive)$")


def _drop_excludes(words: list[str]) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(words):
        w = words[i]
        nxt = words[i + 1] if i + 1 < len(words) else ""
        if _EXCLUDE_WORD.match(w):
            i += 1
        elif (w in _EXCLUDE_OPTS and nxt) or (w in _GLOB_OPTS and nxt.startswith("!")):
            i += 2
        else:
            out.append(w)
            i += 1
    return out


def _secret_words(words: list[str]) -> list[str]:
    """The words that match SECRET_PATHS, deduplicated, at most five."""
    p = _pattern(SECRET_PATHS, False)
    return list(dict.fromkeys(w for w in words if p.search(w)))[:5]


def _exclude_args(words: list[str], secrets: list[str]) -> list[str]:
    """The exclude arguments that keep each of `secrets` out of the search `words` runs:
    a recursive grep, rg or git grep. Empty for any other command."""
    head = words[0].rsplit("/", 1)[-1]
    if head in {"grep", "egrep", "fgrep"} and any(map(_RECURSIVE_GREP.match, words[1:])):
        tool = "grep"
    elif head == "rg":
        tool = "rg"
    elif head == "git" and "grep" in words[1:]:
        tool = "git"
    else:
        return []
    args: list[str] = []
    for w in secrets:
        # `--include=*.env` names the glob after the `=`.
        name = w.split("=", 1)[1] if w.startswith("-") and "=" in w else w
        is_dir = name.endswith("/")
        name = name.rstrip("/").rsplit("/", 1)[-1] or name
        if tool == "grep":
            args.append(f"--exclude{'-dir' if is_dir else ''}='{name}'")
        elif tool == "rg":
            args.append(f"--glob '!{name}'")
        else:
            args.append(f"':(exclude,glob)**/{name}{'/**' if is_dir else ''}'")
    return args


def _naming(secrets: list[str]) -> str:
    return f" The command names {', '.join(f'`{w}`' for w in secrets)}." if secrets else ""


# Commands that run code: an interpreter or shell, anything that execs its argv, and the
# task runners that execute a project's files. A command word computed at runtime (`$PY`)
# or given as a path (`./x.py`, `.venv/bin/python`) counts too, since it could be any of
# them.
_RUNNERS = frozenset(
    {
        "source",
        ".",
        "uv",
        "uvx",
        "npx",
        "pnpm",
        "yarn",
        "npm",
        "make",
        "just",
        "pytest",
        "tox",
        "nox",
        "ssh",
        "hl",
        "docker",
        "kubectl",
        "sudo",
        "doas",
        "pkexec",
        "su",
    }
)
# Schedulers that run a script file or stdin later: `at -f x.sh now`, `batch`, `crontab c`.
_SCHEDULERS = frozenset({"at", "batch", "crontab"})


def _words(text: str) -> list[str] | None:
    lex = shlex.shlex(text, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        return list(lex)
    except ValueError:
        return None


def _argv(words: list[str]) -> list[str]:
    i = 0
    while i < len(words) and (words[i] in _KEYWORDS or _ASSIGNMENT.match(words[i])):
        i += 1
    return words[i:]


def _runs_code(text: str) -> bool:
    """Whether the segment `text` may run code, so a file written earlier could execute."""
    words = _words(text)
    if words is None:
        return True
    argv = _argv(words)
    if not argv:
        return False
    head = argv[0]
    name = posixpath.basename(head)
    return (
        any(c in head for c in "$`/")
        or name in _RUNNERS
        or name in _SCHEDULERS
        or name in _INTERPRETERS
        or name in _SHELLS
        or name in _EXECUTORS
        or re.fullmatch(r"python[0-9.]*", name) is not None
    )


def _is_data_sink(text: str, sep: str) -> bool:
    """Whether the segment `text` stores its heredoc and runs nothing with it: `cat > f`,
    `tee f`, `git commit -F -` and `gh … --body-file -`. A segment piped onward is not one,
    because the next stage may be a shell."""
    words = _words(text)
    if words is None or sep == "|" or "|" in words:
        return False
    argv = _argv(words)
    if not argv:
        return False
    name = posixpath.basename(argv[0])
    pairs = set(zip(argv, argv[1:], strict=False))
    if name == "cat":
        return ">" in argv or ">>" in argv
    if name == "tee":
        return any(not w.startswith("-") for w in argv[1:])
    if name == "git" and ("commit" in argv or "tag" in argv):
        return (
            ("-F", "-") in pairs
            or ("--file", "-") in pairs
            or bool({"-F-", "--file=-"} & set(argv))
        )
    if name == "gh":
        return ("--body-file", "-") in pairs or ("-F", "-") in pairs or "--body-file=-" in argv
    return False


def _without_stored_heredocs(sc: Scan) -> Scan:
    """`sc` rebuilt without the heredoc bodies that are only stored: fed to a data sink, by a
    command where nothing runs code. Every other body stays in the scanned text.

    DECIDED: `deny` strips such a body before every rule runs. #865 rejected the wider
    exemption, an interpreter's body, because that body executes. What `cat > x.py <<EOF …
    EOF` writes can only act once something runs it, and a command that runs anything keeps
    every body here. A write in one call and a run in the
    next is the remaining gap, and the Write tool already opens it: a file it writes is never
    scanned at all. A body whose delimiter is unquoted expands `$(…)` while it is written, so
    that body is never skipped."""
    p = parse(sc.command)
    if not p.ok or p.substitutions or any(_runs_code(s.text) for s in p.segments):
        return sc
    command = sc.command
    for seg in p.segments:
        if not seg.heredocs or not _is_data_sink(seg.text, seg.sep):
            continue
        for body, quoted in zip(seg.heredocs, seg.heredoc_quoted, strict=True):
            if quoted or not any(m in body for m in ("$(", "`", "${")):
                # Removing the first copy is safe even when an identical text sits earlier
                # in the command: the copy left behind is the same text, still scanned.
                command = command.replace(body, "", 1)
    return sc if command == sc.command else build_scan(command)


# Words that open a compound command or a loop header ahead of the command a piece runs:
# `{ jq … f; }`, `( cat f )`, `! grep …`, `if cat f`, `for k in $(jq …)`.
_PIECE_LEADERS = frozenset({"{", "(", "!", "if", "then", "elif", "else", "do", "while", "until"})
_GLUED_OPENER = re.compile(r"^(\$\(|<\(|\(|`)+")


def _command_words(words: list[str]) -> list[str]:
    """`words` from the command a piece runs: compound-command openers, keywords and a
    `for NAME in` header skipped, and a `$(`, `<(`, `(` or backtick glued to the command
    word stripped. The command is what decides whether its first argument is a filter."""
    i = 0
    while i < len(words):
        if words[i] in _PIECE_LEADERS:
            i += 1
        elif words[i] == "for" and i + 2 < len(words) and words[i + 2] == "in":
            i += 3
        else:
            break
    rest = words[i:]
    if rest:
        head = _GLUED_OPENER.sub("", rest[0])
        rest = [head, *rest[1:]] if head else rest[1:]
    return rest


def _piece_read(piece: str) -> str | None:
    """The piece reduced to what `secret_readers` matches, if it reads a secret path: exclude
    arguments dropped, then for a filter command the pattern argument (:931-938)."""
    words = _command_words(piece.split())
    if not words:
        return None
    head = words[0].rsplit("/", 1)[-1]
    words = [words[0], *_drop_excludes(words[1:])]
    piece = " ".join(words)
    if head in _FILTERS:
        rest = words[1:]
        while rest:
            if not rest.pop(0).startswith("-"):
                break
        piece = f"{words[0]} {' '.join(rest)}"
    return piece if bdb_re(piece, rf"\b{READERS}\b.*{SECRET_PATHS}") else None


def _first_read(text: str) -> str | None:
    return next((x for x in re.split(r"[;&|]", normalize(text)) if _piece_read(x)), None)


_WRITE_REDIRECT = re.compile(r"[0-9]*(>|>>|>\||&>|&>>)")
# One sed `s` command and nothing else: an optional line-number address (`1`, `5,$`), a
# delimiter, a pattern, a replacement and only the flags that read and write no file (`w`
# writes one, `e` runs the pattern space, `r` is a separate command this shape cannot hold).
_SED_SUBST = re.compile(
    r"((\d+|\$)(,(\d+|\$))?)?"
    r"s(?P<d>[^\\\n])(\\.|(?!(?P=d)).)*(?P=d)(\\.|(?!(?P=d)).)*(?P=d)[gpiIM0-9]*"
)
# A sed script that only prints the lines an address selects: `/re/p`, `5p`, `1,/re/p`. It
# reads only sed's own operands, so a path inside the address is pattern text.
_SED_ADDR = r"(\d+|\$|/(\\.|[^/\\\n])*/)"
_SED_PRINT = re.compile(rf"{_SED_ADDR}(,{_SED_ADDR})?!?p")
# git grep options that take the next word as a value. `-f` reads its patterns from a file, so
# its value stays a path rather than being blanked as a pattern.
_GIT_GREP_VALUE_OPTS = frozenset({"-A", "-B", "-C", "-m", "--max-count", "--max-depth", "-O"})


def _blank_git_grep_pattern(args: list[str]) -> list[str]:
    """`args` after a `git grep` with its pattern words blanked to `_`: every `-e` value, or the
    first operand when no `-e` is given. Words after `--` are paths and stay."""
    out = list(args)
    has_e = "-e" in out[: out.index("--")] if "--" in out else "-e" in out
    i = 0
    while i < len(out):
        w = out[i]
        if w == "--":
            break
        if w == "-e" and i + 1 < len(out):
            out[i + 1] = "_"
            i += 2
        elif w in _GIT_GREP_VALUE_OPTS or w == "-f":
            i += 2
        elif not w.startswith("-") and not has_e:
            out[i] = "_"
            break
        else:
            i += 1
    return out


def _read_head(text: str) -> str:
    """The words of the segment `text` as `_piece_read` should see them, rejoined. `normalize`
    splits a quoted grep pattern such as `'a\\|\\*\\*/.env'` into several words and keeps
    only the first one out of the match, so the pattern is blanked to `_` while its quotes
    are still known. A sed script that is one `s` command is blanked the same way, since it
    names no file. A write redirect's target is dropped, since `cat > x` reads nothing.
    A public key that a `_PRINTERS` command names as a plain path is blanked too
    (dotfiles #1250); the command word must be the bare name, so `sudo cat` and `/x/cat`
    keep it.
    Every other word is kept, with `;&|` turned to spaces so a quoted name cannot become a
    separator. Text the word splitter refuses, or that holds a substitution (shlex splits `$(`
    and `<(` into tokens of their own, which hides the command word), is returned
    unchanged."""
    words = None if any(m in text for m in ("$(", "<(", ">(", "`")) else _words(text)
    if words is None:
        return text
    kept: list[str] = []
    i = 0
    while i < len(words):
        if _WRITE_REDIRECT.fullmatch(words[i]):
            i += 2
            continue
        kept.append(words[i])
        i += 1
    cmd = _command_words(kept)
    if cmd:
        head = cmd[0].rsplit("/", 1)[-1]
        args = cmd[1:]
        if head in _FILTERS:
            j = next((k for k, w in enumerate(args) if not w.startswith("-")), None)
            if j is not None:
                args[j] = "_"
        elif head == "sed":
            args = ["_" if _SED_SUBST.fullmatch(w) or _SED_PRINT.fullmatch(w) else w for w in args]
        elif head == "git" and "grep" in args:
            k = args.index("grep")
            args = [*args[: k + 1], *_blank_git_grep_pattern(args[k + 1 :])]
        elif cmd[0] in _PRINTERS:
            args = ["_" if _PUBLIC_KEY.fullmatch(w) else w for w in args]
        kept = [*kept[: len(kept) - len(cmd)], cmd[0], *args]
    return " ".join(re.sub(r"[;&|]", " ", w) for w in kept)


def _member_read(text: str, depth: int = 0) -> str | None:
    """The first piece of a quote-aware member of `text` that reads a secret path, or None.
    A member is a segment, a substitution body, or a heredoc body, each split and read the
    same way as SCAN. A segment's own words are read through `_read_head`. A segment carries
    its heredoc bodies, as it does in SCAN, so `cat > x.py <<'EOF'` stays a read of whatever
    the body names: the body is written for a later run, and the command may run it. A body
    is also parsed in turn, so `bash <<'EOF'` is judged on the commands it runs. Text the
    parser refuses is matched whole, as SCAN is."""
    p = parse(text)
    if not p.ok or depth > 4:
        return _first_read(text)
    segments = ("\n".join((_read_head(s.text), *s.heredocs)) for s in p.segments)
    for member in [*segments, *p.substitutions]:
        if hit := _first_read(member):
            return hit
    bodies = (body for s in p.segments for body in s.heredocs)
    return next((hit for body in bodies if (hit := _member_read(body, depth + 1))), None)


def secret_readers(sc: Scan, target: str) -> Verdict | None:
    """:893-944. SCAN split on every `;&|` character (a NAIVE split, deliberately: it is what
    catches a read hidden behind quoting), each piece word-split. The env-dump arm fires
    when the piece matches AND — if the parse succeeded — some quote-aware segment matches
    too (:911-921). Exclude arguments are dropped, then for a filter command the pattern
    argument (:931-938), before the readers arm. The denial names the words that matched,
    and for a recursive search the exclude arguments that would let it through (#802).

    The readers arm is confirmed the same way as the env-dump arm. SCAN joins lines with a
    space, so `cd "$S" || exit 1` and a jq on the next line share one piece whose head is
    `exit`, and the jq filter is matched as a path. When the parse succeeds, some
    segment, substitution or heredoc body must read a secret path too (`_member_read`),
    and the denial names what that piece reads. When no naive piece reads, a quote-aware
    member that reads still denies on its own, since a quoted `;&|` in a file name splits
    the naive scan (#1004)."""
    sc = _without_stored_heredocs(sc)
    confirmed: str | None = None
    for piece in re.split(r"[;&|]", sc.scan):
        words = piece.split()
        if not words:
            continue
        head = words[0].rsplit("/", 1)[-1]
        # `| grep -n env` names `env` as a pattern; a filter prints no environment.
        if (
            head not in _DOC_LEADERS
            and head not in _FILTERS
            and bdb_re(piece, ENV_DUMP)
            and (not sc.parsed or bdb_re(sc.segset, ENV_DUMP))
        ):
            return Verdict("deny", "env-dump", ENV_DUMP_MSG)
        if _piece_read(piece) is None:
            continue
        if sc.parsed:
            if confirmed is None:
                confirmed = _member_read(sc.command) or ""
            piece = confirmed
        if _piece_read(piece):
            return _secret_read_denial(piece)
    # A quoted `;&|` inside a file name splits the naive scan, so `cat "a|b" ~/.ssh/id_rsa`
    # leaves no piece that reads. The quote-aware members keep the read whole (#1004).
    if sc.parsed and confirmed is None and (piece := _member_read(sc.command)):
        return _secret_read_denial(piece)
    return None


def _secret_read_denial(piece: str) -> Verdict:
    """The `secret-read` denial for `piece`, which `_piece_read` matches. It names the words
    that matched, and for a recursive search the exclude arguments that would let it
    through (#802)."""
    read = _piece_read(piece) or ""
    words = _command_words(piece.split())
    words = [words[0], *_drop_excludes(words[1:])]
    secrets = _secret_words(read.split()[1:])
    reason = SECRET_READ_MSG + _naming(secrets)
    if args := _exclude_args(words, secrets):
        reason += (
            " To search a tree that holds them, replace each of those words with its "
            f"parent directory and add {' '.join(args)}. The guard does not count an "
            "exclude argument as a read."
        )
    return Verdict("deny", "secret-read", reason)


# DECIDED (dotfiles #975, operator ruling 2026-10-25): the server repo's ciphertext check
# reads only the SOPS ciphertext, which the public repo already holds, so it passes as this
# exact whole command. A compound command, another flag, or the same check without
# `--ciphertext-only` keeps the refusal. A Python program that names the service-account
# token path stays refused even in a string literal: no narrowing of that arm still refuses
# an `open()` on the token.
_CIPHERTEXT_CHECK = re.compile(
    r"uv run python scripts/secrets_mgmt/cluster_vars\.py check --ciphertext-only "
    r"[\w./][\w./-]*\.sops\.env"
)


def secret_interpreter(sc: Scan, target: str) -> Verdict | None:
    """:945-949. The denial names the words that matched SECRET_PATHS (#802). The ciphertext
    check `_CIPHERTEXT_CHECK` passes."""
    if _CIPHERTEXT_CHECK.fullmatch(sc.command.strip()):
        return None
    sc = _without_python_attributes(_without_stored_heredocs(sc))
    if bdb_re(sc.scan, rf"{_INTERPRETER_WORD}.*{SECRET_PATHS}") or _runs_python_program(
        sc.command, _names_secret, SECRET_PATHS, other_matches=_stdin_program_names_secret
    ):
        return Verdict(
            "deny",
            "secret-read-interpreter",
            "Blocked: reading a secrets file via an interpreter. Ask the user to share the "
            f"specific value needed.{EDIT_TOOL_HINT}{_naming(_secret_words(sc.scan.split()))}",
        )
    return None


# DECIDED (dotfiles #957): a Python attribute access such as `self.env.filters`, `v.key)` or
# `pin.key,` is not a path, so `secret_interpreter` reads it with its dots turned to `_`. It
# does that only where the text is certainly Python source. Two narrowings that inferred
# which text was the program from the shell around it each failed open under review: a
# `python3` word that was a flag's value or another program's argument, a `-c` meant for a
# script, a heredoc fed to a script as data, a heredoc on fd 3. So the gate is a closed list
# of invocation shapes, `_python_source`, and every other shape keeps the plain scan, which
# refuses. A string literal is never masked: `open('server.key')` is how code opens a file
# (#864's DECIDED marker in tests/test_deny.py). A comment is not masked either.
#
# Residual: a `python3` or `.venv` interpreter planted earlier as a shell script runs the
# "Python" heredoc as shell. That is the scratch-script residual every text rule has; the
# guard never reads a file it did not see written.
_PY_FLAG = re.compile(r"-[IuBEsSqOP]+")
_PY_FLAG_THEN_C = re.compile(r"-[IuBEsSqOP]*c")
# Commands that may run before the masked Python segment. A segment that could change what
# the word `python3` runs, such as a function definition, an alias or a PATH assignment, is
# not one of these, so masking stops there.
_BEFORE_PYTHON = frozenset({"cd", "pwd", "true", "echo", "set"})
# Characters that `str.splitlines` or the tokenizer may treat as a line break while
# `io.StringIO` does not. A program holding one is not masked, so token columns are always
# read against the lines they were counted in.
_ODD_BREAKS = frozenset("\r\x0b\x0c\x1c\x1d\x1e\x85  ")


# The value-free `uv run` options seen before `python` in the 2026-10-17 to 2026-10-24
# replay (dotfiles #1000). None of them changes which interpreter runs or what it reads. An
# option that takes a value, such as `--with`, `--python` or `--project`, is left out: its
# value could be read as the program, and `--python` or `--project` can pick an interpreter
# planted earlier. `timeout <N>` and `.venv/bin/python` are left out for the same residual,
# and because neither appeared in a denial that week.
_UV_RUN_FLAGS = frozenset({"--frozen", "--no-project", "--offline", "--quiet", "-q"})
# A script path the shell passes as written: no expansion, no quote, no leading `-`.
_PY_SCRIPT = re.compile(r"[\w./][\w./-]*\.py")


def _past_uv_run(words: list[str]) -> list[str]:
    """`words` past a leading `uv run` and its value-free options (`_UV_RUN_FLAGS`)."""
    if words[:2] != ["uv", "run"]:
        return words
    i = 2
    while i < len(words) and words[i] in _UV_RUN_FLAGS:
        i += 1
    return words[i:]


class _PythonProgram(NamedTuple):
    """The program of a closed-shape Python segment.

    Attributes:
        source: The program text.
        from_heredoc: Whether the program is the segment's heredoc, not a `-c` argument.
    """

    source: str
    from_heredoc: bool


def _python_program(words: list[str], heredocs: tuple[str, ...]) -> _PythonProgram | None:
    """The Python program of a segment whose words are one of the closed shapes, or None.

    The shapes are `python…` or `uv run python…` (`_past_uv_run`), then only value-free
    flags, then either `-c PROGRAM` or a program read from stdin (`-` or nothing) that is
    the segment's one heredoc on fd 0. Any leader, assignment, path-spelled interpreter,
    other flag, script, module, `<` redirect or fd-numbered heredoc returns None."""
    words = _past_uv_run(words)
    if not words or not re.fullmatch(r"python[0-9.]*", words[0]):
        return None
    i = 1
    while i < len(words) and _PY_FLAG.fullmatch(words[i]):
        i += 1
    rest = words[i:]
    if rest and _PY_FLAG_THEN_C.fullmatch(rest[0]):
        return _PythonProgram(rest[1], False) if len(rest) > 1 else None
    if rest and rest[0] == "-":
        rest = rest[1:]
    if not rest or rest[0] not in ("<<", "<<-") or len(heredocs) != 1:
        return None
    if sum("<" in w for w in words) != 1:
        return None
    return _PythonProgram(heredocs[0], True)


def _python_source(words: list[str], heredocs: tuple[str, ...]) -> str | None:
    program = _python_program(words, heredocs)
    return program.source if program else None


def python_reads_heredoc(words: list[str], heredocs: tuple[str, ...]) -> bool:
    """Whether `words` are one of the closed Python shapes (`_python_program`) and read the
    program from the segment's one heredoc."""
    program = _python_program(words, heredocs)
    return program is not None and program.from_heredoc


def _script_arguments_start(argv: list[str]) -> int | None:
    """The index in `argv` of the first argument a Python script receives, or None.

    The launcher is `_python_source`'s, then only value-free interpreter flags, then a
    literal `.py` path (`_PY_SCRIPT`). The words after that path are the script's argv,
    which the guard reads as data for every other program too. `-c`, `-m`, `-` and every
    other flag return None, since each makes a later word the program (dotfiles #1000)."""
    rest = _past_uv_run(argv)
    if not rest or not re.fullmatch(r"python[0-9.]*", rest[0]):
        return None
    i = 1
    while i < len(rest) and _PY_FLAG.fullmatch(rest[i]):
        i += 1
    if i >= len(rest) or not _PY_SCRIPT.fullmatch(rest[i]):
        return None
    return len(argv) - len(rest) + i + 1


def _masked_attributes(program: str) -> str | None:
    """`program` with each attribute access's dot turned to `_` (`v.key` reads `v_key`), or
    None when the program is not safe to mask. A dot is masked only when it sits between a
    name, `)` or `]` and the attribute's name with no space on either side. Strings and
    comments are left as written. A program holding `$` or a backtick may be rewritten by
    the shell before Python sees it, so it is never masked."""
    if "$" in program or "`" in program or _ODD_BREAKS & set(program):
        return None
    lines = io.StringIO(program).readlines()
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(program).readline))
    except tokenize.TokenError, SyntaxError:
        return None
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line))
    chars = list(program)
    for prev, dot, name in zip(tokens, tokens[1:], tokens[2:], strict=False):
        if (
            dot.type == tokenize.OP
            and dot.string == "."
            and name.type == tokenize.NAME
            and (prev.type == tokenize.NAME or prev.string in (")", "]"))
            and prev.end == dot.start
            and dot.end == name.start
        ):
            at = starts[dot.start[0] - 1] + dot.start[1]
            if chars[at] != ".":
                return None
            chars[at] = "_"
    return "".join(chars)


def _plain_python_sources(command: str) -> Iterator[str]:
    """Yields each program of `command` that only a Python interpreter reads.

    Segments are read in order: a `_BEFORE_PYTHON` command is passed over, a closed-shape
    Python segment (`_python_source`) yields its program, and anything else ends the
    reading, since it could change what the word `python3` runs. A command the parser
    refuses, or one with a substitution, yields nothing."""
    p = parse(command)
    if not p.ok or p.substitutions:
        return
    for seg in p.segments:
        words = _words(seg.text)
        if not words:
            return
        source = _python_source(words, seg.heredocs)
        if source is not None:
            yield source
        elif words[0] not in _BEFORE_PYTHON:
            return


def _without_python_attributes(sc: Scan) -> Scan:
    """`sc` rebuilt with the attribute accesses of certain Python source masked
    (`_masked_attributes`). The source is each program of `_plain_python_sources`, except
    one whose text the command holds other than once."""
    command = sc.command
    for source in _plain_python_sources(sc.command):
        masked = _masked_attributes(source)
        if masked is not None and command.count(source) == 1:
            command = command.replace(source, masked)
    return sc if command == sc.command else build_scan(command)


# An interpreter word ends where a command word does. A word followed by `/` or `.` is
# a path component or a file name: `lib/python3.11/site-packages/airflow/secrets/` names
# no interpreter. A trailing `\b` would not do: `python[0-9.]*` backtracks to `python3.`,
# which ends at a word boundary before the `11`.
_INTERPRETER_WORD = r"\b(python[0-9.]*|node|deno|bun|perl|ruby|php|Rscript|osascript)(?![\w./])"
# The words of an environment variable name that mark it a credential. A name is split on
# `_` and on camelCase, then compared word by word, so `GITHUB_TOKEN` and `apiKey` match
# while `TOKENIZERS_PARALLELISM`, `HOME` and `TMPDIR` do not.
_SECRET_NAME_WORDS = frozenset(
    {
        "TOKEN",
        "TOKENS",
        "SECRET",
        "SECRETS",
        "PASSWORD",
        "PASSWORDS",
        "PASSWD",
        "PASSPHRASE",
        "CREDENTIAL",
        "CREDENTIALS",
        "APIKEY",
        "KEY",
        "KEYS",
        "PAT",
    }
)
# An interpreter's read of one variable, the name captured: Python `os.environ[…]`,
# `.environ.get(…)` and `getenv(…)`, Node `process.env.X` and `process.env[…]`, Ruby
# `ENV[…]` and `ENV.fetch(…)`, Perl `$ENV{…}`, Deno `Deno.env.get(…)`. Matched on the raw
# command, so the quotes around the name are optional, and so is the backslash a double-quoted
# `-c` argument puts before an inner quote (`os.environ[\"X\"]`).
_ENV_ACCESS = re.compile(
    r"(?:\benvironb?(?:\.get|\.pop|\.setdefault)?\s*[\[(]|\bgetenv\s*\(|\bprocess\.env\s*\[|"
    r"\bENV\s*\[|\bENV\.fetch\s*\(|\$ENV\{|\bDeno\.env\.get\s*\()\s*b?\\?[\"']?"
    r"([A-Za-z_][A-Za-z0-9_]*)|\bprocess\.env\.([A-Za-z_][A-Za-z0-9_]*)"
)
_PRINTENV = re.compile(
    r"(?:^|[\s;&|(`])printenv((?:\s+-\S+)*(?:\s+[\"']?[A-Za-z_][A-Za-z0-9_]*[\"']?)+)"
)


def _secret_name(name: str) -> bool:
    words = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+", name)
    return any(w.upper() in _SECRET_NAME_WORDS for w in words)


# A Python program that only names an accessor inside a string literal, such as an edit script
# writing `os.environ["PLANKA_PASSWORD"]` into source, reads nothing (the 2026-10-21 denial). A
# program that can run a string as code keeps every match: `exec("…os.environ['X']…")` reads.
_RUNS_STRING = re.compile(
    r"\b(?:exec|eval|compile|system|popen|subprocess|spawn\w*|execv\w*|execl\w*|run|call)\s*\("
)
_LITERAL_TOKENS = frozenset(
    t
    for t in (
        tokenize.STRING,
        getattr(tokenize, "FSTRING_MIDDLE", None),
        getattr(tokenize, "TSTRING_MIDDLE", None),
    )
    if t is not None
)


def _python_programs(command: str) -> list[str]:
    """The heredoc bodies and `-c` arguments of `command`: the texts that may be Python."""
    p = parse(command)
    if not p.ok:
        return []
    programs = [body for seg in p.segments for body in seg.heredocs]
    for seg in p.segments:
        try:
            words = shlex.split(seg.text)
        except ValueError:
            continue
        programs += [words[i + 1] for i, w in enumerate(words[:-1]) if w == "-c"]
    return programs


def _env_names_only_in_strings(command: str) -> Counter[str]:
    """How many times each variable name's accessor sits inside a Python string literal of a
    program in `command`, for programs that tokenize as Python and run no string as code."""
    found: Counter[str] = Counter()
    for program in _python_programs(command):
        if _RUNS_STRING.search(program):
            continue
        try:
            tokens = list(tokenize.generate_tokens(io.StringIO(program).readline))
        except tokenize.TokenError, SyntaxError:
            continue
        starts = [0]
        for line in program.splitlines(keepends=True):
            starts.append(starts[-1] + len(line))
        spans = [
            (starts[t.start[0] - 1] + t.start[1], starts[t.end[0] - 1] + t.end[1])
            for t in tokens
            if t.type in _LITERAL_TOKENS
        ]
        for m in _ENV_ACCESS.finditer(program):
            if any(a <= m.start() < b for a, b in spans):
                found[m.group(1) or m.group(2)] += 1
    return found


def secret_env(sc: Scan, target: str) -> Verdict | None:
    """A read of one environment variable whose name marks it a credential: `printenv NAME`,
    or an interpreter's accessor in a command that runs an interpreter. The `.env` branch of
    SECRET_PATHS stopped matching `os.environ` (#861), which had also been the only thing
    refusing `os.environ['AWS_SECRET_ACCESS_KEY']`, and `ENV_DUMP` refuses only a bare dump.
    The OS sandbox does not cover the environment, so this rule is the only layer there.
    The name decides: `os.environ['HOME']` and `printenv TMPDIR` pass. A stored heredoc is
    skipped as in the secret-read rules."""
    sc = _without_stored_heredocs(sc)
    names: list[str] = []
    for m in _PRINTENV.finditer(sc.command):
        names += [w.strip("\"'") for w in m.group(1).split() if not w.startswith("-")]
    if bdb_re(sc.scan, _INTERPRETER_WORD):
        accessed = Counter(a or b for a, b in _ENV_ACCESS.findall(sc.command))
        names += list((accessed - _env_names_only_in_strings(sc.command)).elements())
    secrets = list(dict.fromkeys(n for n in names if _secret_name(n)))[:5]
    if not secrets:
        return None
    return Verdict(
        "deny",
        "secret-env",
        "Blocked: this reads a credential from the environment into the session. Ask the "
        "user to share the specific value needed, or run a tracked script that reads it "
        "without printing it. If the name is only text in a file you are changing, make the "
        f"change with the Edit or Write tool instead.{_naming(secrets)}",
    )


# --- decrypting rather than reading (:951-1044) -----------------------------------------------

# :971-972. DECIDED (:958-963): these are their own arms, not SECRET_PATHS entries.
# DECIDED (2026-10-24, approved, the `.env.j2` ruling's analogue): a Jinja template whose
# name ends in `secret.yaml.j2` or `.sops.yaml.j2` is tracked source that renders at deploy, so
# the lookahead exempts a trailing `.j2`. The rendered `app-secret.yaml`, a `.j2.bak` copy and a
# `.j2/` directory are still refused. 12 of a week's write and in-place denials were writes of
# such a template (the 2026-10-17 to 2026-10-24 replay).
SOPS_BASENAMES = (
    r"((secrets?\.(ya?ml|json|env|ini)|[^[:space:]/]+\.sops\.(ya?ml|json|env|ini))"
    r"(?!\.j2(?![A-Za-z0-9_./-])))"
)
SOPS_PATHS = rf"(^|[[:space:]])([^[:space:]]*/)?{SOPS_BASENAMES}\b"
# :983. Command position with an env assignment or an ssh/hl host allowed before the binary.
BDB_CMD_AT = (
    r"(^|[;&|(`])[[:space:]]*([A-Za-z_][A-Za-z0-9_]*=[^[:space:]]*[[:space:]]+)*"
    r"((ssh|hl)[[:space:]]+[^[:space:]]+[[:space:]]+)*"
)


def sops_decrypt(sc: Scan, target: str) -> Verdict | None:
    """:985-992."""
    if bdb_re(
        f"{sc.scan}\n{sc.lines}",
        rf"{BDB_CMD_AT}sops\b[^;&|]*((^|[[:space:]])--decrypt([[:space:]]|=|$)|"
        r"(^|[[:space:]])-[A-Za-z]*d([[:space:]]|$)|(^|[[:space:]])(decrypt|exec-env|exec-file)"
        r"([[:space:]]|$))",
    ):
        return Verdict(
            "deny",
            "sops-decrypt",
            "Blocked: this decrypts a SOPS file into the session. Ask the user for the one "
            "value you need, or use `sops <file>` to edit without printing plaintext.",
        )
    return None


# `sops <file>` hands the decrypted file to $SOPS_EDITOR, $EDITOR or $VISUAL, so a command that
# sets one of them chooses what reads the plaintext: `EDITOR=cat sops f` prints it. The
# assignment may sit before the binary, behind `env`, or in an earlier `export`, so any segment
# that sets one counts once another segment runs sops. The name must stand alone, so
# `GIT_EDITOR=true` does not count (dotfiles#1109).
#
# DECIDED: read the parsed words, not the normalized scan. normalize() strips quotes, which
# turns `EDITOR='sh -c x' sops f` into a value with spaces that no assignment pattern bounds,
# and turns `grep "EDITOR=cat sops" notes` into a match. Only an unreadable command falls back
# to the text, which over-denies — the safe direction for this rule.
EDITOR_VARS = frozenset({"SOPS_EDITOR", "EDITOR", "VISUAL"})
SOPS_RUN = rf"{BDB_CMD_AT}(env([[:space:]]+[^[:space:]]+)*[[:space:]]+)?sops\b"
EDITOR_ASSIGN = r"(^|[^A-Za-z0-9_])(SOPS_EDITOR|EDITOR|VISUAL)="


def _sops_and_editor(command: str, depth: int = 0) -> tuple[bool, bool] | None:
    """(runs sops, sets an editor variable) over every segment, or None if unreadable."""
    parsed = parse(command)
    if not parsed.ok:
        return None
    runs = sets = False
    for seg in parsed.segments:
        try:
            words = shlex.split(seg.text)
        except ValueError:
            return None
        i = 0
        while i < len(words):
            name = words[i].split("=", 1)[0]
            if "=" in words[i] and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                sets |= name in EDITOR_VARS
            elif words[i] == "env" or (words[i].startswith("-") and i and words[i - 1] == "env"):
                pass
            else:
                break
            i += 1
        rest = words[i:]
        if rest[:1] in (["export"], ["declare"], ["typeset"]):
            sets |= any(w.split("=", 1)[0] in EDITOR_VARS for w in rest[1:] if "=" in w)
        elif rest and posixpath.basename(rest[0]) == "sops":
            runs = True
        elif rest[:1] in (["ssh"], ["hl"]) and len(rest) > 2 and depth < 2:
            inner = _sops_and_editor(" ".join(rest[2:]), depth + 1)
            if inner is None:
                return None
            runs, sets = runs or inner[0], sets or inner[1]
    return runs, sets


def sops_editor_override(sc: Scan, target: str) -> Verdict | None:
    found = _sops_and_editor(sc.command)
    if found is None:
        subject = f"{sc.scan}\n{sc.lines}"
        hit = bdb_re(subject, SOPS_RUN) and bdb_re(subject, EDITOR_ASSIGN)
    else:
        hit = found[0] and found[1]
    if hit:
        return Verdict(
            "deny",
            "sops-editor-override",
            "Blocked: setting the editor for a sops run chooses what reads the decrypted file, "
            "so it can print plaintext. Use `sops set <file> '[\"key\"]' '\"value\"'` to "
            "change one value, or ask the user to run the edit.",
        )
    return None


_GIT_SOPS_DIFF = (
    rf"{BDB_CMD_AT}git\b[^;&|]*(\bdiff\b|\bshow\b|\blog\b[^;&|]*(-p|--patch)\b)[^;&|]*"
    rf"{SOPS_PATHS}[^;&|]*"
)


def _renders_plaintext(invocation: str) -> bool:
    """Whether one `git diff|show|log -p` naming a SOPS path prints the decrypted text."""
    if re.search(r"(^|\s)--(stat|name-only|name-status)(\s|=|$)", invocation):
        return False
    # A diff driver that decrypts is a textconv, so `--no-textconv` turns it off unless a
    # later `--textconv` turns it back on.
    flags = re.findall(r"(?:^|\s)--(no-textconv|textconv)(?=\s|$)", invocation)
    return not flags or flags[-1] == "textconv"


def git_sops_diff(sc: Scan, target: str) -> Verdict | None:
    """:994-1014. Covers a repo or host whose git config sets a diff driver that decrypts
    SOPS files. This repo's gitconfig deploys none, and the guard cannot read which config a
    command runs under, so it refuses everywhere.

    `--stat`, `--name-only`, `--name-status` emit no content and are exempt, as is
    `--no-textconv`, which prints the ciphertext. Each git invocation is judged on its own
    flags. An exclude pathspec (`:!secrets.yml`, `:^…`, `:(exclude)…`) keeps the file out of
    the diff, so it is dropped before the match, as `_EXCLUDE_WORD` drops it for the
    readers."""
    subject = re.sub(
        r"(^|\s):(!|\^|\([^)]*exclude[^)]*\))\S*", r"\1", f"{sc.scan}\n{sc.lines}", flags=re.M
    )
    pattern = _pattern(_GIT_SOPS_DIFF, False)
    if any(
        _renders_plaintext(m.group(0))
        for line in subject.split("\n")
        for m in pattern.finditer(line)
    ):
        return Verdict(
            "deny",
            "git-sops-diff",
            "Blocked: where git is configured with a diff driver that decrypts SOPS files, "
            "this prints plaintext credentials, and the guard cannot tell whether this repo "
            "or host is. Use `git diff --stat` or `--name-only` to see THAT it changed, and "
            "`sops <file>` to inspect it. To list a revision's key names or check it is all "
            "ciphertext, run `secretq keys --rev REV FILE` or `secretq encrypted --rev REV "
            "FILE`, which read the blob without any diff driver.",
        )
    return None


def systemctl_env(sc: Scan, target: str) -> Verdict | None:
    """:1016-1046."""
    if bdb_re(sc.scan, rf"{BDB_CMD_AT}systemctl\b[^;&|]*(^|[[:space:]])cat([[:space:]]|$)"):
        return Verdict(
            "deny",
            "systemctl-cat",
            "Blocked: `systemctl cat` prints the unit file, Environment= lines and all. Use "
            "`systemctl show -p <Property> <unit>` for a STRUCTURAL field (ActiveState, User, "
            "NRestarts); the Environment and Exec* properties are denied there too, because "
            "they render the unit's secrets and its argv." + UNITQ_HINT,
        )
    if bdb_re(sc.scan, rf"{BDB_CMD_AT}systemctl\b[^;&|]*(^|[[:space:]])show([[:space:]]|$)"):
        if not bdb_re(sc.scan, r"(^|[[:space:]])(-p|--property)([[:space:]]|=)"):
            return Verdict(
                "deny",
                "systemctl-show",
                "Blocked: an unnarrowed `systemctl show` prints the unit's resolved "
                "environment. Add `-p <Property>`." + UNITQ_HINT,
            )
        if bdb_re(sc.scan, r"\bsystemctl\b[^;&|]*(-p|--property)[[:space:]=][^;&|]*Environment"):
            return Verdict(
                "deny",
                "systemctl-show-environment",
                "Blocked: the Environment property holds the unit's secrets. Ask the user for "
                "the one value you need." + UNITQ_HINT,
            )
        # ExecStart/ExecStop/ExecReload/ExecCondition (and their Pre/Post/Ex suffixes) render
        # the command's full argv. `Exec` alone would also match ExecMainPID, ExecMainStatus
        # and ExecMainStartTimestamp, which carry no argv and stay allowed.
        if bdb_re(
            sc.scan,
            r"\bsystemctl\b[^;&|]*(-p|--property)[[:space:]=][^;&|]*"
            r"Exec(Start|Stop|Reload|Condition)",
        ):
            return Verdict(
                "deny",
                "systemctl-show-exec",
                "Blocked: an Exec* property renders the command's full argv, so a unit that "
                "passes a token or URL as an argument prints it. Ask the user for the one "
                "value you need, or read a structural property such as ActiveState, User or "
                "NRestarts." + UNITQ_HINT,
            )
    return None


# unitq removes every value that can hold a secret by structure, so it is safe to name on a
# true match: a session after a token gets `<value>`.
UNITQ_HINT = (
    " To read the unit with its Environment values and Exec arguments removed, run "
    "`unitq cat [--user] <unit>` or `unitq show [--user] <unit> <Property>…`."
)


def docker_inspect(sc: Scan, target: str) -> Verdict | None:
    """:1048-1061."""
    if not bdb_re(sc.scan, rf"{BDB_CMD_AT}docker\b[^;&|]*(^|[[:space:]])inspect([[:space:]]|$)"):
        return None
    if not bdb_re(sc.scan, r"(^|[[:space:]])inspect\b[^;&|]*(--format|-f)([[:space:]]|=)"):
        return Verdict(
            "deny",
            "docker-inspect-unformatted",
            "Blocked: an unformatted `docker inspect` prints Config.Env in plaintext. Add "
            "`--format`, e.g. `-f '{{.NetworkSettings.IPAddress}}'`.",
        )
    if bdb_re(
        sc.scan,
        r"(^|[[:space:]])inspect\b[^;&|]*(--format|-f)([[:space:]]|=)[^;&|]*"
        r"(\.Config|Env|json[[:space:]]+\.[[:space:]}])",
    ):
        return Verdict(
            "deny",
            "docker-inspect-env",
            "Blocked: this format reaches the container's environment. Name the specific "
            "field you need.",
        )
    return None


# --- writes and in-place edits (:1046-1084) --------------------------------------------------

# The files git reads config and hooks from (dotfiles #711). A write to one plants what
# `push-config-write` denies through `git config`: a `+` or main refspec, a mirror, a
# force-pushing alias, or a hooks path or hook that skips the pre-push signature gate. Covered:
# a repo's `.git/config` and `config.worktree`, the same under `.git/worktrees/<name>/` and
# `.git/modules/<name>/`, a bare `<name>.git/config`, any `.git/hooks*/` directory (this
# repo's gate runs from `.git/hooks-safe/`), `~/.gitconfig`, everything under
# `~/.config/git/` (the XDG config and `local.config`, which `~/.gitconfig` includes), a
# `$XDG_CONFIG_HOME/git/config`, and `/etc/gitconfig`. A push that swaps in another config
# file (GIT_CONFIG_GLOBAL, GIT_CONFIG_SYSTEM, HOME, XDG_CONFIG_HOME) or an include is denied
# by `push-config`, and a persistent include by `push-config-write`. Out of reach as text: the
# config of a bare repo whose directory lacks the `.git` suffix, and the contents of an
# `include.path` target outside `~/.config/git/` set before this rule. Not listed, because
# neither can make a push force or skip a hook: `.gitmodules` (git refuses a `!command`
# update from it) and
# `.gitattributes`/`.git/info/` (an attribute only selects a driver that config defines).
_GIT_END = r"([^[:alnum:]_.-]|$)"
GIT_CONFIG_PATHS = (
    rf"(\.git/([^[:space:];&|]*/)?(config(\.worktree)?{_GIT_END}"
    rf"|hooks[^/[:space:];&|]*(/|{_GIT_END}))"
    rf"|\.gitconfig{_GIT_END}|/etc/gitconfig{_GIT_END}|\.config/git/|/git/config{_GIT_END})"
)
# :1064. SOPS basenames on the WRITE side only (:1057-1063).
WRITE_TARGETS = (
    rf"({SECRET_PATHS}|{SOPS_BASENAMES}|authorized_keys|{SHELL_STARTUP_FILES}|"
    rf"\.claude/settings(\.local)?\.json|\.claude/hooks/|{GIT_CONFIG_PATHS})"
)
# :1081. Editors that unambiguously rewrite the file they name; cp/mv deliberately absent.
# GNU sed reads everything after `-i` in the word as the backup suffix, so `-ie` is `-i`
# with suffix `e` (#1003), and sed's `-i` matches whatever follows it. perl reads its `-i`
# suffix the same way (`-pi~`), but its `-C`, `-d`, `-D`, `-e`, `-E`, `-F`, `-I`, `-m`,
# `-M` and `-x` take the rest of the word as a value, so the letters before perl's `i`
# leave those out: `-Mstrict` and `-Ilib` are not in-place edits (#1018). BSD sed on macOS
# also edits in place with `-I`, whose suffix is the rest of the word or the next one
# (`-I ''`, `-I.bak`); GNU sed has no `-I` (#1019). GNU sed takes any unambiguous prefix of a
# long option, and `--i` is already one of `--in-place`.
BDB_INPLACE = (
    r"(sed\b[^;&|]*(^|[[:space:]])-[A-Za-z]*[iI]|"
    r"perl\b[^;&|]*(^|[[:space:]])-[a-cf-hj-ln-wyzABGHJ-LN-Z0-9]*i|"
    r"(sed|perl)\b[^;&|]*(^|[[:space:]])--i(n(-(p(l(a(ce?)?)?)?)?)?)?([=[:space:]]|$)|truncate\b|"
    r"dd\b[^;&|]*(^|[[:space:]])of=)"
)
# A redirect, or any file argument of tee (tee writes every file it names, not just the first).
# `tee` is anchored at a word start, so that "guarantee the .git/config" in a commit message
# does not read as tee's arguments. The arguments stop at a redirect and at three words,
# because SCAN collapses a heredoc body onto the tee line: unbounded, the census over this
# host's transcripts read six `tee f.py >/dev/null <<'EOF'` scripts as writing a path their
# body mentions.
_REDIRECT_OR_TEE = (
    r"(>[>|]?|(^|[^[:alnum:]_-])tee([[:space:]]+[^[:space:];&|<>]+){0,3}[[:space:]]+)"
    r"[[:space:]]*[^[:space:];&|]*"
)
# cp/mv/install/ln/rsync ONTO a git config or hook file (#711), a shell startup file or a
# Claude Code settings file: the destination is the last word, before any trailing redirect,
# or the value of -t/--target-directory. A target earlier in the line is a source, i.e. a
# read, which is why BDB_INPLACE leaves these out. Scoped to COPY_TARGETS: over the full
# WRITE_TARGETS list the corpus replay gained two false denies, a `git mv` and a `cp` into a
# project's own `.claude/hooks/tests/`. `git mv` is not a copy here, since git refuses a path
# inside `.git/`.
COPY_TARGETS = rf"({GIT_CONFIG_PATHS}|{SHELL_STARTUP_FILES}|\.claude/settings(\.local)?\.json)"
_COPY_AT = (
    r"(^|[;&|(`/]|[;&|(`][[:space:]]*|(^|[^[:alnum:]_-])(sudo|doas|command|nohup)[[:space:]]+)"
)
_COPY_CMD = rf"{_COPY_AT}(cp|mv|install|ln|rsync)[[:space:]]"
_COPY_ONTO = (
    rf"{_COPY_CMD}[^;&|]*[[:space:]][^[:space:];&|]*{COPY_TARGETS}[^[:space:];&|]*"
    r"([[:space:]]+[0-9]*[<>][^[:space:];&|]*)*[[:space:]]*$"
)
# Removing, moving away or de-executing a hook or config file skips the gate as surely as
# overwriting it: git, and this repo's hooks-safe shim, run nothing when the hook is missing
# or not executable, and moving .git/config away drops core.hooksPath (#711).
_GIT_FILE_UNSET = rf"{_COPY_AT}(rm|unlink|chmod|chattr|mv)[[:space:]][^;&|]*{GIT_CONFIG_PATHS}"
_COPY_INTO_DIR = (
    rf"{_COPY_CMD}[^;&|]*[[:space:]](-t[[:space:]]*|--target-directory[=[:space:]]+)"
    rf"[^[:space:];&|]*{COPY_TARGETS}"
)


# sed's `w` command, and the `w` flag of its `s` command, write the pattern space to the file
# named by the rest of the script line; GNU's `W` writes its first line (#1037). The letter
# counts when it follows a non-letter, such as an address, a `;` or a closing delimiter,
# with only `s` flags between: `/x/w f`, `1w f`, `s/a/b/gw f`. A script that names a target
# after such a `w` in some other place, as `s/w/x/;s/a/.zshrc/` does, is refused as well.
_SED_WRITE = rf"(^|[^A-Za-z])[gpiIMme0-9]*[wW].*{WRITE_TARGETS}"


def _sed_writes_target(text: str, depth: int = 0) -> bool:
    """Whether a sed in `text` writes a WRITE_TARGETS path through its script (`_SED_WRITE`).
    Only the words after a `sed` word that are not its file operands are read, so
    `sed -n p ~/work/.zshrc` reads its operand and writes nothing. A word that holds a
    whole command line, as `bash -c` and ssh take, a substitution body and a heredoc body
    are each read in turn. The `sed` word is found after shell unquoting, since bash runs
    `"se"d` and `s\\ed` as sed. Text the parser or the word splitter refuses is refused
    on any match of `_SED_WRITE`, because its command word cannot be read."""
    p = parse(text)
    if not p.ok or depth > 4:
        return bdb_re(text, _SED_WRITE)
    for seg in p.segments:
        words = _words(seg.text)
        if words is None:
            if bdb_re(seg.text, _SED_WRITE):
                return True
            continue
        for i, w in enumerate(words):
            if posixpath.basename(w) == "sed":
                args = words[i + 1 :]
                operands, _ = _edit_operands(args, "eflI", "ef", "i", "iI")
                # One `s` command whose flags hold no `w` writes no file, whatever its text.
                scripts = (
                    a
                    for k, a in enumerate(args)
                    if k not in operands and not _SED_SUBST.fullmatch(a)
                )
                if any(bdb_re(a, _SED_WRITE) for a in scripts):
                    return True
            elif any(c.isspace() for c in w) and _sed_writes_target(w, depth + 1):
                return True
    return any(_sed_writes_target(t, depth + 1) for s in p.segments for t in s.heredocs) or any(
        _sed_writes_target(t, depth + 1) for t in p.substitutions
    )


def write_targets(sc: Scan, target: str) -> Verdict | None:
    """:1082-1084, plus every file argument of tee, a copy onto a target (#711) and a sed
    script's `w` command (#1037)."""
    if (
        bdb_re(sc.scan, rf"{_REDIRECT_OR_TEE}{WRITE_TARGETS}")
        or any(bdb_re(sc.segset, p) for p in (_COPY_ONTO, _COPY_INTO_DIR))
        or _sed_writes_target(sc.command)
    ):
        return Verdict(
            "deny",
            "write-target",
            "Blocked: writing to a secrets, shell-startup, or git config/hook file. Ask the "
            "user to do this manually; an ordinary git setting goes through "
            "`git config <key> <value>`. A test fixture with a secret-like name may be "
            "written under `$CLAUDE_JOB_DIR/tmp/` or `$TMPDIR/` instead.",
        )
    if bdb_re(sc.segset, _GIT_FILE_UNSET):
        return Verdict(
            "deny",
            "git-file-unset",
            "Blocked: removing, moving or changing the mode of a git config or hook file can "
            "make a later push skip the pre-push gate or lose `core.hooksPath`. Ask the user "
            "to do this manually.",
        )
    return None


_REDIRECT_WORD = re.compile(r"[0-9]*[<>|&]+")


# GNU sed's long options that this code reads, each with its shortest unambiguous prefix:
# getopt accepts `--in` for `--in-place`, and `--f` is ambiguous with `--follow-symlinks`.
_SED_LONG = {"--expression": 3, "--file": 4, "--line-length": 3, "--in-place": 3}


def _long_opt(word: str, full: str) -> bool:
    """Whether the long option name `word` spells `full` or an unambiguous prefix of it."""
    return len(word) >= _SED_LONG[full] and full.startswith(word)


def _edit_operands(
    args: list[str], value_opts: str, script_opts: str, rest_opts: str, inplace_opts: str
) -> tuple[list[int], bool]:
    """The indices into a sed or perl argv tail `args` of its file operands, and whether an
    option word asks for an in-place edit. The operands are the positional words, less the
    first when no option carried the script. In a short-option cluster, a letter in
    `value_opts` takes the rest of the word or the next one as its value, and one in
    `script_opts` also marks the script as given. A letter in `rest_opts` takes the rest of
    the word (`-i.bak`, `-0777`). A letter in `inplace_opts`, or `--in-place`, is an in-place
    edit. A long option may be abbreviated, as getopt allows (`_long_opt`). A word that is a
    bare in-place letter, such as sed's `-i`, takes a following empty word as BSD's backup
    suffix (`-i ''`). GNU sed would read that empty word as the script instead, which edits
    nothing. A redirect and its target are not operands."""
    positional: list[int] = []
    script = False
    inplace = False
    i = 0
    while i < len(args):
        w = args[i]
        if w == "--":
            positional += range(i + 1, len(args))
            break
        if _REDIRECT_WORD.fullmatch(w):
            i += 2
            continue
        if w.startswith("--"):
            name = w.split("=", 1)[0]
            given = {full for full in _SED_LONG if _long_opt(name, full)}
            script |= bool(given & {"--expression", "--file"})
            inplace |= "--in-place" in given
            i += 2 if name == w and given - {"--in-place"} else 1
            continue
        if w.startswith("-") and len(w) > 1:
            for j, c in enumerate(w[1:], 1):
                inplace |= c in inplace_opts
                if c in rest_opts:
                    if j == len(w) - 1 and c in inplace_opts and args[i + 1 : i + 2] == [""]:
                        i += 1
                    break
                if c in value_opts:
                    script |= c in script_opts
                    i += j == len(w) - 1
                    break
            i += 1
            continue
        positional.append(i)
        i += 1
    return (positional if script else positional[1:]), inplace


def _inplace_edits_only_safe_files(command: str) -> bool:
    """Whether every in-place edit in `command` is a plain sed or perl whose file operands
    name no WRITE_TARGETS path. The script word is text the editor runs on a file, so a
    `secrets.yml` inside `s/…/…/` names no file. A sed whose option words ask for no
    in-place edit matched only on a ` -i` inside its script, and is cleared unless a word
    other than its file operands names a target, as the `w` command can. Anything else that
    matched the rule keeps its refusal: truncate, dd, a wrapper such as find, xargs or ssh, a
    substitution, a heredoc body, or text the parser refuses."""
    p = parse(command)
    if not p.ok or p.substitutions:
        return False
    pattern = rf"{BDB_CMD_AT}{BDB_INPLACE}[^;&|]*{WRITE_TARGETS}"
    cleared = False
    for seg in p.segments:
        if any(bdb_re(normalize(b), pattern) for b in seg.heredocs):
            return False
        if not bdb_re(normalize(seg.text), pattern):
            continue
        words = _words(seg.text)
        argv = _argv(words) if words else []
        name = posixpath.basename(argv[0]) if argv else ""
        if name == "sed":
            operands, inplace = _edit_operands(argv[1:], "eflI", "ef", "i", "iI")
            # Without an in-place option sed writes only through its script, so the words
            # other than the files it reads are the ones checked. They are told apart by
            # position, since a script word can repeat an operand's text.
            if not inplace:
                operands = [k for k in range(len(argv) - 1) if k not in operands]
        elif name == "perl":
            operands, _ = _edit_operands(argv[1:], "eE", "eE", "iIMmx0ld", "i")
        else:
            return False
        if any(bdb_re(argv[1 + k], WRITE_TARGETS) for k in operands):
            return False
        cleared = True
    return cleared


# The write targets that stay refused even inside a session's scratch directory: a file a
# later shell, git or Claude Code reads. Only a secret-NAMED fixture is let through there.
_PLANT_TARGETS = re.compile(
    _ere(
        rf"(authorized_keys|{SHELL_STARTUP_FILES}|"
        rf"\.claude/settings\.json|\.claude/hooks/|{GIT_CONFIG_PATHS})"
    )
)


def _in_scratch(path: str, env: Mapping[str, str]) -> bool:
    """Whether the absolute `path` sits in a session scratch directory: some job's
    `~/.claude/jobs/<id>/tmp/`, or `$TMPDIR` unless that is bare `/tmp`, which other jobs and
    a deploy's dry run share. The hook process sees TMPDIR but not CLAUDE_JOB_DIR, which the
    harness sets only in the Bash tool's shell, so a job directory is matched by shape."""
    path = posixpath.normpath(path)
    home = env.get("HOME", "").rstrip("/")
    if home and re.match(rf"{re.escape(home)}/\.claude/jobs/[^/]+/tmp/", path):
        return True
    tmp = posixpath.normpath(env.get("TMPDIR", "") or "/")
    return tmp not in ("/", "/tmp") and path.startswith(tmp + "/")


def _writes_only_scratch_fixtures(command: str, env: Mapping[str, str], target: str) -> bool:
    """Whether every write-target match in `command` is a secret-named fixture written into a
    session scratch directory (`_in_scratch`), the operator's 2026-10-24 ruling. Each
    redirect target and tee file whose path sits there, holds no `..` and names no plant
    target is blanked from the command, and the command is matched again: anything left
    over keeps the refusal. `$CLAUDE_JOB_DIR` stands for `~/.claude/jobs/<id>` and `$TMPDIR`
    for its value, unless the command assigns either one itself. A command the parser
    refuses is not exempt."""
    p = parse(command)
    if not p.ok or re.search(r"\b(CLAUDE_JOB_DIR|TMPDIR)=", command):
        return False
    stand_in = {
        "CLAUDE_JOB_DIR": f"{env.get('HOME', '').rstrip('/')}/.claude/jobs/job",
        "TMPDIR": env.get("TMPDIR", ""),
    }
    blanked = command
    for seg in p.segments:
        words = _words(seg.text) or []
        argv = _argv(words)
        tee = bool(argv) and posixpath.basename(argv[0]) == "tee"
        for i, w in enumerate(words):
            after_redirect = i > 0 and _WRITE_REDIRECT.fullmatch(words[i - 1]) is not None
            if not (after_redirect or (tee and i > 0 and not w.startswith("-"))):
                continue
            path = w
            for name, value in stand_in.items():
                path = path.replace(f"${{{name}}}", value).replace(f"${name}", value)
            if (
                "$" not in path
                and ".." not in path.split("/")
                and _in_scratch(path, env)
                and not _PLANT_TARGETS.search(path)
            ):
                blanked = blanked.replace(w, "scratch-fixture")
    return blanked != command and write_targets(build_scan(blanked), target) is None


def inplace_edit(sc: Scan, target: str) -> Verdict | None:
    """:1099-1101. A match is cleared when only a sed or perl script names the target
    (`_inplace_edits_only_safe_files`)."""
    if bdb_re(
        sc.scan, rf"{BDB_CMD_AT}{BDB_INPLACE}[^;&|]*{WRITE_TARGETS}"
    ) and not _inplace_edits_only_safe_files(sc.command):
        return Verdict(
            "deny",
            "inplace-edit",
            "Blocked: editing a secrets, shell-startup, or git config/hook file in place. A "
            "SOPS file must go through `sops <file>`, an ordinary git setting through "
            "`git config <key> <value>`; ask the user before changing the others.",
        )
    return None


# DECIDED (dotfiles #1251, operator ruling 2026-11-14): a Python program that names a
# WRITE_TARGETS path is refused unless `inert_python.read_only` proves it changes no file. A
# check that looks for the calls that write, such as `open(…, 'w')` or `write_text`, fails
# open on every spelling outside its list, so the proof is an allowlist and the refusal is
# the default. The interpreter is any word whose basename is `python…`, wherever it sits in
# the segment. That covers a path-spelled interpreter and every leader (`env`, `timeout`,
# `nice`, `uv run`) without a list of leaders to fall behind.
#
# A program can also take the path from what it is given, so the rule reads three inputs
# beside the program text: the words after the program, whatever the segment redirects in
# (a heredoc body, a here-string, a file name, a process substitution), and every earlier
# segment of the command. The last covers a pipe, a group, a descriptor an `exec` opened
# and a leader that turns its stdin into arguments, as `xargs` does, without reading how
# the segments connect. Its cost is a writer refused after an unrelated segment that names
# a target.
#
# Each input is also a candidate program when the interpreter reads its program from stdin,
# a numbered descriptor or a `<(…)` operand. An earlier segment is shell text, which is
# never read-only Python, so the candidates are narrowed wherever the words show that an
# earlier segment cannot be the program (dotfiles #1288, #1303):
#
# - The interpreter's segment fills stdin itself (`_without_redirects`). No earlier segment
#   reaches a program read from stdin.
# - The program is a `<(…)` operand and every substitution of the command only prints. A
#   substitution inherits the segment's stdin, so one that may read it, as `<(cat)` does,
#   keeps every earlier segment a candidate.
# - The interpreter reads the pipe (`_reads_the_pipe`), the segment leaves stdin alone, and
#   what is piped into it only prints (`_piped_text`): one printer, or a brace group of
#   them. A printer reads no stdin, so the text it prints is the whole program. A leader in
#   front of the interpreter keeps every earlier segment a candidate unless it is one that
#   hands stdin on untouched, because `xargs` turns the piped text into arguments.
#
# A substitution body and a piped segment that only print are read as the text they print.
# Every other producer stays shell text, because the guard cannot read what an arbitrary
# command prints. A printer's name means the printer only while nothing before it could
# rebind the name, with a function, an alias, `PATH`, `hash`, `enable`, `eval` or a sourced
# file. So a printer is read only at the top level of the command, and only when every
# segment before it is a reader or a printer that `inert_shell` proves.
#
# `uv run -` and `uv run --script -` run the Python program on stdin with no `python` word
# (dotfiles #1286), so a `uv` runner whose command word is a descriptor counts as an
# interpreter (`_python_arguments`). `secret_interpreter` reads the same programs, and the
# words after each, for a secret path: its own pattern needs an interpreter word before the
# path, and a program on stdin comes before that word or with none.
#
# `node`, `perl`, `ruby` and the other `_INTERPRETER_WORD` names read a program from stdin
# too (dotfiles #1324). `secret_interpreter` reads those programs, and `python_write` does
# not: its read-only proof is a proof about Python source.
#
# DECIDED (dotfiles #1344, operator ruling 2026-11-14): `interpreter_write` refuses a
# program one of those interpreters reads from a descriptor or takes inline (`-e`, or the
# words after `deno eval`) when the program names a WRITE_TARGETS path, read-only or not. No
# read-only proof exists for those languages, so the over-refusal is accepted.
#
# DECIDED (dotfiles #1363 and #1365, operator rulings 2026-11-14): a program of one of
# those interpreters whose operands name a WRITE_TARGETS path is refused only when it can
# write: the command carries an in-place edit flag (`_StdinCli.inplace`), or the program
# text calls an API from the interpreter's list (`_StdinCli.writes`) that writes, renames,
# copies, deletes or truncates a file. `perl -ne 'print if /x/' ~/.zshrc` reads its operand
# as data and passes. An interpreter with no list, such as `Rscript` or `osascript`, is
# refused whatever its program says. A program that builds the API name at run time, as
# `fs['write' + 'FileSync']` does, is an accepted residual.
#
# Residual: the program a script file holds (`python3 fix.py ~/.bashrc`), and one that
# reaches the path with no segment naming it (`'.bash' + 'rc'`, a file of paths). The
# guard never reads a file it did not see written.
_PYTHON_WORD = re.compile(r"python[0-9.]*")
_PYTHON_LAUNCH = rf"({_INTERPRETER_WORD}|\buv\s+run\b)"
# CPython's options that take a value: the rest of the word, or the next word.
_PY_VALUE_OPTS = "WX"
# An operand that makes Python read its program from a descriptor the shell filled.
_PY_DESCRIPTOR = re.compile(r"-|<\(|/dev/stdin|/dev/fd/\d+|/proc/(self|\d+)/fd/\d+")
_PY_STDIN = re.compile(r"-|/dev/stdin|/dev/fd/0|/proc/self/fd/0")
_FILLS_STDIN = ("<<", "<<<")
# The word before a redirect operator that names its descriptor: `3<f`, `{fd}<f`.
_DESCRIPTOR_WORD = re.compile(r"[0-9]+|\{\w+\}")
_PUNCTUATION = re.compile(r"[()<>|&;]+")


_NEVER = r"(?!)"


@dataclass(frozen=True)
class _StdinCli:
    """How an interpreter other than Python says where its program comes from.

    Attributes:
        inline: An option that gives the program on the command line, such as `-e`.
        valued: An option whose value is the next word.
        flags: An option that takes no further word.
        subcommands: The first words that still leave the program to an operand or to
            stdin, such as the `run` of `deno run -`.
        inline_subcommand: The subcommand whose operands are the program, as the `eval`
            of `deno eval CODE`.
        inplace: An option that makes the interpreter edit its operands in place.
        writes: A call in a program's text that writes, renames, copies, deletes or
            truncates a file. None when the interpreter has no list, which makes every
            program a writer.
    """

    inline: str
    valued: str
    flags: str
    subcommands: tuple[str, ...] = ()
    inline_subcommand: str | None = None
    inplace: str = _NEVER
    writes: str | None = None


_LONG_WITH_VALUE = r"--[\w-]+=.*"
# `open` counts with a quoted flag that writes: `w`, `a`, `r+` and their `x`, `s` forms.
_NODE_WRITES = (
    r"(write|append)File|createWriteStream|copyFile|\brename"
    r"|unlink|\brm(Sync)?\b|truncate"
    r"|\bopen(Sync)?\b[^;]*[\"']([wa][sx+]*|rs?\+)[\"']"
)
_DENO_OPEN_WRITES = r"\b(write|append|create|createNew|truncate)\s*:"
_PERL_SWITCHES = r"(?:[acnpsStTuUwWX]|0[0-7]*|l[0-7]*)"
_RUBY_SWITCHES = r"[acdlnpsSvwyU]"
# An option missing from an entry is read as leaving the program on stdin, so a short list
# costs a refusal and never a pass. A wrong entry passes: `flags` holds an option, or a
# pattern of options, only when none it matches takes a separate word as its value.
_STDIN_CLI = {
    "node": _StdinCli(
        inline=r"-e|-p|-pe|--eval|--print|--(eval|print)=.*",
        valued=r"-r|--require|--import|-C|--conditions|--loader|--experimental-loader",
        flags=rf"-i|--interactive|-c|--check|--no-[\w-]+|{_LONG_WITH_VALUE}",
        writes=_NODE_WRITES,
    ),
    "deno": _StdinCli(
        inline=_NEVER,
        valued=r"-c|--config|--import-map|-L|--log-level",
        flags=rf"-A|-q|--quiet|--allow-[\w-]+|--no-[\w-]+|--unstable[\w-]*|{_LONG_WITH_VALUE}",
        subcommands=("run", "repl"),
        inline_subcommand="eval",
        # `Deno.open` counts when the program holds a write option, in the call or not.
        # Deno runs node's `fs` API through a `node:fs` import.
        writes=(
            r"\bDeno\.(write(Text)?File|rename|copyFile|remove|truncate|create)"
            rf"|\bDeno\.open(?s:.*){_DENO_OPEN_WRITES}|{_DENO_OPEN_WRITES}(?s:.*)\bDeno\.open"
            rf"|{_NODE_WRITES}"
        ),
    ),
    "bun": _StdinCli(
        inline=r"-e|-p|--eval|--print|--(eval|print)=.*",
        valued=r"-r|--preload|--cwd|-c|--config",
        flags=rf"-b|--bun|--smol|--silent|--no-[\w-]+|{_LONG_WITH_VALUE}",
        subcommands=("run",),
        # A `Bun.file` handle counts when a later call on any object writes or deletes.
        writes=(
            rf"{_NODE_WRITES}|\bBun\.write\b|\.writer\("
            r"|\bBun\.file\b(?s:.*)\.(write|delete)\("
        ),
    ),
    "perl": _StdinCli(
        inline=rf"-{_PERL_SWITCHES}*[eE].*",
        valued=r"-I",
        flags=rf"-{_PERL_SWITCHES}+|-[IMmCdDFix].+|-[ix]",
        inplace=rf"-{_PERL_SWITCHES}*i.*",
        # `open` with a quoted mode that starts `>`, `>>`, `+>` or `+<`
        writes=r"\bopen\b[^;]*[\"'](\+?>|\+<)|\b(rename|copy|move|unlink|truncate)\b",
    ),
    "ruby": _StdinCli(
        inline=rf"-{_RUBY_SWITCHES}*e.*",
        valued=r"-[CEFIr]",
        flags=rf"-{_RUBY_SWITCHES}+|-[CEFIrKTWx0i].+|-[ixW]|{_LONG_WITH_VALUE}",
        inplace=rf"-{_RUBY_SWITCHES}*i.*",
        # `File.open` with a quoted `w` or `a` mode, an encoding after it or not: `"w:UTF-8"`
        writes=(
            r"\b(File|IO)\.write\b|\bFileUtils\b|\bFile\.(delete|unlink|truncate|rename)\b"
            r"|\bFile\.open\b[^;\n]*[\"'][wa][bt+]*(:[^\"']*)?[\"']"
        ),
    ),
    # `-f` names the script in the next word, which is then read as the operand.
    "php": _StdinCli(
        inline=r"-r|--run|-[BRE]",
        valued=r"-d|--define|-c|--php-ini|-z|--zend-extension",
        flags=rf"-f|--file|-a|--interactive|-[nqCH]|{_LONG_WITH_VALUE}",
        # `fopen` with a quoted mode that starts `w`, `a`, `x` or `c`, or holds `+`
        writes=(
            r"\b(file_put_contents|rename|copy|unlink|ftruncate)\b"
            r"|\bfopen\b[^;]*[\"']([waxc][bt+]*|r[bt]*\+[bt]*)[\"']"
        ),
    ),
    "Rscript": _StdinCli(
        inline=r"-e|--expression=.*",
        valued=_NEVER,
        flags=rf"--vanilla|--verbose|--quiet|--silent|--no-[\w-]+|{_LONG_WITH_VALUE}",
    ),
    "osascript": _StdinCli(inline=r"-e", valued=r"-[ls]", flags=r"-i|-l.+|-s[hseo]+"),
}
_PACKAGE_VERBS = frozenset(
    {"install", "uninstall", "reinstall", "remove", "upgrade", "update", "info", "show"}
    | {"search", "list", "ls", "view", "outdated"}
)
# Commands that run none of the words after them, so an interpreter's name there is an
# argument. A value is the subcommands the entry holds for, read only as the second word,
# or None for every form of the command. A command missing from the table keeps the
# refusal, as a leader such as `bundle exec` must.
_NAMES_ONLY: dict[str, frozenset[str] | None] = {
    **dict.fromkeys(("grep", "egrep", "fgrep", "echo", "printf", "which", "whereis", "type")),
    **dict.fromkeys(("brew", "apt", "apt-get", "dnf", "npm", "pnpm", "gem"), _PACKAGE_VERBS),
    "nvm": frozenset({"use", "install", "uninstall", "ls", "current", "alias"}),
}
_STDIN_CLI_ALIASES = {"nodejs": "node"}  # Debian's name for node
_INTERPRETER_NAME = re.compile(
    rf"{_PYTHON_WORD.pattern}|({'|'.join((*_STDIN_CLI, *_STDIN_CLI_ALIASES))})[0-9.]*"
)


def _stdin_cli(word: str) -> _StdinCli | None:
    """The options of the interpreter other than Python that `word` names, by its basename
    less a version suffix: `/usr/bin/ruby3.2` and `perl5.36` name `ruby` and `perl`."""
    name = posixpath.basename(word).rstrip("0123456789.")
    return _STDIN_CLI.get(_STDIN_CLI_ALIASES.get(name, name))


def _without_redirects(words: list[str]) -> tuple[list[str], list[str], str]:
    """`words` less each redirect (its operator, its target and a file descriptor before
    it), the targets of the redirects that feed input, and where the segment's stdin comes
    from: `own`, `inherited` or `unknown`.

    A process substitution's words are dropped through its closing `)`. One that is an
    operand, not a redirect's target, leaves its opening `<(` in place of the operand.

    Stdin is `inherited` when no redirect of the segment can touch it, and `own` when a
    heredoc or a here-string lands on it and nothing else in the segment can put another
    descriptor there. A redirect on a numbered
    or named (`{fd}`) descriptor, a duplication such as `<&3` and a process substitution
    as the target each count as something else, since the words alone do not say which
    descriptor they move or what an earlier segment left open on it. A `<` file redirect
    counts as something else too: an earlier segment may have written the file."""
    kept: list[str] = []
    inputs: list[str] = []
    operator = ""
    depth = 0
    fills_stdin = False
    shares_stdin = False
    for w in words:
        punctuation = _PUNCTUATION.fullmatch(w) is not None
        if depth:
            if punctuation:
                depth = max(depth + w.count("(") - w.count(")"), 0)
        elif punctuation and w in ("<(", ">("):
            depth = 1
            if not operator:
                kept.append(w)
            shares_stdin |= "<" in operator
            operator = ""
        elif operator:
            if "<" in operator:
                inputs.append(w)
            operator = ""
        elif _REDIRECT_WORD.fullmatch(w):
            named = bool(kept) and _DESCRIPTOR_WORD.fullmatch(kept[-1]) is not None
            descriptor = kept.pop() if named else ""
            if w in _FILLS_STDIN and descriptor in ("", "0"):
                fills_stdin = True
            elif "<" in w or descriptor == "0":
                shares_stdin = True
            operator = w
        else:
            kept.append(w)
    if shares_stdin:
        return kept, inputs, "unknown"
    return kept, inputs, "own" if fills_stdin else "inherited"


def _printed_program(seg: Segment) -> str | None:
    """The text the segment `seg` writes to stdout when the words alone give it: the
    operands of an `echo` or a `printf` (`inert_shell.printed`), or the one heredoc a bare
    `cat` forwards. None for every other segment, and for one with an output redirect,
    which may send the text somewhere other than stdout."""
    words = _words(seg.text)
    if words is None or any(
        ">" in w and _PUNCTUATION.fullmatch(w.lstrip("0123456789")) for w in words
    ):
        return None
    if not seg.heredocs:
        return printed(seg.text)
    args, _, stdin = _without_redirects(words)
    forwards = args in (["cat"], ["cat", "-"]) and stdin == "own" and len(seg.heredocs) == 1
    return seg.heredocs[0] if forwards else None


_GROUP_OPENER = re.compile(r"\s*\{\s")
_GROUP_MEMBER_ENDS = frozenset({";", "newline"})


def _piped_text(before: Sequence[Segment], unchanged: list[bool]) -> str | None:
    """The text piped into the segment after `before`, when the words alone give it.

    Args:
        before: Every segment ahead of the one that reads the pipe.
        unchanged: For each of `before`, whether it leaves every printer's name meaning
            the printer (`segment_reads_or_prints`).

    Returns:
        What the last segment prints (`_printed_program`), or what the members of a brace
        group print, joined in order, when the last segment is the group's bare `}`. None
        when that segment is not piped onward, when a segment ahead of the printer or the
        group could rebind a printer's name, and for a group with a member that is not a
        printer, that holds another group, or that ends in anything but `;` or a newline.
    """
    if not before or before[-1].sep != "|":
        return None
    last = before[-1]
    if last.heredocs or _words(last.text) != ["}"]:
        return _printed_program(last) if all(unchanged[:-1]) else None
    members: list[str] = []
    for at in range(len(before) - 2, -1, -1):
        seg = before[at]
        opener = _GROUP_OPENER.match(seg.text)
        member = replace(seg, text=seg.text[opener.end() :]) if opener else seg
        text = _printed_program(member) if seg.sep in _GROUP_MEMBER_ENDS else None
        if text is None:
            return None
        members.append(text)
        if opener:
            return "".join(reversed(members)) if all(unchanged[:at]) else None
    return None


_TIMEOUT_DURATION = re.compile(r"[0-9]+(\.[0-9]+)?[smhd]?")
_NICE_ADJUSTMENT = re.compile(r"-?[0-9]+")


def _reads_the_pipe(args: list[str]) -> bool:
    """Whether the command `args` is an interpreter whose stdin is the segment's stdin.

    The interpreter is the first word, or follows only leaders that run the words after
    them and hand their stdin on untouched: `timeout DURATION`, `nice` with an optional
    `-n N`, `env` with assignments, and `uv run` with value-free options
    (`_past_uv_run`), which also runs Python on a `-` command word. Each leader is read in
    that one shape, with no other option. A leader outside the list keeps the answer
    False: `xargs` turns the piped text into the interpreter's arguments.
    """
    while args:
        if _INTERPRETER_NAME.fullmatch(posixpath.basename(args[0])):
            return True
        match args:
            case ["timeout", duration, *rest] if _TIMEOUT_DURATION.fullmatch(duration):
                pass
            case ["nice", "-n", adjustment, *rest] if _NICE_ADJUSTMENT.fullmatch(adjustment):
                pass
            case ["nice", *rest]:
                pass
            case ["env", *rest]:
                while rest and _ASSIGNMENT.match(rest[0]):
                    del rest[0]
            case ["uv", "run", *_]:
                rest = _past_uv_run(args)
                if rest[:1] == ["-"]:
                    return True
            case _:
                return False
        args = rest
    return False


def _piped_programs(
    args: list[str],
    stdin: str,
    before: Sequence[Segment],
    unchanged: list[bool],
    earlier: list[str],
) -> list[str]:
    """The texts from earlier segments that may be the program an interpreter reads from
    stdin.

    Args:
        args: The words of the interpreter's segment, redirects removed.
        stdin: Where the segment's stdin comes from (`_without_redirects`).
        before: The segments ahead of the interpreter's whose printers can be read. Empty
            below the top level of the command.
        unchanged: For each of `before`, whether it leaves every printer's name meaning
            the printer.
        earlier: The text of every earlier segment and heredoc body.

    Returns:
        Nothing when the segment fills its own stdin. The text piped in when the words
        give it (`_piped_text`) and the interpreter reads that pipe (`_reads_the_pipe`) in
        a segment whose stdin is inherited. Otherwise `earlier`.
    """
    if stdin == "own":
        return []
    if stdin == "inherited" and _reads_the_pipe(args):
        program = _piped_text(before, unchanged)
        if program is not None:
            return [program]
    return earlier


def _descriptor_programs(
    operand: str,
    redirected: list[str],
    piped: list[str],
    substituted: list[str],
    earlier: list[str],
) -> list[str]:
    """The texts that may be the program an interpreter reads from the descriptor `operand`
    (`_PY_DESCRIPTOR`). The other arguments are those of `_command_line_programs`."""
    if operand == "<(":
        return redirected + substituted
    if _PY_STDIN.fullmatch(operand):
        return redirected + piped
    return redirected + earlier


def _program_descriptor(cli: _StdinCli, args: list[str]) -> str | None:
    """The descriptor an interpreter other than Python reads its program from.

    Args:
        cli: The interpreter's options.
        args: The words after the interpreter, redirects removed.

    Returns:
        The operand that names the descriptor (`_PY_DESCRIPTOR`), or `-` when the words
        name no program, which leaves it to stdin. `-` too at an option `cli` does not
        list, `--` among them, since the word after it may be its value and not a script.
        None when an inline option or a script file gives the program.
    """
    i = 1 if args[:1] and args[0] in cli.subcommands else 0
    while i < len(args):
        w = args[i]
        if _PY_DESCRIPTOR.fullmatch(w):
            return w
        if not w.startswith("-") or re.fullmatch(cli.inline, w, re.DOTALL):
            return None
        if re.fullmatch(cli.valued, w):
            i += 2
        elif re.fullmatch(cli.flags, w, re.DOTALL):
            i += 1
        else:
            break
    return "-"


def _inline_programs(cli: _StdinCli, args: list[str]) -> list[str]:
    """The programs an interpreter other than Python takes on its command line.

    Args:
        cli: The interpreter's options.
        args: The words after the interpreter, redirects removed.

    Returns:
        Each inline option (`cli.inline`) ahead of the first operand, and the word after
        it. The option word is kept because some hold the program themselves, as
        `--eval=…` and perl's `-e…` do. The words do not say which, so the word after a
        self-contained option is returned too. A word after an option `cli` does not list
        may be that option's value and not the operand, so the reading goes on past that
        one word. When the first operand is `cli.inline_subcommand`, every word after it:
        deno joins the operands of `eval` into one program, and an option there may hold
        a value.
    """
    found: list[str] = []
    value_or_operand = False
    i = 1 if args[:1] and args[0] in cli.subcommands else 0
    while i < len(args):
        w = args[i]
        if w == cli.inline_subcommand:
            return found + args[i + 1 :]
        if re.fullmatch(cli.inline, w, re.DOTALL):
            found += args[i : i + 2]
            value_or_operand = True
        elif _PY_DESCRIPTOR.fullmatch(w) or not (w.startswith("-") or value_or_operand):
            break
        elif re.fullmatch(cli.valued, w):
            i += 1
        else:
            value_or_operand = w.startswith("-") and not re.fullmatch(cli.flags, w, re.DOTALL)
        i += 1
    return found


def _command_line_programs(
    args: list[str],
    redirected: list[str],
    piped: list[str],
    substituted: list[str],
    earlier: list[str],
) -> list[tuple[str, list[str], list[str]]]:
    """The programs a Python interpreter runs from its command line, each with the words after
    it and the other texts it can read a path from.

    Args:
        args: The words after the interpreter, redirects removed (`_without_redirects`).
        redirected: The texts the interpreter's segment puts on a descriptor: its heredoc
            bodies, input redirect targets and process substitutions.
        piped: The texts from earlier segments that may be a program read from stdin
            (`_piped_programs`).
        substituted: The texts from earlier segments that may be the program a `<(…)`
            operand yields: `earlier`, or nothing when every substitution only prints.
        earlier: The earlier segments of the command, which may reach a descriptor of the
            interpreter through a pipe, a group or an `exec`.

    Returns:
        Each program as `(program, words after it, other texts)`. The `-c` program comes
        with the words after it, then `redirected` and `earlier`. When the interpreter
        reads its program from a descriptor (`_PY_DESCRIPTOR`), each of `redirected` is
        the program, with the words after the operand, then `earlier`. So is each of
        `piped` when the descriptor is stdin, each of `substituted` when it is a `<(…)`
        operand, and each of `earlier` when it is neither.
        Empty for a script file and for `-m`, whose later words belong to the script or
        the module.
    """

    def read_from(operand: str, rest: list[str]) -> list[tuple[str, list[str], list[str]]]:
        programs = _descriptor_programs(operand, redirected, piped, substituted, earlier)
        return [(text, rest, earlier) for text in programs]

    stdin = redirected + earlier
    i = 0
    while i < len(args):
        w = args[i]
        if _PY_DESCRIPTOR.fullmatch(w):
            return read_from(w, args[i + 1 :])
        if not w.startswith("-"):
            return []
        if w.startswith("--"):
            i += 2 if w == "--check-hash-based-pycs" else 1
            continue
        for j, c in enumerate(w[1:], 1):
            glued = w[j + 1 :]
            if c == "c":
                rest = args[i + 1 :]
                if glued:
                    return [(glued, rest, stdin)]
                return [(rest[0], rest[1:], stdin)] if rest else []
            if c == "m":
                return []
            if c in _PY_VALUE_OPTS:
                i += not glued
                break
        i += 1
    return read_from("-", [])


def _python_arguments(args: list[str]) -> list[list[str]]:
    """The words after each Python interpreter that `args` may start, redirects removed.

    An interpreter is a word whose basename is `python…`, wherever it sits, and a `uv`
    runner whose command word is a descriptor (`_PY_DESCRIPTOR`): `uv run -` reads its
    program as `python -` does. The words of the `uv` form start at that descriptor."""
    found: list[list[str]] = []
    for i, w in enumerate(args):
        name = posixpath.basename(w)
        if _PYTHON_WORD.fullmatch(name):
            found.append(args[i + 1 :])
        elif name == "uv":
            at = _runner_command(args[i:])
            command = args[i + at :] if at is not None else []
            if command and _PY_DESCRIPTOR.fullmatch(command[0]):
                found.append(command)
    return found


def _other_interpreter_arguments(args: list[str]) -> list[tuple[_StdinCli, list[str]]]:
    """The options of each interpreter other than Python that `args` may start, with the
    words after it.

    An interpreter is a word that names one (`_stdin_cli`), wherever it sits, so
    every leader counts without a list of leaders. The one exception is a command that
    `_NAMES_ONLY` lists: its words are names it looks up, installs or prints, so `brew
    install node` and `which ruby` start no interpreter."""
    argv = _argv(_command_words(args))
    if not argv:
        return []
    subcommands = _NAMES_ONLY.get(posixpath.basename(argv[0]), frozenset())
    if subcommands is None or argv[1:2] and argv[1] in subcommands:
        return []
    named = ((_stdin_cli(w), argv[i + 1 :]) for i, w in enumerate(argv))
    return [(cli, after) for cli, after in named if cli is not None]


def _stdin_program_names_secret(cli: _StdinCli, program: str, operands: list[str]) -> bool:
    """Whether a program another interpreter reads from a descriptor names a SECRET_PATHS
    path. Nothing is masked: the text is not known to be Python source."""
    return bdb_re(normalize(program), SECRET_PATHS)


def _names_secret(program: str, arguments: list[str], fed: list[str]) -> bool:
    """Whether a Python `program` names a SECRET_PATHS path, its attribute accesses masked
    as `_changes_target` masks them, or one of the `arguments` after it does. The other
    texts `fed` to it are left out: a segment that only names a secret file is no read."""
    text = normalize(_masked_attributes(program) or program)
    return any(bdb_re(t, SECRET_PATHS) for t in (text, *map(normalize, arguments)))


def _changes_target(program: str, arguments: list[str], fed: list[str]) -> bool:
    """Whether a Python `program` names a WRITE_TARGETS path, or is given one in the
    `arguments` after it or the other texts `fed` to it, and may change it. The program's
    attribute accesses are masked as `secret_interpreter` masks them, so `self.env.filters`
    names no `.env`. A program the shell may rewrite first, one holding `$` or a backtick,
    is never read-only."""
    text = _masked_attributes(program) or program
    if not any(bdb_re(t, WRITE_TARGETS) for t in (text, *arguments, *fed)):
        return False
    return "$" in program or "`" in program or not read_only(program)


def _runs_python_program(
    text: str,
    matches: Callable[[str, list[str], list[str]], bool],
    paths: str,
    depth: int = 0,
    other_matches: Callable[[_StdinCli, str, list[str]], bool] | None = None,
) -> bool:
    """Whether `text` runs a Python program from a command line that `matches` accepts, or
    gives another interpreter a program that `other_matches` accepts.

    A word that holds a whole command line, as `bash -c` and ssh take, a substitution body
    and a heredoc body are each read in turn, except a word or body already read as the
    Python program.

    Args:
        text: A command line.
        matches: Called with each program, the words after it and the other texts it can
            read a path from (`_command_line_programs`).
        paths: The pattern of the paths `matches` looks for. Text the parser or the word
            splitter refuses is accepted when a Python launch comes before one of them,
            because no program can be read out of it.
        depth: How many command lines deep `text` sits.
        other_matches: Called with each interpreter other than Python, a program it reads
            from a descriptor (`_program_descriptor`) or takes inline (`_inline_programs`),
            and the words after the interpreter that hold no inline program. None leaves
            those programs unread.
    """

    def within(nested: str) -> bool:
        return _runs_python_program(nested, matches, paths, depth + 1, other_matches)

    unreadable = rf"{_PYTHON_LAUNCH}.*{paths}"
    p = parse(text)
    if not p.ok or depth > 4:
        return bdb_re(normalize(text), unreadable)
    earlier: list[str] = []
    for at, seg in enumerate(p.segments):
        words = _words(seg.text)
        if words is None:
            if bdb_re(normalize("\n".join((seg.text, *seg.heredocs))), unreadable):
                return True
            continue
        args, redirected, stdin = _without_redirects(words)
        # A printer's name means the printer only while nothing before it could rebind it.
        before = p.segments[:at] if depth == 0 else ()
        unchanged = [segment_reads_or_prints(s) for s in before]
        bodies = p.substitutions if "<(" in words else ()
        prints = [printed(t) if depth == 0 and all(unchanged) else None for t in bodies]
        redirected += seg.heredocs
        redirected += [t if out is None else out for t, out in zip(bodies, prints, strict=True)]
        piped = _piped_programs(args, stdin, before, unchanged, earlier)
        substituted = [] if None not in prints else earlier
        programs: set[str] = set()
        for after in _python_arguments(args):
            found_all = _command_line_programs(after, redirected, piped, substituted, earlier)
            for found in found_all:
                if matches(*found):
                    return True
                programs.add(found[0])
        for cli, after in _other_interpreter_arguments(args) if other_matches else ():
            operand = _program_descriptor(cli, after)
            given = _inline_programs(cli, after)
            operands = [w for w in after if w not in given]
            if operand is not None:
                given += _descriptor_programs(operand, redirected, piped, substituted, earlier)
            for program in given:
                if other_matches(cli, program, operands):
                    return True
                programs.add(program)
        nested = [w for w in words if any(c.isspace() for c in w)] + list(seg.heredocs)
        if any(within(t) for t in nested if t not in programs):
            return True
        earlier += [seg.text, *seg.heredocs]
    return any(within(t) for t in p.substitutions)


@functools.lru_cache(maxsize=16)
def _python_call_lines(program: str) -> tuple[str, ...]:
    """Each argument list of a Python `program` that names git, as a shell command line.

    The lists are those of `call_arguments`. A list of one word is a line as written, so
    the string an `os.system` call takes is read as the shell reads it. Empty for a
    program that provably starts no process (`inert`), and for one `call_arguments`
    cannot read."""
    if inert(program):
        return ()
    lists = call_arguments(program) or ()
    lines = {words[0] if len(words) == 1 else shlex.join(words) for words in lists}
    return tuple(sorted(line for line in lines if "git" in line))


def _without_python_calls(sc: Scan) -> Scan:
    """`sc` rebuilt without the text of each Python program that is read call by call.

    The text is each program of `_plain_python_sources` whose calls are given nothing
    but the literals `call_arguments` lists (`calls_are_all_literal`). A program holding
    `$` or a backtick stays, because the shell may rewrite it before Python reads it, and
    so does one whose text the command holds other than once."""
    command = sc.command
    for source in _plain_python_sources(sc.command):
        if "$" in source or "`" in source or not calls_are_all_literal(source):
            continue
        if command.count(source) == 1:
            command = command.replace(source, "")
    return sc if command == sc.command else build_scan(command)


# DECIDED (dotfiles #1372 and #1380, operator ruling 2026-11-14): `push_main`,
# `push_config` and `push_no_verify` read a Python program one call at a time. The words of
# two calls never combine, so a call that fetches `main` and a call that pushes a feature
# branch is no decision.
def _in_text_or_python_call(sc: Scan, found: Callable[[Scan], bool], depth: int = 0) -> bool:
    """Whether `found` accepts the command, with each Python program read call by call.

    `found` reads the command's text without the Python programs that can be read call
    by call (`_without_python_calls`). Each call of each Python program the command runs
    (`_runs_python_program`) is then read on its own, as the command line its argument
    list spells (`_python_call_lines`). That line may itself run a Python program.

    Args:
        sc: The command.
        found: Whether one command's scan holds what the rule denies.
        depth: How many Python programs deep `sc` sits. Past four, the text is read whole.
    """
    if depth > 4:
        return found(sc)

    def in_a_call(program: str, arguments: list[str], fed: list[str]) -> bool:
        return any(
            _in_text_or_python_call(build_scan(line), found, depth + 1)
            for line in _python_call_lines(program)
        )

    return found(_without_python_calls(sc)) or _runs_python_program(sc.command, in_a_call, _NEVER)


def python_write(sc: Scan, target: str) -> Verdict | None:
    """A `python -c` or stdin program that names a WRITE_TARGETS path, in its text or in an
    argument after it, and is not provably read-only (#1251)."""
    if _runs_python_program(sc.command, _changes_target, WRITE_TARGETS):
        return Verdict(
            "deny",
            "python-write",
            "Blocked: a Python program that names a secrets, shell-startup, or git "
            "config/hook file and is not provably read-only. To read the file, keep the "
            "program to `open()` without a write mode, `Path.read_text` and `json.load`, "
            "and print the result; `str.replace`, `write` and every import outside "
            "`inert_python.py`'s list count as a change. Ask the user before changing the "
            f"file itself.{EDIT_TOOL_HINT}",
        )
    return None


# One perl substitution that runs no code: three delimiters, flags without `e`, and a
# pattern and a replacement of literal text. Perl evaluates code through a `$` or `@`
# interpolation, a `\` escape and a `(?{…})` group, so the text holds no `$`, `@`, `\` or
# `(` at all. It holds no newline either: ruby reads `s#` as `s` and a comment, then runs
# the next line. Its text names no file, as `_inplace_edits_only_safe_files` holds for
# `perl -pi -e`.
_PERL_LITERAL = r"(?:(?!(?P=d))[^$@\\(\n])*"
_PERL_SUBSTITUTION = re.compile(
    rf"s(?P<d>[/#|,!]){_PERL_LITERAL}(?P=d){_PERL_LITERAL}(?P=d)[gimsxnpadlur]*;?",
    re.DOTALL,
)


def _may_write_target(cli: _StdinCli, program: str, operands: list[str]) -> bool:
    """Whether a program an interpreter other than Python runs may change a WRITE_TARGETS
    path.

    Args:
        cli: The interpreter's options.
        program: The program's text.
        operands: The words after the interpreter that hold no inline program.

    Returns:
        True when the program names the path, unless perl runs it as one plain
        substitution (`_PERL_SUBSTITUTION`), which names no file. True too when an operand
        names the path and the program can write it: an operand is an in-place edit flag
        (`cli.inplace`), the program calls a write API (`cli.writes`), or the interpreter
        has no list of them.
    """
    plain = cli is _STDIN_CLI["perl"] and _PERL_SUBSTITUTION.fullmatch(program.strip())
    if not plain and bdb_re(program, WRITE_TARGETS):
        return True
    if not any(bdb_re(w, WRITE_TARGETS) for w in operands):
        return False
    edits_in_place = any(re.fullmatch(cli.inplace, w, re.DOTALL) for w in operands)
    return edits_in_place or cli.writes is None or re.search(cli.writes, program) is not None


def interpreter_write(sc: Scan, target: str) -> Verdict | None:
    """A program that `node`, `perl`, `ruby` or another `_STDIN_CLI` interpreter reads from
    a descriptor or takes inline, and that names a WRITE_TARGETS path (#1344) or can write
    one its operands name (#1363, #1365)."""
    if _runs_python_program(
        sc.command, lambda *_: False, WRITE_TARGETS, other_matches=_may_write_target
    ):
        return Verdict(
            "deny",
            "interpreter-write",
            "Blocked: a node, perl, ruby or other interpreter program, piped in or given "
            "inline, that names a secrets, shell-startup, or git config/hook file, or that "
            "writes, deletes or truncates a file and is given one as an argument. An "
            "interpreter with no list of write calls in the guard, such as Rscript, is "
            "refused given one whatever its program says. The guard cannot prove a "
            "program that names the file read-only, so it refuses one that only reads as "
            "well. To read the file, use the Read tool or `cat`, and pipe the text to the "
            f"program. Ask the user before changing the file itself.{EDIT_TOOL_HINT}",
        )
    return None


# --- terraform / tofu / terragrunt (:1086-1118) -----------------------------------------------

TF_HUMAN = "Use plan to preview; a human applies infra changes."
_TF_VERB = (
    rf"{TF_AT}{TF_BIN}\b([[:space:]]+-[^[:space:]]+)*[[:space:]]+"
    r"(apply|destroy|import|taint|untaint|force-unlock)\b"
)


def terraform(sc: Scan, target: str) -> Verdict | None:
    """:1112-1135. Every arm reads the scan set and folds case."""
    subject = sc.scanset
    if bdb_rei(subject, _TF_VERB):
        return Verdict(
            "deny",
            "terraform-apply",
            "Blocked: state-mutating/destructive terraform command "
            f"(apply/destroy/import/taint/force-unlock). {TF_HUMAN}",
        )
    if bdb_rei(
        subject,
        rf"{TF_AT}terragrunt\b([[:space:]]+-[^[:space:]]+)*[[:space:]]+(run-all|run)"
        r"([[:space:]]+(--all|-[^[:space:]]+))*[[:space:]]+(apply|destroy|import)\b",
    ):
        return Verdict(
            "deny",
            "terragrunt-run",
            f"Blocked: destructive terragrunt run-all/run command. {TF_HUMAN}",
        )
    if bdb_rei(subject, rf"{TF_AT}{TF_BIN}\b.*\bstate[[:space:]]+(rm|mv|push|replace-provider)\b"):
        return Verdict(
            "deny",
            "terraform-state",
            "Blocked: terraform state mutation (state rm/mv/push/replace-provider). state "
            "list/show are fine; mutations must be done by a human.",
        )
    if bdb_rei(subject, rf"{TF_AT}{TF_BIN}\b.*\bworkspace[[:space:]]+delete\b"):
        return Verdict(
            "deny",
            "terraform-workspace-delete",
            "Blocked: terraform/tofu workspace delete drops its state.",
        )
    if bdb_rei(subject, rf"{TF_AT}{TF_BIN}\b.*[[:space:]]--?auto-approve\b"):
        return Verdict(
            "deny",
            "terraform-auto-approve",
            "Blocked: terraform -auto-approve. Non-interactive apply/destroy is not permitted.",
        )
    return None


# --- the --force / -f flag on any branch (dotfiles #701) --------------------------------------

# `git push -h` lists v q d n f u o 4 6 as short options; only -o takes a value.
_FORCE_ANY = rf"{GIT_PUSH_AT}.*{_FORCE_WORD}"
_FORCE_CLUSTER = rf"{GIT_PUSH_AT}.*\s-[vqdnu46]*f"
_PLUS_REFSPEC = rf"{GIT_PUSH_AT}.*\s\+[^\s]"
_MIRROR = rf"{GIT_PUSH_AT}.*\s--mirror{_FLAG_END}"
# The same four spellings as one whole word of a Python program's string literals.
_FORCE_LITERAL = re.compile(r"--force|-[vqdnu46]*f[A-Za-z0-9]*|\+\S+|--mirror")
# A word that starts a push: the subcommand, or an inline alias whose value is one.
_PUSH_LITERAL = re.compile(
    rf"(?:.*(?i:alias)\.[^=]+=!?)?(?:{'|'.join(sorted(PUSH_SUBCOMMANDS))})", re.DOTALL
)
# Two string literals a program joins: `'pu' + 'sh'`, and the `'pu' . 'sh'` of perl and php.
_LITERAL_JOIN = re.compile(r"""["'`]\s*[+.]\s*["'`]""")
# What ends a word of a program's text: a quote, whitespace, a bracket, a comma or a `;`.
# A quote need not pair, so an apostrophe in a comment hides no literal after it. A bracket
# ends a word so that the `qw(push --force)` of perl and the `%w[push --force]` of ruby
# count, and so that the `push` of `list.push(x)` does not.
_TEXT_WORD_END = re.compile(r"""["'`\s()\[\]{},;]+""")
# The opener of a perl `qw` or ruby `%w` word list and its delimiter: `qw/`, `%w|`, `qw<`.
_WORD_LIST_OPEN = re.compile(r"(?:\bqw\s*|%[wWiI])([^\w\s])")


def _words_may_force_push(words: Iterable[str]) -> bool:
    """Whether `words` hold `git`, a push subcommand or an alias for one, and a force
    spelling. The three need not be adjacent or in order."""
    words = list(words)
    return (
        any(posixpath.basename(w) == "git" for w in words)
        and any(_PUSH_LITERAL.fullmatch(w) for w in words)
        and any(_FORCE_LITERAL.fullmatch(w) for w in words)
    )


def _python_may_force_push(program: str, arguments: list[str], fed: list[str]) -> bool:
    """Whether a Python `program` that may start a process holds, as words of its string
    literals, `git`, a push subcommand or an alias for one, and a force spelling.

    The three words need not share a list, so a program that starts a plain push and
    passes `-f` to another command is refused too."""
    return not inert(program) and _words_may_force_push(literal_words(program))


def _program_may_force_push(cli: _StdinCli, program: str, operands: list[str]) -> bool:
    """Whether a program an interpreter other than Python runs holds, as words of its
    text, `git`, a push subcommand or an alias for one, and a force spelling.

    The guard parses none of these languages, so the words are those of the whole text
    (`_TEXT_WORD_END`), with two joined literals read as one. Each delimiter a `qw` or
    `%w` list opens with (`_WORD_LIST_OPEN`) adds the words of a second split that ends
    a word at that delimiter too. A split only adds words, so text that merely looks
    like an opener, such as the `%i-` of a format string, hides none. A program that
    only prints the three words is refused, and so is one that starts a plain push and
    passes `-f` to another command."""
    text = _LITERAL_JOIN.sub("", program)
    words = _TEXT_WORD_END.split(text)
    for opener in {m[1] for m in _WORD_LIST_OPEN.finditer(text)}:
        ends = re.escape("<>" if opener == "<" else opener)
        words += re.split(rf"(?:{_TEXT_WORD_END.pattern}|[{ends}])+", text)
    return _words_may_force_push(words)


def force_push_flag(sc: Scan, target: str) -> Verdict | None:
    """A `--force` or `-f` push to any branch. main/master was denied above with its own
    message; this covers the feature branch.

    DECIDED (dotfiles #701): deny, not the bash's upgrade (:1147-1159), which rewrote the flag
    to `--force-with-lease` through `updatedInput` and ALLOWED the result. The settings deny
    `-f`/`--force` in any position on any branch, so the upgrade stated the opposite intent,
    and it rewrote a command the model had not written. A deny with the lease spelling in its
    reason costs the model one retry. Unlike `force_push`, a `--force-with-lease` elsewhere
    in the command exempts nothing: `git push --force-with-lease origin feat -f` still
    forces. Read per segment, so a `-f` in a later stage (`ls -f`) is not a push flag.

    Two more spellings force without a `-f` word (dotfiles #706). `_FORCE_CLUSTER` is an `f`
    in a short-option cluster (`-uf`, `-fu`): only git push's no-value letters may precede
    it, because `-o` takes the rest of the cluster as its value (`-ofix` is `-o fix`), and
    `--` never starts a match, so `--force-with-lease` and `--follow-tags` stay clear.
    `_PLUS_REFSPEC` is a word that starts with `+` (`+feat`, `+HEAD:feat`); a `+` inside a
    value (`-o ci.variable=a+b`) is not at a word start. `_FORCE_FLAG` itself is left as
    the bash has it, because `force_push` shares it.

    #709 closed the rest of the class. Every pattern anchors on GIT_PUSH_AT, so git's global
    options, a wrapper, or an inline alias before the push hide nothing. send-pack, the
    plumbing under push, reads the same. `--mirror` force-updates every remote ref, so it is a
    force too.

    A Python program can keep `git`, `push` and the flag apart, in a list bound to a name,
    a starred list or a concatenation, so no text pattern matches (#1349). A `-c` or stdin
    program is refused on the words of its literals instead (`_python_may_force_push`). A
    node, perl, ruby or other `_STDIN_CLI` program is refused on the words of its text
    (`_program_may_force_push`, #1368)."""
    if any(
        bdb_re(sc.segset, p) for p in (_FORCE_ANY, _FORCE_CLUSTER, _PLUS_REFSPEC, _MIRROR)
    ) or _runs_python_program(
        sc.command, _python_may_force_push, _NEVER, other_matches=_program_may_force_push
    ):
        return Verdict(
            "deny",
            "force-push-flag",
            "Blocked: `--force`/`-f`/`+<refspec>`/`--mirror` push. Use "
            "`git push --force-with-lease <remote> <branch>`, which refuses to overwrite "
            "commits you have not fetched. main/master stays denied either way.",
        )
    return None


# --- config and hooks that change what a push does (dotfiles #709) --------------------------

_GIT_FALSE = frozenset({"false", "no", "off", "0", ""})
_MAIN_REFS = frozenset({"main", "master", "refs/heads/main", "refs/heads/master"})

# The same decisions for text the parser cannot read, paired with GIT_PUSH_AT in one member.
_PUSH_CONFIG_TEXT = (
    r"remote\.[^\s=]+\.push=\s*\+"
    r"|remote\.[^\s=]+\.push=[^\s]*:(refs/heads/)?(main|master)(\s|$)"
    r"|\s-c\s+remote\.[^\s=]+\.mirror(\s|=\s*(true|yes|on|1)(\s|$))"
    r"|--config-env[\s=]+remote\.[^\s=]+\.(push|mirror)="
    r"|GIT_CONFIG_VALUE_[0-9]+=\s*\+"
    r"|GIT_CONFIG_KEY_[0-9]+=remote\.[^\s=]+\.mirror"
    r"|GIT_CONFIG_PARAMETERS=.*remote\.[^\s=]+\.(push|mirror)"
    r"|\s-c\s+include(if\.[^\s=]+)?\.path="
    r"|--config-env[\s=]+include(if\.[^\s=]+)?\.path="
    r"|GIT_CONFIG_KEY_[0-9]+=include(if\.[^\s=]+)?\.path"
    r"|GIT_CONFIG_PARAMETERS=.*include(if\.[^\s=]+)?\.path"
)
# A config FILE swapped in for the push (#711): git reads its global config from
# GIT_CONFIG_GLOBAL, $HOME/.gitconfig or $XDG_CONFIG_HOME/git/config, and its system config
# from GIT_CONFIG_SYSTEM, so any of these set in the push's command points git at a file no
# write rule has seen. Read from the whole command, since `export X=…; git push` sets it too.
_CONFIG_FILE_ENV = r"(^|[\s;&|(`])(GIT_CONFIG_GLOBAL|GIT_CONFIG_SYSTEM|XDG_CONFIG_HOME|HOME)="
_HIDDEN_ALIAS_TEXT = r"git\s[^;&|]*--config-env[\s=]+alias\."
_NO_VERIFY_TEXT = rf"(\s--no-veri(f|fy)?{_FLAG_END}|core\.hookspath)"


def _config_forces(key: str, value: str | None) -> bool:
    """Does one inline config entry make a plain push force, mirror, or land on main? An
    include counts (#711): it pulls in a file whose contents no rule has read."""
    if key == "include.path" or (key.startswith("includeif.") and key.endswith(".path")):
        return True
    if not key.startswith("remote."):
        return False
    if key.endswith(".mirror"):
        return value is None or value.lower() not in _GIT_FALSE
    if not key.endswith(".push"):
        return False
    if value is None:  # --config-env: the refspec is in a variable the command hides
        return True
    refspec = value.strip()
    return refspec.startswith("+") or refspec.rpartition(":")[2] in _MAIN_REFS


def push_config(sc: Scan, target: str) -> Verdict | None:
    """A push whose inline config (`-c`, `--config-env`, GIT_CONFIG_KEY_n/VALUE_n,
    GIT_CONFIG_PARAMETERS) supplies a `+` refspec, a refspec onto main/master, or
    `remote.<name>.mirror`: a force push, or a push to main, that no flag in the command
    shows. An alias whose value `--config-env` hides counts too, since nothing shows what it
    runs. `push.default` stays no decision: `matching` pushes what `git push --all` does.
    A Python program is read one call at a time (`_in_text_or_python_call`)."""
    if _in_text_or_python_call(sc, _push_takes_config):
        return Verdict(
            "deny",
            "push-config",
            "Blocked: this push takes a remote refspec, mirror setting, alias or include "
            "from inline config (`-c`, `--config-env`, `GIT_CONFIG_*`), or a config file "
            "swapped in through GIT_CONFIG_GLOBAL, GIT_CONFIG_SYSTEM, HOME or "
            "XDG_CONFIG_HOME, that can force-push, push to main/master, or hide what runs. "
            "Push with explicit arguments: "
            "`git push --force-with-lease <remote> <branch>`.",
        )
    return None


def _push_takes_config(sc: Scan) -> bool:
    hit = any(
        (inv.sub in PUSH_SUBCOMMANDS and any(_config_forces(k, v) for k, v in inv.config))
        or (not inv.sub and not inv.shell)
        for inv in sc.gits
    )
    hit = hit or bdb_rei(sc.segset, _HIDDEN_ALIAS_TEXT)
    hit = hit or any(
        bdb_re(line, GIT_PUSH_AT) and bdb_rei(line, _PUSH_CONFIG_TEXT)
        for line in sc.segset.split("\n")
    )
    return hit or (bdb_re(sc.segset, GIT_PUSH_AT) and bdb_re(sc.scan, _CONFIG_FILE_ENV))


def _skips_hooks(inv: Invocation) -> bool:
    if inv.sub not in PUSH_SUBCOMMANDS:
        return False
    if any(key == "core.hookspath" for key, _ in inv.config):
        return True
    for arg in inv.args:
        if arg == "--":
            break
        # git accepts an unambiguous prefix of a long option; `--no-ver` could also be
        # --no-verbose.
        if len(arg) >= len("--no-veri") and "--no-verify".startswith(arg):
            return True
    return False


def _push_skips_hooks(sc: Scan) -> bool:
    return any(_skips_hooks(inv) for inv in sc.gits) or any(
        bdb_re(line, GIT_PUSH_AT) and bdb_rei(line, _NO_VERIFY_TEXT)
        for line in sc.segset.split("\n")
    )


def push_no_verify(sc: Scan, target: str) -> Verdict | None:
    """A push that skips the pre-push hook, the repo's signature gate: `--no-verify` behind
    a global option, where the settings glob `git push *--no-verify*` cannot see it, or
    `core.hooksPath` set inline, which is the same skip by another name. A Python program
    is read one call at a time (`_in_text_or_python_call`), so a `git commit --no-verify`
    in one call and a plain push in the next is no skip."""
    if _in_text_or_python_call(sc, _push_skips_hooks):
        return Verdict(
            "deny",
            "push-no-verify",
            "Blocked: `--no-verify` or an inline `core.hooksPath` skips the pre-push hook, "
            "which is the signature gate. Push without it and fix what the hook reports.",
        )
    return None


_PUSH_RULES = frozenset(
    {
        "force-push-main",
        "force-push-refspec",
        "push-main",
        "force-push-flag",
        "push-config",
        "push-no-verify",
    }
)

# The same writes for text the parser cannot read.
_CONFIG_WRITE_AT = rf"git{GLOBALS_RE}\s+config\b[^;&|]*\s"
_CONFIG_WRITE_TEXT = (
    rf"{_CONFIG_WRITE_AT}(remote\.[^\s=]+\.push\s+\+"
    r"|remote\.[^\s=]+\.push\s+[^\s]*:(refs/heads/)?(main|master)(\s|$)"
    r"|remote\.[^\s=]+\.mirror\s+(true|yes|on|1)(\s|$)"
    r"|core\.hookspath\s"
    r"|include(if\.[^\s]+)?\.path\s"
    r"|alias\.[^\s]+\s+!?[^;&|]*\b(push|send-pack|http-push)\b[^;&|]*"
    r"(\s-[vqdnu46]*f|--force(\s|$)|--mirror|\s\+|--no-veri))"
    rf"|git{GLOBALS_RE}\s+remote\s+add\b[^;&|]*\s--mirror(=push)?(\s|$)"
)


def _alias_pushes_badly(value: str) -> bool:
    """Would running this alias value be denied as a push?"""
    text = value[1:] if value.startswith("!") else f"git {value}"
    return deny(text).rule in _PUSH_RULES


def _write_forces(key: str, value: str) -> bool:
    if _config_forces(key, value) or key == "core.hookspath":
        return True
    return key.startswith("alias.") and _alias_pushes_badly(value)


def config_write(sc: Scan, target: str) -> Verdict | None:
    """A `git config` write or `git remote add --mirror` that makes a LATER plain push force,
    mirror, land on main/master, or skip the pre-push hook. `Bash(git push:*)` approves that
    later push with no prompt, and it reads clean to every rule above, so the write is where
    the decision has to be made. An alias counts when running its value would be denied as a
    push."""
    hit = any(
        remote_add_mirrors_push(inv) or any(_write_forces(k, v) for k, v in config_writes(inv))
        for inv in sc.gits
    )
    if hit or bdb_rei(sc.segset, _CONFIG_WRITE_TEXT):
        return Verdict(
            "deny",
            "push-config-write",
            "Blocked: this config write makes a later plain `git push` force, mirror, push to "
            "main/master or skip the pre-push hook (a `+` or main refspec, "
            "`remote.<name>.mirror`, `remote add --mirror`, `core.hooksPath`, an include, "
            "or an alias that force-pushes). Pass those choices on the push itself, where "
            "they are seen.",
        )
    return None


_MACHINE_SCOPES = frozenset({"--global", "--system"})
_MACHINE_CONFIG_TEXT = rf"git{GLOBALS_RE}\s+config\b[^;&|]*\s--(global|system){_FLAG_END}"


def _writes_machine_config(text: str) -> bool:
    """Whether `text`, one simple command, writes machine-wide git config or may run a
    command that does.

    Only a `git config` invocation that carries the scope itself can be a read, because
    only there are the words known to be its arguments. A word that starts with `#` may
    open a comment that hides the words after it from git, so such a command is no read.
    Any other text that names a scoped `git config` counts as a write, whatever follows it:
    a `bash -c` or ssh payload, or an alias value.
    """
    for inv in invocations(text):
        if inv.sub == "config" and _MACHINE_SCOPES & set(inv.args):
            return any(a.startswith("#") for a in inv.args) or not config_read(inv.args)
    return bdb_re(normalize(text), _MACHINE_CONFIG_TEXT)


def machine_config_write(sc: Scan, target: str) -> Verdict | None:
    """A `git config --global` or `--system` invocation that is not a read (dotfiles #965).

    This replaces the settings deny `Bash(git config --global:*)`, which Claude Code applies
    before any hook runs and so also refused `git config --global --get …`. Reads go on to
    the judge, which approves them through `gitread.config_read`, the same test used here.
    Each segment and substitution body is tested on its own (`_writes_machine_config`), and
    so is each command of a heredoc body whose lines may run.
    """
    p = parse(sc.command)
    if not p.ok:
        hit = bdb_re(sc.scan, _MACHINE_CONFIG_TEXT)
    else:
        texts = [seg.text for seg in p.segments] + list(p.substitutions)
        hit = any(map(_writes_machine_config, texts)) or any(
            machine_config_write(build_scan(body), target) for body in _heredocs_run_as_lines(p)
        )
    if hit:
        return Verdict(
            "deny",
            "machine-config-write",
            "Blocked: this changes git config for every repository on the machine "
            "(`--global` or `--system`). Reading it with `--get`, `--get-all` or `--list` "
            "is allowed as a command of its own, not inside `bash -c` or an ssh payload; ask "
            "the user to make the change.",
        )
    return None


# --- sudo at any command position (dotfiles #863) -----------------------------------------------

# On daniel-box the settings deny `Bash(sudo:*)` is lifted so the auto-mode classifier can
# reach the allow entry for the homelab-takeover-check wrapper (server#5508). This rule is the
# boundary there, and it runs on every host: it refuses every sudo except that one command
# line. The hook's deny side fails closed, so an exception in this code reaches the user as
# an ask, never as an allow.
SUDO_WRAPPER = "/usr/local/sbin/homelab-takeover-check"
_SUDO_ARG = re.compile(r"^[A-Za-z0-9_./,=:@+-]+$")
_ESCALATORS = frozenset({"sudo", "sudoedit", "sudo-rs", "doas", "pkexec", "su", "run0"})
_SHELLS = frozenset(
    {"sh", "bash", "zsh", "dash", "ksh", "ash", "mksh", "fish", "csh", "tcsh", "eval", "busybox"}
)
# Commands that exec the rest of their argv, or take a command as an argument.
_EXECUTORS = frozenset(
    {
        "command", "builtin", "exec", "env", "nohup", "setsid", "time", "nice", "ionice",
        "timeout", "stdbuf", "xargs", "watch", "flock", "chroot", "setpriv", "taskset", "chrt",
        "unshare", "nsenter", "runuser", "parallel", "find", "strace", "ltrace", "unbuffer",
        "script", "entr", "sg", "systemd-run", "firejail", "bwrap", "fakeroot", "sshpass",
    }
)  # fmt: skip

# Commands that run each line of their stdin as a command: a shell, a scheduler, make
# reading its makefile from `-f -`, and ssh, whose remote shell reads the same stdin.
_LINE_RUNNERS = _SHELLS | _SCHEDULERS | {"source", ".", "make", "ssh", "hl"}


def _command_names(text: str) -> list[str] | None:
    """The basenames of the words of the command the segment `text` runs, with compound
    openers, keywords and assignments skipped, or None when the text cannot be split."""
    words = _words(text)
    if words is None:
        return None
    return [posixpath.basename(w) for w in _argv(_command_words(words))]


def _runs_heredoc_lines(text: str) -> bool:
    """Whether the segment `text` runs each line of its stdin as a command.

    True for a line runner, and for a wrapper (`sudo`, `env`, `timeout`) with a line runner
    among its words. A segment that cannot be split into words counts, since nothing proves
    its stdin is data."""
    names = _command_names(text)
    if names is None:
        return True
    if not names:
        return False
    if names[0] in _LINE_RUNNERS:
        return True
    return names[0] in _EXECUTORS | {"sudo", "doas"} and not _LINE_RUNNERS.isdisjoint(names)


def _reads_program(text: str, output_may_run: bool) -> bool:
    """Whether the segment `text` runs an interpreter whose stdin may run as a program.

    Two Python shapes take their program from elsewhere, so their stdin is data: a literal
    `.py` script (`_script_arguments_start`), and a `-c` program that starts no process,
    which therefore cannot `exec` what it reads. Either can still copy its stdin to a file
    or a pipe, so the data counts as a program when `output_may_run`: when another segment
    of the command could run what this one writes. Every other interpreter command counts."""
    words = _words(text)
    argv = _argv(_command_words(words)) if words else []
    if not argv or not _runs_interpreter(argv):
        return False
    if output_may_run:
        return True
    if _script_arguments_start(argv) is not None:
        return False
    return _inert_source(argv, ()) is None


_GROUP_CLOSERS = frozenset({"}", ")", "fi", "done", "esac"})


# A case arm's head, `case x in x)` or `a|*.md)`, in front of the command the arm runs.
_CASE_ARM_HEAD = re.compile(
    r"^\s*(?:case\s+\S+\s+in\s+)?\(?[^()|;&<>\s]+(?:\s*\|\s*[^()|;&<>\s]+)*\s*\)"
)


def _heredocs_run_as_lines(p: Parsed) -> list[str]:
    """The heredoc bodies of `p` whose lines may run as commands.

    A body counts when a line runner or an interpreter may read it: on the reader's own
    stdin, on a stage piped into one (`cat <<EOF | bash`), on the closer of a group that
    holds one (`{ bash; } <<EOF`), or stored by a data sink in a command that runs code
    (`cat > x.sh <<EOF; bash x.sh`). An interpreter's program has no command position, so
    each of its lines is read as one: `os.system('git push --force')` runs the push. The
    one program left out is a Python program that starts no process (`_inert_source`),
    whose lines only name the text. It is left out only when every other segment is a
    reader or a printer `segment_reads_or_prints` proves and the command holds no
    substitution, since anything else, another Python program included, may run a file
    the program writes."""
    segments = p.segments
    reads_or_prints = [segment_reads_or_prints(s) for s in segments]
    runs_code = any(_runs_code(s.text) for s in segments)
    bodies: list[str] = []
    for i, seg in enumerate(segments):
        if not seg.heredocs:
            continue
        readers = [seg]
        for later in segments[i + 1 :]:
            if readers[-1].sep != "|":
                break
            readers.append(later)
        texts = [r.text for r in readers]
        closer = (_words(seg.text) or [""])[0]
        if closer in _GROUP_CLOSERS:
            texts = [s.text for s in segments]
        if closer == "esac":
            texts = [_CASE_ARM_HEAD.sub("", t, count=1) for t in texts]
        stored_then_run = runs_code and _is_data_sink(seg.text, seg.sep)
        output_may_run = bool(p.substitutions) or not all(
            reads_or_prints[:i] + reads_or_prints[i + 1 :]
        )
        inert_source = (
            None
            if output_may_run
            else _inert_source(_words(seg.text) or [], seg.heredocs, seg.heredoc_quoted)
        )
        if stored_then_run or any(
            _runs_heredoc_lines(t) or _reads_program(t, output_may_run) for t in texts
        ):
            bodies += [b for b in seg.heredocs if b != inert_source]
    return bodies


def _takes(one: str = "", two: str = "") -> dict[str, int]:
    return dict.fromkeys(one.split(), 1) | dict.fromkeys(two.split(), 2)


# Where each executor's command word sits: the options that take a separate value, and how
# many plain arguments come before the command (`timeout 5`, `flock FILE`). A glued `-n5` or
# `--signal=KILL` is one word; a short-option cluster is read as getopt reads it. find is
# absent: its commands follow `-exec` and kin. script is absent too, since it takes its
# command only as the `-c` payload.
_EXECUTOR_ARGS: dict[str, tuple[dict[str, int], int]] = {
    "command": (_takes(), 0),
    "builtin": (_takes(), 0),
    "exec": (_takes("-a"), 0),
    "env": (_takes("-u -C -S -P --unset --chdir --split-string"), 0),
    "nohup": (_takes(), 0),
    "setsid": (_takes(), 0),
    "time": (_takes("-f -o --format --output"), 0),
    "nice": (_takes("-n --adjustment"), 0),
    "ionice": (_takes("-c -n --class --classdata"), 0),
    "timeout": (_takes("-s -k --signal --kill-after"), 1),
    "stdbuf": (_takes("-i -o -e --input --output --error"), 0),
    "xargs": (_takes(
        "-I -J -R -n -L -P -s -d -E -a --max-args --max-lines --max-procs --max-chars "
        "--delimiter --eof --arg-file --process-slot-var"
    ), 0),
    "watch": (_takes("-n --interval"), 0),
    "flock": (_takes("-w -E --timeout --conflict-exit-code"), 1),
    "chroot": (_takes("--userspec --groups"), 1),
    "setpriv": (_takes(
        "--reuid --regid --ruid --euid --rgid --egid --groups --inh-caps --ambient-caps "
        "--bounding-set --securebits --pdeathsig --selinux-label --apparmor-profile "
        "--landlock-access --landlock-rule --seccomp-filter"
    ), 0),
    "taskset": (_takes(), 1),
    "chrt": (_takes("-T -P -D --sched-runtime --sched-period --sched-deadline"), 1),
    "unshare": (_takes(
        "-S -G -R -w --setuid --setgid --root --wd --map-user --map-group --map-users "
        "--map-groups --propagation --setgroups"
    ), 0),
    "nsenter": (_takes("-t -S -G --target --setuid --setgid"), 0),
    "runuser": (_takes("-u -g -G -s -w --user --group --supp-group --shell"), 0),
    "parallel": (_takes(
        "-j -S -a -d -I -n -N -L --jobs --sshlogin --arg-file --colsep --delimiter "
        "--replace --joblog --results --tmpdir --max-args"
    ), 0),
    "strace": (_takes("-o -e -p -s -u -E -a -b -I -O -P -S -X"), 0),
    "ltrace": (_takes("-o -e -p -s -u -a -A -D -F -l -n -x"), 0),
    "unbuffer": (_takes(), 0),
    "entr": (_takes(), 0),
    "sg": (_takes(), 1),
    "systemd-run": (_takes(
        "-u -p -E -M -H --unit --property --setenv --machine --host --description --slice "
        "--uid --gid --working-directory --nice --service-type --path-property "
        "--socket-property --timer-property --on-active --on-boot --on-startup "
        "--on-unit-active --on-unit-inactive --on-calendar"
    ), 0),
    "firejail": (_takes(), 0),
    "bwrap": (_takes(
        "--chdir --unsetenv --lock-file --sync-fd --uid --gid --hostname --info-fd "
        "--json-status-fd --userns-block-fd --seccomp --add-seccomp-fd --exec-label "
        "--file-label --remount-ro --proc --dev --tmpfs --mqueue --dir --block-fd --perms "
        "--size --argv0 --userns --userns2 --pidns --overlay-src",
        two="--setenv --bind --bind-try --dev-bind --dev-bind-try --ro-bind --ro-bind-try "
        "--symlink --file --bind-data --ro-bind-data --chmod",
    ), 0),
    "fakeroot": (_takes("-l -s -i --lib --faked"), 0),
    "sshpass": (_takes("-p -f -d -P"), 0),
}  # fmt: skip
_UV_TAKES = _takes(
    "--extra --no-extra --group --no-group --only-group --no-editable-package --env-file -w "
    "--with --with-editable --with-requirements --package --python-platform --index "
    "--default-index -i --index-url --extra-index-url -f --find-links --index-strategy "
    "--keyring-provider -P --upgrade-package --upgrade-group --resolution --prerelease "
    "--prerelease-package --fork-strategy --exclude-newer --exclude-newer-package "
    "--no-sources-package --reinstall-package --link-mode -C --config-setting "
    "--config-settings-package --no-build-isolation-package --no-build-package "
    "--no-binary-package --cache-dir --refresh-package -p --python --color "
    "--allow-insecure-host --directory --project --config-file --from -c --constraints -b "
    "--build-constraints --overrides --torch-backend"
)  # fmt: skip
_NPM_TAKES = _takes(
    "-p --package -w --workspace --prefix --userconfig --registry --cache --loglevel -c --call"
)
# The npm runner options whose value is a shell command line that npm runs in place of a
# command word: `npx -c 'eslint .'`, `npm exec --call='tsc -b'`.
_NPM_PAYLOAD_OPTIONS = ("-c", "--call")
_PNPM_TAKES = _takes(
    "-C --dir -F --filter --workspace-concurrency --reporter --resume-from --package --allow-build"
)
_BUN_TAKES = _takes("-p --package")
# Runners that exec a program named by a later word, keyed by the words that select that mode,
# with the options that take a separate value. The options before a subcommand are skipped
# with the same table, so `uv -q run` and `pnpm -C dir exec` match too. The uv and npm tables
# come from their `--help`; pnpm, yarn and bun are not installed here, so theirs come from
# their docs. The value of `npx -c` is a command line, which `_runner_payloads` parses as shell.
_RUNNER_ARGS: dict[tuple[str, ...], dict[str, int]] = {
    ("uv", "run"): _UV_TAKES,
    ("uv", "tool", "run"): _UV_TAKES,
    ("uvx",): _UV_TAKES,
    ("npx",): _NPM_TAKES,
    ("npm", "exec"): _NPM_TAKES,
    ("pnpm", "exec"): _PNPM_TAKES,
    ("pnpm", "dlx"): _PNPM_TAKES,
    ("pnpx",): _PNPM_TAKES,
    ("yarn", "exec"): _BUN_TAKES,
    ("yarn", "dlx"): _BUN_TAKES,
    ("bunx",): _BUN_TAKES,
    ("bun", "x"): _BUN_TAKES,
}
_FIND_EXEC = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
# Interpreters whose argument is code: `os.system('sudo ...')` has no command position to find.
_INTERPRETERS = frozenset(
    {
        "python", "python2", "python3", "perl", "ruby", "node", "deno", "bun", "lua", "php",
        "awk", "gawk", "mawk", "expect", "tclsh", "Rscript", "julia",
    }
)  # fmt: skip
_KEYWORDS = frozenset(
    {"coproc", "if", "then", "else", "elif", "do", "while", "until", "!", "{", "}"}
)
# `X+=1 sudo id` and `a[0]=1 sudo id` both run sudo: bash takes an append and a subscript
# as a prefix assignment too, the second with only a warning (2026-10-24).
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?\+?=")
_PLAIN_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_BRACE_LIST = re.compile(r"\{[^}]*(,|\.\.)[^}]*\}")
_LOOSE_SPLIT = re.compile(r"""[\s;&|()<>`'"=,{}\\$]+""")
SUDO_MSG = (
    "Blocked: sudo is refused except `sudo -n /usr/local/sbin/homelab-takeover-check` followed "
    "by plain argument words (letters, digits and _ . / , = : @ + -). Any other sudo option, "
    "a wrapper or shell in front of sudo, doas, pkexec, su, or an argument with a shell "
    "metacharacter is not that command. If `sudo` is only text in a file you are changing, "
    "make the change with the Edit or Write tool instead."
)
SUDO_VARIABLE_MSG = (
    'Blocked: a command word is a variable or a substitution (`"$H"`, `$(…)`), which the '
    "sudo boundary cannot resolve and so refuses, since it could spell sudo. Spell the path "
    "as the command word instead."
)
NEST_TOO_DEEP_MSG = (
    "Blocked: this command is nested too deep to read. It wraps a command line in more than "
    "five levels of `bash -c`, `eval` or another executor, and the guard reads no further "
    "than that, so it cannot tell what the innermost command runs. Run the inner command "
    "directly, or with fewer wrappers around it."
)
# What a command shows the sudo boundary, in rising order: the highest rank found anywhere in
# the command decides the message, so a real sudo beside a variable command word is still
# reported as sudo.
_SUDO_CLEAN, _SUDO_VARIABLE, _SUDO_UNREAD, _SUDO_ESCALATES = 0, 1, 2, 3
# What a substitution reads as when a segment is split into words: one word, and an expansion.
_SUB_PLACEHOLDER = "$CLAUDE_GUARD_SUB"


def _loose_hit(s: str) -> bool:
    """Whether any word of `s`, split on shell punctuation, names a privilege escalator."""
    return any(posixpath.basename(p) in _ESCALATORS for p in _LOOSE_SPLIT.split(s) if p)


def _command_lines(words: list[str]) -> tuple[list[list[str]], bool, list[str]]:
    """(the simple commands, whether any redirect appeared, here-string operands). A redirect
    and its operand are dropped, so `2>/dev/null sudo` leaves `sudo` in command position."""
    cmds: list[list[str]] = []
    cur: list[str] = []
    redirected = False
    here: list[str] = []
    i = 0
    while i < len(words):
        w = words[i]
        i += 1
        if w and set(w) <= set(";&|()<>"):
            if set(w) & set("();") or not set(w) & set("<>"):
                cmds.append(cur)
                cur = []
                continue
            redirected = True
            if cur and cur[-1].isdigit():
                cur.pop()
            if i < len(words):
                if w == "<<<":
                    here.append(words[i])
                i += 1
            continue
        cur.append(w)
    cmds.append(cur)
    return cmds, redirected, here


def _is_interpreter(name: str) -> bool:
    return name in _INTERPRETERS or re.fullmatch(r"python[0-9.]*", name) is not None


# The runners that start a program on this host. docker, kubectl, ssh and hl start it in a
# container or on another machine, where a sudo or su is not this boundary's: the `remote`
# rule covers ssh and hl, and access to docker is root on the host already.
_HOST_RUNNERS = _RUNNERS - {"docker", "kubectl", "ssh", "hl"}


def _runs_interpreter(argv: list[str]) -> bool:
    """Whether the command `argv` runs an interpreter: `python3.11`, or one behind a runner
    or executor (`uv run python -`, `env python3 -c …`, `timeout 5 node`)."""
    names = [posixpath.basename(w) for w in argv]
    if _is_interpreter(names[0]):
        return True
    wrapper = names[0] in _HOST_RUNNERS or names[0] in _EXECUTORS
    return wrapper and any(map(_is_interpreter, names[1:]))


def _names_by_expansion(word: str) -> bool:
    """Whether only a variable or substitution names the program `word` runs. A word with a
    space in it is a quoted payload, which the caller parses as shell instead."""
    name = posixpath.basename(word)
    return any(c in name for c in "$`") and " " not in name


def _past_options(
    argv: list[str],
    i: int,
    takes: dict[str, int],
    values: dict[str, list[str]] | None = None,
) -> int:
    """The index of the first word from `i` on that is neither an option nor an option's
    value, past a `--` that ends the options.

    A short-option cluster is read left to right as getopt reads it: in `-fo FILE` the `o`
    takes a value and is the last letter, so FILE is its value, while in `-oL` the `L` is.
    When `values` is given, each one-word value skipped is appended under its option: FILE
    under `-o`, and the `v` of `--opt=v` under `--opt`.
    """
    while i < len(argv) and argv[i].startswith("-") and len(argv[i]) > 1:
        word = argv[i]
        i += 1
        if word == "--":
            break
        option = None
        if word in takes:
            option = word
        elif word.startswith("--"):
            name, eq, value = word.partition("=")
            if eq and values is not None:
                values.setdefault(name, []).append(value)
        else:
            for j, letter in enumerate(word[1:], 2):
                if f"-{letter}" in takes:
                    if j == len(word):
                        option = f"-{letter}"
                    break
        if option is not None:
            if values is not None and takes[option] == 1 and i < len(argv):
                values.setdefault(option, []).append(argv[i])
            i += takes[option]
    return i


def _runner_command(argv: list[str], values: dict[str, list[str]] | None = None) -> int | None:
    """The index of the word the runner `argv` runs as its command (`uv run --with foo X`),
    or None when `argv` starts no runner mode that execs a program. `values` collects the
    runner's option values as `_past_options` does."""
    head = posixpath.basename(argv[0])
    for prefix, takes in _RUNNER_ARGS.items():
        if prefix[0] != head:
            continue
        i = 1
        seen: dict[str, list[str]] = {}
        for word in prefix[1:]:
            i = _past_options(argv, i, takes, seen)
            if i >= len(argv) or argv[i] != word:
                break
            i += 1
        else:
            i = _past_options(argv, i, takes, seen)
            if values is not None:
                values.update(seen)
            return i
    return None


def _option_values(argv: list[str]) -> set[int]:
    """The indices in `argv` of the separate values the executor `argv[0]` takes for its own
    options, read as `_past_options` reads them: `-f FMT` and the `FMT` of `-qf FMT`. A
    glued value (`-n5`, `--signal=KILL`) is part of its option's word and is not listed."""
    takes, _ = _EXECUTOR_ARGS[posixpath.basename(argv[0])]
    found: set[int] = set()
    i = 1
    while i < len(argv) and argv[i].startswith("-") and len(argv[i]) > 1:
        word = argv[i]
        i += 1
        if word == "--":
            break
        option = word if word in takes else None
        if option is None and not word.startswith("--"):
            for j, letter in enumerate(word[1:], 2):
                if f"-{letter}" in takes:
                    option = f"-{letter}" if j == len(word) else None
                    break
        if option is not None:
            found.update(range(i, min(i + takes[option], len(argv))))
            i += takes[option]
    return found


def _executor_command(argv: list[str]) -> int:
    """The index of the word the executor `argv[0]` runs as its command, past its options,
    their values, its leading plain arguments and, for env, its assignments."""
    takes, plain = _EXECUTOR_ARGS[posixpath.basename(argv[0])]
    i = _past_options(argv, 1, takes)
    if posixpath.basename(argv[0]) == "env":
        while i < len(argv) and _ASSIGNMENT.match(argv[i]):
            i += 1
    return i + plain


def _command_tails(argv: list[str]) -> list[list[str]]:
    """The commands the executor or runner `argv` runs, each from its command word on:
    `env X a` runs `X a`, and `find . -exec X {} +` runs `X {} +`. Empty when `argv` is
    neither."""
    name = posixpath.basename(argv[0])
    runner = _runner_command(argv)
    if name == "find":
        return [argv[i + 1 :] for i, w in enumerate(argv) if w in _FIND_EXEC]
    if runner is not None:
        return [argv[runner:]]
    if name in _EXECUTOR_ARGS:
        return [argv[_executor_command(argv) :]]
    return []


def _runs_variable(argv: list[str]) -> bool:
    """Whether the executor or runner chain `argv` runs a command only an expansion names:
    `env $X`, `timeout 5 nice "$X"`, `find . -exec $X {} +`, `uv run --with foo "$X"`. An
    expansion in an option value, a leading plain argument or the command's own arguments
    names nothing, so `timeout "$T" git log "$REV"`, `find . -name "$P"` and `uv run pytest
    -k "$K"` run no variable."""
    return any(
        tail and (_names_by_expansion(tail[0]) or _runs_variable(tail))
        for tail in _command_tails(argv)
    )


def _runner_payloads(argv: list[str]) -> list[str]:
    """The shell command lines an npm runner in the chain `argv` runs from `-c` or `--call`:
    `npx -c 'eslint .'`, `env npm exec --call="$X"`. npm hands that value to a shell, so it
    has a command position of its own, which the runner's command word does not show."""
    values: dict[str, list[str]] = {}
    found: list[str] = []
    if posixpath.basename(argv[0]) in ("npx", "npm") and _runner_command(argv, values) is not None:
        found = [v for option in _NPM_PAYLOAD_OPTIONS for v in values.get(option, [])]
    for tail in _command_tails(argv):
        if tail:
            found += _runner_payloads(tail)
    return found


def _segment_sudo(
    text: str,
    heredocs: tuple[str, ...],
    depth: int,
    nested: bool,
    quoted: tuple[bool, ...] = (),
    contained: bool = False,
) -> int:
    """The rank of what one segment runs: an escalator other than the one allowed command
    line, a payload nested too deep to read (`_sudo_text`), a command word only an
    expansion names, or none of them. The allowed line counts only
    as a whole top-level segment: inside a payload or a substitution it is refused too.
    `quoted` holds whether each heredoc's delimiter is quoted, as the parse reports it.
    `contained` is whether no other segment of the command can run a file this one writes
    (`_contained_inert_sources`)."""
    # Bash joins a backslash-newline before it splits words; shlex would keep the newline in
    # the word, so `sudo\<newline> -n true` would read as a command named "sudo\n".
    joined = text.replace("\\\n", "")
    # shlex splits on the parentheses of `$( )`, so `git log $(git merge-base A B)..B` would
    # read as three commands, the last named `..B`. Each substitution stands as one word that
    # still reads as an expansion, so `$(which sudo) -n true` keeps a variable command word.
    # `_sudo_text` checks the inner commands from `parse`'s substitutions.
    joined = mask_substitutions(joined, _SUB_PLACEHOLDER) or joined
    lex = shlex.shlex(joined, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        words = list(lex)
    except ValueError:
        return _SUDO_ESCALATES if _loose_hit(text) else _SUDO_CLEAN
    cmds, redirected, here = _command_lines(words)
    # A closed-shape Python program that provably starts no process (`_inert_source`) holds
    # `sudo` only as text it writes or compares, so its word search is skipped.
    inert_source = (
        contained and len(cmds) == 1 and _inert_source(words, heredocs, quoted) is not None
    )
    # Bash expands no brace inside quotes, and shlex has removed the quotes by the time a
    # word reaches the brace check. A brace list counts only when one survives in the
    # segment with every quoted character blanked: a Python heredoc body read as shell has
    # a triple-quoted string whose `{a, b}` is one quoted word, while `{sudo,sh,-c,'id'}`
    # keeps its braces and commas outside the quotes.
    bare = _unquoted(joined)
    brace_unquoted = bare is None or _BRACE_LIST.search(bare) is not None
    found = _SUDO_CLEAN
    for cur in cmds:
        skip = 0
        while skip < len(cur) and (cur[skip] in _KEYWORDS or _ASSIGNMENT.match(cur[skip])):
            skip += 1
        argv = cur[skip:]
        if not argv:
            continue
        name = posixpath.basename(argv[0])
        # `hash -p /usr/bin/sudo git` and `alias git=sudo` make a later `git` run sudo, so
        # an escalator they name is refused where they name it (2026-10-24).
        if name in ("hash", "alias") and any(
            posixpath.basename((a.partition("=")[2] if "=" in a else a).split(" ")[0])
            in _ESCALATORS
            for a in argv[1:]
        ):
            return _SUDO_ESCALATES
        # A command word built by expansion, brace or glob could spell an escalator. A brace
        # list or glob that matches one is reported as the escalator it spells; a variable or
        # substitution is refused under its own message, since it names no escalator itself.
        variable = _names_by_expansion(argv[0])
        spelled = (brace_unquoted and _BRACE_LIST.search(name)) or (
            any(c in name for c in "*?[") and any(fnmatch.fnmatchcase(e, name) for e in _ESCALATORS)
        )
        if name in _ESCALATORS or spelled or variable:
            allowed = (
                not nested
                and argv[0] == "sudo"
                and skip == 0
                and len(cmds) == 1
                and not redirected
                and not here
                and not heredocs
                and argv[1:3] == ["-n", SUDO_WRAPPER]
                and all(_SUDO_ARG.match(a) for a in argv[3:])
            )
            if not allowed:
                if name in _ESCALATORS or spelled:
                    return _SUDO_ESCALATES
                found = _SUDO_VARIABLE
            continue
        interpreter = _runs_interpreter(argv)
        # A runner that starts a shell (`uv run bash -c …`, `npx sh -c …`) passes its argv on
        # as an executor does. A runner that starts no shell is not searched: `pytest -k
        # 'sudo and x'` would read as a shell payload.
        runs_shell = name in _HOST_RUNNERS and any(
            posixpath.basename(w) in _SHELLS for w in argv[1:]
        )
        # A runner's command word is checked here, before the executor gate below: past it,
        # every word is searched for an escalator, so `uv run pytest -k sudo` would be refused.
        if _runner_command(argv) is not None and _runs_variable(argv):
            found = max(found, _SUDO_VARIABLE)
        for payload in _runner_payloads(argv):
            found = max(found, _sudo_text(payload, depth + 1, True))
            if found == _SUDO_ESCALATES:
                return found
        if not (interpreter or runs_shell or name in _SHELLS or name in _EXECUTORS):
            continue
        rest = argv[1:]
        if name in ("command", "builtin") and rest[:1] in (["-v"], ["-V"], ["-pv"], ["-pV"]):
            continue  # a lookup, which runs nothing
        # An executor runs its command word as the shell would run it at command position,
        # so an expansion there is as unresolvable as a bare `$X -n true`.
        if _runs_variable(argv):
            found = max(found, _SUDO_VARIABLE)
        # A Python script's own arguments are data: `findings.py open --title "…sudo…"`
        # names the word without running it. Its stdin heredoc is still searched below.
        start = _script_arguments_start(argv) if interpreter else None
        if start is not None:
            rest = argv[1:start]
        # An executor's own option value is data: `/usr/bin/time -f "$f %es"` is a format
        # string, not a command line. env is left out, since its -S value is a payload.
        values = _option_values(argv) if name in _EXECUTOR_ARGS and name != "env" else set()
        rest = [tok for i, tok in enumerate(rest, 1) if i not in values]
        for tok in [] if inert_source else rest:
            if _loose_hit(tok) if interpreter else posixpath.basename(tok) in _ESCALATORS:
                return _SUDO_ESCALATES
            # env -S 'sudo -n true' glues its payload to the option; bash -c, eval and
            # timeout pass theirs as one word with a space in it.
            payload = tok.removeprefix("--split-string=").removeprefix("-S")
            if not interpreter and (payload != tok or any(c in tok for c in " \t\n")):
                found = max(found, _sudo_text(payload, depth + 1, True))
                if found == _SUDO_ESCALATES:
                    return found
        bodies = (*heredocs, *here)
        # An interpreter's heredoc or here-string is its program, not shell, so it gets the
        # word search its `-c` argument gets. The shell parse finds no command position in
        # `os.system('sudo id')`, and it reads a Python dict literal `{"a": [1, 2]}` as a
        # brace expansion that could spell sudo.
        if interpreter:
            if not inert_source and any(_loose_hit(body) for body in bodies):
                return _SUDO_ESCALATES
        else:
            for body in bodies:
                found = max(found, _sudo_text(body, depth + 1, True))
                if found == _SUDO_ESCALATES:
                    return found
    return found


_CASE_HEAD = re.compile(r"\s*(?:(?:do|then|else|elif|\{|!)\s+)*case\s+\S*\s*in(?=\s|$)")
_CASE_END = re.compile(r"\s*esac(?=[\s;&|)]|$)")
# A case pattern up to its `)`: one word, an optional `(` before it. A word with a space in it
# is no pattern, so `(true; su*)` keeps `su*` as a command word.
_CASE_PATTERN = re.compile(r"\s*\(?\s*[^\s()]*\s*\)")
_CASE_ALTERNATIVE = re.compile(r"\s*\(?\s*[^\s()]*\s*")


def _case_arms(segments: tuple[Segment, ...], nested: bool):
    """Each segment as `(text, heredocs, heredoc_quoted, nested)` for the sudo check, with case
    patterns cut.

    The segmenter cuts `case x in a) true;; *) y;; esac` at each `;`, so `*) y` would reach
    the check with the glob `*` as its command word, and `*` matches `sudo`. This walks the
    segments of one parse level with the case state bash keeps: after `case W in` and after
    `;;`, `;&` or `;;&`, a pattern comes before the arm's command, and a `|` between patterns
    cuts a segment too. Only that pattern is dropped; the arm's command is checked, as nested,
    so the one allowed sudo line is refused inside an arm. A segment the state does not
    explain is checked whole, which over-refuses.
    """
    depth = 0
    expect = False
    prev_sep = ""
    for seg in segments:
        sep, prev_sep = prev_sep, seg.sep
        masked = mask_substitutions(seg.text, _SUB_PLACEHOLDER) or seg.text
        bare = _unquoted(masked)
        if bare is None or (depth == 0 and not _CASE_HEAD.match(bare)):
            yield seg.text, seg.heredocs, seg.heredoc_quoted, nested
            continue
        if not bare.strip():
            # `;;` is two `;` cuts around an empty segment; `;&` and `;;&` end in `&`.
            if depth and sep == ";" and seg.sep in (";", "&"):
                expect = True
            continue
        if _CASE_END.match(bare):
            depth -= 1
            expect = False
            yield seg.text, seg.heredocs, seg.heredoc_quoted, nested
            continue
        pos = 0
        while True:
            head = _CASE_HEAD.match(bare, pos)
            if head:
                depth += 1
                expect = True
                pos = head.end()
            if not expect:
                break
            pattern = _CASE_PATTERN.match(bare, pos)
            if pattern:
                expect = False
                pos = pattern.end()
                continue
            rest = bare[pos:]
            if not rest.strip() or (seg.sep == "|" and _CASE_ALTERNATIVE.fullmatch(rest)):
                pos = len(bare)
            break
        if masked[pos:].strip():
            yield masked[pos:], seg.heredocs, seg.heredoc_quoted, True


def _sudo_text(text: str, depth: int = 0, nested: bool = False) -> int:
    """The highest rank anything in `text`, read as shell, reaches: an escalator other than
    the one allowed line, a payload nested too deep to read, a command word only an
    expansion names, or none of them. A command the parser refuses, or one nested too
    deep, is searched word by word instead, which over-refuses."""
    if depth > 4:
        return _SUDO_ESCALATES if _loose_hit(text) else _SUDO_UNREAD
    p = parse(text)
    if not p.ok:
        return _SUDO_ESCALATES if _loose_hit(text) else _SUDO_CLEAN
    found = _SUDO_CLEAN
    contained = depth == 0 and not nested and _contained_inert_sources(p) is not None
    for rank in itertools.chain(
        (
            _segment_sudo(t, h, depth, arm, q, contained)
            for t, h, q, arm in _case_arms(p.segments, nested)
        ),
        (_sudo_text(sub, depth, True) for sub in p.substitutions),
    ):
        found = max(found, rank)
        if found == _SUDO_ESCALATES:
            break
    return found


# DECIDED (2026-10-24, approved): a variable command word whose value the same command sets
# to a literal is judged as that literal, never allowed as a variable. `F="uv run …"; $F x`
# drew 24 refusals in a week although the message says to spell the command out. Each
# resolved rewrite goes back through `_sudo_text`, so `S=sudo; $S id` is refused as sudo.
# Resolution gives up, and the variable refusal stands, on anything that could change a
# variable the text does not show: a heredoc, an IFS assignment, a function definition, or
# a command that can set any name (`eval`, `source`, `trap`, a `-n` nameref, ...). A name
# that `read`, `export`, `printf -v` and their kind set, or that an assignment sets after
# `&&` or `||`, in a pipeline or background job, or inside a compound command, is left
# unresolved.
_VAR_REF = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
# A value is literal when nothing in it expands, globs or quotes. A leading `$PWD/`,
# `$HOME/`, `$TMPDIR/` or `$CLAUDE_JOB_DIR/` is allowed, since it only moves the directory
# and leaves the basename, which is what the boundary reads, literal.
_DIR_PREFIX = re.compile(r"^\$\{?(PWD|HOME|TMPDIR|CLAUDE_JOB_DIR)\}?/")
_LITERAL_VALUE = re.compile(r"[^$`*?\[\]{}\"'\\~]*")
# A command that can set a name its words never show gives up resolution altogether; one
# that sets only names its words spell stops resolving those names. A `-n` nameref on the
# second kind makes it the first.
_VAR_SETTERS = frozenset(
    {
        "source", ".", "eval", "set", "alias", "exec", "trap", "builtin", "command",
        "enable", "coproc",
    }
)  # fmt: skip
_NAME_SETTERS = frozenset(
    {
        "read", "readarray", "mapfile", "declare", "typeset", "local", "export",
        "readonly", "unset", "getopts", "let", "printf",
    }
)  # fmt: skip
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_OPENERS = frozenset({"(", "{", "if", "for", "while", "until", "case", "select"})
_CLOSERS = frozenset({")", "}", "fi", "done", "esac"})
_MAX_VARIANTS = 8


def _literal_value(word: str) -> str | None:
    """The literal value of the shlex word `word`, or None when part of it would expand."""
    value = _DIR_PREFIX.sub("/expanded/", word)
    return value if _LITERAL_VALUE.fullmatch(value) else None


def _literal_variants(command: str) -> list[str]:
    """Rewrites of `command` in which each `$NAME` the command itself set to a literal is
    replaced by that value, one rewrite per value of each literal `for NAME in …` list, at
    most `_MAX_VARIANTS`. A reference in single quotes is left alone, as the shell leaves
    it; one in double quotes takes the value as is, and a bare one takes it word-split.
    Empty when nothing can be resolved safely (the DECIDED comment above lists when)."""
    if "<<" in command or re.search(r"\bIFS=|\w\s*\(\)", command):
        return []
    p = parse(command)
    if not p.ok or p.substitutions:
        return []
    fixed: dict[str, tuple[int, str]] = {}
    loops: list[tuple[str, int, list[str]]] = []
    poisoned: set[str] = set()
    cursor = depth = 0
    after = ";"
    for seg in p.segments:
        words = _words(seg.text)
        at = command.find(seg.text.strip(), cursor)
        if words is None or at < 0:
            return []
        cursor = at + len(seg.text.strip())
        # `then S=sudo` assigns as surely as `S=sudo`, but only when its branch runs, so the
        # keywords and a subshell's `(` ahead of a segment's command are read past, and an
        # assignment behind one is not certain.
        lead = 0
        while lead < len(words) and (words[lead] in _KEYWORDS or words[lead] == "("):
            lead += 1
        cmd = words[lead:]
        head = cmd[0] if cmd else ""
        # The builtin a segment runs sits past any prefix assignment and a `time`, so
        # `A=1 read X` and `time read X` set X as `read X` does.
        run = 0
        while run < len(cmd) and (_ASSIGNMENT.match(cmd[run]) or cmd[run] in ("time", "-p", "--")):
            run += 1
        builtin = cmd[run] if run < len(cmd) else ""
        if builtin in _VAR_SETTERS or (
            builtin in _NAME_SETTERS
            and any(w[:1] == "-" and "n" in w[1:] for w in cmd[run + 1 :])
            and builtin not in ("read", "printf")
        ):
            return []
        # A segment after `&&` or `||` may not run, and a pipeline stage or a background
        # job runs in a subshell, so an assignment in one is not certain. A `;` or newline
        # ends that: what follows it runs, in this shell.
        conditional = after in ("&&", "||", "|", "&") or seg.sep in ("|", "&")
        after = seg.sep
        top = not conditional and depth == 0 and lead == 0
        if builtin in _NAME_SETTERS:
            for w in cmd:
                for name in _NAME.findall(w.split("=", 1)[0]):
                    poisoned.add(name)
                    fixed.pop(name, None)
        elif head == "for" and len(cmd) >= 3 and cmd[2] == "in":
            values = [_literal_value(w) for w in cmd[3:]]
            fixed.pop(cmd[1], None)
            if top and cmd[3:] and None not in values and cmd[1] not in poisoned:
                loops.append((cmd[1], cursor, [v for v in values if v is not None]))
            else:
                poisoned.add(cmd[1])
        elif cmd and all(_ASSIGNMENT.match(w) for w in cmd):
            # `S+=o` and `S[0]=x` change S without setting it to the word's value.
            for w in cmd:
                name = _NAME.match(w).group()
                value = _literal_value(w.partition("=")[2])
                plain = _PLAIN_ASSIGNMENT.match(w)
                if top and plain and value is not None and name not in poisoned:
                    fixed[name] = (cursor, value)
                else:
                    poisoned.add(name)
                    fixed.pop(name, None)
        else:
            # Any other assignment-shaped word, such as a case arm's `x) S=sudo` or a prefix
            # assignment, may or may not change the name, so it stops resolving it.
            for w in words:
                if _ASSIGNMENT.match(w):
                    poisoned.add(_NAME.match(w).group())
                    fixed.pop(_NAME.match(w).group(), None)
        depth = max(
            0, depth + sum(w in _OPENERS for w in words) - sum(w in _CLOSERS for w in words)
        )
    # A name a loop and a later assignment both set has two values at once; resolve neither.
    both = {loop[0] for loop in loops} & set(fixed)
    loops = [loop for loop in loops if loop[0] not in poisoned | both]
    fixed = {name: v for name, v in fixed.items() if name not in both}
    if not fixed and not loops:
        return []
    combos: list[dict[str, tuple[int, str]]] = [dict(fixed)]
    for name, start, values in loops:
        combos = [{**c, name: (start, v)} for c in combos for v in values]
        if len(combos) > _MAX_VARIANTS:
            return []
    return [_substitute(command, binding) for binding in combos]


def _substitute(command: str, binding: dict[str, tuple[int, str]], *, bare: bool = True) -> str:
    """`command` with each reference to a bound name after its binding point replaced, by
    the quote rules `_literal_variants` states. With `bare` False, only a reference inside
    double quotes is replaced."""
    out: list[str] = []
    quote = ""
    i = 0
    while i < len(command):
        c = command[i]
        if c == "\\" and quote != "'":
            out.append(command[i : i + 2])
            i += 2
            continue
        if c in "\"'" and quote in ("", c):
            quote = "" if quote else c
        replaced = quote == '"' or (bare and quote == "")
        m = _VAR_REF.match(command, i) if c == "$" and replaced else None
        name = m and (m.group(1) or m.group(2))
        if m and name in binding and i >= binding[name][0]:
            value = binding[name][1]
            out.append(value if quote == '"' else shlex.join(value.split()))
            i = m.end()
            continue
        out.append(c)
        i += 1
    return "".join(out)


def sudo_boundary(sc: Scan, target: str) -> Verdict | None:
    rank = _sudo_text(sc.command)
    if rank == _SUDO_VARIABLE and (variants := _literal_variants(sc.command)):
        rank = max(map(_sudo_text, variants))
    if rank == _SUDO_ESCALATES:
        hint = TAKEOVER_CHECK_HINT if SUDO_WRAPPER in sc.command else ""
        return Verdict("deny", "sudo-boundary", SUDO_MSG + hint + ROOTQ_HINT)
    if rank == _SUDO_UNREAD:
        return Verdict("deny", "nest-too-deep", NEST_TOO_DEEP_MSG)
    if rank == _SUDO_VARIABLE:
        return Verdict("deny", "sudo-boundary", SUDO_VARIABLE_MSG)
    return None


# The takeover-check shim runs that one allowed line and nothing else, so a session that wraps
# the line in a pipe, a redirect or a `$PWD` argument loses nothing by taking the route.
TAKEOVER_CHECK_HINT = (
    " To pipe or redirect the takeover check's output, or to pass a relative path, run "
    "`takeover-check` with the same flags instead; it merges stderr into stdout."
)
# The rootq shim is the one entry point to homelab-rootq (#1050), so every refusal names it.
ROOTQ_HINT = (
    " To read root-only host state on daniel-box or daniel-server, run `rootq` instead. "
    "Probing sudo, as with `sudo -n true`, is refused too."
)


# --- rootq's sudo test seam (dotfiles #1050) --------------------------------------------------

# The rootq shim (server#6323) runs `/usr/bin/sudo -n /usr/local/sbin/homelab-rootq`, and an
# allow rule approves it by name. The shim also honours HOMELAB_ROOTQ_SUDO as a test seam that
# names the program to run in place of sudo, so a command that sets it and runs rootq would run
# any program with no prompt. The root-side script checks its own arguments, so this rule is
# the only argument check the guard adds for rootq. It refuses a command that runs rootq and
# mentions the seam, or a HOMELAB_ROOTQ prefix a substitution could finish. Runs means rootq is
# a command word, the command an executor, ssh or a shell runs, or the same inside a quoted
# payload such as `bash -c '…'`, so a search for the seam in the server repo's rootq files is
# not refused.
ROOTQ_SEAM = "HOMELAB_ROOTQ_SUDO"
ROOTQ_SEAM_MSG = (
    "Blocked: HOMELAB_ROOTQ_SUDO is the rootq shim's test seam. It names the program the shim "
    "runs in place of sudo, so setting it would run that program under rootq's allow rule. "
    "Run `rootq` without it."
)
# Programs whose later words can be the command they run.
_ROOTQ_LAUNCHERS = _EXECUTORS | _SHELLS | {"ssh"}


def _runs_rootq(command: str, depth: int = 0) -> bool:
    p = parse(command)
    if not p.ok:
        # Fails closed: unparseable text counts when it names rootq at all.
        return "rootq" in command
    for seg in p.segments:
        words = _words(seg.text)
        if words is None:
            if "rootq" in seg.text:
                return True
            continue
        argv = _command_words(words)
        while argv and _assigned(argv[0]):
            argv = argv[1:]
        if argv and argv[0] == "env":
            argv = _past_env(argv)[1] or argv
        if not argv:
            continue
        if posixpath.basename(argv[0]) == "rootq":
            return True
        if posixpath.basename(argv[0]) in _ROOTQ_LAUNCHERS and any(
            posixpath.basename(w) == "rootq" for w in argv[1:]
        ):
            return True
        # A word holding a space or a separator is a payload some program may run as shell.
        if depth < 3 and any(
            _runs_rootq(w, depth + 1) for w in argv[1:] if any(c in w for c in " \t\n;&|")
        ):
            return True
    return False


def rootq_seam(sc: Scan, target: str) -> Verdict | None:
    if "HOMELAB_ROOTQ" not in sc.command and not any(
        ROOTQ_SEAM in w for w in _words(sc.command) or []
    ):
        return None
    return Verdict("deny", "rootq-seam", ROOTQ_SEAM_MSG) if _runs_rootq(sc.command) else None


# --- a changed PATH or code-loading variable ahead of an allow-listed tool ---------------------

# DECIDED: one rule here, not a pinned shebang per tool. A session that can plant
# `./bin/python3` for a `#!/usr/bin/env python3` tool can plant `./bin/ghread` as easily, so the
# rule refuses a change to PATH or to a variable that loads code into a program, followed by a
# command that the user's allow rules approve by name.
#
# Claude Code 2.1.310 already prompts for most of these forms. Its allow matcher strips a
# leading assignment only for its safe-variable list (`wKe`), and its bare-assignment screen
# covers PATH, LD_*, BASH_ENV and HOME. That screen misses PYTHON*, NODE_OPTIONS and PERL5OPT:
# `PYTHONPATH=./pp; <allowed python tool>` runs with no prompt, and when PYTHONPATH is already
# exported, the planted `sitecustomize.py` executes (measured 2026-10-24). This rule covers
# that gap. It also covers the forms Claude Code prompts for, so that a prompt cannot be
# approved without the operator reading it.
#
# The names come from the allow rules, through the loader the judge uses: a segment counts
# when the user-level allow list grants it. `export PATH=…; node --test` therefore passes,
# because no allow rule grants `node --test`. A runner or interpreter never counts
# (`_granted_tool` says why).
_LOADER_NAMES = frozenset(
    {
        "PATH", "BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS", "PS4", "NODE_OPTIONS", "NODE_PATH",
        "PERLLIB", "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS", "CLASSPATH",
        "GCONV_PATH", "BUN_OPTIONS", "ZDOTDIR",
    }
)  # fmt: skip
_LOADER_PREFIXES = ("LD_", "DYLD_", "BASH_FUNC_", "PYTHON", "PERL5", "RUBY", "LUA_")
# Claude Code strips these two from a prefix as safe (2.1.310 `wKe`), and neither loads code.
_INERT_LOADERS = frozenset({"PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE"})
# Builtins that set or export a variable for the commands after them.
_EXPORTERS = frozenset({"export", "declare", "typeset", "local", "readonly"})
_ENV_VALUE_OPTS = frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"})
# Builtins bash runs without a PATH lookup and that load no code, such as the
# `PYTHONPATH=… true` a week's replay held.
_PLAIN_BUILTINS = frozenset({"true", "false", ":", "echo", "printf", "cd", "pwd", "test", "["})
LOADER_ENV_MSG = (
    "Blocked: this command changes {var} and then runs `{tool}`, which an allow rule approves "
    "by name. The change decides which file runs as `{tool}` or what code it loads, so a "
    "planted file would run with no prompt. Run `{tool}` without changing {var}, call it by "
    "its absolute path (`command -v {tool}` prints it), or set {var} as a prefix on only the "
    "command that needs it: `{var}=… <cmd> | {tool}` changes it for `<cmd>` alone."
)


def _loads_code(name: str) -> bool:
    if name in _INERT_LOADERS:
        return False
    return name in _LOADER_NAMES or name.startswith(_LOADER_PREFIXES)


def _assigned(word: str) -> str | None:
    """The name `word` assigns, when it is an assignment."""
    return _NAME.match(word).group() if _ASSIGNMENT.match(word) else None


def _past_env(argv: list[str]) -> tuple[list[str], list[str]]:
    """(the names `env` assigns, the command it runs) for `argv` starting at `env`."""
    names: list[str] = []
    i = 1
    while i < len(argv):
        w = argv[i]
        if w == "--":
            i += 1
            break
        if w in _ENV_VALUE_OPTS:
            i += 2
        elif w.startswith("-"):
            i += 1
        elif name := _assigned(w):
            names.append(name)
            i += 1
        else:
            break
    while i < len(argv) and (name := _assigned(argv[i])):
        names.append(name)
        i += 1
    return names, argv[i:]


def _granted_tool(argv: list[str], allows: Callable[[str], bool]) -> str | None:
    """The bare command name of `argv` when the allow rules grant it, else None. A runner
    or interpreter is never one: an allow rule for `uv run` or `pytest` already runs the
    workspace's code, so a changed variable grants it nothing new. `PYTHONPATH=scripts uv
    run …` was 252 of the 260 commands a week's replay refused before this exemption."""
    if not argv or "/" in argv[0] or any(c in argv[0] for c in "$`"):
        return None
    if argv[0] in _RUNNERS or _is_interpreter(argv[0]) or argv[0] in _PLAIN_BUILTINS:
        return None
    return argv[0] if allows(" ".join(argv)) else None


def loader_env(command: str, env: Mapping[str, str] | None) -> Verdict | None:
    p = parse(command)
    if not p.ok:
        return None
    lazy: list[Callable[[str], bool]] = []

    def allows(segment: str) -> bool:
        if not lazy:
            # Read on first use: only a command that changes a watched variable reads settings.
            e = os.environ if env is None else env
            home = e.get("CLAUDE_GUARD_SETTINGS_HOME") or e.get("HOME", "")
            lazy.append(load_rules(env=e).allows if home else (lambda _s: False))
        return lazy[0](segment)

    changed: str | None = None
    for seg in p.segments:
        words = _words(seg.text)
        if words is None:
            continue
        cmd = _command_words(words)
        lead = 0
        while lead < len(cmd) and _assigned(cmd[lead]):
            lead += 1
        prefix = [n for w in cmd[:lead] if (n := _assigned(w)) and _loads_code(n)]
        argv = cmd[lead:]
        here = prefix[0] if prefix else None
        if argv and argv[0] == "env":
            names, argv = _past_env(argv)
            here = here or next((n for n in names if _loads_code(n)), None)
            if not argv:
                # A bare `env NAME=…` prints the environment and changes nothing after it.
                continue
        elif argv and argv[0] in _EXPORTERS:
            names = [_NAME.match(w).group() for w in argv[1:] if _NAME.match(w)]
            changed = changed or next((n for n in names if _loads_code(n)), None)
            continue
        if not argv:
            changed = changed or here
            continue
        var = here or changed
        if var and (tool := _granted_tool(argv, allows)):
            return Verdict("deny", "loader-env", LOADER_ENV_MSG.format(var=var, tool=tool))
    return None


# --- a raw form a wrapper replaces (dotfiles #1210) -------------------------------------------

# Each refusal names the wrapper, so no prose has to. A gh or docker read is refused only
# where its wrapper is on PATH, so a host with gh but no wrapper keeps the raw form.
_GH_READS = {
    "pr": frozenset({"view", "list", "checks", "diff"}),
    "issue": frozenset({"view", "list"}),
    "run": frozenset({"view", "list"}),
    "stack": frozenset({"view"}),
}
# What `ghread api` sends to gh unchanged, mirrored from ghread: its path pattern, its field
# key pattern, the jq names and the control characters it refuses. A route ghread would then
# refuse leaves the session no way to run the read.
_GHREAD_API_PATH = re.compile(r"/?[A-Za-z0-9{][A-Za-z0-9_.~{}/?=&,%:+@-]*")
_GHREAD_FIELD_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\[\])?")
_GHREAD_JQ_ENV = re.compile(r"\$ENV\b|\benv\b|\$__prog_env\b")
_GHREAD_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_GHREAD_API_VALUED = frozenset(
    {"-X", "--method", "-f", "--raw-field", "-F", "--field", "-q", "--jq"}
)
_GH_API_WORD = re.compile(r"(?:^|[^\w.-])gh\s+api\b")
_DOCKQ_VERBS = frozenset(
    {"ps", "images", "info", "logs", "manifest inspect", "compose ps", "compose logs"}
)
# The flags dockrun's `run` and `pull` parsers accept: (valued flags, bare flags). A valued
# flag maps to the pattern its value must fullmatch for dockrun to pass it on unchanged; each
# is dockrun's own check, tightened where dockrun rewrites or drops a value it accepts. A
# docker run or pull outside these stays at the settings ask, so the operator can still
# approve what dockrun would refuse or change. A bind (`-v`) is left out on purpose: dockrun
# vets its source path, which this rule cannot.
_DOCKRUN_NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]*"
_DOCKRUN_PLATFORM = r"[a-z0-9]+/[a-z0-9]+(?:/[a-z0-9]+)?"
_DOCKRUN_IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]*")
_DOCKRUN_FLAGS: dict[str, tuple[dict[str, re.Pattern[str]], frozenset[str]]] = {
    "run": (
        {
            **dict.fromkeys(
                ("-e", "--env"),
                # KEY=VALUE, at most 4096 characters, no control character but a tab.
                re.compile(r"(?=[^\x00-\x08\x0a-\x1f\x7f]{1,4096}\Z)[A-Za-z_][A-Za-z0-9_]*=.*"),
            ),
            **dict.fromkeys(("-u", "--user"), re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]*")),
            **dict.fromkeys(("-w", "--workdir"), re.compile(r"/[A-Za-z0-9_./@+-]*")),
            "--name": re.compile(_DOCKRUN_NAME),
            "--entrypoint": re.compile(r"[A-Za-z0-9_./][A-Za-z0-9_./-]*"),
            "--network": re.compile(rf"(?!host\Z){_DOCKRUN_NAME}"),
            "--platform": re.compile(_DOCKRUN_PLATFORM),
            "--pull": re.compile(r"missing|always|never"),
            # Loopback only: dockrun rewrites a bare `8080:80`, which listens on every
            # interface, to 127.0.0.1.
            **dict.fromkeys(
                ("-p", "--publish"), re.compile(r"127\.0\.0\.1:[0-9]{1,5}:[0-9]{1,5}(?:/tcp|/udp)?")
            ),
        },
        frozenset({"-d", "--detach", "--init", "--rm"}),
    ),
    "pull": (
        {"--platform": re.compile(_DOCKRUN_PLATFORM)},
        frozenset({"-q", "--quiet"}),
    ),
}  # fmt: skip
_COMPOSE_VALUE_OPTS = frozenset(
    {"-f", "--file", "-p", "--project-name", "--env-file", "--profile", "--project-directory"}
)
_FIND_EXEC = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
GHREAD_MSG = (
    "Blocked: `gh {verb}` prompts, and `ghread {route}` reads the same without a prompt and "
    "never writes to GitHub. Run `ghread {route} …`; `ghread {route} --help` lists its flags, "
    "and `ghread api <path>` GETs any REST path they do not cover. It needs the sandbox off, "
    "like `gh`. To keep a big response out of context, pass `--out <path>` instead of a `>` "
    "redirect, with a literal path: an isolated session refuses one built on `$TMPDIR`, so "
    "run `printenv TMPDIR` once and write the directory it prints."
)
GHREAD_FAILURES_HINT = (
    " To see why a run failed, `ghread run failures <run-id | sha | --pr N>` prints each "
    "failed job's test ids, error lines and annotations, so there is no log to grep."
)
DOCKQ_MSG = (
    "Blocked: run `dockq {verb} …` instead of `docker {verb}`. dockq reads Docker state "
    "without a prompt and never changes it; `dockq {verb} --help` lists its flags. "
    "It needs the sandbox off to reach the Docker socket."
)
DOCKRUN_MSG = (
    "Blocked: run `dockrun {verb} …` instead of `docker {verb}`. dockrun pulls images and "
    "runs `--rm` containers under a fixed policy without a prompt; `dockrun {verb} --help` "
    "lists its flags. It needs the sandbox off to reach the Docker socket."
)
FIND_EXEC_MSG = (
    "Blocked: `find {flag}` runs a command for every match. To search the files `find` "
    "selects, use `rg`, the Grep tool, or `find … -print0 | xargs -0 grep -l <pattern>`."
)


def _stage_argvs(command: str) -> list[list[str]]:
    """The argv of every top-level segment and substitution of `command`, past keywords,
    assignments and a `command`/`env` prefix, with the command word's directory dropped."""
    p = parse(command)
    if not p.ok:
        return []
    texts = [seg.text for seg in p.segments] + list(p.substitutions)
    return [argv for text in texts if (argv := _segment_argv(text))]


def _segment_argv(text: str) -> list[str] | None:
    """The argv one segment's `text` runs, as `_stage_argvs` reads it, or None when it runs
    nothing or does not lex."""
    words = _words(text)
    if words is None:
        return None
    argv = _argv(_command_words(words))
    while argv and argv[0] in ("command", "env", "exec"):
        argv = _past_env(argv)[1] if argv[0] == "env" else argv[1:]
    return [posixpath.basename(argv[0]), *argv[1:]] if argv else None


def _compose_verb(args: list[str]) -> str | None:
    """The subcommand of a `docker compose` whose arguments after `compose` are `args`."""
    i = 0
    while i < len(args):
        if args[i] in _COMPOSE_VALUE_OPTS:
            i += 2
        elif args[i].startswith("-"):
            i += 1
        else:
            return args[i]
    return None


def _route(argv: list[str], has: Callable[[str], bool]) -> Verdict | None:
    tool, args = argv[0], argv[1:]
    if tool == "find":
        flag = next((w for w in args if w in _FIND_EXEC), None)
        return flag and Verdict("deny", "find-exec", FIND_EXEC_MSG.format(flag=flag))
    if tool == "gh" and len(args) >= 2 and args[1] in _GH_READS.get(args[0], ()):
        verb = f"{args[0]} {args[1]}"
        route = "run logs" if verb == "run view" and _reads_log(args) else verb
        if has("ghread"):
            msg = GHREAD_MSG.format(verb=verb, route=route)
            if route == "run logs":
                msg += GHREAD_FAILURES_HINT
            return Verdict("deny", "ghread-route", msg)
    if tool == "gh" and args[:1] == ["search"] and has("ghread"):
        msg = GHREAD_MSG.format(verb="search", route="search")
        return Verdict("deny", "ghread-route", msg)
    if tool == "gh" and args[:1] == ["api"] and _ghread_api_takes(args[1:]) and has("ghread"):
        msg = GHREAD_MSG.format(verb="api", route="api")
        return Verdict("deny", "ghread-route", msg)
    if tool != "docker" or not args:
        return None
    verb = args[0]
    if verb == "compose":
        verb = f"compose {_compose_verb(args[1:])}"
    elif verb == "manifest":
        verb = f"manifest {args[1] if len(args) > 1 else ''}"
    if verb in _DOCKQ_VERBS and has("dockq"):
        return Verdict("deny", "dockq-route", DOCKQ_MSG.format(verb=verb))
    if verb in _DOCKRUN_FLAGS and _dockrun_takes(verb, args[1:]) and has("dockrun"):
        return Verdict("deny", "dockrun-route", DOCKRUN_MSG.format(verb=verb))
    return None


def _dockrun_takes(verb: str, args: list[str]) -> bool:
    """Whether dockrun's `verb` passes every flag ahead of the image in `args`, and the image,
    on to docker unchanged."""
    valued, bare = _DOCKRUN_FLAGS[verb]
    i = 0
    while i < len(args) and args[i].startswith("-"):
        flag, eq, value = args[i].partition("=")
        if flag in valued:
            if eq and not flag.startswith("--"):
                return False  # argparse reads `-e=A=1` as the value `=A=1`; docker as `A=1`.
            if not eq:
                i += 1
                if i == len(args):
                    return False
                value = args[i]
            if not valued[flag].fullmatch(value):
                return False
        elif flag not in bare or eq:
            return False
        i += 1
    return i < len(args) and _DOCKRUN_IMAGE.fullmatch(args[i]) is not None


def _ghread_api_takes(args: list[str]) -> bool:
    """Whether `gh api` with the arguments `args` sends a GET that `ghread api` sends unchanged.

    gh sends GET until a field is given, then POST unless `-X GET` names the method.
    """
    method, fields, paths = None, False, []
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == "--paginate":
            continue
        if not arg.startswith("-"):
            paths.append(arg)
            continue
        flag, eq, value = arg.partition("=")
        if not arg.startswith("--") and len(arg) > 2:
            flag, eq, value = arg[:2], "attached", arg[2:]
            if value.startswith("="):
                return False  # argparse reads `-X=GET` as the value `=GET`.
        if flag not in _GHREAD_API_VALUED:
            return False
        if not eq:
            if i == len(args):
                return False
            value = args[i]
            i += 1
        if len(value) > 4096 or _GHREAD_CONTROL.search(value):
            return False
        if flag in ("-X", "--method"):
            if value != "GET":
                return False
            method = value
        elif flag in ("-q", "--jq"):
            if _GHREAD_JQ_ENV.search(value):
                return False
        else:
            key, sep, field_value = value.partition("=")
            if not sep or not _GHREAD_FIELD_KEY.fullmatch(key):
                return False
            if flag in ("-F", "--field") and field_value.startswith("@"):
                return False
            fields = True
    if (fields and method is None) or len(paths) != 1:
        return False
    path = paths[0]
    return (
        _GHREAD_API_PATH.fullmatch(path) is not None
        and "//" not in path
        and "graphql" not in path.lower()
    )


def _only_ghread_gets(command: str) -> bool:
    """Whether every `gh api` in `command` is a top-level GET that `ghread api` sends unchanged.

    Every `gh api` in the raw text must be one of those, so one hidden in a quoted
    `bash -c` payload keeps the command out.
    """
    gets = [argv for argv in _stage_argvs(command) if argv[:2] == ["gh", "api"]]
    return (
        bool(gets)
        and len(gets) == len(_GH_API_WORD.findall(command))
        and all(_ghread_api_takes(argv[2:]) for argv in gets)
    )


def _reads_log(args: list[str]) -> bool:
    return any(w in ("--log", "--log-failed") for w in args)


def wrapper_route(command: str, env: Mapping[str, str] | None) -> Verdict | None:
    """A deny naming the wrapper that replaces a raw form `command` runs, or None. `env`
    supplies the PATH a wrapper must be on; None means os.environ."""
    path = (os.environ if env is None else env).get("PATH", "")
    found: dict[str, bool] = {}

    def has(tool: str) -> bool:
        if tool not in found:
            found[tool] = bool(path) and shutil.which(tool, path=path) is not None
        return found[tool]

    for argv in _stage_argvs(command):
        if verdict := _route(argv, has):
            return verdict
    return None


# --- the decision ------------------------------------------------------------------------------

# Bash order (:625-1142). The first match wins and carries its message; later tasks append.
RULES: tuple[Rule, ...] = (
    remote,
    rm_root,
    force_push,
    push_main,
    gh_api,
    curl_pipe,
    substitution_download,
    write_secrets_file,
    fork_bomb,
    kill_by_pattern,
    pipe_to_shell,
    disk_wipe,
    secret_readers,
    secret_interpreter,
    secret_env,
    sops_decrypt,
    sops_editor_override,
    git_sops_diff,
    systemctl_env,
    docker_inspect,
    write_targets,
    inplace_edit,
    python_write,
    interpreter_write,
    terraform,
    force_push_flag,
    push_config,
    push_no_verify,
    config_write,
    machine_config_write,
    rootq_seam,
    sudo_boundary,
)

# These rules match `git push`, `git config`, `dd`/`mkfs` and `curl … | sh` as text anywhere
# in a segment, so that `bash -c '…'` and an ssh payload stay covered. A command that
# `runs_none_of_its_words` proves runs none of them, whatever its quoted words say.
_TEXT_RULES: frozenset[Rule] = frozenset(
    {
        force_push,
        push_main,
        force_push_flag,
        push_config,
        push_no_verify,
        config_write,
        machine_config_write,
        disk_wipe,
        curl_pipe,
    }
)


def deny(command: str, cwd: str | None = None, env: Mapping[str, str] | None = None) -> Verdict:
    """The bash's decision for one command. `cwd` resolves a relative word for
    `guard_file_write`, which leaves such a word unread when `cwd` is empty, and is the
    directory `secret_name_on_disk` lists, which asks when `cwd` is empty. `env`
    supplies HOME for the written-out home path (:595-598), CLAUDE_JOB_DIR and TMPDIR for
    the scratch directories a secret-named fixture may be written into, PATH for the
    wrappers `wrapper_route` names, and HOME or CLAUDE_GUARD_SETTINGS_HOME for the allow
    rules `loader_env` reads. None means os.environ for those last two reads."""
    if not command:  # :23
        return NONE
    home = (env or {}).get("HOME", "")
    sc = _without_stored_heredocs(build_scan(command))
    target = rm_target(home)
    skipped = _TEXT_RULES if runs_none_of_its_words(command) else ()
    # Outside RULES, because it lists directories on disk.
    on_disk = secret_name_on_disk(command, cwd, home)
    disk_deny = on_disk if on_disk is not None and on_disk.kind == "deny" else None
    for rule in RULES:
        if rule in skipped:
            continue
        verdict = rule(sc, target)
        if (
            verdict is not None
            and verdict.rule == "write-target"
            and _writes_only_scratch_fixtures(command, env or {}, target)
        ):
            continue
        if verdict is not None:
            # An ask from an earlier rule must not hide a sudo, or a secret file another
            # segment opens, further along the command.
            if verdict.kind != "deny":
                if disk_deny and _names_outside_rule(
                    rule, command, secret_name_scope(command, cwd, home).names, target
                ):
                    verdict = disk_deny
                return sudo_boundary(sc, target) or verdict
            if _GUARD_PROBE.search(command):
                return Verdict(verdict.kind, verdict.rule, verdict.reason + GUARD_PROBE_HINT)
            return verdict
    if disk_deny:
        return disk_deny
    # Last, and outside RULES, because these read `env` beyond HOME, or the cwd.
    return (
        wrapper_route(command, env)
        or loader_env(command, env)
        or guard_file_write(command, cwd, home)
        or unread_program(command)
        or cli_verb_verdict(command)
        or on_disk
        or NONE
    )


_CLI_VERB_VERDICTS = {
    cli_verbs.CREDENTIAL: (
        "deny",
        "Blocked: this command prints a credential into the transcript. For a GitHub read "
        "use `ghread`, which carries the token itself. To hand a token to one command, "
        "capture it in an assignment such as `NAME=$(…)` and never print the variable. To "
        "learn a fact about a secret without its value, use `secretq`.",
    ),
    cli_verbs.CLAUDE_SETTINGS: (
        "ask",
        "Review this command: it rewrites Claude Code's own configuration (plugins, MCP "
        "servers, login or the installed binary). chezmoi generates "
        "`~/.claude/settings.json`, so run `chezmoi diff ~/.claude/settings.json` afterwards "
        "and `chezmoi apply` it if keys were dropped.",
    ),
}


def cli_verb_verdict(command: str) -> Verdict | None:
    """A deny for a command that prints a credential, or an ask for a `claude` subcommand
    that rewrites Claude Code's configuration (`checks/cli_verbs.py`)."""
    found = cli_verb(command)
    if found is None:
        return None
    kind, reason = _CLI_VERB_VERDICTS[found]
    return Verdict(kind, found, reason)


_SED_REASONS = {
    sed.EXEC: (
        "Blocked: this sed script runs a shell command, through the `e` command or the `e` "
        "flag of `s`. Run that command on its own line and give sed its output."
    ),
    sed.UNREAD: (
        "Blocked: the guard cannot read this sed script, and a sed script can run a shell "
        "command. Give the script as literal text on the command line, not through `-f`, "
        "an abbreviated long option or a variable set outside the command."
    ),
}


def unread_program(command: str) -> Verdict | None:
    """A deny for a command an allow rule approves by name that runs a program the guard
    does not read: a sed script's `e` (`checks/sed.py`), or the value of an option such as
    `man -P` (`checks/program_options.py`)."""
    risk = sed_risk(command)
    if risk == sed.UNREAD and (variants := _literal_variants(command)):
        # The script is a `$NAME` the command set itself, so read it with the value.
        risk = next(filter(None, map(sed_risk, variants)), None)
    if risk:
        return Verdict("deny", sed.RULE, _SED_REASONS[risk])
    if reason := program_option(command):
        return Verdict("deny", program_options.RULE, reason)
    return None


def guard_file_write(command: str, cwd: str | None, home: str) -> Verdict | None:
    """A deny for a command that may change a path `claude_guard.protected_paths` lists,
    read as typed and with each `$NAME` it sets to a literal replaced by the value."""
    # Imported here because protected_paths reads this module's word helpers.
    from claude_guard.protected_paths import REASON, RULE, writes_protected_path

    if any(writes_protected_path(c, cwd, home) for c in [command, *_literal_variants(command)]):
        return Verdict("deny", RULE, REASON)
    return None


_CD_WORD = re.compile(r"(?<![A-Za-z0-9_./~-])(cd|pushd)(?![A-Za-z0-9_./~-])")
# `env -C`, `tar -cC`, `git -C`, `tar --directory=`: an option that moves the command
# elsewhere, alone or last in a short-option cluster. A count after it is grep's context option.
_CHDIR_OPTION = re.compile(
    r"(?<!\S)(?:--chdir|--directory)(?:=|\s+)(\S+)|(?<!\S)-[A-Za-z]*C\s*(?!\d+(?:\s|$))(\S+)"
)
_SECRET_NAME = re.compile(r"(?i)(?<![A-Za-z0-9_])[A-Za-z0-9_]+\.secret(?![A-Za-z0-9_])")
# Commands that match a name in every subdirectory, which one listing cannot rule out.
_FILE_SEARCHES = frozenset({"find", "fd", "fdfind"})
# Commands that hand each name a pipe feeds them to another command: `read` is the head of
# a `while read f; do cat "$f"; done` loop.
_NAME_FEEDS = frozenset({"xargs", "parallel", "read"})


class SecretNameScope(NamedTuple):
    """Where to look for the files a command's bare secret-suffix names may open.

    Attributes:
        names: the `Identifier.SECRET` words SECRET_PATHS exempts as enum members, read
            with quotes and backslashes removed, as the shell joins them.
        dirs: the session cwd, every `cd` or `pushd` target and `-C`, `--chdir` or
            `--directory` value the guard could resolve, and every word that names an
            existing directory, such as `chroot /x` or `find /x`.
        unresolved: whether some directory the command may run in is unknown: no session
            cwd, a `cd` or directory option to `-`, `~user`, a variable or a glob, a
            `cd` word the segment parse does not reach, such as one inside `bash -c '…'`
            or a heredoc body, a `find` or `fd` that searches subdirectories, a name
            piped into `xargs`, `parallel` or `while read`, or filtering a pipe inside a
            command substitution whose output a command may open or a process
            substitution one of those reads (`_pipes_name_to_feed`),
            or a name run under an executor
            whose own words expand (`_runs_under_expansion`). Only `_runnable_text` is read
            for the first four, so a commit message changes no directory, even one that
            holds a `"$var"`.
    """

    names: list[str]
    dirs: list[str]
    unresolved: bool


def _cd_operands(command: str) -> Iterator[list[str]]:
    """The operands of each `cd` and `pushd` in `command`, its substitutions included, in
    order. Text the parser refuses is read as one normalised line."""
    p = parse(command)
    pieces = [*(s.text for s in p.segments), *p.substitutions] if p.ok else [command]
    for piece in pieces:
        for part in re.split(r"[;&|]", normalize(piece)):
            words = _command_words(part.split())
            if words and words[0] in ("cd", "pushd"):
                yield [w for w in words[1:] if w not in ("-L", "-P", "--")]


def _mentions(text: str, names: list[str]) -> bool:
    """Whether `text`, read with quotes and backslashes removed, holds one of `names`."""
    return not set(_SECRET_NAME.findall(re.sub(r"[\"'\\]", "", text))).isdisjoint(names)


def _runs_any(argv: list[str], programs: frozenset[str]) -> bool:
    """Whether `argv`, or a command its executor or runner chain runs, is one of
    `programs`: `xargs cat` and `nice xargs cat` both run xargs."""
    return bool(argv) and (
        posixpath.basename(argv[0]) in programs
        or any(_runs_any(tail, programs) for tail in _command_tails(argv))
    )


def _pipes_name_to_feed(command: str, names: list[str], output_opened: bool = False) -> bool:
    """Whether a pipeline stage that holds one of `names` pipes into a later `xargs`,
    `parallel` or `while read` stage. `git ls-files | grep -i Foo.SECRET | xargs cat` opens
    whatever the filter matches, in any subdirectory and in any case, while `git ls-files |
    xargs grep Kind.SECRET` only searches for the name. A command the parser refuses counts
    when it names one of those programs anywhere.

    The body of each `$( )`, backtick and process substitution is read the same way. When
    the command around it may open what it prints (`_opens_substitutions`), a stage that
    holds a name and reads a pipe counts too: `cat $(git ls-files | grep -i Foo.SECRET)` and
    `xargs cat < <(git ls-files | grep -i Foo.SECRET)` open each match. `echo $(git log |
    grep Kind.SECRET)` and `cat <(git ls-files | grep -i Foo.SECRET)` open none, and `cat
    $(cat Kind.SECRET)` opens the name itself, in a directory the check lists."""
    p = parse(command)
    if not p.ok:
        return any(posixpath.basename(w) in _NAME_FEEDS for w in normalize(command).split())
    fed = piped = False
    for seg in p.segments:
        words = _words(seg.text)
        if not words:  # the empty segment the parser cuts after the `|` of `|&`
            continue
        if fed and _runs_any(_argv(_command_words(words)), _NAME_FEEDS):
            return True
        holds = _mentions(seg.text, names)
        if (fed or holds) and _writes_to_feed(seg.text):
            return True
        if output_opened and piped and holds:
            return True
        fed = seg.sep == "|" and (fed or holds)
        piped = seg.sep == "|"
    spans = [s for s in substitution_spans(command) or () if s.kind in _READ_SPANS]
    opened = _opens_substitutions(command, spans, output_opened)
    return any(
        _pipes_name_to_feed(command[s.body : s.end - 1], names, o)
        for s, o in zip(spans, opened, strict=True)
    )


def _writes_to_feed(text: str) -> bool:
    """Whether the segment `text` writes into a `>( )` whose body runs `xargs`, `parallel`
    or `read`, as `tee >(xargs cat)` does."""
    for span in substitution_spans(text) or ():
        if span.kind != "procsub" or text[span.start] != ">":
            continue
        body = parse(text[span.body : span.end - 1]).segments
        if any(_runs_any(_argv(_command_words(_words(b.text) or [])), _NAME_FEEDS) for b in body):
            return True
    return False


_READ_SPANS = frozenset({"paren", "backtick", "procsub"})
_SPAN_MARK = "claudeguardspan{}x"
_OPERAND_ECHOES = frozenset({"echo", "printf"})
# `git commit -am MSG`, `--message MSG`, and the same glued to their value.
_MESSAGE_OPTION = re.compile(r"-[A-Za-z]*m|--message")
_MESSAGE_GLUED = re.compile(r"-[A-Za-z]*m.|--message=")


def _opens_substitutions(command: str, spans: list[Span], output_opened: bool) -> list[bool]:
    """For each of `spans`, whether the command around it may open what it prints.

    A process substitution hands its output to the command as file content, not operands,
    so it is opened only when it feeds `xargs`, `parallel` or `read` (`_feeds_names`).
    `echo` and `printf` pass a command substitution on, so they open it only when
    `output_opened` says what `command` prints is opened or `_keeps_output` says the output
    goes somewhere a later command reads. The message of `git commit -m` opens nothing. Any
    other command may, and so may an assignment, whose value a later `cat "$f"` reads."""
    out: list[str] = []
    last = 0
    for i, span in enumerate(spans):
        out += (command[last : span.start], _SPAN_MARK.format(i))
        last = span.end
    out.append(command[last:])
    opened = [span.kind != "procsub" for span in spans]
    segments = parse("".join(out)).segments
    pieces = [_words(seg.text) or [] for seg in segments]
    for k, seg in enumerate(segments):
        argv = _argv(_command_words(pieces[k]))
        for i, span in enumerate(spans):
            mark = _SPAN_MARK.format(i)
            if mark not in seg.text or not argv:
                continue
            at = next((j for j, w in enumerate(argv) if mark in w), None)
            if span.kind == "procsub":
                opened[i] = _feeds_names(pieces, k, mark)
            elif posixpath.basename(argv[0]) in _OPERAND_ECHOES:
                opened[i] = output_opened or _keeps_output(seg.sep, argv)
            elif argv[:2] == ["git", "commit"] and at is not None:
                glued = _MESSAGE_GLUED.match(argv[at])
                opened[i] = not (glued or (at > 2 and _MESSAGE_OPTION.fullmatch(argv[at - 1])))
    return opened


_LIST_FEEDS = frozenset({"xargs", "parallel"})
# `-a FILE` alone or last in a short-option cluster (`-0a`), `--arg-file`, and parallel's
# `::::` and `::::+`.
_ARG_FILE_OPTION = re.compile(r"-[0-9A-Za-z]*a|--arg-file|::::\+?")
_ARG_FILE_GLUED = r"(?:-[0-9A-Za-z]*a|--arg-file=){}"


def _feeds_names(pieces: list[list[str]], k: int, mark: str) -> bool:
    """Whether the process substitution `mark` in the segment words `pieces[k]` hands its
    lines to `xargs`, `parallel` or `read`: as the argument file of `xargs -a` (alone or in
    a cluster such as `-0a`), `--arg-file` or `parallel ::::`, or on stdin through a `<`
    redirect. A redirect on a
    closing word such as `done`, `fi` or `}` feeds every command of the compound it closes,
    so `while read f; do …; done < <(…)` and `{ xargs cat; } < <(…)` both read it."""
    words = pieces[k]
    at = next((j for j, w in enumerate(words) if mark in w), 0)
    word, before = words[at] if words else "", words[at - 1] if at else ""
    glued = re.fullmatch(_ARG_FILE_GLUED.format(re.escape(mark)), word)
    if glued or (word == mark and _ARG_FILE_OPTION.fullmatch(before)):
        return _runs_any(_argv(_command_words(words)), _LIST_FEEDS)
    if word != mark or before != "<":
        return False
    if words[0] not in _CLOSERS:
        return _runs_any(_argv(_command_words(words[: at - 1] + words[at + 1 :])), _NAME_FEEDS)
    first, depth = k, 0
    while first > 0 and depth >= 0:
        first -= 1
        opened = pieces[first]
        depth += sum(w in _CLOSERS for w in opened) - sum(w in _OPENERS for w in opened)
    return any(_runs_any(_argv(_command_words(w)), _NAME_FEEDS) for w in pieces[first:k])


_FILE_REDIRECTS = frozenset({">", ">>", ">|", "&>", "&>>"})


def _keeps_output(sep: str, argv: list[str]) -> bool:
    """Whether the `echo` or `printf` segment `argv`, ended by `sep`, hands what it prints
    to a later command: through a pipe, such as `echo cat $(…) | sh`, into a variable with
    `printf -v`, or into a file other than `/dev/null`."""
    after = [*argv[1:], ""]
    assigns = posixpath.basename(argv[0]) == "printf" and after[0].startswith("-v")
    return (
        sep == "|"
        or assigns
        or any(
            w in _FILE_REDIRECTS and nxt != "/dev/null" for w, nxt in zip(argv, after, strict=True)
        )
    )


def _wrapper_expands(argv: list[str]) -> bool:
    """Whether an executor or runner in the chain `argv` holds an expansion among its own
    words, before the command it runs: the `$root` of `chroot "$root" cat x`. An `env`
    assignment sets a variable and moves no directory, so it does not count."""
    for tail in _command_tails(argv):
        own = [w for w in argv[1 : len(argv) - len(tail)] if not _ASSIGNMENT.match(w)]
        if any("$" in w or "`" in w for w in own) or (tail and _wrapper_expands(tail)):
            return True
    return False


def _runs_under_expansion(command: str, names: list[str]) -> bool:
    """Whether a segment or substitution that holds one of `names` runs it under an executor
    whose own words expand, such as `chroot "$root" cat Kind.SECRET` or `systemd-run
    --working-directory "$d" cat Kind.SECRET`: that executor may run in a directory the
    guard cannot name. `grep -n Kind.SECRET "$f"` runs under no executor."""
    p = parse(command)
    pieces = [*(s.text for s in p.segments), *p.substitutions] if p.ok else [command]
    for piece in pieces:
        words = _words(piece)
        if words and _mentions(piece, names) and _wrapper_expands(_argv(_command_words(words))):
            return True
    return False


_OPTION_LIKE_VALUES = ("-O", "O", "o")


def runs_no_literal_word(seg: Segment) -> bool:
    """Whether `segment_runs_no_word` proves `seg` inert once each `$NAME` or `${NAME}`
    inside double quotes is read as a literal: the expansion is one word of data to such
    a command, as in `git commit -m "$r find Kind.SECRET"`.

    An expansion may also be an option that runs a program, such as rg's `--pre=sh` or
    `git grep -O<pager>`. So the segment must stay inert when the expansion reads as each of
    `_OPTION_LIKE_VALUES`, a whole option, a short-option cluster and a long-option name."""
    names = {m.group(1) or m.group(2) for m in _VAR_REF.finditer(seg.text)}
    return all(
        segment_runs_no_word(
            replace(seg, text=_substitute(seg.text, dict.fromkeys(names, (0, value)), bare=False))
        )
        for value in _OPTION_LIKE_VALUES
    )


def _runnable_text(command: str) -> str:
    """The normalised text of `command` a shell may run: each segment except one
    `runs_no_literal_word` proves inert and that pipes into nothing, and every heredoc
    body. The whole command when the parse refuses it or it holds a substitution."""
    p = parse(command)
    if not p.ok or p.substitutions:
        return normalize(command)
    kept = [s.text for s in p.segments if s.sep == "|" or not runs_no_literal_word(s)]
    return normalize("\n".join([*kept, *(b for s in p.segments for b in s.heredocs)]))


def secret_name_scope(command: str, cwd: str | None, home: str) -> SecretNameScope:
    """The bare secret-suffix names in `command` and the directories that may hold them.

    SECRET_PATHS exempts a word shaped like `Kind.SECRET`, so an enum member is not read as
    a file. On a case-insensitive filesystem the same word opens `kind.secret`, so whether
    it names a file is a fact about the directory, not the text."""
    from claude_guard.readonly import _resolve

    secret = _pattern(SECRET_PATHS, False)
    unquoted = re.sub(r"[\"'\\]", "", command)
    words = (m.group() for m in _SECRET_NAME.finditer(unquoted))
    names = list(dict.fromkeys(w for w in words if not secret.search(w)))
    if not names:
        return SecretNameScope([], [], False)
    dirs = [cwd] if cwd else []
    cds = list(_cd_operands(command))
    text = normalize(command)
    words = re.split(r"[\s;&|()<>`]+", text)
    runnable = _runnable_text(command)
    unresolved = (
        not cwd
        or len(cds) < len(_CD_WORD.findall(runnable))
        or any(posixpath.basename(w) in _FILE_SEARCHES for w in runnable.split())
        or _pipes_name_to_feed(command, names)
        or _runs_under_expansion(command, names)
    )
    base = cwd or None
    for operands in cds:
        if not operands:
            base = _resolve("~", base, home)
        elif len(operands) == 1:
            base = _resolve(operands[0], base, home)
        else:  # a quoted name with a space, split by normalize
            base = None
        if base is None:
            unresolved = True
        else:
            dirs.append(base)
    bases = list(dict.fromkeys(dirs))
    for m in _CHDIR_OPTION.finditer(runnable):
        found = [_resolve(m.group(1) or m.group(2), b, home) for b in bases or [None]]
        unresolved = unresolved or None in found
        dirs += [f for f in found if f is not None]
    for word in words:
        value = word.partition("=")[2] if word.startswith("-") else word
        if value and not value.startswith("-"):
            found = (_resolve(value, b, home) for b in bases or [None])
            dirs += [f for f in found if f is not None and os.path.isdir(f)]
    return SecretNameScope(names, list(dict.fromkeys(dirs)), unresolved)


def _names_outside_rule(rule: Rule, command: str, names: list[str], target: str) -> bool:
    """Whether a segment or substitution of `command` that holds one of `names` is one
    `rule` says nothing about, judged alone."""
    p = parse(command)
    if not p.ok:
        return False
    for text in [*(s.text for s in p.segments), *p.substitutions]:
        if _mentions(text, names) and rule(build_scan(text), target) is None:
            return True
    return False


def _holds_name(directory: str, names: set[str]) -> bool | None:
    """Whether `directory` holds one of the casefolded `names`; None when it cannot be
    listed. A directory that does not exist holds nothing."""
    try:
        return any(entry.casefold() in names for entry in os.listdir(directory))
    except FileNotFoundError:
        return False
    except OSError:
        return None


def secret_name_on_disk(command: str, cwd: str | None, home: str) -> Verdict | None:
    """A `secret-read` deny for a bare secret-suffix name that matches a file, ignoring
    case, in a directory the command may run in, wherever the word sits in the command. An
    ask when no such file is found but some directory is unknown or cannot be listed."""
    scope = secret_name_scope(command, cwd, home)
    if not scope.names:
        return None
    folded = {n.casefold() for n in scope.names}
    held = [_holds_name(d, folded) for d in scope.dirs]
    if any(held):
        return Verdict(
            "deny",
            "secret-read",
            SECRET_READ_MSG
            + _naming(scope.names)
            + " A file of that name, in another case, is a *.secret file, and a "
            "case-insensitive filesystem opens it.",
        )
    if scope.unresolved or None in held:
        return Verdict(
            "ask",
            "secret-name-unchecked",
            "Review this command: it names "
            + ", ".join(f"`{n}`" for n in scope.names)
            + ". A case-insensitive "
            "filesystem opens such a name as a *.secret file, and the guard cannot list a "
            "directory this command runs in (no session cwd, a `cd` or wrapper directory it "
            "cannot follow, a search of subdirectories, a match piped into a command, or a "
            "directory it cannot read) to rule that file out.",
        )
    return None


# A probe that hands the guard test commands as text is refused for that text. Replay reads
# them from a file and only judges them, so the route is safe whatever the commands are. A
# probe imports the Python package or calls `explain`; running the binary for another
# subcommand, such as `prompt-server` over ssh, is not one.
_GUARD_PROBE = re.compile(r"\bclaude_guard\b|\bclaude-guard[ \t]+explain\b")
GUARD_PROBE_HINT = (
    " To ask the guard about test commands, write them with the Write tool as JSONL "
    '`{"command": "…"}` records, then run `claude-guard replay <file> --deny`.'
)
