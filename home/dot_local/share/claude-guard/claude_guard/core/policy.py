"""The rules' answer for one shell call: refuse it and say what to do instead, or stay silent."""

from collections.abc import Sequence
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
    """One thing the guard refuses. Every example is a test.

    Attributes:
      id: its name in the decision log.
      when: what it matches. Any one is enough.
      reason: what the command would do, as a sentence.
      instead: what to run, or whom to ask, as a sentence.
      refuses: commands it must match.
      allows: near misses it must not match.
      evidence: the recorded command or issue that shows the problem.
      mode: "enforce", "log" to record a match and stay silent, or "off".
    """

    id: str
    when: tuple[Runs | Effect, ...]
    reason: str
    instead: str
    refuses: tuple[str, ...]
    allows: tuple[str, ...]
    evidence: str
    mode: Literal["enforce", "log", "off"] = "enforce"


@dataclass(frozen=True)
class Refuse:
    """A refusal, with the message the session reads."""

    rule: str
    message: str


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
    return tuple(
        Refuse(rule.id, f"Blocked: {rule.reason} {rule.instead}")
        for rule in rules
        if rule.mode == "enforce" and any(_matches(when, scene, done) for when in rule.when)
    )


def judge_file(path: str, facts: Facts, rules: Sequence[Rule]) -> tuple[Refuse, ...]:
    """Every refusal the rules make of a file tool writing `path`."""
    target = resolved(Known(path), None, facts)
    written = {WritesPath(group) for group in groups(target, facts, writes=True)}
    return tuple(
        Refuse(rule.id, f"Blocked: {rule.reason} {rule.instead}")
        for rule in rules
        if rule.mode == "enforce" and written & {*rule.when}
    )


def _matches(when: Runs | Effect, scene: Scene, done: Sequence[frozenset[Effect]]) -> bool:
    if isinstance(when, Runs):
        return any(when.matches(index, scene) for index in range(len(scene.commands)))
    if isinstance(when, NamesKeyFile):
        return names_key_file(scene)
    return any(when in each for each in done)
