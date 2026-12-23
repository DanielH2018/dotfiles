"""Running the wrapped command: the subprocess call and the environment it gets.

Every runner goes through run() rather than subprocess directly, so the timeout
and the colour handling below are decided once. The tests replace this module's
run to capture the argv a runner built without executing it, which only works
while callers reach it as `process.run` — a `from process import run` would bind
the original and miss the replacement.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys

# Ten minutes, which no suite tq is put in front of comes close to. TQ_TIMEOUT=0
# disables the kill for the one that legitimately does.
TIMEOUT = int(os.environ.get("TQ_TIMEOUT") or 600)


def _text(raw):
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace")
    return raw or ""


def _descendants(pid):
    """Every live descendant of `pid`, or none where the table cannot be read."""
    try:
        table = subprocess.run(
            ["ps", "-A", "-o", "pid=", "-o", "ppid="],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    children = {}
    for row in table.splitlines():
        child, parent = map(int, row.split())
        children.setdefault(parent, []).append(child)
    found = []
    queue = [pid]
    while queue:
        started = children.get(queue.pop(), [])
        found += started
        queue += started
    return found


def _stop_tree(proc):
    """Kill the child and everything it started.

    The table is read while the child is alive, because a process whose parent
    has died is reparented and can no longer be traced to this run.
    """
    for pid in _descendants(proc.pid):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    proc.kill()


def run(argv, env):
    """The finished process, plus whether it had to be killed for running long.

    A hung runner is the one failure tq used to handle worse than no tq at all:
    the digest is built after the process exits, so a suite that never exits
    produced no output whatsoever, where the bare runner would at least have
    streamed what it managed first.
    """
    with subprocess.Popen(
        argv,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=TIMEOUT or None)
        except subprocess.TimeoutExpired as expired:
            _stop_tree(proc)
            if sys.platform == "win32":
                # The exception carries no output there.
                stdout, stderr = proc.communicate()
            else:
                # Not communicate(): a process that escaped the kill can hold the
                # pipe open for as long as it lives.
                proc.wait()
                stdout, stderr = expired.stdout, expired.stderr
            # The partial output arrives as bytes even under text=True. 124 is what
            # timeout(1) reports, so a caller reading tq's status has something it
            # already recognises.
            return subprocess.CompletedProcess(
                argv, 124, _text(stdout), _text(stderr)
            ), True
        except:
            proc.kill()
            raise
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr), False


def plain_env():
    """Colour off, by both mechanisms. A FORCE_COLOR in the ambient environment
    makes runners emit ANSI even when stdout is a file, and the two runners
    disagree on precedence — pytest lets NO_COLOR win, node lets FORCE_COLOR
    win — so the only portable answer is to drop FORCE_COLOR outright. It is
    not cosmetic: node's coloured assertion diff marks actual-vs-expected with
    colour *only*, so stripping ANSI from it silently merges the two values."""
    env = os.environ.copy()
    env.pop("FORCE_COLOR", None)
    env["NO_COLOR"] = "1"
    # Leaked into a nested run — tq invoked from inside a test — this makes
    # `node --test` collect nothing and exit 0, which reads as a clean pass.
    env.pop("NODE_TEST_CONTEXT", None)
    # json_target() has already read TQ_JSON by the time the runner starts, so no
    # child needs it, and a nested tq inheriting it writes its own record over
    # this run's. When the path is relative the nested run does not even get that
    # far: it resolves against the inner cwd, and tq dies on the missing
    # directory instead of reporting the tests it just ran.
    env.pop("TQ_JSON", None)
    return env
