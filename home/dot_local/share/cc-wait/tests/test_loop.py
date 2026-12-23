"""The loop under a fake clock: no real time passes and no file is watched."""

import io

from cc_wait import loop
from cc_wait.source import Description, ReadError, Reading


class Script:
    """A bound source that returns scripted readings, one per read."""

    def __init__(self, readings, terminal=None):
        self.readings = list(readings)
        self.terminal = terminal or {"done": 0, "failed": 1}
        self.reads = 0

    def describe(self):
        return Description(terminal=self.terminal, interval_s=10)

    def read(self):
        self.reads += 1
        item = self.readings.pop(0) if len(self.readings) > 1 else self.readings[0]
        if isinstance(item, Exception):
            raise item
        return item


def drive(bound, budget_s=100):
    """Run the loop with a clock that advances by each wait's timeout."""
    now = [0.0]
    out = io.StringIO()
    code = loop.run(
        bound,
        budget_s,
        lambda: "cc-wait thing 1",
        out=out,
        clock=lambda: now[0],
        wait_change=lambda _paths, timeout: now.__setitem__(0, now[0] + timeout),
        stamp=lambda: "T",
    )
    return code, out.getvalue().splitlines()


def test_a_terminal_state_ends_the_wait_with_its_own_code():
    bound = Script([Reading("running", "a"), Reading("running", "a"), Reading("failed", "boom")])
    code, lines = drive(bound)
    assert code == 1
    assert lines == ["T running: a", "WAIT: failed boom"]


class Digested(Script):
    def digest(self, reading):
        return f"why {reading.state}\n"


def test_a_source_s_digest_follows_the_verdict_line():
    code, lines = drive(Digested([Reading("failed", "boom")]))
    assert code == 1
    assert lines == ["WAIT: failed boom", "why failed"]


def test_the_budget_elapsing_exits_75_with_the_resume_command():
    code, lines = drive(Script([Reading("running")]), budget_s=25)
    assert code == 75
    assert lines[-1] == "WAIT: timeout still running after 25s; re-run: cc-wait thing 1"


def test_a_read_that_keeps_failing_gives_up_with_2():
    bound = Script([ReadError("no route")])
    code, lines = drive(bound, budget_s=1000)
    assert code == 2
    assert bound.reads == loop.MAX_READ_FAILURES
    assert "no route" in lines[-1]


def test_one_failed_read_is_retried_rather_than_ending_the_wait():
    code, _ = drive(Script([ReadError("blip"), Reading("done", "ok")]))
    assert code == 0


class Remote(Script):
    def describe(self):
        return Description(terminal=self.terminal, interval_s=10, remote=True)

    def __repr__(self):  # The cache key; every real bound source is a dataclass with one.
        return "Remote()"


def test_two_waits_on_one_remote_source_share_a_read(tmp_path):
    """The second waiter inside the interval reads the first one's result, not the API."""
    first, second = Remote([Reading("running")]), Remote([Reading("running")])
    for bound in (first, second):
        assert loop.run(bound, 0, lambda: "r", out=io.StringIO(), cache=tmp_path) == 75
    assert (first.reads, second.reads) == (1, 0)


def _wait_after_a_cached_done(tmp_path, second):
    """Run `second` after another waiter's `done` reading went into the cache."""
    assert (
        loop.run(Remote([Reading("done")]), 0, lambda: "r", out=io.StringIO(), cache=tmp_path) == 0
    )
    return loop.run(second, 0, lambda: "r", out=io.StringIO(), cache=tmp_path)


def test_a_cached_terminal_reading_a_fresh_read_confirms_is_clean(tmp_path):
    second = Remote([Reading("done")])
    assert _wait_after_a_cached_done(tmp_path, second) == 0
    assert second.reads == 1


def test_a_cached_terminal_reading_the_caller_undid_is_flagged(tmp_path):
    """dotfiles#1105: a `room` the caller has since filled must not end its next wait."""
    second = Remote([Reading("running")])
    assert _wait_after_a_cached_done(tmp_path, second) == 75
    assert second.reads == 1


def test_a_local_source_never_reads_through_the_cache(tmp_path):
    first, second = Script([Reading("done", "ok")]), Script([Reading("done", "ok")])
    for bound in (first, second):
        loop.run(bound, 100, lambda: "r", out=io.StringIO(), cache=tmp_path)
    assert (first.reads, second.reads) == (1, 1)
