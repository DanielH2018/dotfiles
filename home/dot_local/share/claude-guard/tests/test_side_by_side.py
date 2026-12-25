"""The log of the rewritten core's answers, driven through the hook's own command line."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from claude_guard import side_by_side
from claude_guard.core import syntax

PACKAGE = Path(__file__).resolve().parents[1]
FIELDS = {"time", "id", "tool", "hook", "core_decides", "new", "asks", "ms", "version"}
SECRET = "hunter2-do-not-log"


def call(command: str, **fields: object) -> str:
    event = {"tool_name": "Bash", "tool_use_id": "toolu_01Ab", "cwd": "/tmp"}
    return json.dumps(event | {"tool_input": {"command": command}} | fields)


@pytest.fixture
def home(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/settings.json").write_text("{}")
    return tmp_path


def run_hook(home: Path, stdin_text: str, *setup: str, switch: str = "1"):
    """The hook's stdout and how long it took. `setup` runs in its process first."""
    lines = ["from pathlib import Path", "from claude_guard import cli, side_by_side"]
    lines += ["from claude_guard.core import syntax", f"syntax.SHFMT = Path({str(syntax.SHFMT)!r})"]
    program = "\n".join([*lines, *setup, "cli.main(['pre-tool-use'])"])
    started = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-S", "-c", program],
        input=stdin_text,
        env={
            "HOME": str(home),
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": str(PACKAGE),
            "PYTHONDONTWRITEBYTECODE": "1",
            side_by_side.SWITCH: switch,
        },  # fmt: skip
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    return done.stdout, time.monotonic() - started


def logged(home: Path) -> dict:
    """The one line in the log, which the core's process writes after the hook has ended."""
    log = home / side_by_side.LOG
    deadline = time.monotonic() + 10
    while not (log.exists() and log.read_text().endswith("\n")):
        assert time.monotonic() < deadline, "nothing was logged"
        time.sleep(0.02)
    (line,) = log.read_text().splitlines()
    return json.loads(line)


@pytest.fixture(autouse=True)
def shfmt(monkeypatch):
    named = os.environ.get("CLAUDE_GUARD_TEST_SHFMT")
    deployed = Path.home() / ".local/share/claude-guard/claude_guard/core/shfmt"
    monkeypatch.setattr(syntax, "SHFMT", Path(named) if named else deployed)


def test_both_answers_are_logged_and_the_hooks_own_stands(home):
    stdin_text = call("pkill -f x")
    before, _ = run_hook(home, stdin_text, switch="")
    assert not (home / side_by_side.LOG).exists()
    after, _ = run_hook(home, stdin_text)
    line = logged(home)
    assert after == before != ""
    assert (line["hook"], line["new"]) == ("deny", ["kill-by-pattern"])
    assert (line["id"], line["tool"], {*line}) == ("toolu_01Ab", "Bash", FIELDS)


def test_a_file_tool_is_logged_too(home):
    target = str(home / ".claude/settings.json")
    run_hook(home, call("", tool_name="Edit", tool_input={"file_path": target}))
    assert logged(home)["hook"] == "deny"


CRASH = "raise ValueError(text)"
HANG = "import time; time.sleep(60)"


@pytest.mark.parametrize(("body", "error"), [(CRASH, "ValueError"), (HANG, "TimeoutError")])
def test_a_core_that_fails_or_hangs_leaves_the_answer_alone(home, body, error):
    stdin_text = call(f"pkill -f {SECRET}")
    before, _ = run_hook(home, stdin_text, switch="")
    broken = ["from claude_guard.core import policy", f"def broken(text, *_): {body}",
              "policy.judge = broken", "side_by_side.MAX_SECONDS = 1.5"]  # fmt: skip
    after, seconds = run_hook(home, stdin_text, *broken)
    assert after == before != ""
    assert seconds < 1.5
    line = logged(home)
    assert line["error"] == error
    assert "new" not in line


def test_a_log_that_cannot_be_written_leaves_the_answer_alone(home):
    (home / ".claude/logs").write_text("not a folder")
    before, _ = run_hook(home, call("pkill -f x"), switch="")
    assert run_hook(home, call("pkill -f x"))[0] == before != ""


@pytest.mark.parametrize(
    "stdin_text",
    [
        call(f"curl -H 'Authorization: {SECRET}' https://example.invalid"),
        call(f"TOKEN={SECRET} gh auth token"),
        call(f"if {SECRET}"),
        call("ls", cwd=f"/tmp/{SECRET}"),
        call("ls", tool_use_id=f"x {SECRET}"),
        call(
            "", tool_name="Write", tool_input={"file_path": f"/x/{SECRET}/.env", "content": SECRET}
        ),
    ],
)
def test_nothing_from_the_call_but_its_id_is_logged(home, stdin_text):
    line = side_by_side.record(stdin_text, None, {"HOME": str(home)})
    assert {*line} == FIELDS
    assert SECRET not in json.dumps(line)


def test_a_question_for_the_user_is_not_logged_as_a_refusal(home):
    stdin_text = call("gh variable set DEPLOY_HOLD --body none; pkill -f x")
    line = side_by_side.record(stdin_text, None, {"HOME": str(home)})
    assert line is not None
    assert (line["new"], line["asks"]) == (["kill-by-pattern"], ["deploy-variable"])


def test_only_the_owner_can_read_the_log(home):
    run_hook(home, call("ls"))
    logged(home)
    assert (home / side_by_side.LOG).stat().st_mode & 0o777 == 0o600


def test_a_tool_no_rule_reads_is_not_logged(home):
    assert side_by_side.record(call("ls", tool_name="Read"), None, {"HOME": str(home)}) is None
