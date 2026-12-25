"""claude-guard command line.

    claude-guard core "<command>"          # how the rewritten core reads the command
    claude-guard decider [core]            # which guard decides here; `core` tests the core
                                            # through the real hook, then lets it decide
    claude-guard permission-request        # hook entry: hook JSON on stdin, allow line or
                                            # nothing on stdout
    claude-guard segment --json            # decomposition of the command on stdin,
                                            # cmdparse.sh's shape
    claude-guard explain "<command>"       # the segments, and the decision with its rule
    claude-guard replay <jsonl> --judge    # allow count and the allowed commands, judged
                                            # against the deployed settings
    claude-guard pre-tool-use              # hook entry: hook JSON on stdin, deny/ask JSON
                                            # or nothing on stdout
    claude-guard replay <jsonl> --deny     # deny/ask/allow verdict and reason per record,
                                            # git conventions included; a {file_path, cwd}
                                            # record is judged as a file-tool call
    claude-guard post-tool-use             # bash-write-fanout.sh's helper: hook JSON on
                                            # stdin, {stripped, context} JSON on stdout
    claude-guard prompt-server             # stdio MCP server: the headless sessions'
                                            # --permission-prompt-tool (prompt_tool.py)

Both hook entries are live-only: slice 6 retired the allow side's shadow mode (2026-09-17)
and the deny side's (2026-09-18, with the bash hook it shadowed) -- see claude_guard.hook.
`segment --json` exists for tests and to inspect the segmenter's shape, never for the hook path.
"""

import argparse
import json
import os
import sys
from pathlib import Path

from claude_guard import decider, prompt_tool
from claude_guard.event import parse as parse_event
from claude_guard.hook import (
    ASK_JSON,
    combine_conventions,
    conventions,
    decide,
    permission_request,
    post_tool_use,
    pre_tool_use,
    unreviewed_verdict,
)
from claude_guard.segment import Parsed, parse
from claude_guard.side_by_side import log_core_answer


def to_json_shape(p: Parsed) -> dict:
    """The dict `cmdparse.sh --json` prints, so the two can be compared field for field."""
    return {
        "status": p.status,
        "nseg": len(p.segments),
        "seg": [s.text for s in p.segments],
        "sep": [s.sep for s in p.segments],
        "heredoc": ["\x1f".join(s.heredocs) for s in p.segments],
        "subseg": list(p.substitutions),
    }


def cmd_segment(args: argparse.Namespace) -> int:
    command = sys.stdin.read()
    print(json.dumps(to_json_shape(parse(command))))
    return 0


def cmd_explain(args: argparse.Namespace) -> int:
    p = parse(args.command)
    print(f"status: {p.status}")
    cwd = args.cwd if args.cwd is not None else os.getcwd()
    d = decide(args.command, cwd, os.environ)
    reasons = iter(d.reasons)
    for i, seg in enumerate(p.segments):
        text = seg.text.strip()
        # judge() records one reason per non-empty segment, up to and including the one
        # that refused; segments after that carry none.
        reason = next(reasons, None) if text else None
        suffix = f" -> {reason}" if reason else ""
        print(f"[{i}] sep={seg.sep} heredocs={len(seg.heredocs)}: {text}{suffix}")
    for i, sub in enumerate(p.substitutions):
        print(f"sub[{i}]: {sub.strip()}")
    print(f"decision: {'allow' if d.allow else 'defer'} rule={d.rule}")
    return 0 if p.ok else 1


def cmd_core(args: argparse.Namespace) -> int:
    from claude_guard.core import explain as core  # the hooks here have no use for it

    lines, silent = core.explain(args.command)
    print("\n".join(lines))
    return 0 if silent else 1


def cmd_decider(args: argparse.Namespace) -> int:
    if args.choice and (wrong := decider.choose_core(os.environ)):
        now = "core still decides" if decider.core_decides() else "deny.py still decides"
        print(f"claude-guard: the core was not chosen; {now}:", file=sys.stderr)
        print("\n".join(f"  {each}" for each in wrong), file=sys.stderr)
        return 1
    if decider.core_decides():
        print(f"The rewritten core decides. To go back to deny.py: rm {decider.SETTING}")
    else:
        print("deny.py decides. To let the rewritten core decide: claude-guard decider core")
    return 0


def _records(path: str) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def _head(command: str) -> str:
    return command.replace("\n", "⏎")[:90]


def cmd_replay(args: argparse.Namespace) -> int:
    chosen = sum((args.judge, args.deny))
    if chosen != 1:
        print("replay: pass exactly one of --judge or --deny", file=sys.stderr)
        return 2
    records = _records(args.corpus)
    if args.deny:
        return _replay_deny(records)
    return _replay_judge(records)


def _replay_judge(records: list[dict]) -> int:
    """Judge every record against the deployed settings; print the allowed ones and the
    tally. This is the slice-3 cutover gate (spec row 3, `ALLOW 84/1058` on the prompted
    corpus) with its bash-chain comparison removed in slice 6 -- every BASH_CHAIN member it
    compared against was already deleted from disk in slice 3, so `--compare-hooks` was
    computing an AGREE tally against hooks that could not run. The ALLOW tally alone is
    still the load-bearing gate; see claude_guard.hook's module docstring."""
    allowed = 0
    for i, rec in enumerate(records):
        # Fix round 1, F1: the corpus's own record shape is {command, cwd} (module
        # docstring above) -- a record missing `command` or `cwd` is malformed, and a
        # silent "" default used to get `cwd` wrong twice: it read as the hook PROCESS's
        # own cwd before clean_reset_safe refused a falsy cwd outright, and even now it
        # would just silently under-count ALLOW for every cwd-sensitive shape in a
        # malformed corpus rather than surfacing the bad record. Indexing raises loudly
        # instead of defaulting to "" -- fail-closed, same posture as clean_reset_safe's
        # own refusal. Item 5 (fix round 2): an uncaught KeyError here used to escape
        # main() as a bare traceback, silently dropping the partial ALLOW tally a gate
        # reading this command's output needs even on a malformed record. Catch it, name
        # the record and the missing key, and still print what was tallied so far.
        try:
            command = rec["command"]
            cwd = rec["cwd"]
        except KeyError as exc:
            print(f"MALFORMED RECORD {i}: missing key {exc.args[0]!r}", file=sys.stderr)
            print(f"ALLOW {allowed}/{len(records)}")
            return 1
        # The record's cwd stands in for the session's project, and no job directory is known.
        d = decide(command, cwd, {**os.environ, "CLAUDE_PROJECT_DIR": cwd, "CLAUDE_JOB_DIR": ""})
        if d.allow:
            allowed += 1
            print(f"ALLOW: {_head(command)}")
    print(f"ALLOW {allowed}/{len(records)}")
    return 0


def _replay_deny(records: list[dict]) -> int:
    """Run the deciding guard over the corpus and print each non-none verdict. The slice-4
    cutover gate ran this with `--compare-hook` against block-dangerous-bash.sh (`AGREE
    1058/1058` on the prompted corpus, `AGREE 281/281` on the vectors); slice 6 deleted that
    hook, so the agreement half is gone and the vector file (`tests/test_deny.py`) is the
    rules' oracle. The git conventions are merged in the way the PreToolUse hook merges them,
    so a merge or an amend shows the ask that hook would print. Each verdict line is followed
    by its reason, indented, because the reason is what names the form to run instead. A
    record with no `cwd` runs in this process's cwd, as `explain` does. While the core decides,
    deny.py's answer on a call that auto mode would not review is shown too."""
    for rec in records:
        cwd = rec.get("cwd", os.getcwd())
        if "file_path" in rec:
            path = rec["file_path"]
            v = decider.file_verdict(path, cwd, os.environ)
            if v.kind != "none":
                print(f"{v.kind.upper()} {v.rule}: {rec.get('tool', 'Edit')} {_head(path)}")
                print(f"    {v.reason}")
            continue
        command = rec["command"]
        background, guard = rec.get("background", False), decider.chosen()
        v = guard(command, cwd, os.environ, background)
        v = combine_conventions(v, conventions(command, cwd))
        if v.kind == "none":
            tool_input = {"command": command, "run_in_background": background}
            call = {"tool_name": "Bash", "tool_input": tool_input, "cwd": cwd}
            event = parse_event(json.dumps({**call, "permission_mode": "auto"}))
            second = unreviewed_verdict(event, command, os.environ, guard)
            v = v if second.kind == "allow" else second
        if v.kind != "none":
            print(f"{v.kind.upper()} {v.rule}: {_head(command)}")
            if v.reason:
                print(f"    {v.reason}")
    return 0


def cmd_permission_request(args: argparse.Namespace) -> int:
    # The allow-path failure contract: nothing on stdout, exit 0, whatever happens.
    try:
        out = permission_request(sys.stdin.read(), os.environ)
    except Exception:
        return 0
    if out:
        print(out)
    return 0


def cmd_pre_tool_use(args: argparse.Namespace) -> int:
    # The deny-path failure contract: an exception reaching here prints ask, exit 0.
    text = ""
    try:
        text = sys.stdin.read()
        out = pre_tool_use(text, os.environ)
    except Exception:
        out = ASK_JSON
    if out:
        print(out)
    log_core_answer(text, out, os.environ)
    return 0


def cmd_post_tool_use(args: argparse.Namespace) -> int:
    # post_tool_use() catches what it can decide about; anything else is the shim's
    # "Python failed" path, which it reports.
    print(post_tool_use(sys.stdin.read(), os.environ))
    return 0


def cmd_prompt_server(args: argparse.Namespace) -> int:
    return prompt_tool.main()


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="claude-guard", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("permission-request", help="PermissionRequest hook entry (stdin JSON)")
    p.set_defaults(fn=cmd_permission_request)

    pt = sub.add_parser("pre-tool-use", help="PreToolUse hook entry (stdin JSON): deny rules")
    pt.set_defaults(fn=cmd_pre_tool_use)

    po = sub.add_parser("post-tool-use", help="bash-write-fanout.sh's parser and apply report")
    po.set_defaults(fn=cmd_post_tool_use)

    ps = sub.add_parser(
        "prompt-server", help="stdio MCP server answering a headless session's permission prompts"
    )
    ps.set_defaults(fn=cmd_prompt_server)

    s = sub.add_parser("segment", help="decompose the command on stdin")
    s.add_argument(
        "--json", action="store_true", required=True, help="print cmdparse.sh's JSON shape"
    )
    s.set_defaults(fn=cmd_segment)

    co = sub.add_parser("core", help="show how the rewritten core reads a command")
    co.add_argument("command")
    co.set_defaults(fn=cmd_core)

    de = sub.add_parser("decider", help="show which guard decides here, or let the core decide")
    de.add_argument("choice", nargs="?", choices=[decider.CORE])
    de.set_defaults(fn=cmd_decider)

    e = sub.add_parser("explain", help="show how a command segments")
    e.add_argument("command")
    e.add_argument(
        "--cwd",
        default=None,
        help="session cwd for git-reset/heredoc-write confinement (default: this process's cwd)",
    )
    e.set_defaults(fn=cmd_explain)

    r = sub.add_parser("replay", help="run a JSONL of {command, cwd} records")
    r.add_argument("corpus")
    r.add_argument(
        "--judge",
        action="store_true",
        help="judge every record against the deployed settings; print the allowed ones",
    )
    r.add_argument(
        "--deny",
        action="store_true",
        help="run the deny rules on every record; print each non-none verdict",
    )
    r.set_defaults(fn=cmd_replay)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
