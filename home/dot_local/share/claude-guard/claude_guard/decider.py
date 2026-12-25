"""Which guard judges a call: the rewritten core, or the rules in deny.py.

The core decides only where the file `decider` beside this module holds the word `core`. Where the
file is missing or holds anything else, deny.py decides. So deleting the file goes back to
deny.py on the next call, in every session, and needs no working guard and no Python.

The file sits inside the package folder for two reasons. The server repo's triage and Renovate
setups copy that folder, so those agents follow the operator's choice. And both guards refuse
a session's write to it.
"""

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from claude_guard import protected_paths
from claude_guard.deny import NONE, Verdict, deny

if TYPE_CHECKING:
    from claude_guard.core.policy import Refuse

PACKAGE = Path(__file__).parent
SETTING = PACKAGE / "decider"
SHIM = ".claude/hooks/guard-pre-tool-use.sh"
CORE = "core"


def core_decides() -> bool:
    try:
        return SETTING.read_text().strip() == CORE
    except OSError, ValueError:
        return False


def verdict(command: str, cwd: str | None, env: Mapping[str, str], background: bool) -> Verdict:
    """The deciding guard's answer for a shell call. Raises what that guard raises."""
    if core_decides():
        return _merged(core_answers(command, cwd, env, background))
    return deny(command, cwd, env)


def file_verdict(path: str, cwd: str | None, env: Mapping[str, str]) -> Verdict:
    """The deciding guard's answer for a file tool writing `path`."""
    if core_decides():
        return _merged(core_file_answers(path, cwd, env))
    if protected_paths.protects_file(path, cwd or "", env.get("HOME", "")):
        return Verdict("deny", protected_paths.FILE_RULE, protected_paths.FILE_REASON)
    return NONE


def withheld(command: str, cwd: str | None, env: Mapping[str, str]) -> Verdict:
    """What deny.py says against approving `command` while the core decides.

    The core only refuses or stays silent, so a call it is silent on goes on to whoever
    approves calls. Those checks were written behind deny.py, and would approve commands
    that only deny.py stops. NONE while deny.py decides, because `verdict` has asked it."""
    return deny(command, cwd, env) if core_decides() else NONE


def core_answers(
    command: str, cwd: str | None, env: Mapping[str, str], background: bool
) -> tuple[Refuse, ...]:
    from claude_guard.core.facts import Facts
    from claude_guard.core.policy import judge
    from claude_guard.core.rules import RULES

    return judge(command, Facts(env["HOME"], cwd or env["HOME"], background), RULES)


def core_file_answers(path: str, cwd: str | None, env: Mapping[str, str]) -> tuple[Refuse, ...]:
    from claude_guard.core.facts import Facts
    from claude_guard.core.policy import judge_file
    from claude_guard.core.rules import RULES

    return judge_file(path, Facts(env["HOME"], cwd or env["HOME"]), RULES)


def _merged(answers: tuple[Refuse, ...]) -> Verdict:
    """One verdict from the core's answers. A refusal beats a question."""
    kind = "ask" if all(answer.ask for answer in answers) else "deny"
    told = [answer for answer in answers if answer.ask == (kind == "ask")]
    if not told:
        return NONE
    return Verdict(kind, told[0].rule, "\n".join(answer.message for answer in told))


# What a working core answers through the real hook, and what deny.py answers once the file is
# gone. deny.py refuses a program held in a variable and the core does not, so that call shows
# which of them answered.
_UNKNOWN = {"command": '"$TOOL" --version'}
_SMOKE = (
    ("a refused command", "Bash", {"command": "sudo id"}, "deny"),
    ("an unreadable command", "Bash", {"command": "echo 'a"}, "deny"),
    ("an unknown command", "Bash", _UNKNOWN, None),
    ("a harmless command", "Bash", {"command": "mkdir -p build"}, None),
    ("a write to a password file", "Write", {"file_path": "/etc/shadow"}, "deny"),
)


def smoke(shim: Path, env: Mapping[str, str]) -> list[str]:
    """Runs `shim` on a copy of this package in which the core decides, then on the same copy
    with the file deleted. Returns what went wrong, which is nothing when both work."""
    wrong = []
    with tempfile.TemporaryDirectory(prefix="claude-guard-smoke-") as folder:
        package = Path(folder) / PACKAGE.name
        shutil.copytree(PACKAGE, package, ignore=shutil.ignore_patterns("__pycache__"))
        there = {**env, "CLAUDE_GUARD_HOME": folder, "CLAUDE_GUARD_CORE_LOG": "0"}
        setting = package / SETTING.name
        setting.write_text(CORE)
        for name, tool, tool_input, expected in _SMOKE:
            answered = _answer(shim, tool, tool_input, there)
            if answered != expected:
                wrong.append(f"{name}: expected {expected}, got {answered}")
        setting.unlink()
        if (answered := _answer(shim, "Bash", _UNKNOWN, there)) != "deny":
            wrong.append(f"the way back to deny.py: expected deny, got {answered}")
    return wrong


def _answer(
    shim: Path, tool: str, tool_input: Mapping[str, str], env: Mapping[str, str]
) -> str | None:
    """The hook's decision on one call, or None when it makes none."""
    event = {"tool_name": tool, "tool_input": tool_input, "cwd": env["HOME"]}
    try:
        done = subprocess.run(
            ["bash", str(shim)],
            input=json.dumps(event),
            env=dict(env),
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        printed = json.loads(done.stdout) if done.stdout.strip() else {}
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        return type(error).__name__
    return printed.get("hookSpecificOutput", {}).get("permissionDecision")


def choose_core(env: Mapping[str, str]) -> list[str]:
    """Lets the core decide on this host, unless `smoke` finds something wrong. Returns that."""
    wrong = smoke(Path(env["HOME"]) / SHIM, env)
    if not wrong:
        fresh = SETTING.with_name(f"{SETTING.name}.{os.getpid()}")
        fresh.write_text(f"{CORE}\n")
        fresh.replace(SETTING)
    return wrong
