"""bin/guard-replay.py: what it counts, and which changed answers it lists."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import claude_guard

PACKAGE = Path(claude_guard.__file__).parent
SCRIPT = Path(__file__).resolve().parents[5] / "bin" / "guard-replay.py"
SHFMT = Path(
    os.environ.get("CLAUDE_GUARD_TEST_SHFMT")
    or Path.home() / ".local/share/claude-guard/claude_guard/core/shfmt"
)


def called(name: str, command: str, session: str, cwd: str, time: str = "2026-12-20") -> dict:
    part = {"type": "tool_use", "id": name, "name": "Bash", "input": {"command": command}}
    return {"sessionId": session, "cwd": cwd, "timestamp": time, "message": {"content": [part]}}


def stopped(name: str) -> dict:
    said = "PreToolUse:Bash hook error: Blocked"
    part = {"type": "tool_result", "tool_use_id": name, "is_error": True, "content": said}
    return {"message": {"content": [part]}}


@pytest.fixture
def replay(tmp_path):
    """Runs the script in a home that holds a guard and the given transcript, against a copy of
    the guard without its kill-by-pattern rule and its worktree check."""
    installed = tmp_path / ".local/share/claude-guard/claude_guard"
    changed = tmp_path / "changed/claude_guard"
    for copy in (installed, changed):
        shutil.copytree(PACKAGE, copy, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(SHFMT, installed / "core/shfmt")
    with (changed / "core/rules.py").open("a") as rules:
        rules.write('\nRULES = tuple(rule for rule in RULES if rule.id != "kill-by-pattern")\n')
    with (changed / "checks/worktree_escape.py").open("a") as check:
        check.write("\ndef verdict(command, cwd):\n    return None\n")

    def run(records: list[dict], *options: str) -> str:
        log = tmp_path / ".claude/projects/one/session.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text("".join(json.dumps(record) + "\n" for record in records))
        done = subprocess.run(
            [sys.executable, str(SCRIPT), str(changed.parent), *options],
            env={**os.environ, "HOME": str(tmp_path)}, capture_output=True, text=True,
        )  # fmt: skip
        assert done.returncode == 0, done.stderr
        return done.stdout

    return run


def test_it_lists_each_changed_answer_of_the_core_and_of_a_check_outside_it(replay, tmp_path):
    repo = tmp_path / "repo"
    worktree = repo / ".claude/worktrees/one"
    worktree.mkdir(parents=True)
    (repo / ".git").mkdir()
    (worktree / ".git").write_text(f"gitdir: {repo}/.git/worktrees/one\n")
    out = replay(
        [
            called("toolu_kill", "pkill -f server.py", "work", "/tmp"),
            stopped("toolu_kill"),
            called("toolu_escape", f"echo a > {repo}/file", "work", str(worktree)),
            called("toolu_same", "sudo ls", "work", "/tmp"),
        ]
    )
    assert "changed answers: 2, 2 of them in ordinary sessions" in out
    assert "toolu_kill  ordinary  deny kill-by-pattern -> silent" in out
    assert "toolu_escape  ordinary  deny worktree-escape -> silent" in out
    assert "1 calls     1 sessions     0 ran  deny kill-by-pattern  toolu_kill" in out
    assert "steering rules left out: 1 (33.33%)" in out
    assert "server.py" not in out


def test_a_session_about_the_guard_is_not_ordinary(replay):
    about = [called(f"toolu_{n}", "cat claude_guard/hook.py", "guard", "/tmp") for n in range(5)]
    out = replay([*about, called("toolu_kill", "pkill -f server.py", "guard", "/tmp")])
    assert "6 calls, 0 of them shell commands in ordinary sessions" in out
    assert "changed answers: 1, 0 of them in ordinary sessions" in out


def test_since_leaves_out_earlier_calls(replay):
    old = called("toolu_old", "pkill -f server.py", "work", "/tmp", "2026-11-30T10:00:00Z")
    out = replay([old, called("toolu_new", "ls", "work", "/tmp")], "--since", "2026-12-01")
    assert out.startswith("1 calls, 1 of them")
    assert "changed answers: 0" in out
