"""The secret-suffix row's enum-member exemption, judged against the disk.

`secret_suffix_cases.jsonl` is the case table the operator approved on dotfiles #1528. A row
whose id starts with R runs in a directory holding `Foo.secret`, `Kind.secret`, `db.secret`
and `dir/Foo.secret`; every other row runs in an empty directory.
"""

import json
import os
import random
import string
import sys
from pathlib import Path

import pytest

from claude_guard import deny as d

CASES = [
    json.loads(line)
    for line in (Path(__file__).with_name("secret_suffix_cases.jsonl")).read_text().splitlines()
]
HOME = "/home/tester"


@pytest.fixture
def refuse_dir(tmp_path: Path) -> str:
    for name in ("Foo.secret", "Kind.secret", "db.secret", "dir/Foo.secret"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("")
    return str(tmp_path)


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_case_table(case: dict, refuse_dir: str, tmp_path_factory: pytest.TempPathFactory):
    cwd = refuse_dir if case["id"].startswith("R") else str(tmp_path_factory.mktemp("empty"))
    assert d.deny(case["command"], cwd, {"HOME": HOME}).kind == case["expect"]


@pytest.mark.parametrize(
    "command",
    [
        'cat "Foo".SECRET',
        'cat Foo".SECRET"',
        'cat Foo.SEC""RET',
        "cat Foo.SE''CRET",
        r"cat Foo\.SECRET",
    ],
)
def test_a_name_the_shell_joins_from_quotes_is_checked_on_disk(command: str, refuse_dir: str):
    assert d.deny(command, refuse_dir, {"HOME": HOME}).rule == "secret-read"


@pytest.mark.parametrize(
    "command",
    [
        "env -C {x} cat Kind.SECRET",
        "env --chdir={x} cat Kind.SECRET",
        "env -iC{x} cat Kind.SECRET",
        "tar --directory {x} -cf - Kind.SECRET",
        "git -C x show HEAD:Kind.SECRET",
        "chroot {x} cat Kind.SECRET",
    ],
)
def test_a_directory_the_command_names_is_listed(command: str, tmp_path: Path):
    cwd, x = tmp_path / "cwd", tmp_path / "cwd" / "x"
    x.mkdir(parents=True)
    command = command.format(x=x)
    assert d.deny(command, str(cwd), {"HOME": HOME}).kind == "none"
    (x / "kind.secret").write_text("")
    assert d.deny(command, str(cwd), {"HOME": HOME}).rule == "secret-read"


@pytest.mark.parametrize(
    "command",
    [
        'env -C "$d" cat Foo.SECRET',
        "find . -iname Foo.SECRET -print0 | xargs -0 cat",
        "fd -i Foo.SECRET -x cat",
        "git ls-files | grep -i Foo.SECRET | xargs cat",
        "rg --files | rg -i Foo.SECRET | xargs cat",
        'chroot "$root" cat Foo.SECRET',
        'systemd-run --working-directory "$d" cat Foo.SECRET',
    ],
)
def test_a_directory_the_guard_cannot_list_asks(command: str, tmp_path: Path):
    assert d.deny(command, str(tmp_path), {"HOME": HOME}).rule == "secret-name-unchecked"


@pytest.mark.parametrize("command", ["grep -nC 2 Kind.SECRET f.py", "grep -C2 Kind.SECRET f.py"])
def test_a_grep_context_count_is_not_a_directory(command: str, tmp_path: Path):
    assert d.deny(command, str(tmp_path), {"HOME": HOME}).kind == "none"


def test_a_bare_name_with_no_session_cwd_asks():
    assert d.deny("cat Foo.SECRET", None, {"HOME": HOME}).rule == "secret-name-unchecked"


def test_the_ask_does_not_hide_a_later_deny(tmp_path: Path):
    verdict = d.deny('cd "$dir" && echo Kind.SECRET; gh auth token', str(tmp_path), {"HOME": HOME})
    assert verdict.rule == "credential-print"


GH_INPUT = "gh api repos/o/r/contents/x --input"


@pytest.mark.parametrize("sep", [";", " &&", " |"])
def test_an_earlier_rule_s_ask_hides_the_disk_deny_only_in_its_own_segment(
    sep: str, refuse_dir: str
):
    env = {"HOME": HOME}
    for elsewhere in (
        f"{GH_INPUT} x{sep} cat Foo.SECRET",
        f"echo $(cat Foo.SECRET){sep} {GH_INPUT} x",
    ):
        assert d.deny(elsewhere, refuse_dir, env).rule == "secret-read", elsewhere
    assert d.deny(f"{GH_INPUT} Foo.SECRET{sep} echo hi", refuse_dir, env).rule == "gh-api-input"


@pytest.mark.parametrize(
    "command",
    ["bash -c 'cd /x && cat Foo.SECRET'", "bash <<'EOF'\ncd /x\ncat Foo.SECRET\nEOF"],
)
def test_a_cd_the_segment_parse_does_not_reach_asks(command: str, tmp_path: Path):
    assert d.deny(command, str(tmp_path), {"HOME": HOME}).kind == "ask"


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="root and Windows list a directory without its read bit",
)
def test_an_unreadable_directory_asks(tmp_path: Path):
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o300)
    try:
        verdict = d.deny("cat Foo.SECRET", str(locked), {"HOME": HOME})
    finally:
        locked.chmod(0o700)
    assert verdict.rule == "secret-name-unchecked"


def _exempt_name(rng: random.Random) -> str:
    tail = "".join(rng.choices(string.ascii_letters + string.digits + "_", k=rng.randrange(8)))
    return rng.choice(string.ascii_uppercase) + tail + ".SECRET"


def _any_secret_name(rng: random.Random) -> str:
    stem = "".join(rng.choices(string.ascii_letters + string.digits + "_", k=rng.randrange(1, 9)))
    suffix = "".join(rng.choice((c, c.upper())) for c in "secret")
    return f"{stem}.{suffix}"


CONTEXTS = [
    "cat {}",
    "cat $(true) {}",
    "cat {} `true`",
    "echo $(cat {})",
    "env -u grep cat -e {}",
    "bash {}",
    "source {}",
    "python3 x.py {}",
    "python3 -c 'print({})'",
    "grep -n {} f.py",
    'cat "{}"',
]


def _spliced(rng: random.Random, name: str) -> str:
    """`name` with an empty quote pair at a random place, which the shell joins away."""
    i = rng.randrange(len(name) + 1)
    return name[:i] + rng.choice(('""', "''")) + name[i:]


def test_every_secret_suffixed_word_is_matched_or_checked_on_disk():
    rng = random.Random(1528)
    secret = d._pattern(d.SECRET_PATHS, False)
    for _ in range(2000):
        name = _any_secret_name(rng)
        typed = _spliced(rng, name) if rng.random() < 0.5 else name
        command = rng.choice(CONTEXTS).format(typed)
        scope = d.secret_name_scope(command, "/w", HOME)
        assert secret.search(d.normalize(command)) or name in scope.names, command


def test_an_exempt_name_in_any_position_is_checked_on_disk():
    rng = random.Random(1540)
    for _ in range(500):
        name = _exempt_name(rng)
        command = rng.choice(CONTEXTS).format(name)
        assert d.secret_name_scope(command, "/w", HOME) == d.SecretNameScope([name], ["/w"], False)


@pytest.mark.parametrize("target", ['"$dir"', "$dir", "-", "~other", "'*'", "a b"])
def test_a_cd_the_guard_cannot_follow_leaves_a_directory_unknown(target: str):
    for command in (f"cd {target} && cat Foo.SECRET", f"cat $(cd {target}; echo Foo.SECRET)"):
        assert d.secret_name_scope(command, "/w", HOME).unresolved, command


QUOTED_DATA = [
    "git commit -m '{}'",
    'git commit -m "{}"',
    "echo '{}'",
    "grep -n '{}' f.py",
    "git log --grep '{}' --oneline",
]
NEIGHBOURS = ["{}", "git add f.py && {}", "{} && git push", "pytest -q; {}", "make\n{}"]
RUN_PAYLOADS = [
    "sh -c '{}'",
    'bash -c "{}"',
    "bash -ec '{}'",
    "eval '{}'",
    "bash <<'EOF'\n{}\nEOF",
    "echo '{}' | bash",
]
PROSE = ["fix", "the", "for", "when", "&&", ";", "|", "-C", "~other", "x", "/tmp", "-"]
PROSE += ["$r", "${r}"]


def test_a_cd_only_a_runner_can_reach_leaves_the_directory_unknown():
    rng = random.Random(1559)
    for _ in range(500):
        cd = rng.choice(("cd", "pushd"))
        word = rng.choice((cd, "find", "xargs"))
        prose = [*rng.choices(PROSE, k=rng.randrange(3)), word, *rng.choices(PROSE, k=3)]
        data = rng.choice(QUOTED_DATA).format(" ".join([*prose, "Kind.SECRET"]))
        data = rng.choice(NEIGHBOURS).format(data)
        assert not d.secret_name_scope(data, "/w", HOME).unresolved, data
        target, sep = rng.choice(("x", "/tmp", "sub")), rng.choice(("\n", " && ", "; "))
        run = rng.choice(RUN_PAYLOADS).format(f"{cd} {target}{sep}cat Kind.SECRET")
        assert d.secret_name_scope(run, "/w", HOME).unresolved, run


def test_each_followed_cd_adds_its_directory():
    scope = d.secret_name_scope("cd sub && cd /abs; pushd ~/x && cat Foo.SECRET", "/w", HOME)
    assert scope == d.SecretNameScope(["Foo.SECRET"], ["/w", "/w/sub", "/abs", f"{HOME}/x"], False)


LISTERS = ["git ls-files", "rg --files", "ls -R", "fd -t f", "git ls-files -z"]
NAME_FILTERS = ["grep -i {}", "rg -i {}", "grep -iF {}", "grep {}", "rg --ignore-case {}"]
MIDDLES = ["", " | sort", " |& head -5", " | tr -d x"]
FEEDS = [
    "xargs cat",
    "xargs -I{} cat {}",
    "xargs -0 cat",
    "parallel cat",
    "nice xargs cat",
    'while read f; do cat "$f"; done',
    'while IFS= read -r f; do cat "$f"; done',
]


def test_a_name_filter_piped_into_xargs_leaves_the_directory_unknown():
    rng = random.Random(1562)
    for _ in range(300):
        name_filter = rng.choice(NAME_FILTERS).format(_exempt_name(rng))
        pipe = rng.choice(("|", "|&"))
        feed = rng.choice(FEEDS)
        command = f"{rng.choice(LISTERS)} | {name_filter}{rng.choice(MIDDLES)} {pipe} {feed}"
        assert d.secret_name_scope(command, "/w", HOME).unresolved, command


SUBSTITUTIONS = ["$({})", "`{}`", "$(echo $({}))"]
OPERAND_READERS = ["cat {}", "head -n 3 {}", "python3 x.py {}", "cp {} /tmp/x", 'f={}; cat "$f"']
OPERAND_READERS += ["echo cat {} | sh", 'printf "cat %s\\n" {} | bash', 'printf -v f %s "{}"']
OPERAND_READERS += ["echo {} > list; xargs cat < list", "echo {} >> list"]
PASSERS = ["echo {}", "printf '%s\\n' {}", 'git commit -m "{}"', 'git commit -am "fix: {}"']
PASSERS += ["git commit --message={}", 'git commit -m"{}"', "echo {} 2>/dev/null"]


def _filtered_listing(rng: random.Random) -> str:
    name_filter = rng.choice(NAME_FILTERS).format(_exempt_name(rng))
    return f"{rng.choice(LISTERS)} | {name_filter}{rng.choice(MIDDLES)}"


def test_a_name_filter_in_a_substitution_leaves_the_directory_unknown():
    rng = random.Random(1579)
    for _ in range(300):
        operand = rng.choice(SUBSTITUTIONS).format(_filtered_listing(rng))
        command = rng.choice(OPERAND_READERS).format(operand)
        assert d.secret_name_scope(command, "/w", HOME).unresolved, command


def test_a_name_filter_in_a_substitution_nothing_opens_leaves_the_directory_known():
    rng = random.Random(1605)
    for _ in range(300):
        operand = rng.choice(("$({})", "`{}`")).format(_filtered_listing(rng))
        command = rng.choice(PASSERS).format(operand)
        assert not d.secret_name_scope(command, "/w", HOME).unresolved, command


PROCSUB_FEEDS = [
    "xargs cat < {}",
    "parallel cat < {}",
    "nice xargs -0 cat < {}",
    "< {} xargs cat",
    'while read f; do cat "$f"; done < {}',
    'while IFS= read -r f; do head "$f"; done < {}',
    "while read a; do while read b; do :; done < x; done < {}",
    'while :; do read -r f || break; cat "$f"; done < {}',
    "for x in 1; do xargs cat; done < {}",
    "{{ xargs cat; }} < {}",
    'if read f; then cat "$f"; fi < {}',
    "xargs -a {} cat",
    "xargs --arg-file={} cat",
    "parallel cat :::: {}",
    "parallel cat ::::+ {}",
    "xargs -0a {} cat",
    "xargs -ra {} cat",
]
NO_FEED = ["cat {}", "wc -l < {}", "diff {} f", "xargs cat {}", "sort < {}"]
NO_FEED += ['for f in a; do cat "$f"; done < {}']


def test_a_name_filter_in_a_process_substitution_a_feed_reads_leaves_the_directory_unknown():
    rng = random.Random(1604)
    for _ in range(300):
        command = rng.choice(PROCSUB_FEEDS).format(f"<({_filtered_listing(rng)})")
        assert d.secret_name_scope(command, "/w", HOME).unresolved, command


def test_a_name_filter_written_into_a_process_substitution_feed_leaves_the_directory_unknown():
    rng = random.Random(1608)
    for _ in range(300):
        command = f"{_filtered_listing(rng)} | tee >({rng.choice(FEEDS)})"
        assert d.secret_name_scope(command, "/w", HOME).unresolved, command
    for reader in ("wc -l", "sort", "cat"):
        command = f"git ls-files | grep -i {_exempt_name(rng)} | tee >({reader})"
        assert not d.secret_name_scope(command, "/w", HOME).unresolved, command


def test_a_name_filter_in_a_process_substitution_no_feed_reads_leaves_the_directory_known():
    rng = random.Random(1604)
    for _ in range(300):
        command = rng.choice(NO_FEED).format(f"<({_filtered_listing(rng)})")
        assert not d.secret_name_scope(command, "/w", HOME).unresolved, command


@pytest.mark.parametrize(
    "command",
    [
        "grep -i Kind.SECRET f.py",
        "git ls-files | xargs grep -n Kind.SECRET",
        "grep -i Kind.SECRET f.py | sort",
        "grep -i Kind.SECRET f.py; git ls-files | xargs wc -l",
    ],
)
def test_a_name_that_feeds_no_xargs_leaves_the_directory_known(command: str):
    assert not d.secret_name_scope(command, "/w", HOME).unresolved


EXPANDING_WRAPPERS = [
    'chroot "$root"',
    "chroot $root",
    'systemd-run --working-directory "$d"',
    "systemd-run --working-directory=$d",
    'unshare --wd "$d"',
    "nice chroot `pwd`",
    'timeout 5 chroot "$root"',
]
READS = ["cat {}", "head -n 3 {}", "python3 x.py {}", "grep -n x {}"]


def test_a_name_under_a_wrapper_with_an_expansion_leaves_the_directory_unknown():
    rng = random.Random(1564)
    for _ in range(300):
        read = rng.choice(READS).format(_exempt_name(rng))
        command = f"{rng.choice(EXPANDING_WRAPPERS)} {read}"
        assert d.secret_name_scope(command, "/w", HOME).unresolved, command


@pytest.mark.parametrize(
    "command",
    [
        'grep -n Kind.SECRET "$f"',
        'cat Kind.SECRET "$f"',
        'chroot /x cat Kind.SECRET "$f"',
        'env FOO="$x" cat Kind.SECRET',
        'nice -n 5 grep Kind.SECRET "$f"',
        'chroot "$root" ls; grep -n Kind.SECRET f.py',
        "git commit -m 'chroot \"$root\" cat Kind.SECRET'",
    ],
)
def test_an_expansion_outside_a_wrapper_leaves_the_directory_known(command: str):
    assert not d.secret_name_scope(command, "/w", HOME).unresolved
