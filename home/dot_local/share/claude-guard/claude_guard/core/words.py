"""What bash passes for one word: its exact text, or the parts of it that are fixed.

Typical usage example:

  word(node)   # 'a b'        -> Known("a b")
  word(node)   # "$HOME/a b"  -> Partial((Hole("HOME"), "/a b"), "one")
"""

import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any, Literal

type Count = Literal["one", "any"]


@dataclass(frozen=True)
class Hole:
    """A stretch of a word that bash fills in at run time.

    Attributes:
      name: the variable that fills it, "HOME" for a leading `~`, "*" for a wildcard, or None
        for anything else.
    """

    name: str | None = None


@dataclass(frozen=True)
class Known:
    """A word bash passes as exactly this text."""

    text: str


@dataclass(frozen=True)
class Partial:
    """A word whose text is not all fixed.

    Attributes:
      parts: the fixed text and the holes, in order.
      count: "one" word, or "any" number of them, none included.
    """

    parts: tuple[str | Hole, ...]
    count: Count


type Word = Known | Partial

UNKNOWN = Partial((Hole(),), "one")
ANY = Partial((Hole(),), "any")
HOME = Hole("HOME")
WILDCARD = Hole("*")

# `text` puts a stand-in where a hole was, so that text parsed again keeps it as one. The code
# points are Unicode's private use area, which has no meaning to bash.
_STAND_IN = 0xE000
_STAND_INS = re.compile("([\ue000-\uefff])")


def made(parts: Iterable[str | Hole], count: Count = "one") -> Word:
    """The word those parts make, with neighbouring text joined."""
    joined: list[str | Hole] = []
    for part in parts:
        match part, joined[-1:]:
            case str(), [str() as before]:
                joined[-1] = before + part
            case _ if part != "":
                joined.append(part)
    if count == "one" and all(isinstance(part, str) for part in joined):
        return Known("".join(part for part in joined if isinstance(part, str)))
    return Partial(tuple(joined), count)


def parts(word: Word) -> tuple[str | Hole, ...]:
    """The word's text and holes, in order."""
    return (word.text,) if isinstance(word, Known) else word.parts


def start(word: Word) -> str:
    """The fixed text the word begins with: all of a Known word, "" before a leading hole."""
    match parts(word):
        case (str() as first, *_):
            return first
    return ""


def text(words: Sequence[Word], holes: list[Hole]) -> str:
    """The words joined by spaces, as `eval` and `ssh` join them, to be parsed again.

    Each hole becomes a stand-in and joins `holes`, which `word` takes to put it back."""
    out = []
    for each in words:
        for part in parts(each):
            if isinstance(part, Hole):
                holes.append(part)
                part = chr(_STAND_IN + (len(holes) - 1) % 0x1000)
            out.append(part)
        out.append(" ")
    return "".join(out[:-1])


def word(node: Any, holes: Sequence[Hole] = ()) -> Word:
    """The word that a shfmt Word node stands for."""
    nodes = node.get("Parts") or ()
    braces = _has_braces(nodes)
    found: list[str | Hole] = []
    split = False
    for index, part in enumerate(nodes):
        match part["Type"]:
            case "Lit":
                after = "".join(_unescaped(later) for later in nodes[index + 1 :])
                value = part["Value"]
                value, brace, rest = value.partition("{") if braces else (value, "", "")
                for piece in _bare(value, brace + rest + after, first=index == 0):
                    filled = _filled(piece, holes)
                    split |= piece == WILDCARD
                    split |= isinstance(piece, str) and _splits(filled)
                    found += filled
                if brace:  # every word the braces make starts with what is before them
                    return made([*found, Hole()], "any")
            case "SglQuoted":
                value = part.get("Value", "")
                found += [Hole()] if part.get("Dollar") else _filled(value, holes)
            case "DblQuoted":
                for inner in part.get("Parts") or ():
                    found += _quoted(inner, holes)
                    split |= _is_list(inner)
            case _:
                found.append(_hole(part))
                split |= _splits(found[-1:])
    return made(found, "any" if split else "one")


def body(node: Any, *, quoted: bool, holes: Sequence[Hole] = ()) -> Word:
    """The text a heredoc feeds its command. `quoted` says its marker was quoted."""
    found: list[str | Hole] = []
    for part in node.get("Parts") or ():
        found += _filled(part["Value"], holes) if quoted else _quoted(part, holes)
    return made(found)


def _splits(pieces: Iterable[str | Hole]) -> bool:
    """Whether an unquoted expansion among them may make several words. `$HOME` never does."""
    return any(isinstance(piece, Hole) and piece != HOME for piece in pieces)


def _quoted(node: Any, holes: Sequence[Hole]) -> list[str | Hole]:
    """What a node inside double quotes, or inside an unquoted heredoc, passes."""
    if node["Type"] != "Lit":
        return [_hole(node)]
    return _filled(re.sub(r'\\([$`"\\])', r"\1", node["Value"]), holes)


def _bare(value: str, after: str, *, first: bool) -> Iterator[str | Hole]:
    """An unquoted literal, with its escapes resolved and its `~` and wildcards as holes."""
    index = 0
    while index < len(value):
        char, rest = value[index], value[index + 1 :]
        if char == "\\":
            index += 1
            yield rest[:1]
        elif char in "*?" or (char == "[" and "]" in rest + after):
            yield WILDCARD
        elif char == "~" and first and index == 0:
            yield HOME if rest[:1] == "/" or not rest + after else Hole()
        elif char == "~" and value[index - 1 : index] in ("=", ":"):
            yield Hole()
        else:
            yield char
        index += 1


def _filled(piece: str | Hole, holes: Sequence[Hole]) -> list[str | Hole]:
    """The piece with each stand-in turned back into the hole it stands for."""
    if isinstance(piece, Hole) or not holes:
        return [piece]
    filled: list[str | Hole] = []
    for part in _STAND_INS.split(piece):
        number = ord(part) - _STAND_IN if _STAND_INS.fullmatch(part) else len(holes)
        filled.append(holes[number] if number < len(holes) else part)
    return filled


def _hole(node: Any) -> Hole:
    """The hole an expansion leaves, named when it is a plain `$name` or `${name}`."""
    plain = {"Type", "Pos", "End", "Dollar", "Rbrace", "Short", "Param"}
    if node["Type"] != "ParamExp" or node.keys() - plain or node["Param"]["Value"] == "*":
        return Hole()
    return Hole(node["Param"]["Value"])


def _is_list(node: Any) -> bool:
    """Whether a double-quoted expansion can still make several words, as `"$@"` does."""
    if node["Type"] != "ParamExp":
        return False
    index = (node.get("Index") or {}).get("Parts") or [{}]
    return "@" in (node["Param"]["Value"], index[0].get("Value")) or "Names" in node


def _has_braces(nodes: Sequence[Any]) -> bool:
    """Whether brace expansion may turn the word into several."""
    raw = "".join(map(_unescaped, nodes))
    return "{" in raw and re.search(r"\{.*(?:,|\.\.).*\}", raw, re.S) is not None


def _unescaped(node: Any) -> str:
    """An unquoted literal without its escaped characters, or a filler for anything else."""
    return re.sub(r"\\.", "", node["Value"], flags=re.S) if node["Type"] == "Lit" else "_"
