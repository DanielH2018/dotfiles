"""Logs what the rewritten core would answer beside what the hook did answer.

It runs only where CLAUDE_GUARD_CORE_LOG is "1", and only after the hook has printed its answer.
The core then runs in a process of its own, so nothing it does can change or delay that answer.

A line holds the call's id, both answers, the time and the core's version. It never holds the
command, a path or an error's message, because any of those can carry a secret. The transcript
has the command under the same id.
"""

import json
import os
import re
import signal
import sys
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

from claude_guard.event import PreToolUseEvent, parse

if TYPE_CHECKING:
    from claude_guard.core.policy import Refuse

SWITCH = "CLAUDE_GUARD_CORE_LOG"
LOG = ".claude/logs/guard-core.jsonl"
MAX_SECONDS = 2.0
TOOLS = ("Bash", "Edit", "Write", "NotebookEdit")


def log_core_answer(stdin_text: str, answer: str | None, env: Mapping[str, str]) -> None:
    """Starts the core on the call in `stdin_text`, which the hook answered with `answer`.

    Returns at once and never raises."""
    if env.get(SWITCH) != "1" or not hasattr(os, "fork"):
        return
    try:
        sys.stdout.flush()
        if os.fork():
            return
    except OSError:
        return
    try:
        _leave_the_hook()
        signal.signal(signal.SIGALRM, _out_of_time)
        signal.setitimer(signal.ITIMER_REAL, MAX_SECONDS)
        line = record(stdin_text, answer, env)
        signal.setitimer(signal.ITIMER_REAL, 0)
        _append(Path(env["HOME"]) / LOG, line)
    finally:
        os._exit(0)


def record(stdin_text: str, answer: str | None, env: Mapping[str, str]) -> dict[str, object] | None:
    """The line for one call, or None for a call that no rule reads."""
    event = parse(stdin_text)
    if event is None or event.tool_name not in TOOLS:
        return None
    call = event.tool_use_id or ""
    line: dict[str, object] = {
        "time": datetime.now(UTC).isoformat(timespec="seconds"),
        "id": call if re.fullmatch(r"\w{1,64}", call, re.ASCII) else None,
        "tool": event.tool_name,
        "old": _decision(answer),
    }
    started = time.perf_counter()
    try:
        answers = _core_answers(event, env)
        line["new"] = [answer.rule for answer in answers if not answer.ask]
        line["asks"] = [answer.rule for answer in answers if answer.ask]
    except Exception as error:
        line["error"] = type(error).__name__
    line["ms"] = round((time.perf_counter() - started) * 1000, 1)
    line["version"] = _version()
    return line


def _core_answers(event: PreToolUseEvent, env: Mapping[str, str]) -> tuple[Refuse, ...]:
    """The core's refusals of the call, and its questions about it."""
    # Loaded here because the hook itself has no use for the core until it decides.
    from claude_guard.core.facts import Facts
    from claude_guard.core.policy import judge, judge_file
    from claude_guard.core.rules import RULES

    home = env["HOME"]
    if event.bash and event.tool_name == "Bash":
        facts = Facts(home, event.cwd or home, event.bash.run_in_background)
        return judge(event.bash.command, facts, RULES)
    path = event.tool_input.get("file_path") or event.tool_input.get("notebook_path")
    facts = Facts(home, event.cwd or home)
    return judge_file(str(path), facts, RULES) if path else ()


def _decision(answer: str | None) -> str:
    """The hook's answer: "deny", "ask", "allow" or "none"."""
    if not answer:
        return "none"
    decided = json.loads(answer).get("hookSpecificOutput", {}).get("permissionDecision")
    return decided if decided in ("deny", "ask", "allow") else "none"


def _version() -> str:
    """A digest of the core's code, which tells two versions' lines apart."""
    code = sorted((Path(__file__).parent / "core").glob("*.py"))
    return sha256(b"".join(path.read_bytes() for path in code)).hexdigest()[:12]


def _leave_the_hook() -> None:
    """Gives up the hook's process group and output, which the hook's caller waits on."""
    os.setsid()
    nothing = os.open(os.devnull, os.O_RDWR)
    for descriptor in (0, 1, 2):
        os.dup2(nothing, descriptor)


def _out_of_time(*_: object) -> None:
    raise TimeoutError


def _append(log: Path, line: dict[str, object] | None) -> None:
    if line is None:
        return
    log.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.write(descriptor, (json.dumps(line) + "\n").encode())
