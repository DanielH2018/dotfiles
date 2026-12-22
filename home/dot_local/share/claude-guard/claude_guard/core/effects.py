"""What a command certainly does, for the rules that no list of spellings can cover.

An effect is reported only when it holds whatever the unknown words turn out to be. Anything
less certain is left to auto mode's classifier.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass

from claude_guard.core.invocation import Invocation, Scene
from claude_guard.core.words import Hole, Known, Partial, Word, parts, start


@dataclass(frozen=True)
class PrintsSecret:
    """Prints a stored secret where the session sees it.

    Attributes:
      kind: "environment" for every variable, "variable" for one named like a credential,
        "container" for a container's variables, "unit" for a systemd unit's, "cluster" for
        a Kubernetes Secret, or "diff" for a SOPS file that git may decrypt.
    """

    kind: str


type Effect = PrintsSecret

SECRET_NAME = re.compile(
    r"(?i)(?:^|_)(?:token|secret|password|passwd|api_?key|private_?key|access_?key|credentials?)"
    r"(?:_[A-Za-z0-9]+)?$"
)
SOPS_FILE = re.compile(r"(?:^|/)(?:secrets?|[^/]+\.sops)\.(?:ya?ml|json|env|ini)$")


def effects(index: int, scene: Scene) -> Iterator[Effect]:
    """Everything the command at `index` certainly does."""
    invocation = scene.invocations[index]
    if invocation and not scene.commands[index].captured:
        yield from _printed(index, invocation, scene)


def _printed(index: int, it: Invocation, scene: Scene) -> Iterator[PrintsSecret]:
    reading = it.reading
    match it.subcommand:
        case "env" | "printenv" | "export" | "declare" | "set":
            dumps = not reading.operands and (it.program != "set" or not reading.options)
            dumps &= it.program not in ("export", "declare") or not reading.has("f", "F")
            if dumps and reading.complete and not _names_only(index, scene):
                yield PrintsSecret("environment")
            if it.program == "printenv" and any(map(_names_secret, reading.operands)):
                yield PrintsSecret("variable")
        case "echo" | "printf":
            holes = (
                part.name for word in it.arguments for part in parts(word) if type(part) is Hole
            )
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
    """Whether whatever reads this output may show only variables' names or a count."""
    readers = scene.readers(index)
    return bool(readers) and all(reader is None or _drops_values(reader) for reader in readers)


def _drops_values(reader: Invocation) -> bool:
    match reader.program:
        case "wc":
            return True
        case "grep":
            return reader.reading.has("count", "quiet") or not reader.reading.complete
        case "cut":
            fields = reader.reading.values("fields")
            return not reader.reading.complete or any(
                field == Known("1") or isinstance(field, Partial) for field in fields
            )
    return False


def _names_secret(word: Word) -> bool:
    return isinstance(word, Known) and SECRET_NAME.search(word.text) is not None


def _shows_environment(template: Word) -> bool:
    shown = start(template)
    whole = re.search(r"\{\{\s*(?:json\s+)?\.(?:Config)?\s*\}\}", shown) or shown == "json"
    return bool(whole) or re.search(r"\.Config\.Env\b|\.Env\b", shown) is not None


def _prints_cluster_secret(it: Invocation) -> bool:
    match it.reading.operands:
        case (Known("create"), Known("token"), *_):
            return True
        case (Known("config"), Known("view"), *_):
            return it.reading.has("raw", "flatten")
        case (Known("get"), Known(kind), *_) if re.match(r"secrets?(?:/|,|$)", kind):
            formats = it.reading.values("output")
            chosen = start(formats[-1]) if formats else ""
            metadata = re.fullmatch(r"[^{]*\{\.metadata[^{}]*\}[^{]*", chosen.partition("=")[2])
            return not metadata and re.match(r"yaml|json|.*template|custom-col", chosen) is not None
    return False


def _diffs_sops_file(it: Invocation) -> bool:
    reading = it.reading
    quiet = ("stat", "name-only", "name-status", "numstat", "shortstat", "quiet", "no-patch")
    if not reading.complete or reading.has(*quiet, "no-textconv", "summary"):
        return False
    if it.subcommand == "git log" and not reading.has("patch"):
        return False
    paths = [word.text for word in it.arguments if isinstance(word, Known)]
    return any(SOPS_FILE.search(path) and ":" not in path for path in paths)
