import json
import time

import pytest
from hypothesis import given
from hypothesis import strategies as st

from claude_guard.core import syntax
from claude_guard.core.syntax import Script, Unreadable, read

PIECES = st.sampled_from(
    [
        "$(",
        "`",
        "${",
        "$((",
        "<<E\n",
        "<<'E'\n",
        "\nE\n",
        "@(",
        "'",
        '"',
        "\\\n",
        "time -p ",
        "((",
        "))",
    ]
)
LETTERS = st.text(alphabet="recab \n;&|(){}<>'\"`$\\#=[]*?!~0:-\r\x00é\ud800", max_size=12)


@given(st.lists(st.one_of(PIECES, LETTERS), max_size=8).map("".join))
def test_any_text_gives_a_script_or_a_reason_in_time(text):
    started = time.monotonic()
    assert isinstance(read(text), Script | Unreadable)
    assert time.monotonic() - started < syntax.MAX_SECONDS + 1


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("if true", syntax.SYNTAX_ERROR),
        ("echo 'a", syntax.SYNTAX_ERROR),
        ("echo a\r\n", syntax.CONTROL),
        ("echo \0", syntax.CONTROL),
        ("echo \ud800", syntax.NOT_TEXT),
        ("cat <<E\nx", syntax.HEREDOC_END),
        ("cat <<E$\nx\nE$\n", syntax.HEREDOC_END),
        ("cat <<E\na \\\nb\nE\n", syntax.HEREDOC_JOIN),
        ("cat <<E && (\nx\nE\necho a\n)", syntax.HEREDOC_END),
        ("cat <<E && (\nx\n)\nE\necho a\n", syntax.HEREDOC_OPEN),
        ("echo \"${x:-'$(date)'}\"", syntax.QUOTED_CODE),
        ("echo $(( '$(date)' ))", syntax.QUOTED_CODE),
        ("echo @(a|$(date))", syntax.GLOB_CODE),
        ("time -- date", syntax.TIME_OPTION),
        ("echo " + "a" * syntax.MAX_TEXT, syntax.TOO_BIG),
        ("echo $(" * 200 + "date" + ")" * 200, syntax.TOO_BIG),
        ("$(echo " * 1000 + ")" * 1000, syntax.TOO_BIG),
    ],
)
def test_a_shape_bash_may_read_differently_is_refused(text, why):
    assert read(text) == why


@pytest.mark.parametrize(
    "text",
    [
        "",
        "cat <<'E'\na \\\nb\nE\n",
        "cat <<E && echo b\nx\nE\n",
        "cat <<E | (cat)\nx\nE\n",
        "echo '$(date)' $((1<<2))",
        "echo \"${x:-'a b'}\" \"${x:-$(echo '$a')}\"",
        "ls @(a|b)",
        "time date",
        "echo " + "$(echo " * 20 + ")" * 20,
    ],
)
def test_a_near_miss_is_read(text):
    assert isinstance(read(text), Script)


def test_a_parser_that_hangs_is_stopped(monkeypatch, tmp_path):
    slow = tmp_path / "shfmt"
    slow.write_text("#!/bin/sh\nexec sleep 30\n")
    slow.chmod(0o755)
    monkeypatch.setattr(syntax, "SHFMT", slow)
    monkeypatch.setattr(syntax, "MAX_SECONDS", 0.2)
    started = time.monotonic()
    assert read("echo a") == syntax.TOO_BIG
    assert time.monotonic() - started < 5


def test_a_missing_parser_is_not_a_verdict_on_the_command(monkeypatch, tmp_path):
    monkeypatch.setattr(syntax, "SHFMT", tmp_path / "absent")
    with pytest.raises(OSError):
        read("echo a")


def test_the_tree_is_the_whole_command():
    script = read("echo a; date")
    assert isinstance(script, Script)
    assert [s["Cmd"]["Type"] for s in script.root["Stmts"]] == ["CallExpr", "CallExpr"]
    assert json.dumps(script.root)
