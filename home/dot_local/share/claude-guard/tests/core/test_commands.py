import pytest

from claude_guard.core.commands import Command, listed, within
from claude_guard.core.syntax import Script, Unreadable, read
from claude_guard.core.words import ANY, HOME, UNKNOWN, WILDCARD, Hole, Known, Partial, made


def commands(text: str) -> tuple[Command, ...]:
    script = read(text)
    assert isinstance(script, Script)
    found = listed(script)
    assert not isinstance(found, Unreadable)
    return found


def last(text: str) -> Command:
    return commands(text)[-1]


@pytest.mark.parametrize(
    ("text", "via"),
    [
        ("timeout 5 git push", ["timeout"]),
        ("timeout -k 1 -s KILL 5 git push", ["timeout"]),
        ('timeout "$T" git push', ["timeout"]),
        ("env -i -u B A=1 git push", ["env"]),
        ("nice -n 5 git push", ["nice"]),
        ("nice -5 git push", ["nice"]),
        ("exec -a x git push", ["exec"]),
        ("command -p git push", ["command"]),
        ("/usr/bin/env git push", ["env"]),
        ("env timeout 5 nohup git push", ["env", "timeout", "nohup"]),
        ("uv run git push", ["uv"]),
        ("uv --directory x run --with a --python=3.15 -q -- git push", ["uv"]),
        ("runlog name --tail 5 -- git push", ["runlog"]),
        ("redproof HEAD a b -- git push", ["redproof"]),
        ("bash -c 'git push'", ["bash"]),
        ("bash -eu -o pipefail -c 'git push' name arg", ["bash"]),
        ("/bin/sh -lc 'git push'", ["sh"]),
        ("bash <<< 'git push'", ["bash"]),
        ("bash -s -- a <<'E'\ngit push\nE", ["bash"]),
        ("eval git push", ["eval"]),
        ("eval 'git push'", ["eval"]),
        ("trap 'git push' EXIT", ["trap"]),
        ("ssh host git push", ["ssh"]),
        ("ssh -o A=b -p 22 u@host 'git push'", ["ssh"]),
        ("ssh host <<'E'\ngit push\nE", ["ssh"]),
        ("ssh host -t -p 22 git push", ["ssh"]),
        ("ssh -t host -- git push", ["ssh"]),
        ("ssh host bash -s <<'E'\ngit push\nE", ["ssh", "bash"]),
        ("ssh host 'cd a && bash' <<'E'\ngit push\nE", ["ssh", "bash"]),
        ("env - A=1 git push", ["env"]),
        ("ssh host \"bash -c 'git push'\"", ["ssh", "bash"]),
        ("find . -name x -exec git push \\;", ["find"]),
        ("find . -execdir git push +", ["find"]),
        ("eval -- git push", ["eval"]),
        ("docker exec -it -u a box git push", ["docker"]),
        ("docker compose exec -T box git push", ["docker"]),
        ("kubectl exec -n a box -c b -- git push", ["kubectl"]),
        ("find . -exec a \\; -exec git push \\;", ["find"]),
    ],
)
def test_a_wrapped_command_is_listed(text, via):
    assert (Known("git"), Known("push")) in [c.words for c in commands(text) if [*c.via] == via]


@pytest.mark.parametrize(
    "text",
    ["command -v git", "bash a.sh", "ssh host", "xargs", "uv sync", "timeout 5", "trap - EXIT"],
)
def test_a_wrapper_that_runs_nothing_lists_only_itself(text):
    assert len(commands(text)) == 1


@pytest.mark.parametrize(
    "text",
    [
        "ssh host 'cat > a' <<'E'\ngit push\nE",
        "ssh host 'a | bash' <<'E'\ngit push\nE",
        "ssh host 'bash < a' <<'E'\ngit push\nE",
        "bash 3<<'E'\ngit push\nE",
        "bash <<'E'\nbash\nE",
    ],
)
def test_a_heredoc_that_no_shell_reads_runs_nothing(text):
    assert "git" not in [command.name for command in commands(text)]


def test_the_words_a_wrapper_adds_are_unknown():
    assert last("a | xargs -n 1 cp -f").words == (Known("cp"), Known("-f"), ANY)
    assert last("a | xargs -I{} cp {} b/{}").words[1:] == (UNKNOWN, made(["b/", Hole()]))
    assert last("find . -exec cp {} \\;").words == (Known("cp"), UNKNOWN)


def test_an_option_only_bash_knows_hides_the_wrapped_name():
    assert last("env $OPTIONS git push").name is None


@pytest.mark.parametrize(
    ("text", "cwd"),
    [
        ("git push", None),
        ("cd a && git push", Known("a")),
        ("cd a; cd b; git push", Known("a/b")),
        ("cd /a && cd b && git push", Known("/a/b")),
        ("cd ~/a && git push", made([HOME, "/a"])),
        ('cd "$HOME" && git push', made([HOME])),
        ("cd && git push", made([HOME])),
        ("cd $x && git push", made([Hole("x")])),
        ("cd - && git push", UNKNOWN),
        ("(cd a); git push", None),
        ("x=$(cd a); git push", None),
        ("cd a | b; git push", None),
        ("a | cd b; git push", None),
        ("cd a & git push", None),
        ("bash -c 'cd a'; git push", None),
        ("eval 'cd a'; git push", Known("a")),
        ("bash -c 'cd a; git push'", Known("a")),
        ("if x; then cd a; fi; git push", UNKNOWN),
        ("if x; then cd a; else cd a; fi; git push", Known("a")),
        ("x || cd a; git push", UNKNOWN),
        ("cd a || exit 1; git push", Known("a")),
        ("f() { cd a; }; git push", None),
        ("f() { cd a; }; f; git push", UNKNOWN),
        ("env -C a git push", Known("a")),
        ("ssh host 'git push'", UNKNOWN),
        ("ssh host 'cd /a; git push'", Known("/a")),
    ],
)
def test_the_folder_a_command_runs_in(text, cwd):
    assert last(text).cwd == cwd


def test_a_path_is_seen_from_the_session_folder():
    assert within(None, Known("a")) == Known("a")
    assert within(Known("/x"), Known("a")) == Known("/x/a")
    assert within(Known("/x"), Known("/a")) == Known("/a")
    assert within(Known("/x"), made([HOME, "/a"])) == made([HOME, "/a"])
    assert within(Known("/x"), UNKNOWN) == UNKNOWN


def test_a_piped_command_names_its_source():
    found = commands("curl x | tee a | cat")
    assert [found[c.stdin_from].name if c.stdin_from is not None else None for c in found] == [
        None,
        "curl",
        "tee",
    ]
    assert last("curl $(a) | env cat").stdin_from == 0


def test_only_a_while_or_until_counts_as_a_loop():
    looped = {c.name: c.in_loop for c in commands("for i in $(a); do b; done; while c; do d; done")}
    assert looped == {"a": False, "b": False, "c": True, "d": True}


def test_a_redirect_is_listed_with_its_command_or_alone():
    assert last("a >b").redirects[0].target == Known("b")
    group = commands("{ a; } >b")
    assert [(c.name, len(c.redirects)) for c in group] == [("", 1), ("a", 0)]
    assert last("cat <<'E'\n$x\nE").stdin == Known("$x\n")
    assert last("cat <<E\n\\$x $y\nE").stdin == made(["$x ", Hole("y"), "\n"])


def test_assignments_and_declarations_keep_their_values():
    command = last("A=1 B=$x git push")
    assert [(a.name, a.value) for a in command.assigns] == [
        ("A", Known("1")),
        ("B", Partial((Hole("x"),), "any")),
    ]
    assert last("export A=1 B").words == (Known("export"), Known("A=1"), Known("B"))


def test_a_wildcard_and_the_home_folder_keep_their_names():
    assert last("ls ~/*").words[1] == Partial((HOME, "/", WILDCARD), "any")
    assert last('ls "$HOME"/a').words[1] == made([HOME, "/a"])
    assert last("ls '~/a' \\*").words[1:] == (Known("~/a"), Known("*"))
    assert last('ls ~"/a"').words[1] == made([Hole(), "/a"])


def test_braces_keep_what_is_before_them():
    assert last("ls ~/a/{b,c}.d").words[1] == Partial((HOME, "/a/", Hole()), "any")
    assert last("ls x\\{y{b,c}").words[1] == Partial(("x", Hole()), "any")
    assert last("ls {b,c}").words[1] == ANY


def test_a_test_is_listed_with_every_word_it_looks_at():
    (test, inner) = commands("[[ -f a && ( ~/b == c || -n $(d) ) ]]")
    assert test.words == (Known("[["), Known("a"), made([HOME, "/b"]), Known("c"), ANY)
    assert (inner.name, inner.inside, inner.captured) == ("d", 0, True)


@pytest.mark.parametrize("text", ["env " * 50 + "a", "eval a;" * 200])
def test_wrappers_without_end_are_refused(text):
    script = read(text)
    assert isinstance(script, Script)
    assert isinstance(listed(script), Unreadable)
