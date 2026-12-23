"""Run a child process so that a timeout stops it and everything it started."""

import contextlib
import os
import signal
import subprocess


def run_group(cmd: list[str], *, timeout: float, **kwargs) -> subprocess.CompletedProcess:
    """`subprocess.run` that kills the child's whole process group on a timeout or interrupt.

    ghread runs gh as its own child, and a repo probe under `uv run` runs Python as one, so
    killing the direct child alone would leave the grandchild running.

    The child leads its own session, so a signal sent to cc-wait's process group does not
    reach it.

    Raises:
      subprocess.TimeoutExpired: the command outlived `timeout`; its group is already killed.
    """
    kwargs.pop("check", None)
    if kwargs.pop("capture_output", False):
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with subprocess.Popen(cmd, start_new_session=True, **kwargs) as proc:
        try:
            out, err = proc.communicate(timeout=timeout)
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
