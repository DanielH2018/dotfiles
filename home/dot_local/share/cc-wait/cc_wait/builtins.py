"""The sources every repo gets: `file`, `task` and `exit` here, and those of `cc_wait.github`,
`cc_wait.systemd`, `cc_wait.k8s` and `cc_wait.clock`, all registered in BUILTINS.

`file` and `exit` require a way to see failure, not only success. `file` takes `--fail` or
`--pid`, and `exit` reads a recorded exit code, so neither can wait out its whole budget on a
writer that already died. `task` needs neither: the harness marks how a background command
ended at the end of its output file.
"""

import os
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path

from cc_wait import clock, github, k8s, systemd
from cc_wait.source import (
    BUDGET_ELAPSED,
    ArgParser,
    Description,
    ParsedSource,
    ReadError,
    Reading,
    SourceError,
)

# Output file names the harness gives a background command, a subagent and a workflow.
_COMMAND_OUTPUT = re.compile(r"b[a-z0-9]+\.output")
_UNMARKED_OUTPUT = re.compile(r"(a[0-9a-f]{16}|w[a-z0-9]{8})\.output")
# The harness's closing marker. It can follow the command's last text with no newline between.
_END_MARKER = re.compile(r"\[(?:exited with code (-?\d+)|killed)\]\Z")
_TAIL_BYTES = 4096


def _pid_alive_windows(pid: int) -> bool:
    """Windows has no signal 0: os.kill(pid, 0) there terminates the process, so ask the
    kernel for its exit status instead. STILL_ACTIVE (259) means it has not exited."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        # Access denied means it exists under another user; anything else means it is gone.
        return ctypes.get_last_error() == 5
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return code.value == 259
    finally:
        kernel32.CloseHandle(handle)


def pid_alive(pid: int) -> bool:
    """Whether a process with `pid` exists. Signal 0 checks without delivering anything."""
    if sys.platform == "win32":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # It exists and belongs to another user.
        return True
    return True


@dataclass(frozen=True)
class FileWait:
    path: Path
    match: re.Pattern | None
    fail: re.Pattern | None
    pid: int | None

    def describe(self) -> Description:
        terminal = {"matched" if self.match else "present": 0}
        if self.fail:
            terminal["failed"] = 1
        if self.pid is not None:
            terminal["writer-exited"] = 1
        return Description(terminal=terminal, watch=(str(self.path),), interval_s=5.0)

    def read(self) -> Reading:
        # The writer's liveness is read BEFORE the file, so a line it wrote just before it
        # exited is always seen: the order rules out reporting writer-exited over a match.
        writer_alive = self.pid is None or pid_alive(self.pid)
        found = self._scan()
        if found:
            return found
        if not writer_alive:
            return Reading("writer-exited", f"pid {self.pid} exited with no matching line")
        return Reading("waiting" if self.match else "absent", str(self.path))

    def _scan(self) -> Reading | None:
        if not self.match:
            return Reading("present", str(self.path)) if self.path.exists() else None
        try:
            text = self.path.read_text(errors="replace")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ReadError(f"cannot read {self.path}: {exc}") from exc
        # The first line to match either pattern decides, as it would for a reader of the log.
        for line in text.splitlines():
            if self.fail and self.fail.search(line):
                return Reading("failed", line.strip())
            if self.match.search(line):
                return Reading("matched", line.strip())
        return None


class FileSource(ParsedSource):
    name = "file"
    summary = "a path appears, or a line matching --match is written to it"

    def parser(self) -> ArgParser:
        parser = ArgParser(prog="cc-wait file", add_help=False)
        parser.add_argument("path")
        parser.add_argument("--match", help="success: a line matching this regex")
        parser.add_argument("--fail", help="failure: a line matching this regex")
        parser.add_argument("--pid", type=int, help="failure: this writer exits first")
        return parser

    def bind(self, args: list[str]) -> FileWait:
        parser = self.parser()
        ns = parser.parse_args(args)
        if ns.fail is None and ns.pid is None:
            message = "give --fail, --pid or both: a wait must be able to see its writer fail"
            path = Path(ns.path)
            if path.parent.name == "tasks" and _COMMAND_OUTPUT.fullmatch(path.name):
                command = shlex.join(["cc-wait", "task", ns.path])
                message += f"\nfor a background command's output, run: {command}"
            parser.error(message)
        if ns.fail is not None and ns.match is None:
            parser.error("--fail reads lines, so it needs --match for the success line")
        try:
            match = re.compile(ns.match) if ns.match is not None else None
            fail = re.compile(ns.fail) if ns.fail is not None else None
        except re.error as exc:
            raise SourceError(f"cc-wait file: bad regex: {exc}") from exc
        return FileWait(Path(ns.path), match, fail, ns.pid)


@dataclass(frozen=True)
class TaskWait:
    path: Path

    def describe(self) -> Description:
        return Description(
            terminal={"succeeded": 0, "failed": 1, "killed": 1},
            watch=(str(self.path),),
            interval_s=5.0,
        )

    def read(self) -> Reading:
        try:
            with self.path.open("rb") as handle:
                size = handle.seek(0, os.SEEK_END)
                handle.seek(max(0, size - _TAIL_BYTES))
                tail = handle.read(_TAIL_BYTES).decode(errors="replace")
        except FileNotFoundError:
            return Reading("absent", str(self.path))
        except OSError as exc:
            raise ReadError(f"cannot read {self.path}: {exc}") from exc
        marker = _END_MARKER.search(tail.rstrip())
        if not marker:
            return Reading("running", str(self.path))
        code = marker.group(1)
        if code is None:
            return Reading("killed", "the harness stopped the command")
        if int(code) == 0:
            return Reading("succeeded", "exit code 0")
        detail = f"exit code {code}"
        if int(code) == BUDGET_ELAPSED:
            detail += ": the command stopped with its own wait still open"
        return Reading("failed", detail)


class TaskSource(ParsedSource):
    name = "task"
    summary = "a background command ends: exit code 0 (0), any other code or killed (1)"

    def parser(self) -> ArgParser:
        parser = ArgParser(prog="cc-wait task", add_help=False)
        parser.add_argument("output_file", help="the output file of a background command")
        return parser

    def bind(self, args: list[str]) -> TaskWait:
        parser = self.parser()
        path = Path(parser.parse_args(args).output_file)
        if _UNMARKED_OUTPUT.fullmatch(path.name):
            parser.error(
                f"{path.name} is the output of an agent or a workflow, which gets no end marker; "
                "wait for its task notification"
            )
        return TaskWait(path)


@dataclass(frozen=True)
class ExitWait:
    rc_file: Path
    pid: int | None

    def describe(self) -> Description:
        return Description(
            terminal={"succeeded": 0, "failed": 1, "died": 1},
            watch=(str(self.rc_file),),
            interval_s=5.0,
        )

    def read(self) -> Reading:
        # Liveness first, then the file, for the same reason as FileWait.read: a process
        # writes its code and then exits, so a dead pid with no code means it was killed.
        alive = self.pid is None or pid_alive(self.pid)
        try:
            raw = self.rc_file.read_text().strip()
        except FileNotFoundError:
            raw = ""
        except OSError as exc:
            raise ReadError(f"cannot read {self.rc_file}: {exc}") from exc
        # A shell's `> rc` creates the file before the code is written, so empty is no code yet.
        if not raw:
            if not alive:
                return Reading("died", f"pid {self.pid} exited without writing {self.rc_file}")
            return Reading("running", str(self.rc_file))
        if raw == "0":
            return Reading("succeeded", "exit code 0")
        return Reading("failed", f"exit code {raw}")


class ExitSource(ParsedSource):
    name = "exit"
    summary = (
        "a process records its exit code in --rc-file (and --pid, if given, is alive until then)"
    )

    def parser(self) -> ArgParser:
        parser = ArgParser(prog="cc-wait exit", add_help=False)
        parser.add_argument("--rc-file", required=True)
        parser.add_argument("--pid", type=int, help="the process that writes --rc-file")
        return parser

    def bind(self, args: list[str]) -> ExitWait:
        ns = self.parser().parse_args(args)
        return ExitWait(Path(ns.rc_file), ns.pid)


BUILTINS = {
    source.name: source
    for source in (
        FileSource(),
        TaskSource(),
        ExitSource(),
        github.PrSource(),
        github.CiSource(),
        systemd.UnitSource(),
        k8s.RolloutSource(),
        k8s.FieldSource(),
        clock.TimeSource(),
    )
}
