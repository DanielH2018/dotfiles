"""One reader of command-line options, driven by a table per program.

Typical usage example:

  PUSH = table("f force", "o push-option=", "force-with-lease[=]", abbreviates=True)
  PUSH.read(words)   # -uf origin feat -> options u and force, operands origin and feat
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType

from claude_guard.core.words import HOME, Hole, Known, Word, made, parts


class Takes(Enum):
    """What value an option takes."""

    NOTHING = ""
    VALUE = "="  # the rest of its word, or the next word
    ATTACHED = "[=]"  # the rest of its word only


@dataclass(frozen=True)
class Reading:
    """A command's words, split by its program's table.

    Attributes:
      options: each option's full name and value, in order.
      operands: the words that are neither options nor their values.
      complete: False when some word may be an option that is not in `options`: one the table
        lacks, or one whose start is only known at run time.
    """

    options: tuple[tuple[str, Word | None], ...]
    operands: tuple[Word, ...]
    complete: bool

    def has(self, *names: str) -> bool:
        """Whether any of these options was given."""
        return any(name in names for name, _ in self.options)

    def values(self, *names: str) -> tuple[Word, ...]:
        """The values given to these options, in order."""
        return tuple(value for name, value in self.options if name in names and value)


@dataclass(frozen=True)
class Table:
    """The options of one program or subcommand. Build one with `table`."""

    names: Mapping[str, tuple[str, Takes]]
    permutes: bool
    abbreviates: bool

    def read(self, words: Sequence[Word]) -> Reading:
        """The words after the program's name, split into options and operands."""
        options: list[tuple[str, Word | None]] = []
        operands: list[Word] = []
        complete = True
        rest = list(words)
        while rest:
            word = rest.pop(0)
            if word == Known("--"):
                operands += rest
                break
            first, *after = parts(word)
            if isinstance(first, Hole) or not first.startswith("-") or word == Known("-"):
                # `$DIR/a` is a path, `$A:b` a pair. Only a bare `$X` may turn out to be an option.
                plain = first == HOME or re.search("[/:]", str(after[:1]))
                complete &= not isinstance(first, Hole) or bool(plain)
                operands.append(word)
                if not self.permutes:
                    operands += rest
                    break
                continue
            read_one = self._long if first.startswith("--") else self._short
            found, understood = read_one(word, rest)
            options += found
            complete &= understood
        return Reading(tuple(options), tuple(operands), complete)

    def _long(self, word: Word, rest: list[Word]) -> tuple[list[tuple[str, Word | None]], bool]:
        head, *tail = parts(word)
        name, equals, value = str(head)[2:].partition("=")
        if tail and not equals:
            return [], False
        full = self._full(name)
        if full is None:
            return [(name, made([value, *tail]) if equals else None)], False
        canonical, takes = full
        if equals:
            return [(canonical, made([value, *tail]))], True
        if takes is Takes.VALUE:
            return [(canonical, rest.pop(0) if rest else None)], True
        return [(canonical, None)], True

    def _full(self, name: str) -> tuple[str, Takes] | None:
        if name in self.names:
            return self.names[name]
        if not self.abbreviates or not name:
            return None
        near = {self.names[full] for full in self.names if len(full) > 1 and full.startswith(name)}
        return near.pop() if len(near) == 1 else None

    def _short(self, word: Word, rest: list[Word]) -> tuple[list[tuple[str, Word | None]], bool]:
        head, *tail = parts(word)
        letters = str(head)[1:]
        found: list[tuple[str, Word | None]] = []
        for index, letter in enumerate(letters):
            canonical, takes = self.names.get(letter, (letter, None))
            attached = made([letters[index + 1 :], *tail])
            if takes is None:
                return [*found, (letter, None)], False
            if takes is Takes.NOTHING:
                found.append((canonical, None))
            elif attached != Known(""):
                return [*found, (canonical, attached)], True
            else:
                next_word = rest.pop(0) if takes is Takes.VALUE and rest else None
                return [*found, (canonical, next_word)], True
        return found, not tail


def table(*lines: str, permutes: bool = True, abbreviates: bool = False) -> Table:
    """A table of a program's options, with `=` or `[=]` after those that take a value.

    Args:
      lines: one of three forms. "-abc" is three short options, "--one,two=" is two long ones
        that share an ending, and "o push-option=" is one option's names, of which a Reading
        reports the last.
      permutes: whether options may follow operands.
      abbreviates: whether an unambiguous start of a long name stands for it.
    """
    names: dict[str, tuple[str, Takes]] = {}
    for line in lines:
        takes = next(each for each in reversed(Takes) if line.endswith(each.value))
        spelled = line.removesuffix(takes.value)
        if spelled.startswith("--"):
            names |= {name: (name, takes) for name in re.split(r"[,\s]+", spelled[2:])}
        elif spelled.startswith("-"):
            names |= {letter: (letter, takes) for letter in spelled[1:]}
        else:
            *short, last = spelled.split()
            names |= dict.fromkeys([*short, last], (last, takes))
    return Table(MappingProxyType(names), permutes, abbreviates)
