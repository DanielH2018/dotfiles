"""The rules' answer for one call: refuse it, ask the user about it, or stay silent."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from claude_guard.core import syntax
from claude_guard.core.commands import listed
from claude_guard.core.effects import Effect, NamesKeyFile, WritesPath, effects, names_key_file
from claude_guard.core.facts import Facts
from claude_guard.core.invocation import Runs, Scene, invoke
from claude_guard.core.paths import groups, resolved
from claude_guard.core.syntax import Unreadable
from claude_guard.core.words import Known


@dataclass(frozen=True)
class Rule:
    """One thing the guard refuses or asks about. Every example is a test.

    Attributes:
      id: its name in the decision log.
      when: what it matches. Any one is enough.
      reason: what the command would do, as a sentence.
      instead: what to run, or whom to ask, as a sentence.
      refuses: commands it must match, whichever way the mode answers them.
      allows: near misses it must not match.
      evidence: the recorded command or issue that shows the problem.
      mode: "enforce", "ask" to let the user decide, or "log" or "off" to stay silent.
    """

    id: str
    when: tuple[Runs | Effect, ...]
    reason: str
    instead: str
    refuses: tuple[str, ...]
    allows: tuple[str, ...]
    evidence: str
    mode: Literal["enforce", "ask", "log", "off"] = "enforce"


@dataclass(frozen=True)
class Refuse:
    """A refusal, or a question for the user when `ask` is set, with the message to show."""

    rule: str
    message: str
    ask: bool = False


UNREADABLE = "unreadable"


def judge(text: str, facts: Facts, rules: Sequence[Rule]) -> tuple[Refuse, ...]:
    """Every refusal the rules make of `text`, in the rules' order. Empty means silence."""
    script = syntax.read(text)
    commands = script if isinstance(script, Unreadable) else listed(script)
    if isinstance(commands, Unreadable):
        message = f"claude-guard can't read this command: it holds {commands.shape}."
        return (Refuse(UNREADABLE, f"{message} {commands.instead}"),)
    scene = Scene(commands, tuple(map(invoke, commands)), facts, text)
    done = [frozenset(effects(index, scene)) for index in range(len(commands))]
    return _answers(
        rule for rule in rules if any(_matches(when, scene, done) for when in rule.when)
    )


def judge_file(path: str, facts: Facts, rules: Sequence[Rule]) -> tuple[Refuse, ...]:
    """Every refusal the rules make of a file tool writing `path`."""
    target = resolved(Known(path), None, facts)
    written = {WritesPath(group) for group in groups(target, facts, writes=True)}
    return _answers(rule for rule in rules if written & {*rule.when})


def _answers(matched: Iterable[Rule]) -> tuple[Refuse, ...]:
    lead = {"enforce": "Blocked", "ask": "Needs your approval"}
    return tuple(
        Refuse(rule.id, f"{lead[rule.mode]}: {rule.reason} {rule.instead}", rule.mode == "ask")
        for rule in matched
        if rule.mode in lead
    )


def _matches(when: Runs | Effect, scene: Scene, done: Sequence[frozenset[Effect]]) -> bool:
    if isinstance(when, Runs):
        return any(when.matches(index, scene) for index in range(len(scene.commands)))
    if isinstance(when, NamesKeyFile):
        return names_key_file(scene)
    return any(when in each for each in done)
