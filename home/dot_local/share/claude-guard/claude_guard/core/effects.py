"""What a command certainly does, for the rules that no list of spellings can cover.

An effect is reported only when it holds whatever the unknown words turn out to be. Anything
less certain is left to auto mode's classifier.
"""

import posixpath
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from claude_guard.core.commands import SILENT, within
from claude_guard.core.invocation import Invocation, Scene
from claude_guard.core.paths import groups, is_everything, resolved
from claude_guard.core.pushes import updates
from claude_guard.core.words import HOME, Hole, Known, Partial, Word, made, parts, start


class Effect:
    """Something a command certainly does."""


@dataclass(frozen=True)
class PrintsSecret(Effect):
    """Prints a stored secret where the session sees it.

    Attributes:
      kind: "environment" for every variable, "variable" for one named like a credential,
        "container" for a container's variables, "unit" for a systemd unit's, "cluster" for
        a Kubernetes Secret, or "diff" for a SOPS file that git may decrypt.
    """

    kind: str


@dataclass(frozen=True)
class ReadsPath(Effect):
    """Shows the session or another program a file of this `group`, "secret" of paths.groups."""

    group: str


@dataclass(frozen=True)
class WritesPath(Effect):
    """Changes, replaces or removes a file of this `group`, any of paths.groups."""

    group: str


@dataclass(frozen=True)
class PushesRef(Effect):
    """Updates a remote branch: `how` is "main" for main or master, "force" if it drops commits."""

    how: str


@dataclass(frozen=True)
class SetsVariable(Effect):
    """Sets or deletes the GitHub Actions variable `name`, given in upper case. `clears` says
    whether that deletes it, sets it to `none` or gives a value the command does not show."""

    name: str
    clears: bool


@dataclass(frozen=True)
class SkipsHooks(Effect):
    """Commits or pushes without the repository's hooks, or points git at other hooks."""


@dataclass(frozen=True)
class DeletesEverything(Effect):
    """Deletes the root folder, the home folder, or all that is in one of them."""


@dataclass(frozen=True)
class NamesKeyFile(Effect):
    """Names a private key or credential file anywhere in its text, other than to list it."""


@dataclass(frozen=True)
class Titles(Effect):
    """Titles a pull request with a type prefix or a ticket number."""


@dataclass(frozen=True)
class Sleeps(Effect):
    """Sleeps for 10 seconds or more, or in a polling loop."""


SECRET_NAME = re.compile(
    r"(?i)(?:^|_)(?:token|(?-i:PAT)|(?:secret|password|passwd|passphrase|credential"
    r"|(?:api|private|access|encryption|signing|age)_?key)s?)"
    r"(?!_(?:names?|files?|path|dir|count|limit|type)$)(?:_[A-Za-z0-9]+)?$"
)
NOT_SECRET = re.compile(r"\.metadata\.(?:name|namespace|creationTimestamp|labels[\w.]*)|\.type")
SOPS_FILE = re.compile(r"(?:^|/)(?:secrets?|[^/]+\.sops)\.(?:ya?ml|json|env|ini)$")
# The one pattern matched against the raw text, so that it also sees inside a Python or Node
# one-liner. Kubeconfig is left out, because `kubectl --kubeconfig` names it all the time.
KEY_FILE = re.compile(
    r"\.ssh/id_(?:rsa|ed25519|ecdsa)(?!\.pub)|\.config/sops/age|\.agekey\b|\.aws/credentials"
    r"|\.claude/\.credentials\.json|\.docker/config\.json|\.git-credentials|\.netrc\b"
    r"|/etc/g?shadow\b|\.config/gh/hosts|\.gnupg/"
)
TITLE = re.compile(
    r"(?i)^\s*(?:feat|fix|chore|docs|refactor|tests?|ci|build|perf|style|revert)(?:\([^)]*\))?!?\s*:"
)
# Names that share a ticket's shape, such as SHA-256.
TICKET = re.compile(
    r"\b(?!(?:SHA|UTF|CVE|CWE|ISO|RFC|PEP|TLS|SSL|HTTP|AES|RSA|ECMA|IEEE|MD|ED|ES|IPV|ADR)-)"
    r"[A-Z]{2,10}-\d+\b"
)
# Programs that show a file's contents, and which operand is the first file.
READERS = {
    "cat": 0, "tac": 0, "nl": 0, "head": 0, "tail": 0, "less": 0, "more": 0, "bat": 0,
    "strings": 0, "xxd": 0, "hexdump": 0, "od": 0, "base64": 0, "base32": 0, "cut": 0, "sort": 0,
    "uniq": 0, "source": 0, ".": 0, "diff": 0, "cmp": 0, "paste": 0, "grep": 1, "egrep": 1,
    "fgrep": 1, "rg": 1, "sed": 1, "awk": 1, "gawk": 1, "mawk": 1, "jq": 1, "yq": 1, "perl": 1,
}  # fmt: skip
COPIERS = ("cp", "mv", "install", "ln", "rsync", "scp")
CHANGERS = {"tee": 0, "touch": 0, "truncate": 0, "rm": 0, "unlink": 0, "shred": 0, "rmdir": 0,
            "chmod": 1, "chown": 1, "chgrp": 1, "chattr": 1}  # fmt: skip


def effects(index: int, scene: Scene) -> Iterator[Effect]:
    """Everything the command at `index` certainly does."""
    invocation, command = scene.invocations[index], scene.commands[index]

    def touched(words: Iterable[Word], *, writes: bool) -> Iterator[Effect]:
        for word in words:
            path = resolved(word, command.cwd, scene.facts)
            for group in groups(path, scene.facts, writes=writes):
                yield WritesPath(group) if writes else ReadsPath(group)

    for redirect in command.redirects:
        yield from touched([redirect.target], writes=redirect.op != "<") if redirect.is_file else ()
    if invocation is None:
        return
    if not command.captured:
        yield from _printed(index, invocation, scene)
    if not command.captured or invocation.program in (*COPIERS, "curl"):
        yield from touched(_read(invocation), writes=False)
    yield from touched(_written(invocation), writes=True)
    if invocation.program == "rm" and invocation.reading.has("recursive"):
        paths = [resolved(word, command.cwd, scene.facts) for word in invocation.arguments]
        if any(is_everything(path, scene.facts) for path in paths):
            yield DeletesEverything()
    yield from _git(index, invocation, scene)
    yield from _set_variable(invocation)
    if invocation.subcommand in ("gh pr create", "gh pr edit"):
        for title in invocation.reading.values("title"):
            if TITLE.search(start(title)) or TICKET.search(start(title)):
                yield Titles()
    if invocation.program == "sleep" and not (scene.facts.background or command.background):
        long = sum(map(_seconds, invocation.arguments)) >= 10
        if long or command.in_loop:
            yield Sleeps()


def names_key_file(scene: Scene) -> bool:
    """Whether the text names a key file other than as a word that only `ls`, `stat`, `test` or
    an unknown program is given."""
    harmless = 0
    for command in scene.commands:
        for word in command.words if command.name in ("ls", "stat", *SILENT) else ():
            named = "".join(part for part in parts(word) if isinstance(part, str))
            # An unknown program may be `ls`, but not when the file is inside a longer text.
            is_path = command.name or re.fullmatch(r"[\w./-]+", named)
            harmless += bool(is_path and KEY_FILE.search(named))
    return len(KEY_FILE.findall(scene.text)) > harmless


def _read(it: Invocation) -> tuple[Word, ...]:
    """The files whose contents a command shows or copies."""
    reading = it.reading
    if it.program in COPIERS and it.program != "ln":
        return it.arguments if reading.has("target-directory") else it.arguments[:-1]
    if it.program == "curl":
        sent = reading.values("data", "data-binary", "form", "d", "F", "T", "upload-file")
        return tuple(made([start(word).partition("@")[2], *parts(word)[1:]]) for word in sent)
    first = READERS.get(it.program)
    if first is None:
        return ()
    has_script = reading.has("expression", "file", "e", "f", "regexp", "from-file")
    if has_script or not first:
        return it.arguments
    # An unknown word may be an option that takes the next one, and then comes the pattern.
    return it.arguments[first if reading.complete else first + 2 :]


def _written(it: Invocation) -> tuple[Word, ...]:
    """The files a command creates, changes or removes."""
    reading, arguments = it.reading, it.arguments
    if it.program in COPIERS:
        folder = reading.values("target-directory")
        sources, target = (arguments, folder[0]) if folder else (arguments[:-1], None)
        if target is None:
            if not sources or not reading.complete:  # an unknown word may be `-t`
                return ()
            target = arguments[-1]
        where_known = all(isinstance(part, str) or part == HOME for part in parts(target))
        inside = [
            made([*parts(target), "/", posixpath.basename(word.text.rstrip("/"))])
            for word in sources
            if isinstance(word, Known) and where_known
        ]
        return (target, *inside, *(sources if it.program == "mv" else ()))
    if it.program in ("sed", "perl", "yq"):
        return _read(it) if reading.has("in-place") else ()
    if it.program == "dd":
        outputs = [word for word in arguments if start(word).startswith("of=")]
        return tuple(made([start(word)[3:], *parts(word)[1:]]) for word in outputs)
    if it.program in ("curl", "wget", "sort"):
        return reading.values("output", "output-document")
    if it.subcommand == "git config" and reading.has("global", "system") and _changes_config(it):
        return (made([HOME, "/.gitconfig"]),)
    first = CHANGERS.get(it.program)
    if it.program == "chmod" and reading.has(*"rwxXst"):  # `chmod -x file`, a mode
        first = 0
    return () if first is None else arguments[first:]


def _changes_config(it: Invocation) -> bool:
    reads = ("get", "get-all", "get-regexp", "list", "show-origin", "show-scope", "name-only")
    if not it.reading.complete or it.reading.has(*reads):
        return False
    if it.reading.has("unset", "unset-all", "edit", "remove-section", "rename-section"):
        return True
    given = it.arguments
    return len(given) > 1 and isinstance(given[0], Known) and given[0].text not in ("get", "list")


def _set_variable(it: Invocation) -> Iterator[SetsVariable]:
    """The variable a `gh` call sets or deletes, by its own subcommand or through the API."""
    reading, names = it.reading, it.arguments[:1]
    method = [start(word).upper() for word in reading.values("method")[-1:]]
    if it.subcommand == "gh api":
        sends = reading.has("method", "raw-field", "field", "input") and method != ["GET"]
        names = (*names, *reading.values("raw-field", "field")) if sends and method != [""] else ()
    elif it.subcommand not in ("gh variable set", "gh variable delete", "gh variable remove"):
        return
    fields = reading.values("raw-field", "field")
    given = [*reading.values("body"), *(w for w in fields if "value=".startswith(start(w)[:6]))]
    known = [word.text.removeprefix("value=").strip() for word in given if isinstance(word, Known)]
    gone = (
        "DELETE" in method or it.subcommand.endswith(("delete", "remove")) or reading.has("input")
    )
    hidden = (reading.complete and not given) or any(start(w).startswith("value=@") for w in given)
    for name in names:
        text = "".join(part if isinstance(part, str) else "?" for part in parts(name))
        if found := re.fullmatch(r"(?:.*/variables/|name=)?(\w+)", text):
            yield SetsVariable(found[1].upper(), gone or hidden or "none" in known)


def _git(index: int, it: Invocation, scene: Scene) -> Iterator[Effect]:
    named = [start(word).lower() for word in it.arguments[:2]]
    if it.subcommand == "git config" and "core.hookspath" in named and _changes_config(it):
        yield SkipsHooks()
    if it.subcommand not in ("git push", "git commit"):
        return
    keys = [start(word).partition("=")[0].lower() for word in it.reading.values("config")]
    if it.reading.has("no-verify") or "core.hookspath" in keys:
        yield SkipsHooks()
    if it.subcommand == "git push":
        for update in updates(it, _current_branch(index, it, scene)):
            if update.branch in ("main", "master"):
                yield PushesRef("main")
            if update.force:
                yield PushesRef("force")


def _current_branch(index: int, push: Invocation, scene: Scene) -> str | None:
    """The branch a plain push updates, unless an earlier command may have changed it."""
    moves = {"checkout", "switch", "init", "clone", "worktree", "branch", "symbolic-ref"}
    for other in scene.invocations[:index]:
        if other is None:
            return None
        if other.program == "git":
            verb = next(iter(other.reading.operands), None)
            if not isinstance(verb, Known) or verb.text in moves:
                return None
    folder = scene.commands[index].cwd
    for each in push.reading.values("C"):
        folder = within(folder, each)
    return scene.facts.push_branch(resolved(folder or Known("."), None, scene.facts))


def _seconds(word: Word) -> float:
    """How long a `sleep` operand is at least."""
    found = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", start(word))
    unit = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
    return float(found[1]) * unit[found[2]] if found else 0.0


def _printed(index: int, it: Invocation, scene: Scene) -> Iterator[PrintsSecret]:
    reading = it.reading
    match it.subcommand:
        case "env" | "printenv" | "export" | "declare" | "set":
            dumps = not reading.operands and not reading.has("f", "F")
            if dumps and reading.complete and not _names_only(index, scene):
                yield PrintsSecret("environment")
            if it.program == "printenv" and any(map(_names_secret, reading.operands)):
                yield PrintsSecret("variable")
        case "echo" | "printf":
            holes = [part.name for w in it.arguments for part in parts(w) if type(part) is Hole]
            if any(name and SECRET_NAME.search(name) for name in holes):
                yield PrintsSecret("variable")
        case "docker inspect" | "docker container inspect":
            formats = reading.values("format")
            if _shows_environment(formats[-1]) if formats else reading.complete:
                yield PrintsSecret("container")
        case "systemctl" if reading.operands[:1] == (Known("show"),):
            named = ",".join(map(start, reading.values("property", "value-of")))
            if re.search(r"(?i)Environment|Exec(Start|Stop|Reload|Condition)", named):
                yield PrintsSecret("unit")
        case "kubectl":
            if _prints_cluster_secret(it):
                yield PrintsSecret("cluster")
        case "git diff" | "git show" | "git log":
            if _diffs_sops_file(it):
                yield PrintsSecret("diff")


def _names_only(index: int, scene: Scene) -> bool:
    """Whether whatever reads this output, in the end, may show only names or a count."""
    fed = [(reader, scene.invocations[reader]) for reader in scene.readers(index)]
    return bool(fed) and all(not it or _drops_values(it) or _names_only(i, scene) for i, it in fed)


def _drops_values(reader: Invocation) -> bool:
    match reader.program:
        case "wc":
            return True
        case "grep":
            return reader.reading.has("count", "quiet") or not reader.reading.complete
        case "cut":
            fields = reader.reading.values("fields")
            first = any(field == Known("1") or isinstance(field, Partial) for field in fields)
            return first or not reader.reading.complete
    return False


def _names_secret(word: Word) -> bool:
    return isinstance(word, Known) and SECRET_NAME.search(word.text) is not None


def _shows_environment(template: Word) -> bool:
    whole = r"json$|.*\{\{\s*(?:json\s+)?\.(?:Config)?\s*\}\}"
    return re.match(rf"(?s){whole}|.*\.Env\b", start(template)) is not None


def _prints_cluster_secret(it: Invocation) -> bool:
    match it.reading.operands:
        case (Known("create"), Known("token"), *_):
            return True
        case (Known("config"), Known("view"), *_):
            return it.reading.has("raw", "flatten")
        case (Known("get"), Known(kind), *_) if re.match(r"secrets?(?:/|,|$)", kind):
            formats = it.reading.values("output")
            chosen = start(formats[-1]).removeprefix("=") if formats else ""
            fields = re.findall(r"\.\w[\w.]*", chosen.replace(".items[*]", ""))
            only_names = fields and all(map(NOT_SECRET.fullmatch, fields))
            return not only_names and bool(re.match(r"yaml|json|.*template|custom-col", chosen))
    return False


def _diffs_sops_file(it: Invocation) -> bool:
    reading = it.reading
    quiet = ("stat", "name-only", "name-status", "numstat", "shortstat", "quiet", "no-patch")
    no_patch = it.subcommand == "git log" and not reading.has("patch")
    if no_patch or not reading.complete or reading.has(*quiet, "no-textconv", "summary"):
        return False
    paths = [word.text for word in it.arguments if isinstance(word, Known)]
    return any(SOPS_FILE.search(path) and ":" not in path for path in paths)
