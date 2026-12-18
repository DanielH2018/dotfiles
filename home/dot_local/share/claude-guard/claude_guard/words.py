"""The words of one command as bash expands them, beside the words the guards read.

Typical usage example:

    words = bash_words('git -C "$d" log -- src/*')
    [w.text for w in words]     # ['git', '-C', '$d', 'log', '--', 'src/*'], as shlex.split
    words[2].single             # True: a quoted expansion is one word
    words[2].dash               # True: that word may start with `-`
    words[5].dash               # False: every match of `src/*` starts with `s`

The guards read a command's words with `shlex.split`, which removes quotes and leaves every
expansion as typed. Bash then expands the same text, and the words it passes can differ:

    $o  ${o}  $1  $(cmd)  `cmd`     unquoted: any number of words, each starting with anything
    "$o"  "${o:-x}"  "$(cmd)"       one word, starting with anything
    "$@"  "${a[@]}"                 any number of words
    {a,b}  {1..3}                   one word per alternative
    *  ?  [                         one word per matching file name
    ~  ~user                        one word, a home directory
    <(cmd)  >(cmd)                  one word, a `/dev/fd` path
    $'…'  $"…"                      one word, decoded or translated
    "\\$"  "\\`"                      one word; bash drops the backslash and shlex keeps it
    backslash-newline               no text at all; alone between two words, no word
    # at the start of a word        no word, for it or for anything after it

`Word` records what bash can make of each word, and every allow path asks it the same two
questions: does this word become exactly one word (`single`), and can a word it becomes
start with `-` (`dash`). A prefix settles the second: every word that `./*`, `src/*`,
`x{a,b}` or `x"$o"` becomes starts with that prefix. An unquoted `x$o` has no such bound,
because the value of `$o` splits into words of its own.

The model assumes bash's default options. `nullglob`, `failglob` and `extglob` are off, so a
glob with no match stays as typed, and `set -f` is not in effect.
"""

import shlex
from dataclasses import dataclass

_NAME_START = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_")
_NAME = _NAME_START | frozenset("0123456789")
_SPECIAL_PARAMS = frozenset("@*#?$!-0123456789")
_GROUPS = {"{": "}", "(": ")", "[": "]"}
_GLOB = frozenset("*?[")
_UNKNOWN = ""


@dataclass(frozen=True, slots=True)
class Word:
    """One word of a command.

    Attributes:
        text: the word as `shlex.split` reads it, which is what a guard reads.
        start: the offset of the word in the command.
        literal: bash passes exactly `text`, as one word.
        single: bash passes exactly one word.
        dash: a word bash passes may start with `-`.
    """

    text: str
    start: int
    literal: bool
    single: bool
    dash: bool


class _Shape:
    """What the scan has learned about the word it is reading."""

    def __init__(self, start: int) -> None:
        self.start = start
        self.seen = False  # bash passes a word at all
        self.literal = True
        self.splits = False  # an unquoted expansion or a quoted `$@`: any number of words
        self.globs = False
        self.lead: str | None = None  # the first character, `_UNKNOWN` when not fixed
        self.braces = 0
        self.listed = False
        self.brace_list = False
        self.brace_led = False

    def fixed(self, char: str) -> None:
        self.seen = True
        if self.lead is None:
            self.lead = char

    def expands(self, *, quoted: bool, many: bool = False) -> None:
        self.literal = False
        self.splits = self.splits or many or not quoted
        self.fixed(_UNKNOWN)

    def word(self, text: str) -> Word:
        lead = _UNKNOWN if self.brace_list and self.brace_led else self.lead
        return Word(
            text,
            self.start,
            literal=self.literal and not self.brace_list,
            single=self.seen and not (self.splits or self.globs or self.brace_list),
            dash=self.splits or lead in (_UNKNOWN, "-"),
        )


def _closing(text: str, i: int, opener: str) -> int | None:
    """The offset of the character that closes the `opener` group whose body starts at `i`."""
    closer = _GROUPS[opener]
    depth = 1
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c in "'\"":
            i = text.find(c, i + 1)
            if i == -1:
                return None
        elif c == opener:
            depth += 1
        elif c == closer:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _backtick_end(text: str, i: int) -> int | None:
    while i < len(text):
        if text[i] == "\\":
            i += 2
        elif text[i] == "`":
            return i
        else:
            i += 1
    return None


def _dollar(text: str, i: int, shape: _Shape, *, quoted: bool) -> int | None:
    """Reads the `$` at `text[i]` into `shape`. Returns the offset after what it introduces,
    or None when that never closes."""
    nxt = text[i + 1 : i + 2]
    if nxt and nxt in _NAME_START:
        end = i + 2
        while end < len(text) and text[end] in _NAME:
            end += 1
        shape.expands(quoted=quoted)
        return end
    if nxt and nxt in _SPECIAL_PARAMS:
        shape.expands(quoted=quoted, many=nxt == "@")
        return i + 2
    if nxt in _GROUPS:
        end = _closing(text, i + 2, nxt)
        if end is None:
            return None
        shape.expands(quoted=quoted, many=nxt == "{" and "@" in text[i + 2 : end])
        return end + 1
    if nxt == "'" and not quoted:
        end = i + 2
        while end < len(text) and text[end] != "'":
            end += 2 if text[end] == "\\" else 1
        if end >= len(text):
            return None
        shape.literal = False
        shape.seen = True
        if end > i + 2:
            shape.fixed(_UNKNOWN if text[i + 2] == "\\" else text[i + 2])
        return end + 1
    if nxt == '"' and not quoted:
        shape.expands(quoted=True)
        return i + 1
    shape.fixed("$")
    return i + 1


def _double_quoted(text: str, i: int, shape: _Shape) -> int | None:
    """Reads the double-quoted string whose body starts at `i` into `shape`. Returns the
    offset after its closing quote, or None when it never closes."""
    shape.seen = True
    while i < len(text):
        c = text[i]
        nxt = text[i + 1 : i + 2]
        if c == '"':
            return i + 1
        if c == "\\" and nxt == "\n":
            shape.literal = False
            i += 2
        elif c == "\\" and nxt and nxt in '$`"\\':
            shape.literal = shape.literal and nxt in '"\\'
            shape.fixed(nxt)
            i += 2
        elif c == "$":
            end = _dollar(text, i, shape, quoted=True)
            if end is None:
                return None
            i = end
        elif c == "`":
            end = _backtick_end(text, i + 1)
            if end is None:
                return None
            shape.expands(quoted=True)
            i = end + 1
        else:
            shape.fixed(c)
            i += 1
    return None


def _bare(c: str, nxt: str, shape: _Shape) -> None:
    """Reads the unquoted character `c`, which starts no quote, expansion or escape."""
    if c in _GLOB:
        shape.literal = False
        shape.globs = True
        shape.fixed(_UNKNOWN)
    elif c == "{":
        shape.braces += 1
        shape.brace_led = shape.brace_led or shape.lead is None
    elif shape.braces and (c == "," or (c == "." and nxt == ".")):
        shape.listed = True
    elif c == "}" and shape.braces:
        shape.brace_list = shape.brace_list or shape.listed
        shape.braces -= 1
    shape.fixed(c)


def _scan(text: str) -> tuple[list[_Shape], int] | None:
    """The shape of each word of `text` and the offset where a comment starts, which is the
    end of `text` when it has none. None when a quote or an expansion never closes."""
    shapes: list[_Shape] = []
    shape: _Shape | None = None
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        nxt = text[i + 1 : i + 2]
        if c in " \t\n":
            shape = None
            i += 1
            continue
        if shape is None:
            if c == "#":
                return shapes, i
            shape = _Shape(i)
            shapes.append(shape)
            if c == "~":
                shape.literal = False
        end: int | None = i + 1
        if c == "\\":
            if not nxt:
                return None
            if nxt == "\n":
                shape.literal = False
            else:
                shape.fixed(nxt)
            end = i + 2
        elif c == "'":
            close = text.find("'", i + 1)
            if close == -1:
                return None
            shape.seen = True
            if close > i + 1:
                shape.fixed(text[i + 1])
            end = close + 1
        elif c == '"':
            end = _double_quoted(text, i + 1, shape)
        elif c == "$":
            end = _dollar(text, i, shape, quoted=False)
        elif c == "`":
            close = _backtick_end(text, i + 1)
            end = None if close is None else close + 1
            shape.expands(quoted=False)
        elif c in "<>" and nxt == "(":
            close = _closing(text, i + 2, "(")
            end = None if close is None else close + 1
            shape.literal = False
            shape.fixed("/")
        else:
            _bare(c, nxt, shape)
        if end is None:
            return None
        i = end
    return shapes, n


def bash_words(text: str) -> list[Word] | None:
    """The words of the one command `text`, each as `shlex.split` reads it and as bash may
    expand it.

    A word bash never passes is still listed, with `literal`, `single` and `dash` all
    False, because a guard that splits with `shlex` reads it: a backslash-newline alone
    between two words, and every word of a comment.

    Returns:
        None when `shlex.split` cannot split `text`, or splits it into other words than
        bash does. An unquoted space inside `$( )` or `${ }` does that, and so does a
        carriage return. None also when a comment holds a newline: bash ends the comment
        there, even after a backslash, and runs the rest as another command.
    """
    try:
        texts = shlex.split(text)
        scanned = _scan(text)
        if scanned is None or "\n" in text[scanned[1] :]:
            return None
        shapes, comment = scanned
        words: list[Word] = []
        for k, shape in enumerate(shapes):
            end = shapes[k + 1].start if k + 1 < len(shapes) else comment
            read = shlex.split(text[shape.start : end])
            if len(read) != 1:
                return None
            words.append(shape.word(read[0]))
        unread = shlex.split(text[comment:])
    except ValueError:
        return None
    words += [Word(t, comment, literal=False, single=False, dash=False) for t in unread]
    return words if [w.text for w in words] == texts else None
