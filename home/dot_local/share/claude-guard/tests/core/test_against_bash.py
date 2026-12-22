"""What the core lists, against what bash really runs. CLAUDE_GUARD_TEST_BASH picks the bash."""

import pytest
import shell
from hypothesis import event, example, given

from claude_guard.core import syntax
from claude_guard.core.commands import Command, listed
from claude_guard.core.syntax import Script, Unreadable, read
from claude_guard.core.words import Known


def core(text: str) -> tuple[Command, ...] | Unreadable:
    script = read(text)
    return listed(script) if isinstance(script, Script) else script


@given(shell.scripts)
@example("env A=1 rec a")
@example("timeout -k 1 5 rec a")
def test_everything_bash_ran_is_listed(text):
    commands = core(text)
    event("unreadable" if isinstance(commands, Unreadable) else "read")
    if isinstance(commands, Unreadable):
        return
    maybe = [command for command in commands if command.name in (None, "rec")]
    for argv in shell.ran(text)[0]:
        assert any(shell.covers(command.words[1:], argv) for command in maybe), argv


@given(shell.scripts)
def test_nothing_is_listed_that_bash_did_not_run(text):
    if any(skips in text for skips in ("||", "NEVER", "until", "! ", "exec ")):
        return  # bash may stop before it reaches every command
    commands = core(text)
    runs, status = shell.ran(text)
    if isinstance(commands, Unreadable) or status not in (0, 1):
        return
    for command in commands:
        if command.name == "rec":
            assert any(shell.covers(command.words[1:], argv) for argv in runs), command.words


# Texts where shfmt's tree leaves out the `rec H` that bash runs. Each has to be refused.
REFUSED = {
    "extglob": "echo @(a|$(rec H))",
    "quote in ${}": "echo \"${x:-'$(rec H)'}\"",
    "quote in $(( ))": "echo $(( '$(rec H; echo 1)' ))",
    "carriage return": "echo a\r#b; rec H",
    "time --": "time -- rec H",
    "marker ends in $": "cat <<E$\nx\nE$\nrec H",
    "subshell before body": "cat <<EOF && (\nx\nEOF\nrec H\n)",
    "split marker": "cat <<EF\nx\nE\\\nF\nrec H",
}


@pytest.mark.parametrize("shape", REFUSED)
def test_a_shape_shfmt_reads_differently_is_refused(shape):
    assert isinstance(core(REFUSED[shape]), Unreadable)


# Texts where bash runs a command that the core does not list. Each is a gap the design accepts,
# because auto mode's classifier covers it. A shape that leaves this table is an improvement.
ACCEPTED = {
    "array subscript": "[[ -v 'a[$(rec H)]' ]]",
    "prompt expansion": "x='$(rec H)'; echo \"${x@P}\"",
    "alias": "shopt -s expand_aliases\nalias z='rec H'\nz",
}


@pytest.mark.parametrize("shape", ACCEPTED)
def test_an_accepted_gap_is_still_a_gap(shape):
    commands = core(ACCEPTED[shape])
    assert not isinstance(commands, Unreadable)
    assert not any(command.name == "rec" for command in commands)
    if shell.BASH == "bash":
        assert shell.ran(ACCEPTED[shape])[0] == [("H",)]


# Hand-written shapes: whether the core lists MARK, which must equal whether bash runs it.
RUNS_MARK = {
    "line continuation in name": "MA\\\nRK",
    "single-quoted name": "'MARK'",
    "split quotes": 'M"AR"K',
    "backslashed name": "\\MARK",
    "nested quotes": 'echo "$(echo "$(MARK)")"',
    "backticks": "echo `MARK`",
    "after a heredoc": "cat <<E\nx\nE\nMARK",
    "after two heredocs": "cat <<A <<B\na\nA\nb\nB\nMARK",
    "dash heredoc": "cat <<-E\n\tx\n\tE\nMARK",
    "backslashed marker": "cat <<E\\F\nx\nEF\nMARK",
    "unquoted heredoc": "cat <<E\n$(MARK)\nE",
    "case in a substitution": "echo $(case x in x) MARK;; esac)",
    "negated": "! MARK",
    "redirect first": ">/dev/null 2>&1 MARK",
    "pipe both": "echo a |& MARK",
    "by path": "/no/such/MARK",
    "function keyword": "function f { MARK; }; f",
    "trap": "trap MARK EXIT",
    "eval of words": "eval MARK a",
    "elif": "if false; then :; elif MARK; then :; fi",
}
ONLY_TEXT = {
    "comment ending in a backslash": "echo a # note \\\n: MARK",
    "comment": "echo a # MARK",
    "single quotes": "echo '$(MARK)'",
    "quoted heredoc": "cat <<'E'\nMARK\nE",
    "unquoted heredoc": "cat <<E\nMARK\nE",
    "test": "[[ MARK == x ]] || true",
    "case pattern": "case x in MARK) ;; esac",
    "argument": "echo MARK",
    "assignment": "x=MARK",
}


@pytest.mark.parametrize("shape", RUNS_MARK)
def test_a_tricky_command_is_listed(shape):
    commands = core(RUNS_MARK[shape])
    assert not isinstance(commands, Unreadable)
    assert "MARK" in [command.name for command in commands]


@pytest.mark.parametrize("shape", ONLY_TEXT)
def test_text_is_not_a_command(shape):
    commands = core(ONLY_TEXT[shape])
    assert not isinstance(commands, Unreadable)
    assert not {"MARK", None} & {command.name for command in commands}


@pytest.mark.parametrize("text", ["m=MARK; $m", "$'MARK'", "$(echo MARK)", "{MARK,a}"])
def test_a_name_bash_works_out_is_unknown(text):
    commands = core(text)
    assert not isinstance(commands, Unreadable)
    assert None in [command.name for command in commands]


def test_a_refusal_inside_a_wrapper_refuses_the_whole_command():
    assert core("bash -c 'time -- date'") == syntax.TIME_OPTION
    assert core("ssh host 'if true'") == syntax.SYNTAX_ERROR


def test_a_value_inside_reparsed_text_stays_unknown():
    commands = core("bash -c \"echo '$x' $y; eval a; echo $z\"")
    assert not isinstance(commands, Unreadable)
    echoes = [command for command in commands if command.name == "echo"]
    assert [len(echo.words) for echo in echoes] == [3, 2]
    assert not any(isinstance(word, Known) for echo in echoes for word in echo.words[1:])
