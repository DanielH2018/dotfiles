"""Every command a script runs, each with the words bash passes it.

A command inside a listed wrapper, such as `timeout` or `bash -c`, is listed too, after the
wrapper itself. A command whose name bash works out at run time is listed with that name unknown.

Typical usage example:

  match listed(script):
      case Unreadable(): ...
      case commands:
          for command in commands: ...
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from claude_guard.core import syntax
from claude_guard.core.syntax import Script, Unreadable
from claude_guard.core.words import (
    HOME,
    UNKNOWN,
    WILDCARD,
    Hole,
    Known,
    Partial,
    Word,
    body,
    made,
    parts,
    start,
    text,
    word,
)
from claude_guard.core.wrappers import Text, Words, opened

# Each text a wrapper parses again costs one shfmt call.
MAX_TEXTS = 100
MAX_NESTING = 8
SILENT = (None, "[", "[[", "test")  # print none of their words. None may be one of them.


@dataclass(frozen=True)
class Redirect:
    """One redirection.

    Attributes:
      op: the operator, such as ">" or "<<".
      target: the file, or the marker of a heredoc.
      body: a heredoc's or herestring's text, or None.
      fd: the number in front of the operator, or "".
    """

    op: str
    target: Word
    body: Word | None
    fd: str = ""

    @property
    def is_file(self) -> bool:
        """Whether the target is a file, not text or another descriptor such as `2>&1`."""
        number = self.op in (">&", "<&") and re.fullmatch(r"\d*-?", start(self.target))
        return not self.op.startswith("<<") and not number


@dataclass(frozen=True)
class Assign:
    """One `NAME=value` in front of a command."""

    name: str
    value: Word


@dataclass(frozen=True)
class Command:
    """One command, or a redirection with no command of its own.

    Attributes:
      words: the program and its arguments. Empty for a bare redirection or assignment.
      assigns: the assignments in front of it.
      redirects: its redirections.
      via: the wrappers it was found inside, outermost first.
      cwd: the folder it runs in, relative to the session's, or None for the session's own.
      stdin_from: the index of the command piped into it, or None.
      in_loop: whether it runs inside a `while` or `until`, which can wait on something.
      wrapper: the index of the command that wraps it, or None.
      inside: the index of the command whose words or input its output fills, or None.
      captured: whether its output goes into a variable or /dev/null, where nobody sees it.
      background: whether an `&` lets the shell go on without it.
    """

    words: tuple[Word, ...]
    assigns: tuple[Assign, ...] = ()
    redirects: tuple[Redirect, ...] = ()
    via: tuple[str, ...] = ()
    cwd: Word | None = None
    stdin_from: int | None = None
    in_loop: bool = False
    wrapper: int | None = None
    inside: int | None = None
    captured: bool = False
    background: bool = False

    @property
    def name(self) -> str | None:
        """The program's name without its folder, "" when there is none, None when unknown."""
        if not self.words:
            return ""
        first = self.words[0]
        return first.text.rpartition("/")[2] if isinstance(first, Known) else None

    @property
    def stdin(self) -> Word | None:
        """The text a heredoc or herestring feeds it, or None."""
        inputs = [r for r in self.redirects if r.op.startswith("<") and r.fd in ("", "0")]
        return inputs[-1].body if inputs else None


def within(folder: Word | None, path: Word) -> Word:
    """`path` as seen from the session's folder, when it is written from `folder`."""
    if folder is None or start(path).startswith("/") or parts(path)[:1] == (HOME,):
        return path
    if start(path) == "" and isinstance(path, Partial) and path.parts[0] != WILDCARD:
        return UNKNOWN
    return made([*parts(folder), "/", *parts(path)])


def listed(script: Script) -> tuple[Command, ...] | Unreadable:
    """Every command `script` runs, or why the text inside one of them cannot be trusted."""
    lister = _Lister()
    try:
        lister.visit(script.root, Command(()))
    except _Refused as refused:
        return refused.why
    return tuple(lister.found)


def _discards_output(redirect: Redirect) -> bool:
    output = redirect.op in ("&>", "&>>") or (
        redirect.op in (">", ">>") and redirect.fd in ("", "1")
    )
    return output and redirect.target == Known("/dev/null")


class _Refused(Exception):
    def __init__(self, why: Unreadable):
        self.why = why


class _Lister:
    """Walks one script. `at` is always a wordless Command that carries where the walk is."""

    def __init__(self) -> None:
        self.found: list[Command] = []
        self.cwd: Word | None = None
        self.holes: Sequence[Hole] = ()
        self.moving: set[str] = set()  # the script's functions that change folder
        self.texts = 0

    def visit(self, node: Any, at: Command) -> int | None:
        """Lists the commands under a node, and returns the index of the last one it ran."""
        if not isinstance(node, dict):
            return self._each(node, at)
        match node.get("Type"):
            case None if "Cmd" in node or "Redirs" in node:
                return self._statement(node, at)
            case "IfClause" | None if "Then" in node:  # an `elif` or `else` has no Type
                others = [node.get("Else")] if "Cond" in node else []
                return self._branches([node["Then"], *others], at, node.get("Cond", ()))
            case "CaseClause":
                return self._branches([*node.get("Items", ()), None], at, node["Word"])
            case "WhileClause":
                return self._branches([node["Do"], None], replace(at, in_loop=True), node["Cond"])
            case "ForClause":
                self.visit(node["Loop"], at)
                return self._branches([node["Do"], None], at, ())
            case "BinaryCmd":
                return self._binary(node, at)
            case "Subshell" | "CmdSubst" | "ProcSubst" | "CoprocClause":
                return self._apart(syntax.children(node), at)
            case "FuncDecl":
                return self._function(node, at)
            case "TestClause":
                words = (Known("[["), *self._tested(node["X"]))
                index = self._list(replace(at, words=words, cwd=self.cwd))
                self._each(syntax.children(node), replace(at, inside=index, captured=True))
                return index
        return self._each(syntax.children(node), at)

    def _tested(self, node: Any) -> list[Word]:
        """The words that a `[[ ]]` looks at."""
        if "Parts" in node:
            return [word(node, self.holes)]
        return [each for side in ("X", "Y") if side in node for each in self._tested(node[side])]

    def _each(self, nodes: Any, at: Command) -> int | None:
        last = None
        for node in nodes:
            index = self.visit(node, at) if isinstance(node, dict | list) else None
            last = last if index is None else index
        return last

    def _apart(self, node: Any, at: Command) -> int | None:
        """Visits what runs in a shell of its own, so its `cd` stays there."""
        kept = self.cwd
        index = self._each(node, at)
        self.cwd = kept
        return index

    def _branches(self, nodes: Sequence[Any], at: Command, first: Any) -> int | None:
        """Visits `first`, then branches of which one or none runs."""
        index = self.visit(first, at)
        before, ends = self.cwd, []
        for node in nodes:
            self.cwd = before
            if node is not None:
                index = self.visit(node, at)
            ends.append(self.cwd)
        self.cwd = ends[0] if all(end == ends[0] for end in ends) else UNKNOWN
        return index

    def _binary(self, node: Any, at: Command) -> int | None:
        if node["Op"] in ("|", "|&"):
            source = self._apart([node["X"]], at)
            return self._apart([node["Y"]], replace(at, stdin_from=source, redirects=()))
        if node["Op"] == "||":
            return self._branches([node["Y"], None], at, node["X"])
        return self._each([node["X"], node["Y"]], at)

    def _function(self, node: Any, at: Command) -> int | None:
        before, self.cwd = self.cwd, UNKNOWN
        first = len(self.found)
        self.visit(node["Body"], at)
        if any(command.name in ("cd", "pushd", "popd") for command in self.found[first:]):
            self.moving.add(node["Name"]["Value"])
        self.cwd = before
        return None

    def _statement(self, node: Any, at: Command) -> int | None:
        before = self.cwd
        command = node.get("Cmd") or {}
        redirects = tuple(map(self._redirect, node.get("Redirs", ())))
        unseen = at.captured or any(map(_discards_output, redirects))
        at = replace(at, captured=unseen, background=at.background or "Background" in node)
        if command.get("Type") in ("CallExpr", "DeclClause", None):
            index = self._simple(command, replace(at, redirects=(*at.redirects, *redirects)))
        else:
            if redirects:
                self._list(replace(at, redirects=redirects, cwd=self.cwd))
            index = self.visit(command, at)
        for redirect in node.get("Redirs", ()):
            self.visit(redirect, replace(at, inside=index))
        if node.get("Background"):
            self.cwd = before
        return index

    def _simple(self, node: Any, at: Command) -> int:
        words = [word(arg, self.holes) for arg in node.get("Args", ())]
        if node.get("Type") == "DeclClause":
            words = [Known(node["Variant"]["Value"]), *map(self._declared, node.get("Args", ()))]
        assigns = tuple(
            Assign(each["Name"]["Value"], self._value(each)) for each in node.get("Assigns", ())
        )
        index = self._list(replace(at, words=tuple(words), assigns=assigns, cwd=self.cwd))
        at = replace(at, redirects=())
        for each in (*node.get("Assigns", ()), *node.get("Args", ())):
            unseen = at.captured or "Name" in each or self.found[index].name in SILENT
            self.visit(each, replace(at, inside=index, captured=unseen))
        self._open(index, here=True)
        return index

    def _list(self, command: Command) -> int:
        self.found.append(command)
        return len(self.found) - 1

    def _open(self, index: int, *, here: bool) -> None:
        """Lists what a command runs in turn. `here` says a `cd` in it moves this shell."""
        command = self.found[index]
        name = command.name
        if name is None:
            return
        if here:
            self._move(command)
        if len(command.via) > MAX_NESTING:
            raise _Refused(syntax.TOO_BIG)
        via = (*command.via, name)
        for run in opened(name, command.words[1:], command.stdin):
            cwd = within(command.cwd, run.cwd) if run.cwd else command.cwd
            match run:
                case Words(words):
                    stdin = command.stdin_from if run.keeps_stdin else None
                    inner = replace(command, words=words, via=via, cwd=cwd, stdin_from=stdin)
                    added = tuple(Assign(name, value) for name, value in run.assigns)
                    inner = replace(inner, assigns=(*inner.assigns, *added))
                    self._open(
                        self._list(replace(inner, wrapper=index)),
                        here=here and name in ("command", "builtin"),
                    )
                case Text(words, same_shell=same_shell):
                    own = words == (command.stdin,)
                    fed = tuple(each for each in command.redirects if each.body and not own)
                    at = replace(command, words=(), assigns=(), redirects=fed, via=via, cwd=None)
                    at = replace(at, wrapper=index)
                    self._read(words, at, cwd, here=here and same_shell)

    def _read(self, words: Sequence[Word], at: Command, cwd: Word | None, *, here: bool) -> None:
        """Lists the commands in text that a wrapper hands to a shell."""
        self.texts += 1
        if self.texts > MAX_TEXTS:
            raise _Refused(syntax.TOO_BIG)
        holes: list[Hole] = []
        script = syntax.read(text(words, holes))
        if isinstance(script, Unreadable):
            if holes:
                self._list(replace(at, words=(UNKNOWN,), cwd=cwd))
                return
            raise _Refused(script)
        kept, self.holes, self.cwd = (self.holes, self.cwd), holes, cwd
        self.visit(script.root, at)
        self.holes, before = kept
        if not here:
            self.cwd = before

    def _move(self, command: Command) -> None:
        """Follows a `cd` to the folder the commands after it run in."""
        if command.name in ("popd", *self.moving):
            self.cwd = UNKNOWN
        if command.name not in ("cd", "pushd"):
            return
        flags = ("-L", "-P", "-e", "-@", "--")
        targets = [each for each in command.words[1:] if each not in map(Known, flags)]
        if not targets:
            self.cwd = made([HOME])
        elif targets[0] == Known("-"):
            self.cwd = UNKNOWN
        else:
            self.cwd = within(command.cwd, made(parts(targets[0])))

    def _redirect(self, node: Any) -> Redirect:
        target = word(node["Word"], self.holes)
        if node["Op"] == "<<<":
            return Redirect("<<<", target, target)
        fed = None
        if "Hdoc" in node:
            marker = node["Word"]["Parts"]
            quoted = any(part["Type"] != "Lit" or "\\" in part["Value"] for part in marker)
            fed = body(node["Hdoc"], quoted=quoted, holes=self.holes)
        return Redirect(node["Op"], target, fed, node.get("N", {}).get("Value", ""))

    def _declared(self, node: Any) -> Word:
        """An argument of `export`, `local` or `declare`, as it was written."""
        if "Name" not in node:
            return self._value(node)
        name = node["Name"]["Value"]
        return Known(name) if node.get("Naked") else made([name, "=", *parts(self._value(node))])

    def _value(self, node: Any) -> Word:
        if "Array" in node or "Index" in node or node.get("Append"):
            return UNKNOWN
        return word(node.get("Value") or {}, self.holes)
