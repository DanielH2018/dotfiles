"""What the core makes of a command and what it answers, as lines for a person to read."""

import shlex

from claude_guard.core import syntax
from claude_guard.core.commands import Command, listed
from claude_guard.core.facts import here
from claude_guard.core.policy import judge
from claude_guard.core.rules import RULES
from claude_guard.core.syntax import Unreadable
from claude_guard.core.words import Hole, Known, Word


def explain(text: str) -> tuple[list[str], bool]:
    """One line per command in `text` and per refusal, and whether the guard stays silent."""
    script = syntax.read(text)
    commands = script if isinstance(script, Unreadable) else listed(script)
    if isinstance(commands, Unreadable):
        return [f"unreadable: {commands.shape}. {commands.instead}"], False
    refusals = judge(text, here(), RULES)
    lines = [f"[{index}] {_line(command)}" for index, command in enumerate(commands)]
    answers = [f"refused by {refusal.rule}: {refusal.message}" for refusal in refusals]
    return [*lines, *(answers or ["silent"])], not refusals


def _line(command: Command) -> str:
    words = [*map(_shown, command.words)]
    words += [f"{redirect.op}{_shown(redirect.target)}" for redirect in command.redirects]
    notes = [
        f"via {' '.join(command.via)}" if command.via else "",
        f"in {_shown(command.cwd)}" if command.cwd else "",
        f"fed by [{command.stdin_from}]" if command.stdin_from is not None else "",
        "in a loop" if command.in_loop else "",
    ]
    return "  ".join([" ".join(words), *(f"({note})" for note in notes if note)])


def _shown(word: Word) -> str:
    if isinstance(word, Known):
        return shlex.quote(word.text)
    parts = (f"<{part.name or '?'}>" if isinstance(part, Hole) else part for part in word.parts)
    return "".join(parts) + ("..." if word.count == "any" else "")
