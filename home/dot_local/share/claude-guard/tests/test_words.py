"""The word model against bash itself.

`test_bash_keeps_every_promise_the_model_makes` runs each generated word through the real
shell, in a directory and with variables chosen to turn an expansion into an option, and
checks the three promises a `Word` makes. It needs `bash` on PATH.
"""

import itertools
import shutil
import subprocess
import sys

import pytest

from claude_guard.words import bash_words


def flags(text: str) -> list[str]:
    """One string per word: `L` literal, `1` single, `-` may start with a dash."""
    words = bash_words(text)
    assert words is not None, text
    return [
        ("L" if w.literal else "") + ("1" if w.single else "") + ("-" if w.dash else "")
        for w in words
    ]


@pytest.mark.parametrize(
    ("word", "expected"),
    [
        ("plain", "L1"),
        ("-x", "L1-"),
        ("'$o'", "L1"),
        ('"a b"', "L1"),
        ("\\$o", "L1"),
        ("end$", "L1"),
        ('"a$|b$"', "L1"),
        ("{}", "L1"),
        ("HEAD@{1}", "L1"),
        ('"{a,b}"', "L1"),
        ("'*'", "L1"),
        ("a#b", "L1"),
        # an expansion with nothing fixed before it
        ("$o", "-"),
        ("${o}", "-"),
        ("$1", "-"),
        ("$(pwd)", "-"),
        ("`pwd`", "-"),
        ("$((0-5))", "-"),
        ("$[0-5]", "-"),
        ('"$o"', "1-"),
        ('"${o:--x}"', "1-"),
        ('"$(pwd)"', "1-"),
        ('"$@"', "-"),
        ('"${a[@]}"', "-"),
        ('"$*"', "1-"),
        ("$'-x'", "1-"),
        ("$'\\x2dx'", "1-"),
        ('$"x"', "1-"),
        ("{-x,y}", "-"),
        ("{1..3}", "-"),
        ("*", "-"),
        ("?", "-"),
        ("[a-z]*", "-"),
        ("''*", "-"),
        ('-"$o"', "1-"),
        # a fixed first character other than `-`
        ('x"$o"', "1"),
        ('"x$o"', "1"),
        ("x$o", "-"),
        ('x"$@"', "-"),
        ("./*", ""),
        ("src/*.py", ""),
        ("x{a,b}", ""),
        ("x{1..3}", ""),
        ("~", "1"),
        ("~/src", "1"),
        ("<(true)", "1"),
        ("$'x'", "1"),
        ('"a\\$"', "1"),
        ('"a\\`"', "1"),
        ("pre\\\nfix", "1"),
        ("-\\\n-pre=sh", "1-"),
    ],
)
def test_one_word_is_read_as_bash_expands_it(word: str, expected: str):
    assert flags(word) == [expected]


def test_a_backslash_newline_between_words_and_a_comment_pass_no_word():
    assert flags("git log \\\n -5") == ["L1", "L1", "", "L1-"]
    assert flags("git status # --short $o") == ["L1", "L1", "", "", ""]


def test_a_word_shlex_reads_differently_from_bash_is_unreadable():
    for text in ["echo $(echo a b)", "echo ${o:-a b}", "a\rb", "echo 'x", 'echo "$(echo "a b")"']:
        assert bash_words(text) is None, text
    # bash ends the comment at the newline and runs `rm x`
    assert bash_words("ls # c \\\nrm x") is None


PIECES = ["x", "-", "./", "''", '""', "\\*", "'$o'", "a#b", "{}", "{x}", "\\$o"]
PIECES += ["$o", '"$o"', "${o}", '"${o:-d}"', "$e", '"$e"', "$1", '"$1"', "$@", '"$@"', "$*"]
PIECES += ['"$*"', '"${a[@]}"', "${a[@]}", "$(pwd)", '"$(pwd)"', "`pwd`", "$((0-5))", "$[0-5]"]
PIECES += ['"$((0-5))"', "$#", "$?", "*", "?", "[a-z-]*", "*b", "{a,-b}", "{-b,a}", "{1..2}"]
PIECES += ["~", "~/", "~+", "$'-n'", "$'\\x2dn'", "$'a'", '$"x"', "<(true)", '"\\$o"', '"\\`"']
PIECES += ["#x", "\\\n", '"a\\\nb"']

SETUP = r"""
cd "$1" || exit 1
export HOME="$1/home"
o='-x y'; e=''; a=(-m 'n o')
set -- -p 'q r'
p() { printf '%s\0' "$@"; printf '\1'; }
"""


@pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("bash"), reason="needs a POSIX bash"
)
def test_bash_keeps_every_promise_the_model_makes(tmp_path):
    for name in ["-rf", "--pre=sh", "-", "a", "ab", "-b", "a b"]:
        (tmp_path / name).write_text("")
    (tmp_path / "home").mkdir()
    texts = list(PIECES) + ["".join(pair) for pair in itertools.product(PIECES, repeat=2)]
    cases = [(t, bash_words(t)) for t in texts]
    cases = [(t, words[0]) for t, words in cases if words is not None and len(words) == 1]
    assert len(cases) > 2000
    script = SETUP + "".join(f"p {text} ;\n" for text, _ in cases)
    out = subprocess.run(
        ["bash", "-c", script, "bash", str(tmp_path)], capture_output=True, check=True
    ).stdout.decode()
    passed = [chunk.split("\0")[:-1] for chunk in out.split("\1")[:-1]]
    assert len(passed) == len(cases)
    for (text, word), got in zip(cases, passed, strict=True):
        if word.literal:
            assert got == [word.text], text
        if word.single:
            assert len(got) == 1, text
        if not word.dash:
            assert not any(g.startswith("-") for g in got), text
