"""A command read the way its program reads it, and the pattern a rule matches it with.

Typical usage example:

  invoke(command)   # git -C x push -uf origin -> program git, operands push and origin,
                    # options C, set-upstream and force
"""

from dataclasses import dataclass, replace

from claude_guard.core.commands import Command
from claude_guard.core.facts import Facts
from claude_guard.core.options import Reading
from claude_guard.core.specs import LENIENT, PREFIXES, PROGRAMS
from claude_guard.core.words import Known, Word


@dataclass(frozen=True)
class Invocation:
    """One command whose program is known.

    Attributes:
      program: the program's name, without its folder.
      reading: its options, and its operands with the subcommand first.
      depth: how many of the operands name the subcommand.
    """

    program: str
    reading: Reading
    depth: int = 0

    @property
    def subcommand(self) -> str:
        """The program and its subcommand, such as "git push"."""
        words = (word.text for word in self.reading.operands[: self.depth] if type(word) is Known)
        return " ".join((self.program, *words))

    @property
    def arguments(self) -> tuple[Word, ...]:
        """The operands after the subcommand."""
        return self.reading.operands[self.depth :]


def invoke(command: Command) -> Invocation | None:
    """How the program reads the command's words, or None when its name is unknown."""
    if not command.name:
        return None
    path, rest, reading = command.name, command.words[1:], Reading((), (), True)
    subcommand: list[Word] = []
    while True:
        table = PROGRAMS.get(path, LENIENT)
        step = replace(table, permutes=False).read(rest)
        first = step.operands[0] if step.operands else None
        deeper = f"{path} {first.text}" if isinstance(first, Known) else ""
        if deeper not in PREFIXES or first is None:
            step = table.read(rest)
            operands = (*subcommand, *step.operands)
        reading = Reading(
            (*reading.options, *step.options), step.operands, reading.complete and step.complete
        )
        if deeper not in PREFIXES or first is None:
            return Invocation(command.name, replace(reading, operands=operands), len(subcommand))
        subcommand.append(first)
        path, rest = deeper, step.operands[1:]


@dataclass(frozen=True)
class Scene:
    """Everything a rule may ask about one shell call.

    Attributes:
      commands: every command the call runs.
      invocations: how each command's program reads it, or None when its name is unknown.
      facts: what the host says.
      text: the call as it was typed. Only the key-file rule reads it.
    """

    commands: tuple[Command, ...]
    invocations: tuple[Invocation | None, ...]
    facts: Facts
    text: str = ""

    def names(self, index: int | None) -> set[str]:
        """The program at `index` and every program it wraps."""
        if index is None:
            return set()
        family = {index}
        for other, command in enumerate(self.commands[index + 1 :], index + 1):
            if command.wrapper in family:
                family.add(other)
        return {self.commands[member].name or "" for member in family}

    def readers(self, index: int) -> list[int]:
        """The indexes of the commands that the output of the one at `index` is piped into,
        without the wrappers around them."""
        source: int | None = index
        while source is not None:
            fed = [
                other
                for other, command in enumerate(self.commands)
                if command.stdin_from == source
                and all(each.wrapper != other for each in self.commands)
                # A substitution shares its command's input, but its output is only a word.
                and (command.inside is None or self.commands[command.inside].stdin_from != source)
            ]
            if fed:
                return fed
            source = self.commands[source].wrapper
        return []


@dataclass(frozen=True)
class Runs:
    """Matches a command by its program and words. Every string holds names split by spaces.

    Attributes:
      programs: the programs, any of them. `*` is every program.
      words: the operands it starts with. `a|b` in one place matches either.
      has: options of which one was given.
      lacks: options of which none was given. An unreadable word may be one, so it counts.
      bare: whether nothing may follow `words`.
      via: wrappers, one of which the command was found inside.
      fed_by: programs, one of which is piped into it. `*` is any.
      inside: programs, one of which takes its output as words or input.
      shown: whether its output reaches the session, not a variable.
      foreground: whether the call holds the session until it ends.
      sets: variables, one of which is set in front of it.
      installed: a program this host must have, or the rule does not apply. The rule never
        applies to a command that runs on another host or in a container.
    """

    programs: str
    words: str = ""
    has: str = ""
    lacks: str = ""
    bare: bool = False
    via: str = ""
    fed_by: str = ""
    inside: str = ""
    shown: bool = False
    foreground: bool = False
    sets: str = ""
    installed: str = ""

    def matches(self, index: int, scene: Scene) -> bool:
        """Whether the command at `index` is certainly one of these."""
        invocation, command = scene.invocations[index], scene.commands[index]
        if invocation is None or not _any(self.programs, {invocation.program}):
            return False
        reading, words = invocation.reading, self.words.split()
        operands = reading.operands
        here = not {"ssh", "docker", "kubectl"} & {*command.via}
        return (
            len(operands) >= len(words)
            and all(
                isinstance(operand, Known) and operand.text in word.split("|")
                for operand, word in zip(operands, words, strict=False)
            )
            and (not self.has or reading.has(*self.has.split()))
            and not (self.lacks and (reading.has(*self.lacks.split()) or not reading.complete))
            and not (self.bare and (len(operands) > len(words) or not reading.complete))
            and (not self.via or bool({*self.via.split()} & {*command.via}))
            and (not self.fed_by or _any(self.fed_by, scene.names(command.stdin_from)))
            and (not self.inside or _any(self.inside, scene.names(command.inside)))
            and not (self.shown and command.captured)
            and not (self.foreground and (scene.facts.background or command.background))
            and (not self.sets or _any(self.sets, {each.name for each in command.assigns}))
            and (not self.installed or (here and scene.facts.has(self.installed)))
        )


def _any(wanted: str, names: set[str]) -> bool:
    return bool(names) if wanted == "*" else bool({*wanted.split()} & names)
