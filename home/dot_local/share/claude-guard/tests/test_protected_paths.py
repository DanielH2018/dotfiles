import os
import random

import pytest
from test_expansion_options import CANNOT_BE_OPTION, MAY_BECOME

from claude_guard import deny as d
from claude_guard.protected_paths import DIRS, FILES, _typed_words, writes_protected_path


@pytest.fixture
def home(tmp_path):
    home = tmp_path / "home"
    (home / ".claude" / "hooks").mkdir(parents=True)
    (home / ".local" / "bin").mkdir(parents=True)
    (home / "repo").mkdir()
    return str(home)


def test_a_write_through_a_link_on_disk_is_compared_at_its_target(home, tmp_path):
    link = tmp_path / "elsewhere"
    os.symlink(f"{home}/.claude/hooks", link)
    assert writes_protected_path(f"cp /tmp/x {link}/guard-pre-tool-use.sh", f"{home}/repo", home)
    assert not writes_protected_path(f"cp /tmp/x {tmp_path}/other.sh", f"{home}/repo", home)


def test_a_protected_directory_that_is_a_link_is_protected_where_it_points(home, tmp_path):
    real = tmp_path / "real-bin"
    real.mkdir()
    os.rmdir(f"{home}/.local/bin")
    os.symlink(real, f"{home}/.local/bin")
    assert writes_protected_path(f"cp /tmp/x {real}/envq", f"{home}/repo", home)


def test_the_settings_ask_on_every_protected_path_and_allow_none(template_permissions):
    asked = {f"Edit(~/{d}/**)" for d in DIRS} | {f"Edit(~/{f})" for f in FILES}
    assert asked - set(template_permissions["ask"]) == set()
    allowed = [r[len("Edit(~/") : -1] for r in template_permissions["allow"] if r[:7] == "Edit(~/"]
    assert [p for p in allowed if p in FILES or any(p.startswith(d + "/") for d in DIRS)] == []


@pytest.mark.parametrize(
    ("command", "cwd", "refused"),
    [
        ("cp /tmp/x .local/bin/envq", "", False),
        ("cp /tmp/x .local/bin/envq", "{home}", True),
        ("cp /tmp/x ../.local/bin/envq", "{home}/repo", True),
        ("cp /tmp/x .claude/hooks/tests/test_t.py", "{home}/repo", False),
        ("cp /tmp/x envq", "{home}/.local/bin", True),
        ("cd /tmp && cp /tmp/x envq", "{home}/.local/bin", False),
        ("ls -la", "{home}/.local/bin", False),
    ],
)
def test_a_relative_word_is_read_from_the_working_directory(home, command, cwd, refused):
    assert writes_protected_path(command, cwd.format(home=home), home) is refused


@pytest.mark.parametrize(
    "command",
    [
        "~/.local/bin/ghread pr view 1",
        "bash ~/.claude/hooks/session-context.sh",
        "python3 ~/.claude/hooks/prune-worktrees.py --check --all",
        "bin/deployed abc123 ~/.claude/settings.json",
        "chezmoi apply ~/.claude/settings.json",
        "ssh daniel-server 'cd ~/.local/share/chezmoi && chezmoi apply ~/.local/bin/ghread'",
        "source ~/.local/bin/env",
        'export PATH="$HOME/.local/bin:$PATH"',
        "test -x ~/.local/bin/uv && echo present",
        'ls ~/.local/bin | while read f; do echo "$f"; done',
        "git commit -m 'Refuse a cp onto ~/.local/bin/envq'",
        "tar -czf /tmp/backup.tgz ~/.claude",
        "node ~/.claude/plugins/cache/p/1/run.js",
        "chezmoi apply ~/.claude/CLAUDE.md",
        "cp ~/.claude/CLAUDE.md /tmp/",
        "cp notes.md ~/",
        "rsync -a ~/.claude/ /tmp/backup/",
        "cat > /tmp/notes.md <<'EOF'\ncp /tmp/x ~/.local/bin/envq is refused\nEOF\nruff format .",
        "~/.local/bin/uv run pytest -q; node --test tests/x.test.js",
        "uv run --python ~/.local/bin/python3.15 pytest -q",
        "python3 -c \"print(open('/tmp/notes.md').read())\" ~/notes.md",
        "python3 -m json.tool ~/.claude/settings.json",
        "python3 -c \"import os; os.environ['PATH'] = os.path.expanduser('~/.local/bin')\"",
        'c=$(ls ~/.local/bin/chezmoi); ln -sfn "$c" /tmp/chezmoi',
        "sed -n 's|~/.local/bin/||p' docs/tools.md",
        "sort $HOME/.claude/settings.json",
        "find ${HOME}/.claude/skills -name '*.md'",
        "f=~/.claude/settings.json; sort $f",
    ],
)
def test_a_command_that_cannot_write_the_path_it_names_passes(home, command):
    assert not writes_protected_path(command, f"{home}/repo", home)


@pytest.mark.parametrize("path", [*FILES, *(f"{d}/x" for d in DIRS)])
def test_a_copy_onto_every_protected_path_is_refused(home, path):
    assert writes_protected_path(f"cp /tmp/x ~/{path}", f"{home}/repo", home)


# TODO: https://github.com/DanielH2018/dotfiles/issues/1624 - the lexer cuts an unquoted
# `$( )` at its parentheses, so no word holds it.
_SPLIT_BY_THE_LEXER = "$(echo {w})"
_OPTION_FORMS = [f.replace("{w}", "-o") for f in MAY_BECOME if f != _SPLIT_BY_THE_LEXER]


@pytest.mark.parametrize("word", _OPTION_FORMS)
def test_a_word_that_may_become_an_option_is_read_as_one_beside_a_protected_path(home, word):
    assert writes_protected_path(f"sort {word} ~/.claude/settings.json", f"{home}/repo", home)


@pytest.mark.parametrize("word", [w for w in _OPTION_FORMS if "$" in w])
def test_an_expansion_in_a_command_a_protected_path_is_piped_to_is_read_as_typed(home, word):
    command = f"cat ~/.claude/settings.json | sort {word} x"
    assert writes_protected_path(command, f"{home}/repo", home)


@pytest.mark.parametrize("word", CANNOT_BE_OPTION)
def test_a_word_that_cannot_become_an_option_passes_beside_a_protected_path(home, word):
    assert not writes_protected_path(f"sort {word} ~/.claude/settings.json", f"{home}/repo", home)
    command = f"cat ~/.claude/settings.json | sort {word} x"
    assert not writes_protected_path(command, f"{home}/repo", home)


# ssh drops the local quotes, so the remote shell meets `$( )` unquoted: #1624 again.
@pytest.mark.parametrize("word", [w for w in _OPTION_FORMS if "$(" not in w])
def test_an_unquoted_ssh_payload_is_read_as_the_remote_shell_reads_it(home, word):
    command = f"ssh daniel-server sort {word} ~/.claude/settings.json"
    assert writes_protected_path(command, f"{home}/repo", home)


@pytest.mark.parametrize(
    "command",
    [
        "for f in -o ~/.claude/settings.json; do sort $f ~/.claude/settings.json; done",
        "f=~/.claude/settings.json; f=-o; sort $f ~/.claude/settings.json",
        "ls | while read f; do sort $f ~/.claude/settings.json; done",
        "for f in ~/.claude/rules/x.md; do f=-o; sort $f ~/.claude/rules/x.md; done",
        "f=~/.claude/rules/x.md; printf -v f %s -o; sort $f ~/.claude/rules/x.md",
        "f=~/.claude/rules/x.md; mapfile -t f; sort $f ~/.claude/rules/x.md",
        "f=~/.claude/rules/x.md; f+=-o; sort $f ~/.claude/rules/x.md",
        'f=~/.claude/rules/x.md; eval "$x"; sort $f ~/.claude/rules/x.md',
    ],
)
def test_a_name_bound_in_more_than_one_place_is_read_as_an_expansion(home, command):
    assert writes_protected_path(command, f"{home}/repo", home)


def test_a_loop_over_words_that_cannot_start_with_a_dash_binds_its_name(home):
    command = 'for f in ~/.claude/hooks/*.sh; do rg -n x "$f"; done'
    assert not writes_protected_path(command, f"{home}/repo", home)


_LEXER_EDGES = [
    "sort a\\ ",
    "sort a\\  b",
    "sort '' \"\" x",
    "sort x>out 2>&1",
    'sort "2">x',
    "( sort x )",
    "sort a\\\nb",
    "sort 'a b'c\"d e\" f",
    "sort x\r",
    "sort\tx\t",
    "sort x |& cat",
    "sort $'a\\'b' \"a\\\"b\"",
    "sort #x x# y",
]
_SHELL_CHARACTERS = "ab -'\"\\$|;&()<>#\t\r\n{}*~="


def _drawn(count: int = 3000) -> list[str]:
    rng = random.Random(1623)
    return [
        "".join(rng.choice(_SHELL_CHARACTERS) for _ in range(rng.randint(1, 14)))
        for _ in range(count)
    ]


def test_each_typed_word_reads_back_as_the_word_the_deny_lexer_reads():
    for text in _LEXER_EDGES + _drawn():
        words = d._words(text)
        read = _typed_words(text)
        if words is None:
            assert read is None, repr(text)
            continue
        assert read is not None, repr(text)
        assert read[0] == words, repr(text)
        assert [d._words(t) for t in read[1]] == [[w] for w in words], repr(text)
