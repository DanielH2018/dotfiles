"""Command text to shfmt's syntax tree, or the reason the text cannot be trusted as read.

The only module that runs shfmt. Bash runs commands that shfmt's tree leaves out in a few
odd shapes, so a text holding one is `Unreadable` rather than read wrongly. Each such shape,
and each limit here, has a test in tests/core.

Typical usage example:

  match read(command):
      case Script() as script:
          commands.listed(script)
      case Unreadable(shape, instead):
          ...
"""

import json
import re
import subprocess
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from threading import Timer
from typing import Any

# chezmoi's .chezmoiexternal.toml.tmpl places the pinned build beside this module, so a copy of
# the package folder carries it. Never looked up on PATH, where any other shfmt could answer.
SHFMT = Path(__file__).with_name("shfmt")

# The largest recorded command is 23 KB and its tree 326 KB. The tree has its own limit because
# 8 KB of nested `$(echo ` makes 383 MB of it.
MAX_TEXT = 64 * 1024
MAX_TREE = 4 * 1024 * 1024
MAX_SECONDS = 2.0
# Levels of JSON, about seven to a nested `$( )`. Later stages recurse, so this keeps them well
# inside Python's own limit.
MAX_DEPTH = 300

type Node = Mapping[str, Any]


@dataclass(frozen=True)
class Script:
    """A command text that shfmt read in full.

    Attributes:
      root: shfmt's tree, as its `--to-json` prints it.
    """

    root: Node


@dataclass(frozen=True)
class Unreadable:
    """A command text the guard cannot vouch for.

    Attributes:
      shape: what the text holds, as a noun phrase.
      instead: how to write the same command so the guard can read it.
    """

    shape: str
    instead: str


SYNTAX_ERROR = Unreadable("a bash syntax error", "Check the quotes, brackets and heredocs.")
TOO_BIG = Unreadable(
    "more shell than the guard reads", "Write a script file and run that, or split the command."
)
CONTROL = Unreadable("a carriage return or NUL byte", "Remove it.")
NOT_TEXT = Unreadable("text that is not valid Unicode", "Write the bytes as an escape instead.")
HEREDOC_END = Unreadable(
    "a heredoc whose end marker is missing or oddly spelled",
    "End it with a plain word on a line of its own.",
)
HEREDOC_JOIN = Unreadable(
    "a line ending in a backslash inside an unquoted heredoc",
    "Quote the marker, as in <<'EOF', or join the lines.",
)
HEREDOC_OPEN = Unreadable(
    "a parenthesis opened between a heredoc's marker and its body",
    "Put the heredoc in a command of its own.",
)
QUOTED_CODE = Unreadable(
    "single quotes around a $ or a backtick inside ${ } or $(( ))",
    "Set a variable first, and use that.",
)
GLOB_CODE = Unreadable("a substitution inside an extended glob", "Set a variable first.")
TIME_OPTION = Unreadable("an option after the word time", "Leave the option out.")


def read(text: str) -> Script | Unreadable:
    """`text` as shfmt reads it, or why it cannot be trusted. Never raises on any text.

    Raises:
      OSError: shfmt is missing or cannot be started, which says nothing about the text.
    """
    if "\r" in text or "\0" in text:
        return CONTROL
    try:
        source = text.encode()
    except UnicodeEncodeError:
        return NOT_TEXT
    if len(source) > MAX_TEXT:
        return TOO_BIG
    tree = _shfmt(source)
    if isinstance(tree, Unreadable):
        return tree
    try:
        root = json.loads(tree)
    except RecursionError:
        return TOO_BIG
    except ValueError:
        return SYNTAX_ERROR
    return _doubt(root, source) or Script(root)


def _shfmt(source: bytes) -> bytes | Unreadable:
    with subprocess.Popen(
        [SHFMT, "-ln", "bash", "--to-json"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env={},
    ) as process:
        assert process.stdin and process.stdout
        deadline = Timer(MAX_SECONDS, process.kill)
        deadline.start()
        try:
            try:
                process.stdin.write(source)
                process.stdin.close()
            except BrokenPipeError:
                pass
            tree = process.stdout.read(MAX_TREE + 1)
            if len(tree) > MAX_TREE:
                process.kill()
                return TOO_BIG
            status = process.wait()
        finally:
            deadline.cancel()
    if status < 0:
        return TOO_BIG
    return tree if status == 0 else SYNTAX_ERROR


def _doubt(root: Node, source: bytes) -> Unreadable | None:
    """The first shape in the tree that bash may read differently from shfmt, or None."""
    stack = [(root, False, 0)]
    while stack:
        node, expanding, depth = stack.pop()
        if depth > MAX_DEPTH:
            return TOO_BIG
        if isinstance(node, dict):
            if found := _node_doubt(node, expanding, source):
                return found
            match node.get("Type"):
                case "ParamExp" | "ArithmExp" | "ArithmCmd":
                    expanding = True
                case "CmdSubst" | "ProcSubst":
                    expanding = False
        stack.extend((child, expanding, depth + 1) for child in children(node))
    return None


def children(node: Any) -> Iterator[Any]:
    """The nodes and lists directly inside `node`."""
    values = node.values() if isinstance(node, dict) else node
    return (value for value in values if isinstance(value, dict | list))


def _node_doubt(node: Node, expanding: bool, source: bytes) -> Unreadable | None:
    match node.get("Type"):
        case "ExtGlob" if re.search(r"[$`]|[<>]\(", node["Pattern"].get("Value", "")):
            return GLOB_CODE
        case "SglQuoted" if expanding and re.search(r"[$`]", node.get("Value", "")):
            return QUOTED_CODE
        case "TimeClause" if _first_text(node.get("Stmt")).startswith("-"):
            return TIME_OPTION
    # A redirect has no Type, which tells its `<<` from the shift operator's.
    if "Type" not in node and node.get("Op") in ("<<", "<<-"):
        return _heredoc_doubt(node, source)
    return None


def _first_text(statement: Node | None) -> str:
    words = ((statement or {}).get("Cmd") or {}).get("Args") or [{}]
    return (words[0].get("Parts") or [{}])[0].get("Value", "")


def _heredoc_doubt(node: Node, source: bytes) -> Unreadable | None:
    if "ClosePos" not in node:
        return HEREDOC_END
    span = source[node["Word"]["End"]["Offset"] : node["ClosePos"]["Offset"]]
    rest_of_line, _, body = span.partition(b"\n")
    marker = node["Word"]["Parts"]
    quoted = any(part["Type"] != "Lit" or "\\" in part["Value"] for part in marker)
    if not quoted and b"\\\n" in body:
        return HEREDOC_JOIN
    if re.search(rb"\(\s*$", rest_of_line):
        return HEREDOC_OPEN
    return None
