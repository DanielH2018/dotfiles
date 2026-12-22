"""Which paths the rules protect, for a command and for a file tool."""

from dataclasses import replace

import pytest

from claude_guard import protected_paths
from claude_guard.core import paths
from claude_guard.core.facts import Facts
from claude_guard.core.paths import UNKNOWN, groups, resolved
from claude_guard.core.policy import judge_file
from claude_guard.core.rules import RULES
from claude_guard.core.words import ANY, HOME, WILDCARD, Hole, Known, made

HOST = Facts(home="/home/u", cwd="/home/u/repo")


def test_the_guard_protects_what_the_old_one_does():
    old = {each.strip("/") for each in (*protected_paths.DIRS, *protected_paths.FILES)}
    assert set(paths.GUARD) == old


@pytest.mark.parametrize(
    ("word", "folder", "path"),
    [
        (Known("a"), None, "/home/u/repo/a"),
        (Known("../a/./b"), None, "/home/u/a/b"),
        (Known("/a//b/"), None, "/a/b"),
        (made([HOME, "/a"]), Known("/x"), "/home/u/a"),
        (Known("a"), Known("sub"), "/home/u/repo/sub/a"),
        (Known("a"), made([HOME, "/x"]), "/home/u/x/a"),
        (made([WILDCARD]), Known("/"), "/*"),
        (made(["a/", Hole("X")]), None, f"/home/u/repo/a/{UNKNOWN}"),
        (Known("a"), ANY, f"{UNKNOWN}/a"),
        (made([Hole("X"), "/a"]), Known("/x"), UNKNOWN),
    ],
)
def test_a_word_resolves_to_the_path_the_command_opens(word, folder, path):
    assert resolved(word, folder, HOST) == path


SECRET = ["/home/u/repo/.env", "/home/u/repo/.env.local", "/home/u/.netrc", "/x/a.pem", "/x/A.PEM",
          f"{UNKNOWN}/.env", f"/x/{UNKNOWN}.pem", "/x/*.pem", "/x/a.env", f"{UNKNOWN}/a.env"]  # fmt: skip
NOT_SECRET = ["/tmp/a/.env", "/x/.env.example", "/x/environment", "/x/a.pub", "/x/*", "/x/.env.*",
              f"/x/{UNKNOWN}", f"/x/.env.{UNKNOWN}", "/x/a.env.j2", "/x/a.sops.env",
              f"/x/{UNKNOWN}.env", "/x/*.env"]  # fmt: skip


def test_a_secret_is_known_by_its_name():
    assert [path for path in SECRET if groups(path, HOST, writes=False) != {"secret"}] == []
    assert [path for path in NOT_SECRET if groups(path, HOST, writes=False)] == []


@pytest.mark.parametrize(
    ("path", "group"),
    [
        ("~/.claude/hooks", "guard"),
        ("~/.claude/hooks/a/b.py", "guard"),
        ("~/.claude/settings.json", "guard"),
        ("~/.claude/hooks-old", None),
        ("~/.claude/projects/x/memory/a.md", None),
        ("/x/.claude/settings.json", None),
        ("/x/.git/config", "git"),
        ("/x/.git/worktrees/w/config.worktree", "git"),
        ("/x/.git/hooks/pre-push", "git"),
        ("/x/.git/HEAD", None),
        ("~/.bashrc", "startup"),
        ("/x/.bashrc", None),
        ("/dev/sda1", "device"),
        ("/dev/null", None),
        ("/x/secrets/secrets.yml", "secret"),
        ("/x/a.sops.yaml", "secret"),
        ("/x/.sops.yaml", None),
        ("/x/secret.yaml.j2", None),
    ],
)
def test_a_protected_file_is_known_by_where_it_is(path, group):
    path = path.replace("~", HOST.home)
    assert groups(path, HOST, writes=True) == ({group} if group else set())
    assert group == "secret" or not groups(path, HOST, writes=False)


def test_a_file_tool_is_refused_where_a_command_is():
    def rules(path: str) -> list[str]:
        return [refusal.rule for refusal in judge_file(path, HOST, RULES)]

    assert rules("/home/u/.claude/settings.json") == ["guard-file-write"]
    assert rules(".env") == ["secret-write"]
    assert rules("/home/u/repo/.git/hooks/pre-push") == ["git-file-write"]
    assert rules("/home/u/repo/src/a.py") == []
    assert rules("/home/u/repo/a.env") == []
    quiet = [replace(rule, mode="log") for rule in RULES]
    assert judge_file(".env", HOST, quiet) == ()
