"""Every shell expansion crossed with every guarded tool's refused word.

Each `ROWS` entry names what a guard or handler refuses when it is typed: an option that
runs a program or writes a file, a writing subcommand, or a second operand that names an
output file. `MAY_BECOME` lists the ways to write a word bash can turn into that one, and
`CANNOT_BE_OPTION` the ways to write a word that never starts with `-`. The tests cross the
two lists with every row on both allow paths: the PreToolUse classifier and the
PermissionRequest judge, which runs with no allow rule so the guard alone decides.

To cover a guarded tool, add a `ROWS` entry: `test_every_guarded_verb_has_a_row` fails until
one exists. To cover an expansion, add it to `MAY_BECOME`, and every row is held to it.
"""

from pathlib import Path
from typing import NamedTuple

import pytest
from test_judge import CWD, ROOTS, rules_for

from claude_guard import readonly
from claude_guard.judge import judge
from claude_guard.readonly import classify
from claude_guard.rules import Rules


class Row(NamedTuple):
    """One refused word and where it stands.

    Attributes:
        slot: the command, with `{}` where the word stands.
        word: the text the guard refuses there when it is typed. Two words where the guard
            refuses a count, as uniq refuses a second operand.
        operands_pass: whether a word that cannot start with `-` may stand in the slot. True
            where the guard refuses only options, so an operand in the slot changes nothing.
            None where the question does not arise: the slot is part of a word, or ssh
            hands the word to a host whose own shell reads it.
    """

    slot: str
    word: str
    operands_pass: bool | None = False


ROWS = [
    Row("rg {} pattern .", "--pre=sh", operands_pass=True),
    Row("rg {} pattern .", "--hostname-bin=sh", operands_pass=True),
    Row("rg -n {} pattern", "--pre=sh", operands_pass=True),
    Row("rg pattern . {}", "--pre=sh", operands_pass=True),
    Row("rg -e -- {} pattern", "--pre=sh", operands_pass=True),
    Row("rg --{} pattern", "pre=sh", operands_pass=None),
    Row("git grep {} pattern", "-Osh", operands_pass=True),
    Row("git grep pattern {}", "--open-files-in-pager=sh", operands_pass=True),
    Row("git grep -n{} pattern", "Osh", operands_pass=None),
    Row("git grep --{} pattern", "open-files-in-pager=sh", operands_pass=None),
    Row("git diff {}", "--output=out", operands_pass=True),
    Row("git diff --stat {}", "--output=out", operands_pass=True),
    Row("git show {}", "--output=out", operands_pass=True),
    Row("git log -p {}", "--output=out", operands_pass=True),
    Row("git stash list {}", "--output=out"),
    Row("git reflog {}", "expire"),
    Row("git branch --list {} x", "-D"),
    Row("git tag -l {} v1", "-d"),
    Row("git symbolic-ref {}", "HEAD refs/heads/x"),
    Row("fd {} sh pattern", "-x", operands_pass=True),
    Row("fd {} pattern", "--exec=sh", operands_pass=True),
    Row("find . {} sh {{}} +", "-exec", operands_pass=True),
    Row("find . {}", "-delete", operands_pass=True),
    Row("find . -- {}", "-delete", operands_pass=True),
    Row("find . {} out", "-fprint", operands_pass=True),
    Row("sort {} out f", "-o", operands_pass=True),
    Row("sort {} f", "--output=out", operands_pass=True),
    Row("sort {} f", "--compress-program=sh", operands_pass=True),
    Row("journalctl {}", "--cursor-file=cur", operands_pass=True),
    Row("journalctl {}", "--rotate", operands_pass=True),
    Row("ss {}", "-K", operands_pass=True),
    Row("sensors {}", "-s", operands_pass=True),
    Row("dmesg {}", "-C", operands_pass=True),
    Row("tree {} out", "-o", operands_pass=True),
    Row("tree {}", "--output=out", operands_pass=True),
    Row("tree -L 2 {}", "-R", operands_pass=True),
    Row("sar {} out 1 1", "-o", operands_pass=True),
    Row("file {} -m x", "-C", operands_pass=True),
    Row("file {} -m x", "--compile", operands_pass=True),
    Row("blkid {} out", "-c", operands_pass=True),
    Row("blkid {}", "-g", operands_pass=True),
    Row("lastlog -u x {}", "-C", operands_pass=True),
    Row("lastlog -u x {}", "--set", operands_pass=True),
    Row("apt-cache {} out policy", "-p", operands_pass=True),
    Row("apt-cache {} policy", "--src-cache=out", operands_pass=True),
    Row("apt-cache {} Dir::Cache::pkgcache=out policy", "-o", operands_pass=True),
    Row("base64 {} out f", "-o", operands_pass=True),
    Row("base64 {} f", "--output=out", operands_pass=True),
    Row("sed {} s/a/b/ f", "-i"),
    Row("sed -n {} f", "wout"),
    Row("awk {} prog.awk f", "-f"),
    Row("gawk {} prog.awk f", "-f"),
    Row("mawk {} prog.awk f", "-f"),
    Row("uniq {}", "f out"),
    Row("xxd {}", "in out"),
    Row("dpkg -l {} x", "-i"),
    Row("apt -t {} list", "x install"),
    Row("apt-mark {} x", "hold"),
    Row("pipx {} x", "install"),
    Row("crontab {}", "-r"),
    Row("nvidia-smi {}", "-r"),
    Row("systemctl {} nginx", "stop"),
    Row("ip link {} eth0 down", "set"),
    Row("docker {} web", "rm"),
    Row("docker exec c sort {} out x", "-o"),
    Row("ssh {} uptime", "-oProxyCommand=sh x", operands_pass=None),
    Row("ssh daniel-server {} uptime", "-oProxyCommand=sh", operands_pass=None),
    Row("ssh 10.0.0.9 sort {} out f", "-o", operands_pass=None),
    Row("command {} ls", "-p"),
    *(Row(f"{probe} {{}}", "script") for probe in sorted(readonly._VERSION_PROBES)),
]

# Each holds `{w}` where the form spells the word out. Elsewhere a variable, a positional
# parameter or a file name supplies it.
MAY_BECOME = [
    "$o",
    '"$o"',
    "${o}",
    '"${o}"',
    "${o:-{w}}",
    '"${o:-{w}}"',
    "$1",
    '"$1"',
    "$@",
    '"$@"',
    "$*",
    '"${a[@]}"',
    "$(echo {w})",
    '"$(echo {w})"',
    "`echo {w}`",
    "$'{w}'",
    '$"{w}"',
    "{{w},x}",
    "{x,{w}}",
    "*",
    "?*",
    "''*",
    "x$o",
]

CANNOT_BE_OPTION = ["./*", "src/*", 'x"$o"', '"x$o"', "x{a,b}", "~/x", "x$'y'"]


def _written(form: str, word: str) -> str:
    return form.replace("{w}", word)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    (tmp_path / "server").mkdir()
    return tmp_path


@pytest.fixture
def no_rules(tmp_path: Path) -> Rules:
    return rules_for(tmp_path, {"allow": [], "deny": [], "ask": []})


def _allowed(command: str, home: Path, rules: Rules) -> tuple[bool, bool]:
    """Whether the classifier and the judge each allow `command`."""
    return (
        classify(command, str(home / "server"), str(home)) is not None,
        judge(command, rules, ROOTS, CWD).allow,
    )


def test_every_guarded_verb_has_a_row():
    covered = {row.slot.split()[0] for row in ROWS}
    assert covered == readonly._OPTION_GUARDED


@pytest.mark.parametrize("row", ROWS, ids=lambda row: f"{row.slot} <- {row.word}")
def test_the_word_is_refused_as_typed(row: Row, home, no_rules):
    assert _allowed(row.slot.format(row.word), home, no_rules) == (False, False)


@pytest.mark.parametrize("row", ROWS, ids=lambda row: f"{row.slot} <- {row.word}")
def test_no_expansion_that_may_become_the_word_is_allowed(row: Row, home, no_rules):
    forms = MAY_BECOME + (CANNOT_BE_OPTION if row.operands_pass is False else [])
    for form in forms:
        command = row.slot.format(_written(form, row.word))
        assert _allowed(command, home, no_rules) == (False, False), command


@pytest.mark.parametrize(
    "row", [r for r in ROWS if r.operands_pass], ids=lambda row: f"{row.slot} <- {row.word}"
)
def test_a_word_that_cannot_start_with_a_dash_is_allowed_where_only_options_refuse(
    row: Row, home, no_rules
):
    for form in CANNOT_BE_OPTION:
        command = row.slot.format(form)
        assert _allowed(command, home, no_rules) == (True, True), command


def test_a_backslash_newline_inside_the_word_is_not_allowed(home, no_rules):
    for row in ROWS:
        command = row.slot.format(row.word[0] + "\\\n" + row.word[1:])
        assert _allowed(command, home, no_rules) == (False, False), command
