"""`systemd` against a fake `systemctl show`: unit properties in, a state out."""

import functools
import io
import os
import shlex
import subprocess
import sys

import pytest

from cc_wait import cli, systemd
from cc_wait.source import ReadError, SourceError, validate

ONESHOT = {"Type": "oneshot", "RemainAfterExit": "no", "LoadState": "loaded"}
SIMPLE = {"Type": "simple", "RemainAfterExit": "no", "LoadState": "loaded"}


def show(props: dict[str, str], calls: list | None = None):
    """A runner printing `props` as `systemctl show` does: Key=Value, in its own order."""

    def run(cmd, **_kwargs):
        if calls is not None:
            calls.append(cmd)
        text = "".join(f"{k}={v}\n" for k, v in reversed(list(props.items())))
        return subprocess.CompletedProcess(cmd, 0, text, "")

    return run


def read(props, **kwargs):
    wait = systemd.UnitWait("tick.service", kwargs.get("user", False), show(props))
    validate(wait.describe())
    return wait.read()


def test_a_oneshot_that_ran_cleanly_succeeded_and_says_when():
    props = {
        **ONESHOT,
        "ActiveState": "inactive",
        "SubState": "dead",
        "Result": "success",
        "StateChangeTimestamp": "Sun 2026-10-04 17:40:01 UTC",
        "ExecMainStartTimestamp": "Sun 2026-10-04 17:39:12 UTC",
        "ExecMainExitTimestamp": "Sun 2026-10-04 17:40:01 UTC",
    }
    reading = read(props)
    assert reading.state == "succeeded"
    assert "17:40:01" in reading.detail


def test_a_oneshot_that_never_ran_is_not_a_clean_run():
    """Measured on apt-daily-upgrade.service: loaded, never run, Result=success."""
    props = {
        **ONESHOT,
        "ActiveState": "inactive",
        "SubState": "dead",
        "Result": "success",
        "StateChangeTimestamp": "Sun 2026-10-04 15:51:10 UTC",
        "ExecMainStartTimestamp": "",
    }
    reading = read(props)
    assert reading.state == "stopped"
    assert "has not run" in reading.detail


# What `systemctl show` prints once systemd has unloaded a oneshot, measured on user units. A
# not-found unit reads CollectMode=inactive whatever mode it ran with.
UNLOADED = {
    "ActiveState": "inactive",
    "SubState": "dead",
    "Result": "success",
    "ExecMainStartTimestamp": "",
}
TRANSIENT_GONE = {**UNLOADED, "LoadState": "not-found", "Type": "", "CollectMode": "inactive"}


def read_twice(before, after, collect="inactive"):
    """A wait that has read `before` as running and reads `after` next."""
    reads = [show({**ONESHOT, "CollectMode": collect, **props}) for props in (before, after)]
    wait = systemd.UnitWait("tick.service", False, lambda cmd, **kw: reads.pop(0)(cmd, **kw))
    assert wait.read().state == "running"
    return wait


@pytest.mark.parametrize("after", [UNLOADED, TRANSIENT_GONE], ids=["unit-file", "transient"])
@pytest.mark.parametrize(
    ("collect", "state", "detail"),
    [
        ("inactive", "succeeded", "unloaded it"),
        # A failed run is unloaded too, and then reads Result=success.
        ("inactive-or-failed", "stopped", "lost its result"),
    ],
)
def test_a_oneshot_unloaded_during_the_wait_is_judged_by_what_the_wait_saw(
    collect, state, detail, after
):
    reading = read_twice({"ActiveState": "activating"}, after, collect).read()
    assert reading.state == state
    assert detail in reading.detail


def test_a_oneshot_only_ever_queued_is_not_a_run():
    """A queued job can be cancelled before the unit starts."""
    reading = read_twice({"ActiveState": "inactive", "Job": "7"}, UNLOADED).read()
    assert reading.state == "stopped"
    assert "has not run" in reading.detail


def test_a_service_that_vanished_while_starting_is_not_a_clean_run():
    """Only a oneshot ends by exiting; a notify service that is gone did not stay up."""
    with pytest.raises(ReadError, match="not-found"):
        read_twice({"Type": "notify", "ActiveState": "activating"}, TRANSIENT_GONE).read()


@pytest.mark.parametrize(
    ("collect", "after", "expected"),
    [
        ("inactive", UNLOADED, (0, "succeeded")),
        ("inactive", TRANSIENT_GONE, (0, "succeeded")),
        ("inactive-or-failed", TRANSIENT_GONE, (1, "stopped")),
    ],
)
def test_a_resumed_wait_remembers_that_the_unit_ran(
    tmp_path, monkeypatch, collect, after, expected
):
    """The unit is mid-run when the budget elapses, and unloaded before the resume reads it."""
    running = {**ONESHOT, "ActiveState": "activating", "CollectMode": collect}
    unloaded = {**ONESHOT, "CollectMode": collect, **after}
    monkeypatch.setattr(systemd.shutil, "which", lambda _name: "/usr/bin/systemctl")
    unit_wait = systemd.UnitWait

    def wait(argv, props):
        out = io.StringIO()
        fake = functools.partial(unit_wait, run=show(props))
        monkeypatch.setattr(systemd, "UnitWait", fake)
        code = cli.main(argv, out=out, cwd=tmp_path, env={})
        return code, out.getvalue().splitlines()[-1]

    code, line = wait(["systemd", "tick.service", "--budget", "0.01"], running)
    assert code == 75
    resume = shlex.split(line.partition("re-run: ")[2])
    code, line = wait(resume[1:], unloaded)
    assert (code, line.split()[1]) == expected


def test_a_queued_start_job_keeps_an_inactive_unit_running():
    """Right after `systemctl start --no-block`, only Job= says a run is coming."""
    props = {
        **ONESHOT,
        "ActiveState": "inactive",
        "SubState": "dead",
        "Result": "success",
        "Job": "148153",
    }
    assert read(props).state == "running"


def test_a_failed_unit_fails_with_its_result():
    props = {**ONESHOT, "ActiveState": "failed", "SubState": "failed", "Result": "exit-code"}
    reading = read(props)
    assert reading.state == "failed"
    assert "exit-code" in reading.detail


def test_an_auto_restart_after_a_failure_is_still_running():
    props = {
        **SIMPLE,
        "ActiveState": "activating",
        "SubState": "auto-restart",
        "Result": "exit-code",
    }
    assert read(props).state == "running"


def test_a_service_that_came_up_is_active():
    props = {**SIMPLE, "ActiveState": "active", "SubState": "running", "Result": "success"}
    assert read(props).state == "active"


def test_a_service_that_should_stay_up_but_is_inactive_is_stopped():
    props = {**SIMPLE, "ActiveState": "inactive", "SubState": "dead", "Result": "success"}
    assert read(props).state == "stopped"


def test_a_missing_unit_is_not_read_as_a_clean_run():
    """Measured: systemctl show of a missing unit prints ActiveState=inactive, Result=success."""
    props = {
        "LoadState": "not-found",
        "ActiveState": "inactive",
        "Result": "success",
        "Type": "oneshot",
    }
    with pytest.raises(ReadError, match="not-found"):
        read(props)


@pytest.mark.skipif(sys.platform == "win32", reason="systemd is Linux-only")
def test_user_asks_the_user_manager():
    calls: list = []
    systemd.UnitWait("x.service", True, show({**SIMPLE, "ActiveState": "active"}, calls)).read()
    assert calls[0][:3] == ["systemctl", "--user", "show"]


@pytest.mark.skipif(sys.platform == "win32", reason="systemd is Linux-only")
def test_a_user_wait_finds_the_bus_when_the_session_has_no_runtime_dir(monkeypatch):
    """Measured: a bridge session has no XDG_RUNTIME_DIR, and systemctl --user then fails."""
    runtime = f"/run/user/{os.getuid()}"
    monkeypatch.setattr(systemd.os.path, "isdir", lambda path: path == runtime)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    seen: dict = {}

    def run(cmd, **kwargs):
        seen.update(kwargs)
        return show({**SIMPLE, "ActiveState": "active"})(cmd)

    systemd.UnitWait("x.service", True, run).read()
    assert seen["env"]["XDG_RUNTIME_DIR"] == runtime
    assert systemd.user_env({"XDG_RUNTIME_DIR": "/run/user/7"}) is None


def test_bind_refuses_a_name_systemctl_would_read_as_an_option():
    with pytest.raises(SourceError, match="not a unit name"):
        systemd.UnitSource().bind(["--", "--now"])
