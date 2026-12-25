"""Shows what claude-guard says about this host's recorded tool calls.

    uv run --no-project --managed-python --python 3.15 bin/guard-replay.py \\
        [<changed folder>] [--since YYYY-MM-DD]

The calls come from the transcripts under ~/.claude/projects. The installed guard judges
each one, with the core deciding. A changed folder is one that holds a `claude_guard/`,
such as a worktree's home/dot_local/share/claude-guard. With one, the script also lists
each call that the changed guard answers differently.

No recorded command runs, and nothing is written. The output names calls by ID and never
shows a command. It leaves out deny.py, the chezmoi apply guard, and the checks that
read a call's sandbox flag, its agent or the state of a git checkout. A check that reads
the disk reads it as it is today, so the check for writes outside a worktree is silent
on a call from a worktree that is gone.
"""

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from multiprocessing import Pool
from pathlib import Path

INSTALLED = Path.home() / ".local/share/claude-guard"
FILE_TOOLS = ("Edit", "Write", "NotebookEdit")
# A session about the guard is full of commands made up to test it. An ordinary session
# edited no guard file and named the guard in fewer calls than this.
GUARD_CALLS = 5
NAMES_GUARD = re.compile(r"claude_guard|claude-guard|deny\.py|guard-core")
STOPPED = re.compile(
    r"PreToolUse:\w+ hook error|Permission (?:to use|for this)|The user doesn't want|"
    r"(?:Error: )?Blocked"
)
# Rules that only name a better tool.
STEERS = {"use-ghread", "wait-by-hand", "kill-by-pattern"}


@dataclass
class Call:
    id: str
    tool: str
    text: str
    background: bool
    cwd: str
    time: str
    session: str
    ran: bool = True
    ordinary: bool = True


def parts() -> Iterator[tuple[dict, dict]]:
    """Every tool call and result in the transcripts, each with its record."""
    for path in sorted(Path.home().glob(".claude/projects/**/*.jsonl")):
        with path.open(errors="replace") as lines:
            for line in lines:
                if '"tool_use"' not in line and '"tool_result"' not in line:
                    continue
                try:
                    record = json.loads(line)
                    content = record["message"]["content"]
                except (ValueError, KeyError, TypeError):
                    continue
                if isinstance(content, list):
                    yield from (
                        (record, part) for part in content if isinstance(part, dict)
                    )


def recorded() -> list[Call]:
    """Each recorded command and file edit, once per call ID."""
    calls: dict[str, Call] = {}
    stopped = set()
    for record, part in parts():
        given = part.get("input")
        if part.get("type") == "tool_use" and isinstance(given, dict):
            tool = part.get("name")
            if tool == "Bash":
                text = given.get("command")
            elif tool in FILE_TOOLS:
                text = given.get("file_path") or given.get("notebook_path")
            else:
                continue
            if isinstance(text, str) and part["id"] not in calls:
                calls[part["id"]] = Call(
                    part["id"],
                    tool,
                    text,
                    background=given.get("run_in_background") is True,
                    cwd=record.get("cwd") or str(Path.home()),
                    time=record.get("timestamp") or "",
                    session=record.get("sessionId") or "",
                )
        elif part.get("type") == "tool_result" and part.get("is_error") is True:
            body = part.get("content")
            if isinstance(body, list):
                body = " ".join(
                    str(b.get("text", "")) for b in body if isinstance(b, dict)
                )
            if STOPPED.match(str(body)):
                stopped.add(part.get("tool_use_id"))
    named = Counter()
    for call in calls.values():
        if NAMES_GUARD.search(call.text) or NAMES_GUARD.search(call.cwd):
            named[call.session] += 1 if call.tool == "Bash" else GUARD_CALLS
    for call in calls.values():
        call.ran = call.id not in stopped
        call.ordinary = named[call.session] < GUARD_CALLS
    return list(calls.values())


def load(folder: str) -> None:
    """Makes this process judge with the package in `folder`, with the core deciding."""
    sys.path.insert(0, folder)
    from claude_guard import decider
    from claude_guard.core import syntax

    decider.core_decides = lambda: True
    if not syntax.SHFMT.is_file():  # a source tree has none
        syntax.SHFMT = INSTALLED / "claude_guard/core/shfmt"


def answer(call: Call) -> str:
    """`deny <rule>`, `ask <rule>` or `silent`."""
    from claude_guard import decider, hook

    try:
        if call.tool == "Bash":
            verdict = hook.rule_verdict(
                call.text,
                call.cwd,
                os.environ,
                None,
                "auto",
                call.background,
                decider.core,
            )
        else:
            verdict = decider.file_verdict(call.text, call.cwd, os.environ)
    except Exception as error:
        return f"ask crash:{type(error).__name__}"
    return "silent" if verdict.kind == "none" else f"{verdict.kind} {verdict.rule}"


def answers(folder: Path, calls: list[Call]) -> list[str]:
    with Pool(min(6, os.cpu_count() or 1), load, (str(folder.resolve()),)) as pool:
        return pool.map(answer, calls, chunksize=100)


def core_rules() -> set[str]:
    """The IDs of the installed core's rules."""
    sys.path.insert(0, str(INSTALLED))
    from claude_guard.core.rules import RULES

    return {rule.id for rule in RULES}


def main() -> None:
    summary, _, rest = (__doc__ or "").partition("\n\n")
    parser = argparse.ArgumentParser(
        description=summary,
        epilog=rest,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "changed", nargs="?", type=Path, help="the folder of a changed guard"
    )
    parser.add_argument(
        "--since", default="", metavar="YYYY-MM-DD", help="skip earlier calls"
    )
    given = parser.parse_args()
    if given.changed and not (given.changed / "claude_guard").is_dir():
        parser.error(f"{given.changed} holds no claude_guard/")

    calls = [call for call in recorded() if call.time >= given.since]
    installed = answers(INSTALLED, calls)
    shell = sum(call.ordinary and call.tool == "Bash" for call in calls)
    print(f"{len(calls)} calls, {shell} of them shell commands in ordinary sessions")

    hits = defaultdict(list)
    for call, said in zip(calls, installed, strict=True):
        if call.ordinary and said != "silent":
            hits[said].append(call)
    for said, found in sorted(hits.items(), key=lambda item: -len(item[1])):
        sessions = len({call.session for call in found})
        ran = sum(call.ran for call in found)
        last = " ".join(
            call.id for call in sorted(found, key=lambda call: call.time)[-3:]
        )
        print(f"{len(found):6} calls {sessions:5} sessions {ran:5} ran  {said}  {last}")
    counted = core_rules() - STEERS
    refused = sum(
        call.tool == "Bash"
        for said, found in hits.items()
        if said.partition(" ")[2] in counted
        for call in found
    )
    rate = f"{refused} ({refused / max(shell, 1):.2%})"
    print(f"stopped by the core, steering rules left out: {rate}")

    if given.changed:
        after = answers(given.changed, calls)
        both = zip(calls, installed, after, strict=True)
        changed = [each for each in both if each[1] != each[2]]
        ordinary = sum(call.ordinary for call, _, _ in changed)
        total = f"{len(changed)}, {ordinary} of them in ordinary sessions"
        print(f"changed answers: {total}")
        for call, before, now in sorted(changed, key=lambda each: (each[1], each[2])):
            where = "ordinary" if call.ordinary else "guard session"
            print(f"  {call.id}  {where}  {before} -> {now}")


if __name__ == "__main__":
    main()
