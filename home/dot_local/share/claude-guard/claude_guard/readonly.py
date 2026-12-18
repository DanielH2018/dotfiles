"""The PreToolUse read-only classifier: allow a Bash command that provably cannot write or exec.

Ported from the server repo's `.claude/hooks/auto-approve-readonly.py` (dotfiles #628), so the
allow reaches every repo this package's hook runs in rather than one. `classify` returns a
reason string when the WHOLE command line is read-only (every stage of every pipeline and
sequence), else None, and None is always "no decision": the prompt stands.

Safety model (deny by default), as on the server:
  * Substitution is refused outright -- $(...), backticks, ${...} -- and so is anything the
    segmenter reports as a substitution or cannot read.
  * Stages come from `claude_guard.segment`. Within a stage, shlex(punctuation_chars=True)
    makes every operator its own token, so a redirect or a paren never hides in a word.
    Backgrounding, subshells, heredocs and writes to a real file are refused.
  * Bash expands a stage's words after this module reads them. A guarded verb's stage
    passes only when `guard_misreads` finds no word that bash may turn into something
    its guard decides on: an option, a subcommand, an extra operand or a program text.
  * Each stage's program is on `TIER1` (read-only under any argument) or passes a per-verb
    guard: `remote_guards.GUARDS`, the listing forms of `gitread.READ_SUBCOMMANDS`, and the
    handlers below (ssh, docker, systemctl, ip, and the local-only fd, base64, xxd,
    `command -v` and version-probe guards).

Where this differs from the server copy, deliberately (the #628 plan's three decisions):
  1. The allow applies only when the session cwd is `$HOME` itself or under a trusted repo
     (`TRUSTED_REPOS`). A git read in an untrusted clone runs that clone's `core.fsmonitor`,
     `diff.external` and pager config, so git also refuses when a `cd`, `-C`, `--git-dir` or
     `--work-tree` points it anywhere else. An ssh command is judged on the remote side, where
     the host (not the directory) is the trust boundary, so the directory checks stop there.
  2. `printenv`, `docker inspect`/`config` and `systemctl show`/`cat`/`show-environment`
     refuse: each prints environment values, the reason the package's remote tables already
     leave them out.
  3. Gaps both copies shared are closed in `remote_guards` itself, so the local and remote
     sides refuse them alike: `git diff --output=FILE` writes, `git grep -O<cmd>` execs,
     `sort --compress-program` execs, and a long option abbreviated past an exact-name
     check (`sort --outp=F`). This module carried them as local-only pre-checks (`_GAPS`)
     until dotfiles #647 folded them into the shared guards.
"""

import os
import re
import shlex
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from claude_guard.checks.remote_guards import FLAG_MUTATES, GIT_READONLY, GUARDS, flag_guard
from claude_guard.deny import Verdict, runs_no_literal_word
from claude_guard.gitargv import GLOBAL_WITH_ARG
from claude_guard.gitread import git_read
from claude_guard.segment import parse
from claude_guard.tables import SECRET_PATH_RE, TIER1, TRUSTED_SSH_HOSTS
from claude_guard.winpath import is_drive_abs, opaque_component
from claude_guard.words import Word, bash_words

# Repos under $HOME whose own git config is ours. Their worktrees sit inside them
# (`.claude/worktrees/`), so a prefix match covers those too. `$HOME` itself is trusted only
# as an exact match: as a prefix it would admit every clone under it.
TRUSTED_REPOS: tuple[str, ...] = ("server", ".local/share/chezmoi")

# A program named by path runs whatever sits at that path, so `/tmp/x/cat` is not `cat`.
_SYSTEM_BIN_DIRS = frozenset({"/usr/bin", "/bin", "/usr/sbin", "/sbin", "/usr/local/bin"})

# --- shell structure ---------------------------------------------------------------------------

_SUBST = ("`", "$(", "${")
_OP_TOKEN = re.compile(r"[();<>&|]+\Z")  # a token made ENTIRELY of shell operators
_FORBIDDEN = frozenset({"(", ")", "&"})  # subshell / backgrounding
# Separators the segmenter cuts on. One surviving as a token means it did not (a quoted `;`
# stays inside its word and never gets here), which is a refusal, not a second stage.
_STAGE_SEPS = frozenset({";", "&&", "||", "|", "|&"})
_SAFE_REDIR_TARGETS = frozenset({"/dev/null"})


def _is_redirect(tok: str) -> bool:
    return bool(tok) and ("<" in tok or ">" in tok) and all(c in "<>&" for c in tok)


_FD_MARK = "\x00"
_FD_PREFIX = re.compile(r"\d+(?=[<>])")


def _mark_fd_numbers(text: str) -> str:
    """Replace each fd number glued to a redirect operator (`2>`, not `2 >`) with `_FD_MARK`.

    Only an unquoted, unescaped digit run that starts a word counts, as in bash. shlex yields
    the same tokens for `2>` and `2 >`, so the glue is read from the raw text.
    """
    out: list[str] = []
    quote = ""
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if quote:
            if c == "\\" and quote == '"' and i + 1 < n:
                out.append(text[i : i + 2])
                i += 2
                continue
            if c == quote:
                quote = ""
        elif c == "\\" and i + 1 < n:
            out.append(text[i : i + 2])
            i += 2
            continue
        elif c in "'\"":
            quote = c
        elif c.isdigit() and (i == 0 or text[i - 1].isspace()):
            m = _FD_PREFIX.match(text, i)
            if m:
                out.append(_FD_MARK)
                i = m.end()
                continue
        out.append(c)
        i += 1
    return "".join(out)


def _strip_redirects(stage: list[str]) -> list[str] | None:
    """The stage's argv with write-free redirects dropped, or None if a redirect writes.

    Allowed: input redirects (`< file`), writes and dups that target /dev/null, and fd
    duplication (`2>&1`). Any redirect that writes a real file refuses.
    """
    argv: list[str] = []
    i, n = 0, len(stage)
    while i < n:
        t = stage[i]
        if _is_redirect(t):
            if argv and argv[-1] == _FD_MARK:
                argv.pop()
            if i + 1 >= n:
                return None
            target = stage[i + 1]
            if _OP_TOKEN.match(target):  # process substitution `<( ... )`
                return None
            if "<" in t and ">" not in t:
                pass  # a pure input redirect reads
            elif ">&" in t or "<&" in t:
                if not target.isdigit():
                    return None
            elif target not in _SAFE_REDIR_TARGETS:
                return None
            i += 2
            continue
        argv.append(t)
        i += 1
    if _FD_MARK in argv:
        return None
    return argv


# --- directories: where a git stage runs -------------------------------------------------------


@dataclass
class _Scope:
    """What the stages of one command line are judged against.

    Attributes:
        home: the session's `$HOME`, realpath'd.
        here: the directory the next stage runs in, as far as `cd` tracking can tell; None
            once a `cd` target could not be resolved. Unused on the remote side.
        remote: True inside an ssh command, where no directory is checked.
    """

    home: str
    here: str | None
    remote: bool = False


def _trusted(path: str, home: str) -> bool:
    real = os.path.realpath(path)
    if real == home:
        return True
    for repo in TRUSTED_REPOS:
        root = os.path.realpath(os.path.join(home, repo))
        if real == root or real.startswith(root + os.sep):
            return True
    return False


_UNRESOLVABLE = re.compile(r"[$*?\[\]{}]")


def _win_resolvable(target: str) -> bool:
    """win32 only. Whether `target` means the same path to bash as to `ntpath`.

    The two disagree on `C:x` (ntpath joins it onto the base, bash resolves it from the
    drive's root: `cd C:Users` lands in /c/Users), on a rooted `/x` or `\\x` (the MSYS
    root, not the base's drive), and on a backslash, which shlex has already stripped from
    an unquoted word. Only a drive-letter absolute path or a plain relative one without `:`
    or a leading separator passes.

    A `..` after a named component is refused too: realpath collapses `junc/..` as text,
    while `cd -P` (and git) follow a junction first and climb out of its target. A leading
    `..` is fine, since the base it climbs from is already physical."""
    named = False
    for part in re.split(r"[\\/]", target):
        if part == "..":
            if named:
                return False
        elif part not in ("", "."):
            named = True
    if is_drive_abs(target):
        return ":" not in target[2:]
    return ":" not in target and target[:1] not in ("/", "\\")


def _resolve_path(target: str, base: str | None, home: str) -> str | None:
    """The absolute path `target` names from `base`, or None when this cannot know it.

    A variable, a glob, `~user` and `cd -` all depend on state the hook does not see."""
    if not target or target == "-" or _UNRESOLVABLE.search(target):
        return None
    if target == "~" or target.startswith("~/"):
        return os.path.realpath(home + target[1:])
    if target.startswith("~"):
        return None
    if sys.platform == "win32" and not _win_resolvable(target):
        return None
    if os.path.isabs(target):
        return os.path.realpath(target)
    if base is None:
        return None
    return os.path.realpath(os.path.join(base, target))


def _resolve(target: str, base: str | None, home: str) -> str | None:
    """`_resolve_path`, except that on win32 a target Python's resolution cannot be trusted
    for is None: one outside `home`, or one through a component bash follows and Python does
    not (a Cygwin `.lnk` symlink, a SYSTEM file, an unfollowed reparse point)."""
    real = _resolve_path(target, base, home)
    if real is not None and sys.platform == "win32" and real != home:
        if opaque_component(home, real):
            return None
    return real


def _cd(argv: list[str], scope: _Scope) -> str:
    if not scope.remote:
        args = [a for a in argv[1:] if a not in ("-L", "-P", "--")]
        target = args[0] if args else "~"
        scope.here = _resolve(target, scope.here, scope.home) if len(args) <= 1 else None
    return "cd"


# git options that point it at another directory, each of which must stay trusted.
_GIT_DIR_OPTS = frozenset({"-C", "--git-dir", "--work-tree"})


def _git_dirs_trusted(argv: list[str], scope: _Scope) -> bool:
    if scope.remote:
        return True
    where = scope.here
    i, n = 1, len(argv)
    while i < n and argv[i].startswith("-"):
        a = argv[i]
        key, eq, value = a.partition("=")
        if key in _GIT_DIR_OPTS:
            if not eq:
                if i + 1 >= n:
                    return False
                value = argv[i + 1]
                i += 1
            path = _resolve(value, where, scope.home)
            if path is None or not _trusted(path, scope.home):
                return False
            if key == "-C":
                where = path
        i += 1
    return where is not None and _trusted(where, scope.home)


# The `remote_guards.GUARDS` verbs the local side admits. nvidia-smi stays out, as on the
# server: no host in the fleet has the hardware.
_LOCAL_GUARDED = frozenset(GUARDS) - {"nvidia-smi"}

# --- verbs with a local handler ----------------------------------------------------------------

_SYSTEMCTL_WRITE = frozenset(
    {
        "start",
        "stop",
        "restart",
        "reload",
        "reload-or-restart",
        "try-restart",
        "try-reload-or-restart",
        "enable",
        "disable",
        "reenable",
        "preset",
        "preset-all",
        "mask",
        "unmask",
        "link",
        "revert",
        "set-default",
        "isolate",
        "kill",
        "clean",
        "freeze",
        "thaw",
        "set-property",
        "edit",
        "daemon-reload",
        "daemon-reexec",
        "set-environment",
        "unset-environment",
        "import-environment",
        "reset-failed",
        "add-wants",
        "add-requires",
        "emergency",
        "rescue",
        "halt",
        "poweroff",
        "reboot",
        "suspend",
        "hibernate",
        "default",
        "switch-root",
    }
)
# Decision 2: these print unit `Environment=` values.
_SYSTEMCTL_SECRET = frozenset({"show", "cat", "show-environment"})


def _systemctl(argv: list[str], scope: _Scope) -> str | None:
    refused = _SYSTEMCTL_WRITE | _SYSTEMCTL_SECRET
    return None if any(a in refused for a in argv[1:]) else "systemctl"


_IP_WRITE = frozenset(
    {
        "add",
        "del",
        "delete",
        "set",
        "change",
        "replace",
        "flush",
        "append",
        "prepend",
        "save",
        "restore",
    }
)


def _ip(argv: list[str], scope: _Scope) -> str | None:
    return None if any(a in _IP_WRITE for a in argv[1:]) else "ip"


# Decision 2: `docker inspect`, `container`/`image`/`service inspect` and `config inspect`
# print a container's Env[] or a config's content.
_DOCKER_READ = frozenset(
    {
        "ps",
        "images",
        "logs",
        "version",
        "info",
        "stats",
        "top",
        "port",
        "history",
        "events",
        "diff",
        "search",
        "df",
    }
)
_DOCKER_GROUP_READ = frozenset({"ls", "logs", "ps", "df", "top", "history", "version", "events"})
_DOCKER_GROUPS = frozenset(
    {
        "network",
        "volume",
        "container",
        "image",
        "system",
        "node",
        "service",
        "config",
        "context",
        "secret",
        "stack",
        "plugin",
    }
)
# The groups whose `inspect` carries no environment, as in the package's `_DOCKER_NESTED`.
_DOCKER_INSPECT_OK = frozenset({"network", "volume", "context", "node"})
_DOCKER_VALUE_FLAGS = frozenset(
    {
        "-u",
        "--user",
        "-e",
        "--env",
        "-w",
        "--workdir",
        "-l",
        "--label",
        "--env-file",
        "--detach-keys",
    }
)


def _docker(argv: list[str], scope: _Scope) -> str | None:
    rest = argv[1:]
    if not rest:
        return None
    if rest[0] == "exec":
        # rest = ['exec', <flags...>, <container>, <inner cmd> <args...>]
        i, n = 1, len(rest)
        while i < n and rest[i].startswith("-"):
            if rest[i] == "--":
                i += 1
                break
            i += 2 if rest[i] in _DOCKER_VALUE_FLAGS else 1
        # The inner command runs in the container, so no host directory is checked for it.
        inner = _argv_readonly(rest[i + 1 :], _Scope(scope.home, None, remote=True))
        return ("docker exec " + inner) if inner else None
    if rest[0] in _DOCKER_READ:
        return "docker " + rest[0]
    if rest[0] in _DOCKER_GROUPS and len(rest) >= 2:
        sub = rest[1]
        if sub in _DOCKER_GROUP_READ or (sub == "inspect" and rest[0] in _DOCKER_INSPECT_OK):
            return f"docker {rest[0]} {sub}"
    return None


# ssh flags that change only how we connect, never what runs. Everything else refuses, which
# keeps out -L/-R/-D (forwarding), -F (another config), -A (agent) and -J/-W (proxying).
_SSH_FLAGS = frozenset({"-q", "-T", "-n", "-4", "-6"})
_SSH_VALUE_FLAGS = frozenset({"-i", "-p", "-l", "-o"})
# -o takes arbitrary config, including ProxyCommand/LocalCommand, which run a command on THIS
# machine. Only these keys pass.
_SSH_OPTIONS = frozenset(
    {
        "batchmode",
        "connectionattempts",
        "connecttimeout",
        "identitiesonly",
        "loglevel",
        "serveralivecountmax",
        "serveraliveinterval",
        "stricthostkeychecking",
    }
)
# The remote shell expands a glob after this check has run, so `/proc/self/enviro?` can
# still become a secret path over there.
_SSH_GLOB = re.compile(r"[*?\[\]\\]")


def _ssh(argv: list[str], scope: _Scope) -> str | None:
    """`ssh [opts] [user@]host CMD...` where CMD is itself read-only.

    ssh joins its remaining arguments with spaces and hands the result to the remote shell,
    so re-classifying that string is what the far side runs."""
    if scope.remote:
        return None  # a second hop is worth confirming, not recursing into
    i, n = 1, len(argv)
    while i < n:
        a = argv[i]
        if a in _SSH_FLAGS:
            i += 1
        elif a in _SSH_VALUE_FLAGS:
            if i + 1 >= n:
                return None
            if a == "-o":
                key = re.split(r"[=\s]", argv[i + 1].strip(), maxsplit=1)[0].lower()
                if key not in _SSH_OPTIONS:
                    return None
            i += 2
        elif a.startswith("-"):
            return None
        else:
            break
    if i >= n:
        return None
    host = argv[i].split("@", 1)[-1]
    if host not in TRUSTED_SSH_HOSTS:
        return None
    remote = " ".join(argv[i + 1 :])
    if not remote.strip():
        return None  # no command means an interactive shell
    if SECRET_PATH_RE.search(remote) or _SSH_GLOB.search(remote):
        return None
    return f"ssh {host}" if _classify(remote, _Scope(scope.home, None, remote=True)) else None


# Not `GUARDS` entries, so `checks/remote.py` does not admit them. `fd -l` runs a fixed `ls -l`.
_LOCAL_FLAG_GUARDS = {
    "fd": flag_guard(("--exec", "--exec-batch"), "xX"),
    "base64": flag_guard(("--output",), "o"),
}


def _flag_guarded(argv: list[str], scope: _Scope) -> str | None:
    name = argv[0].rpartition("/")[2]
    return name if _LOCAL_FLAG_GUARDS[name](argv) else None


# xxd's flags that take the next word as their value when nothing is stuck to them.
_XXD_VALUED = frozenset(
    {"-c", "-cols", "-g", "-groupsize", "-l", "-len", "-o", "-offset", "-s", "-seek", "-skip"}
    | {"-n", "-name", "-R"}
)


def _xxd(argv: list[str], scope: _Scope) -> str | None:
    """`xxd [opts] [infile]`: a second file operand is an output file, in every mode.

    xxd reads options only up to its first operand, so every word after that one is a file,
    a word starting with `-` included."""
    i, n = 1, len(argv)
    while i < n:
        a = argv[i]
        if a == "--":
            i += 1
            break
        if a == "-" or not a.startswith("-"):
            break
        i += 2 if a in _XXD_VALUED else 1
    return "xxd" if n - i <= 1 else None


def _command(argv: list[str], scope: _Scope) -> str | None:
    # Every form but -v and -V runs its operand.
    return "command" if len(argv) > 1 and argv[1] in ("-v", "-V") else None


# A probe whose verb downloads or execs another toolchain is not here: `go version` under
# GOTOOLCHAIN, rustup's `rustc` under a rust-toolchain.toml.
_VERSION_PROBES = {
    "bash": ("--version",),
    "node": ("--version",),
    "python": ("--version",),
    "python3": ("--version",),
    "java": ("-version", "--version"),
    "javac": ("--version",),
    "kotlin": ("-version",),
    "fzf": ("--version",),
}


def _version_probe(argv: list[str], scope: _Scope) -> str | None:
    name = argv[0].rpartition("/")[2]
    return name if len(argv) == 2 and argv[1] in _VERSION_PROBES[name] else None


_HANDLERS: dict[str, Callable[[list[str], _Scope], str | None]] = {
    "ssh": _ssh,
    "docker": _docker,
    "systemctl": _systemctl,
    "ip": _ip,
    "xxd": _xxd,
    "command": _command,
    **dict.fromkeys(_LOCAL_FLAG_GUARDS, _flag_guarded),
    **dict.fromkeys(_VERSION_PROBES, _version_probe),
}

# The gitread forms this module admits. `git config` is not one: it reads the global and
# system scopes, which hold `credential.*`, `sendemail.smtpPass` and `http.<url>.extraHeader`.
_GIT_LOCAL_READS = frozenset(
    {"branch", "tag", "remote", "stash", "worktree", "reflog", "check-ignore"}
)


# The verbs a guard or handler grants by reading their words as typed. A TIER1 verb is a
# read under any argument, so an expansion among its words changes nothing.
_OPTION_GUARDED = frozenset(GUARDS) | frozenset(_HANDLERS)

# The guarded verbs whose guard refuses a word that starts with `-`, wherever it sits, and
# does nothing else. Every other guard or handler also matches a word by its value, counts
# the operands, scans a program text or needs an option to be present, as dpkg's does, so
# it needs every word exactly as bash passes it.
_REFUSED_BY_OPTION = frozenset(
    {"git", "rg", "fd", "find", "sort", "journalctl", "base64"}
) | frozenset(FLAG_MUTATES)


def _option_may_follow(words: list[Word], *, ends_options: bool = True) -> bool:
    """Whether a word of `words` that bash expands may reach the command as an option.

    A word that cannot start with `-` is an operand however many words it becomes. Nothing
    after a `--` is an option, when `ends_options` says the command stops reading options
    there. A `--` straight after an option may be that option's value, as in `rg -e --`,
    so it ends nothing. An option written `--name=value` already has its value."""
    value_may_follow = False
    for w in words:
        if not w.literal:
            if w.dash:
                return True
            value_may_follow = value_may_follow and not w.single
        elif w.text == "--" and ends_options and not value_may_follow:
            return False
        else:
            value_may_follow = w.text.startswith("-") and "=" not in w.text
    return False


def _git_misreads(words: list[Word]) -> bool:
    """`guard_misreads` for a git command. The value of a global option such as `-C` must be
    exactly one word, or the words after it move: `git -C $d status` can run as
    `git -C . -c core.fsmonitor=sh status`. The arguments of a `GIT_READONLY` subcommand are
    held to `_option_may_follow`, and every other subcommand's to their typed text, since
    `gitread` tells its reads from its writes by a word's value or by a count."""
    i = 1
    while i < len(words) and words[i].text.startswith("-"):
        if not words[i].literal:
            return True
        if words[i].text in GLOBAL_WITH_ARG:
            if i + 1 < len(words) and not words[i + 1].single:
                return True
            i += 1
        i += 1
    rest = words[i:]
    if rest and rest[0].literal and rest[0].text in GIT_READONLY:
        return _option_may_follow(rest[1:])
    return not all(w.literal for w in rest)


def guard_misreads(segment: str) -> bool:
    """Whether bash may pass the one command in `segment` words that change what its guard
    or handler decides from the typed text (`claude_guard.words`).

    A guard in `_REFUSED_BY_OPTION` refuses only an option, such as rg's `--pre=sh`, fd's
    `-x`, find's `-exec`, sort's `-o` or git's `--output=FILE`. It misreads a word that may
    become one: an expansion that may start with `-`, such as `$o`, `"$o"`, `{-x,y}` or
    `*`. A word with a fixed first character other than `-` cannot, so `./*`, `src/*` and
    `x"$o"` pass, and so does any word after a `--` that ends the options.

    rg's option grammar is known (`deny.runs_no_literal_word`), so for rg a quoted expansion
    also passes as an option's value or behind a `--` that follows a flag: `rg -e "$o" x`
    and `rg -i -- "$o" x`.

    Every other guard and handler matches words by value, counts them or scans a program,
    as systemctl's `stop`, uniq's second operand and a sed script are read. It misreads any
    word bash does not pass exactly as typed.

    A segment `shlex` cannot split counts, and so does one it splits into other words than
    bash does, since no guard reads either."""
    try:
        argv = shlex.split(segment)
    except ValueError:
        return True
    name = argv[0].rpartition("/")[2] if argv else ""
    if name not in _OPTION_GUARDED:
        return False
    words = bash_words(segment)
    if words is None:
        return True
    if all(w.literal for w in words):
        return False
    if name not in _REFUSED_BY_OPTION:
        return True
    if name == "git":
        return _git_misreads(words)
    if name == "rg" and any(w.dash and not w.literal for w in words):
        p = parse(segment)
        return not (p.ok and len(p.segments) == 1 and runs_no_literal_word(p.segments[0]))
    return _option_may_follow(words[1:], ends_options=name != "find")


def _argv_readonly(argv: list[str], scope: _Scope) -> str | None:
    """A reason string when one command and its arguments are read-only, else None."""
    if not argv:
        return None
    head, _, name = argv[0].rpartition("/")
    if head and head not in _SYSTEM_BIN_DIRS:
        return None
    if name == "cd":
        return _cd(argv, scope)
    if name in TIER1:
        return name
    handler = _HANDLERS.get(name)
    if handler:
        return handler(argv, scope)
    if name == "git":
        if not (GUARDS["git"](argv) or git_read(argv, _GIT_LOCAL_READS)):
            return None
        return "git" if _git_dirs_trusted(argv, scope) else None
    if name in _LOCAL_GUARDED and GUARDS[name](argv):
        return name
    return None


def _classify(command: str, scope: _Scope) -> str | None:
    stripped = command.rstrip()
    if not stripped or stripped.endswith("\\"):
        return None
    if any(s in command for s in _SUBST) or _FD_MARK in command:
        return None
    parsed = parse(command)
    if not parsed.ok or parsed.substitutions:
        return None
    reasons = []
    for seg in parsed.segments:
        if seg.sep == "&" or seg.heredocs:
            return None
        try:
            lex = shlex.shlex(_mark_fd_numbers(seg.text), posix=True, punctuation_chars=True)
            lex.whitespace_split = True
            # shlex's default reads a `#` inside a word as a comment, which bash does not.
            lex.commenters = ""
            stage = list(lex)
        except ValueError:
            return None
        if not stage or any(tok in _FORBIDDEN or tok in _STAGE_SEPS for tok in stage):
            return None
        argv = _strip_redirects(stage)
        if not argv or any(_OP_TOKEN.match(tok) for tok in argv):
            return None
        if guard_misreads(seg.text):
            return None
        reason = _argv_readonly(argv, scope)
        if not reason:
            return None
        reasons.append(reason)
    return "read-only: " + " | ".join(reasons) if reasons else None


def classify(command: str, cwd: str | None, home: str) -> str | None:
    """A reason string when `command`, run in `cwd`, is provably read-only, else None.

    None also when `home` is empty or `cwd` is neither `home` nor inside a trusted repo."""
    if not home or cwd is None:
        return None
    home = os.path.realpath(home)
    if not _trusted(cwd, home):
        return None
    return _classify(command, _Scope(home, os.path.realpath(cwd)))


def stages_read_only(command: str, home: str) -> bool:
    """True when every stage of `command` is a read by this module's verb tables, wherever
    it runs.

    The directory checks `classify` makes are off: they guard against an untrusted clone's
    git config, which is a question about approving the command, not about what it
    touches. `claude_guard.bypass` asks only the second question."""
    if not home:
        return False
    return _classify(command, _Scope(os.path.realpath(home), None, remote=True)) is not None


def command_reads_only(segment: str, *, unseen_arguments: bool = False) -> bool:
    """True when the one command `segment` runs is a read by this module's verb tables,
    wherever it runs.

    With `unseen_arguments`, the command gets words `segment` does not show, as `xargs`
    adds them from stdin. No guard can read those, so only a `TIER1` verb passes.

    This is the allow rules' question about a segment, so it reads as a prefix rule does: a
    redirect is not judged, and the caller decides what the segment may write through one.
    A redirect's words stay in the argv as operands. Dropping one could hide a flag from a
    guard, as in `find -name '>' -delete`, where the quoted `>` is an operand to the shell.
    The directory checks are off, as in `stages_read_only`."""
    try:
        argv = shlex.split(segment)
    except ValueError:
        return False
    if unseen_arguments and (not argv or argv[0].rpartition("/")[2] not in TIER1):
        return False
    if guard_misreads(segment):
        return False
    return _argv_readonly(argv, _Scope("", None, remote=True)) is not None


def readonly(command: str, cwd: str | None, env: Mapping[str, str]) -> Verdict | None:
    """`classify` as an allow Verdict, or None. Never raises: a failure here is no decision,
    not the deny side's ask, because this side can only ever remove a prompt."""
    try:
        reason = classify(command, cwd, env.get("HOME", ""))
    except Exception:
        return None
    return Verdict("allow", "readonly", reason) if reason else None
