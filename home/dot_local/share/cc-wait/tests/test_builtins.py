import os
import subprocess
import sys

import pytest

from cc_wait.builtins import BUILTINS, ExitSource, FileSource
from cc_wait.source import SourceError, validate


@pytest.fixture
def dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def file_wait(*args):
    bound = FileSource().bind([str(a) for a in args])
    validate(bound.describe())
    return bound


def test_file_a_matching_line_is_matched(tmp_path):
    log = tmp_path / "log"
    log.write_text("starting\nVERDICT: settled\n")
    reading = file_wait(log, "--match", "^VERDICT:", "--fail", "^Traceback").read()
    assert (reading.state, reading.detail) == ("matched", "VERDICT: settled")


def test_file_the_first_terminal_line_decides(tmp_path):
    log = tmp_path / "log"
    log.write_text("Traceback (most recent call last):\nVERDICT: settled\n")
    reading = file_wait(log, "--match", "^VERDICT:", "--fail", "^Traceback").read()
    assert reading.state == "failed"


def test_file_a_writer_that_exits_without_the_line_is_a_failure(tmp_path, dead_pid):
    log = tmp_path / "log"
    log.write_text("starting\n")
    reading = file_wait(log, "--match", "^VERDICT:", "--pid", dead_pid).read()
    assert reading.state == "writer-exited"


def test_file_a_missing_file_with_a_live_writer_is_still_waiting(tmp_path):
    # This process is the live writer, so pid_alive must answer True for the wait to stay open.
    reading = file_wait(tmp_path / "log", "--match", "^VERDICT:", "--pid", os.getpid()).read()
    assert reading.state == "waiting"


def test_file_without_a_way_to_see_failure_is_refused(tmp_path):
    with pytest.raises(SourceError, match="--fail, --pid"):
        FileSource().bind([str(tmp_path / "log"), "--match", "^done"])


@pytest.mark.parametrize(
    "path, hinted",
    [("tasks/bqh34hc0u.output", True), ("tasks/notes.log", False), ("bqh34hc0u.output", False)],
)
def test_file_refusing_a_command_output_names_the_task_wait(tmp_path, path, hinted):
    with pytest.raises(SourceError) as refused:
        FileSource().bind([str(tmp_path / path), "--match", "^done"])
    assert (f"cc-wait task {tmp_path / path}" in str(refused.value)) is hinted


def task_wait(tmp_path, text):
    output = tmp_path / "bqh34hc0u.output"
    output.write_text(text)
    bound = BUILTINS["task"].bind([str(output)])
    validate(bound.describe())
    return bound


@pytest.mark.parametrize(
    "text, state, detail",
    [
        ("ok\n[exited with code 0]\n", "succeeded", "exit code 0"),
        ("boom[exited with code 2]", "failed", "exit code 2"),
        (
            "waiting\n[exited with code 75]\n",
            "failed",
            "exit code 75: the command stopped with its own wait still open",
        ),
        ("half a line[killed]\n", "killed", "the harness stopped the command"),
    ],
)
def test_task_the_end_marker_decides(tmp_path, text, state, detail):
    bound = task_wait(tmp_path, "x" * 10_000 + text)
    reading = bound.read()
    assert (reading.state, reading.detail) == (state, detail)
    assert bound.describe().terminal[state] == (0 if state == "succeeded" else 1)


def test_task_a_marker_with_output_after_it_is_still_running(tmp_path):
    assert task_wait(tmp_path, "[exited with code 0]\nmore\n").read().state == "running"


@pytest.mark.parametrize("name", ["ac71d400e8b0be47d.output", "w72x7m7gd.output"])
def test_task_refuses_agent_and_workflow_output(tmp_path, name):
    with pytest.raises(SourceError, match="agent or a workflow"):
        BUILTINS["task"].bind([str(tmp_path / name)])


def exit_wait(rc_file, pid=None):
    args = ["--rc-file", str(rc_file)] + (["--pid", str(pid)] if pid else [])
    return ExitSource().bind(args)


def test_exit_a_zero_code_succeeded(tmp_path):
    (tmp_path / "rc").write_text("0\n")
    assert exit_wait(tmp_path / "rc").read().state == "succeeded"


def test_exit_a_non_zero_code_failed(tmp_path):
    (tmp_path / "rc").write_text("3\n")
    reading = exit_wait(tmp_path / "rc").read()
    assert (reading.state, reading.detail) == ("failed", "exit code 3")


def test_exit_a_dead_process_with_no_code_died(tmp_path, dead_pid):
    assert exit_wait(tmp_path / "rc", dead_pid).read().state == "died"


def test_exit_no_code_yet_is_running(tmp_path):
    assert exit_wait(tmp_path / "rc").read().state == "running"


def test_exit_an_empty_file_is_no_code_yet(tmp_path, dead_pid):
    """A shell's `> rc` creates the file before it writes the code."""
    (tmp_path / "rc").write_text("")
    assert exit_wait(tmp_path / "rc", os.getpid()).read().state == "running"
    assert exit_wait(tmp_path / "rc", dead_pid).read().state == "died"
