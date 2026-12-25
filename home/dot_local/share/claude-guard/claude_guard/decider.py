"""Which guard judges a call: the rewritten core, or the rules in deny.py.

The core decides only where the file `decider` beside this module holds the word `core`. Where the
file is missing or holds anything else, deny.py decides. So deleting the file goes back to
deny.py on the next call, in every session, and needs no working guard and no Python.

The file sits inside the package folder for two reasons. The server repo's triage and Renovate
setups copy that folder before each run, so those agents follow the operator's choice. And
both guards refuse a session's write to it.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from claude_guard import protected_paths
from claude_guard.deny import NONE, Verdict, deny
from claude_guard.segment import parse

if TYPE_CHECKING:
    from claude_guard.core.policy import Refuse

PACKAGE = Path(__file__).parent
SETTING = PACKAGE / "decider"
SHIM = ".claude/hooks/guard-pre-tool-use.sh"
CORE = "core"

# A guard's answer on a shell command, from its text, folder, environment and whether it runs in
# the background. It raises what the guard raises.
type Guard = Callable[[str, str | None, Mapping[str, str], bool], Verdict]


def core_decides() -> bool:
    """Whether the setting names the core. guard-pre-tool-use.sh reads it the same way."""
    try:
        return SETTING.read_bytes().partition(b"\n")[0].strip(b" \t") == CORE.encode()
    except OSError:
        return False


def chosen() -> Guard:
    """The guard that decides. A caller asks once per call, so that one call never gets half its
    answer from each guard when the setting changes under it."""
    return core if core_decides() else deny_py


def deny_py(command: str, cwd: str | None, env: Mapping[str, str], _background: bool) -> Verdict:
    return deny(command, cwd, env)


def core(command: str, cwd: str | None, env: Mapping[str, str], background: bool) -> Verdict:
    return _merged(core_answers(command, cwd, env, background))


def file_verdict(path: str, cwd: str | None, env: Mapping[str, str]) -> Verdict:
    """The answer for a file tool writing `path`. The path list holds whichever guard decides,
    because it follows links and the core does not."""
    if protected_paths.protects_file(path, cwd or "", env.get("HOME", "")):
        return Verdict("deny", protected_paths.FILE_RULE, protected_paths.FILE_REASON)
    return _merged(core_file_answers(path, cwd, env)) if core_decides() else NONE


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


_REMOTE = re.compile(r"\b(?:ssh|scp|rsync)\b")
_ONLY_MENTIONS = re.compile(r"\s*(?:git(?!\s+-c)|gh|ghread|rg|grep)\s")
_WRITES_TEXT = re.compile(r"\s*cat\s")
_REDIRECT = re.compile(r"(?<!\d)\d*(?:&>>?|>>?[|&]?|<)\s*[^\s;|&()]+")
_SETTING_NAME = re.compile(r"\bdecider\b(?!\.py|[\w-])")


def _runs_choice(text: str) -> bool:
    """Whether `text` holds `claude-guard decider core`, whatever quotes or redirects it has."""
    text = re.sub(r"[\"'\\]", "", text.replace("\\\n", " ").replace("\n", " ; "))
    words = [word for word in _REDIRECT.sub(" ", text).split() if word != "--"]
    return any(
        verb == "decider"
        and re.match(r"core(?![\w-])", what)
        and re.search("claude[-_]guard", program)
        for program, verb, what in zip(words, words[1:], words[2:], strict=False)
    )


def _lets_core_decide(command: str) -> bool:
    """Whether a command in `command` would, or names the setting beside a call to another host."""
    segments = parse(command).segments
    remote = any(_REMOTE.search(s.text) for s in segments)
    for segment in segments:
        if _ONLY_MENTIONS.match(segment.text) or (not remote and _WRITES_TEXT.match(segment.text)):
            continue
        text = " ".join((segment.text, *segment.heredocs))
        names_setting = "claude_guard" in text and _SETTING_NAME.search(text)
        if _runs_choice(text) or (names_setting and _REMOTE.search(segment.text)):
            return True
    return not segments and _runs_choice(command)


def choice_verdict(command: str) -> Verdict:
    """A deny for text that would let the core decide, or that names another host's setting.
    `choose_core` refuses inside a session too, but a session can reach a host where it sees
    none. A commit message, a search or a note may name both. It is a check on text, so a
    command that hides the words gets past it."""
    if not any(_lets_core_decide(each) for each in (command, *parse(command).substitutions)):
        return NONE
    reason = "Blocked: only the user chooses which guard decides. Ask them to run it."
    return Verdict("deny", "guard-choice", reason)


# What a working core answers through the real hook. deny.py refuses a program held in a variable
# and the core does not, so that call shows which of them answered.
_UNKNOWN = {"command": '"$TOOL" --version'}
_SMOKE = (
    ("a refused command", "Bash", {"command": "sudo id"}, "deny"),
    ("an unreadable command", "Bash", {"command": "echo 'a"}, "deny"),
    ("an unknown command", "Bash", _UNKNOWN, None),
    ("a harmless command", "Bash", {"command": "mkdir -p build"}, None),
    ("a question", "Bash", {"command": "gh variable set DEPLOY_HOLD --body none"}, "ask"),
    ("a write to a password file", "Write", {"file_path": "/etc/shadow"}, "deny"),
)
# Claude Code stops the hook after 10 seconds and then runs the call unchecked.
_MAX_SECONDS = 9


def smoke(shim: Path, env: Mapping[str, str]) -> list[str]:
    """Runs `shim` on a copy of this package in which the core decides, then on the copy with the
    setting deleted, then on one that hangs. Returns what went wrong."""
    with tempfile.TemporaryDirectory(prefix="claude-guard-smoke-") as folder:
        # As deep as the installed package is, because a module reads its fifth parent folder.
        home = Path(folder, ".local/share/claude-guard")
        package = home / PACKAGE.name
        shutil.copytree(PACKAGE, package, ignore=shutil.ignore_patterns("__pycache__"))
        there = {**env, "CLAUDE_GUARD_HOME": str(home), "CLAUDE_GUARD_CORE_LOG": "0"}
        setting = package / SETTING.name
        setting.write_text(CORE)
        found = [
            (name, expected, _answer(shim, tool, tool_input, there))
            for name, tool, tool_input, expected in _SMOKE
        ]
        setting.unlink()
        found.append(("the way back to deny.py", "deny", _answer(shim, "Bash", _UNKNOWN, there)))
        setting.write_text(CORE)
        (package / "cli.py").write_text("import time\ntime.sleep(60)\n")
        hung = _answer(shim, "Bash", _UNKNOWN, there | {"CLAUDE_GUARD_TIMEOUT_S": "1"})
        found.append(("a judge that hangs", "deny", hung))
    return [f"{name}: expected {want}, got {got}" for name, want, got in found if want != got]


def _answer(
    shim: Path, tool: str, tool_input: Mapping[str, str], env: Mapping[str, str]
) -> str | None:
    """The hook's decision on one call, or None when it makes none."""
    event = {"tool_name": tool, "tool_input": tool_input, "cwd": env["HOME"]}
    event["permission_mode"] = "auto"
    try:
        done = subprocess.run(
            ["bash", str(shim)],
            input=json.dumps(event),
            env=dict(env),
            capture_output=True,
            text=True,
            timeout=_MAX_SECONDS,
            check=True,
        )
        printed = json.loads(done.stdout) if done.stdout.strip() else {}
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        return type(error).__name__
    return printed.get("hookSpecificOutput", {}).get("permissionDecision")


def choose_core(env: Mapping[str, str]) -> list[str]:
    """Lets the core decide on this host, unless `smoke` finds something wrong. Returns that.

    The installed hook then answers one call too, and the setting is taken back when it does
    not answer as the core. Inside a Claude session this refuses: the user picks the guard. A
    session's ssh call has no CLAUDECODE there, but no terminal either."""
    if env.get("CLAUDECODE") or not sys.stdin.isatty():
        return ["only the user can choose the guard, in their own terminal."]
    shim = Path(env["HOME"]) / SHIM
    if wrong := smoke(shim, env):
        return wrong
    fresh = SETTING.with_name(f"{SETTING.name}.{os.getpid()}")
    fresh.write_text(f"{CORE}\n")
    fresh.replace(SETTING)
    got: str | None = "no answer"
    try:
        got = _answer(shim, "Bash", _UNKNOWN, env)
    finally:
        if got is not None:
            SETTING.unlink()
    return [] if got is None else [f"the installed hook: expected None, got {got}"]
