"""The PermissionRequest contract: stdin JSON in, a decision line or nothing out.

Function-level here; Task 6 appends the tests that drive the shim as a subprocess with a
temp HOME the way tests/hooks/allow-compound-bash.test.js drives the bash hook.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_git_reset import _make_repo

from claude_guard import hook
from claude_guard.deny import NONE, Verdict
from claude_guard.hook import (
    ALLOW_JSON,
    ASK_JSON,
    permission_request,
    pre_tool_use,
    pre_tool_use_json,
)

PKG_DIR = Path(__file__).resolve().parents[1]
HOOKS = PKG_DIR.parents[3] / "home" / "private_dot_claude" / "hooks"

PERMS = {
    "allow": ["Bash(git status:*)", "Bash(ls:*)", "Bash(echo:*)"],
    "deny": ["Bash(rm:*)"],
    "ask": [],
}


def home_with(tmp_path: Path, perms: dict = PERMS) -> Path:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text(json.dumps({"permissions": perms}))
    return home


def payload(command: str) -> str:
    return json.dumps({"tool_input": {"command": command}})


def env_for(home: Path, **extra: str) -> dict[str, str]:
    return {"HOME": str(home), "PATH": "/usr/bin:/bin", **extra}


# --- live mode -----------------------------------------------------------------------------


def test_live_mode_prints_the_allow_line_for_an_allowed_chain(tmp_path):
    home = home_with(tmp_path)
    assert permission_request(payload("git status && ls"), env_for(home)) == ALLOW_JSON


def test_live_mode_prints_nothing_for_a_refused_chain(tmp_path):
    home = home_with(tmp_path)
    assert permission_request(payload("git status && rm -rf /"), env_for(home)) is None


def test_malformed_or_command_less_stdin_is_no_decision(tmp_path):
    home = home_with(tmp_path)
    env = env_for(home)
    assert permission_request("{ not json", env) is None
    assert permission_request(json.dumps({"tool_input": {}}), env) is None
    assert permission_request(json.dumps({"tool_input": {"command": 5}}), env) is None
    assert permission_request("", env) is None


# --- cwd threading (fix round 1, F5) ----------------------------------------------------------


def test_permission_request_threads_the_sessions_cwd_into_the_decision(tmp_path):
    # A real, clean repo makes `git reset --hard origin/master` allow ONLY when the hook
    # actually read `.cwd` off the stdin payload and passed it through decide()/judge() to
    # clean_reset_safe -- dropping `event.cwd` at permission_request's decide() call would
    # make this refuse instead, since clean_reset_safe refuses a missing cwd outright.
    home = home_with(tmp_path)
    work = _make_repo(tmp_path)
    stdin = json.dumps({"tool_input": {"command": "git reset --hard origin/master"}, "cwd": work})
    assert permission_request(stdin, env_for(home)) == ALLOW_JSON


def test_permission_request_passes_a_missing_cwd_to_the_judge_as_none(tmp_path, monkeypatch):
    seen = []

    def spy(command, rules, roots, cwd, *rest):
        seen.append(cwd)
        return hook.Decision(False, "spy", ())

    monkeypatch.setattr(hook, "judge", spy)
    permission_request(payload("git status"), env_for(home_with(tmp_path)))
    assert seen == [None]


def test_a_missing_cwd_never_probes_the_hook_processs_own_directory(tmp_path, monkeypatch):
    # The process sits in a clean repo behind origin, where the reset is allowed given a cwd.
    # With no cwd in the payload, `git -C` must not fall back to this directory.
    home = home_with(tmp_path)
    monkeypatch.chdir(_make_repo(tmp_path))
    command = "git reset --hard origin/master"
    assert permission_request(payload(command), env_for(home)) is None
    assert (
        permission_request(
            json.dumps({**json.loads(payload(command)), "cwd": os.getcwd()}), env_for(home)
        )
        == ALLOW_JSON
    )


@pytest.mark.skipif(not os.path.exists("/proc/self/stat"), reason="lock ownership reads /proc")
def test_permission_request_threads_the_subagents_id_into_the_decision(tmp_path):
    # A subagent's isolation worktree is owned only through the payload's agent_id, so a
    # mutation that drops `event.agent_id` at permission_request's call must turn this red.
    home = home_with(tmp_path)
    work = _make_repo(tmp_path)
    tree = os.path.join(work, ".claude", "worktrees", "agent-a41336082886a72e3")
    subprocess.run(["git", "worktree", "add", "-q", tree], cwd=work, check=True)
    with open("/proc/self/stat") as fh:
        start = fh.read().rpartition(")")[2].split()[19]
    lock = f"claude agent agent-a41336082886a72e3 (pid {os.getpid()} start {start})"
    subprocess.run(["git", "worktree", "lock", "--reason", lock, tree], cwd=work, check=True)
    call = {"tool_input": {"command": "git checkout -B local-8004 origin/master"}, "cwd": tree}
    agent = json.dumps({**call, "agent_id": "a41336082886a72e3"})
    assert permission_request(agent, env_for(home)) == ALLOW_JSON
    assert permission_request(json.dumps(call), env_for(home)) is None


def test_permission_request_reads_the_job_dir_from_its_environment(tmp_path):
    home = home_with(tmp_path, {"allow": [], "deny": [], "ask": ["Bash(rm:*)"]})
    job = str(home / ".claude" / "jobs" / "abc123")
    stdin = payload('rm -rf "$CLAUDE_JOB_DIR/tmp/body.md"')
    assert permission_request(stdin, env_for(home, CLAUDE_JOB_DIR=job)) == ALLOW_JSON
    assert permission_request(stdin, env_for(home)) is None


# --- an ask from the PreToolUse side ----------------------------------------------------------

ASK_COVERED_PERMS = {
    "allow": [
        "Bash(cd:*)",
        "Bash(cat:*)",
        "Bash(gh api:*)",
        "Bash(claude mcp:*)",
        "Bash(git commit:*)",
    ],
    "deny": [],
    "ask": [],
}

# One command per kind of ask that deny() or the git conventions return, each one an allow
# rule above would approve.
PRE_TOOL_USE_ASKS = [
    ('cd "$dir" && cat Foo.SECRET', "secret-name-unchecked"),
    ("gh api -X POST repos/a/b/issues/1/comments -f body=x", "gh-api-method"),
    ("claude mcp add foo -- npx foo", "claude-settings-write"),
    ("git commit --amend -m x", "git-conventions"),
]


@pytest.mark.parametrize(("command", "rule"), PRE_TOOL_USE_ASKS)
def test_the_judge_never_allows_a_command_the_pre_tool_use_side_asks_about(tmp_path, command, rule):
    cwd = tmp_path / "work"
    cwd.mkdir()
    env = env_for(home_with(tmp_path, ASK_COVERED_PERMS))
    asked = hook.combine_conventions(
        hook.decider.deny_py(command, str(cwd), env, False), hook.conventions(command, str(cwd))
    )
    assert (asked.kind, asked.rule) == ("ask", rule)
    decision = hook.decide(command, str(cwd), env)
    assert not decision.allow
    assert decision.rule == f"ask-rule:{rule}"


def test_the_same_allow_rules_approve_a_command_nothing_asks_about(tmp_path):
    env = env_for(home_with(tmp_path, ASK_COVERED_PERMS))
    assert hook.decide("claude mcp list", str(tmp_path), env).allow


CHECK_ASK_COVERED_PERMS = {
    "allow": [
        "Bash(gh workflow run:*)",
        "Bash(hosts/bootstrap-host.sh:*)",
        "Bash(chezmoi apply:*)",
        "Bash(runlog:*)",
        "Bash(gh api:*)",
    ],
    "deny": [],
    "ask": [],
}

# One command per PreToolUse-only check that asks, each one an allow rule above would approve.
CHECK_ASKS = [
    ("gh workflow run promote.yml -f sha=abc123", "homelab-deploy"),
    ("hosts/bootstrap-host.sh daniel-pi0", "homelab-deploy"),
    ("chezmoi apply", "chezmoi-apply-guard"),
    ("runlog x -- gh api -X POST repos/a/b/issues/1/comments -f body=x", "gh-api-method"),
]


def check_env(tmp_path: Path) -> dict[str, str]:
    """An environment whose `chezmoi` never answers in time, so the apply guard asks."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    chezmoi = bin_dir / "chezmoi"
    chezmoi.write_text("#!/bin/sh\nsleep 5\n")
    chezmoi.chmod(0o755)
    return {
        "HOME": str(home_with(tmp_path, CHECK_ASK_COVERED_PERMS)),
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "CHEZMOI_APPLY_GUARD_TIMEOUT_S": "0",
    }


@pytest.mark.parametrize(("command", "rule"), CHECK_ASKS)
def test_the_judge_never_allows_a_command_a_pre_tool_use_only_check_asks_about(
    tmp_path, command, rule
):
    env = check_env(tmp_path)
    stdin = json.dumps(
        {"tool_input": {"command": command}, "cwd": str(tmp_path), "permission_mode": "default"}
    )
    assert json.loads(pre_tool_use(stdin, env))["hookSpecificOutput"]["permissionDecision"] == "ask"
    decision = hook.decide(command, str(tmp_path), env)
    assert not decision.allow
    assert decision.rule == f"ask-rule:{rule}"


@pytest.mark.parametrize(
    "command",
    [
        "gh workflow run ci.yml",
        "chezmoi apply --dry-run",
        "runlog x -- gh api repos/a/b/issues/1/comments",
    ],
)
def test_the_same_allow_rules_approve_a_command_no_check_asks_about(tmp_path, command):
    assert hook.decide(command, str(tmp_path), check_env(tmp_path)).allow


def _raise(*_args, **_kwargs):
    raise RuntimeError("check failed")


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (hook.decider, "deny_py"),
        (hook, "footgun"),
        (hook, "awk_risk"),
        (hook.worktree_escape, "verdict"),
        (hook.read_only_agents, "verdict"),
        (hook.homelab_deploy, "verdict"),
        (hook.waits, "hand_wait"),
        (hook.wrapped, "settings_verdict"),
    ],
)
def test_the_judge_never_allows_a_command_a_pre_tool_use_check_raised_on(
    tmp_path, monkeypatch, owner, name
):
    env = env_for(home_with(tmp_path))
    monkeypatch.setattr(owner, name, _raise)
    stdin = json.dumps({"tool_input": {"command": "echo hi"}, "cwd": str(tmp_path)})
    assert pre_tool_use(stdin, env) == ASK_JSON
    decision = hook.decide("echo hi", str(tmp_path), env)
    assert (decision.allow, decision.rule) == (False, "ask-rule:exception")


def test_the_judge_reads_a_hand_wait_as_the_call_runs_it(tmp_path):
    env = env_for(home_with(tmp_path, {"allow": ["Bash(sleep:*)"], "deny": [], "ask": []}))
    assert not hook.decide("sleep 300", str(tmp_path), env).allow
    assert hook.decide("sleep 300", str(tmp_path), env, background=True).allow


# --- the shim, driven as the harness drives it ---------------------------------------------

SHIM = HOOKS / "executable_guard-permission-request.sh"
BASH = shutil.which("bash") or "/bin/bash"
skip_no_uv = pytest.mark.skipif(not shutil.which("uv"), reason="uv unavailable")


def _has_managed_python() -> bool:
    r = subprocess.run(
        ["uv", "python", "find", "--no-project", "--managed-python", "--system", "3.15"],
        capture_output=True,
        check=False,
    )
    return r.returncode == 0


# The shims resolve only a uv-managed 3.15 and stay silent without one. A Windows host that has
# a system 3.15 but never ran `uv python install 3.15` is that case; POSIX never takes this
# skip, so a runner missing the interpreter still fails there.
skip_no_managed_python_on_windows = pytest.mark.skipif(
    sys.platform == "win32" and shutil.which("uv") is not None and not _has_managed_python(),
    reason="no uv-managed Python 3.15 on this Windows host; run `uv python install 3.15`",
)


def run_shim(
    stdin_text: str, env: dict[str, str], cwd: Path | None = None
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [BASH, str(SHIM)], input=stdin_text, capture_output=True, text=True, env=env, cwd=cwd
    )


def _uv_managed_python_dir() -> str | None:
    """Where uv keeps its managed interpreters, asked of uv rather than assumed under $HOME.

    NO_COLOR because `uv python dir` wraps the path in ANSI escapes even off a tty, and a
    symlink to an escape-wrapped path resolves to nothing.
    """
    if not shutil.which("uv"):
        return None
    r = subprocess.run(
        ["uv", "python", "dir"],
        capture_output=True,
        text=True,
        env={**os.environ, "NO_COLOR": "1"},
        check=False,
    )
    return r.stdout.strip() or None


def shim_env(home: Path, **extra: str) -> dict[str, str]:
    # XDG_DATA_HOME is here for the shim's uv lookup, not for the test: `uv python find`
    # derives its search path from $HOME (or $XDG_DATA_HOME) at call time, so the fake HOME
    # above -- needed so permission_request() reads an isolated settings.json -- would
    # otherwise hide the managed 3.15 toolchain, and every shim test would measure the
    # no-interpreter path instead of the behaviour it names.
    #
    # It used to be the operator's REAL ~/.local/share, which pointed every run of this suite
    # at live data (#585). A tmp_path sibling holding the one entry uv reads -- a symlink to
    # its managed-python dir -- answers the lookup just as well, and every other path under
    # XDG_DATA_HOME now resolves inside tmp_path. The symlink is built only when uv is
    # installed: the two no-interpreter tests call this helper too, and their whole point is
    # a lookup that cannot answer.
    data = home.parent / "xdg-data"
    if not (data / "uv" / "python").exists():
        managed = _uv_managed_python_dir()
        if managed:
            (data / "uv").mkdir(parents=True, exist_ok=True)
            (data / "uv" / "python").symlink_to(managed)
    return {
        "HOME": str(home),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "XDG_DATA_HOME": str(data),
        "CLAUDE_GUARD_HOME": str(PKG_DIR),
        "CLAUDE_GUARD_BASH_HOOKS_DIR": str(HOOKS),
        **extra,
    }


@skip_no_uv
@skip_no_managed_python_on_windows
def test_shim_prints_the_allow_line_live(tmp_path):
    # The shim is live-only -- slice 6 retired CLAUDE_GUARD_SHADOW and the switch it fed, so
    # there is no variable left to set here (module docstring, claude_guard.hook).
    home = home_with(tmp_path)
    r = run_shim(payload("git status && ls"), shim_env(home))
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["hookSpecificOutput"]["decision"]["behavior"] == "allow"


def test_shim_prints_nothing_and_exits_zero_without_an_interpreter(tmp_path):
    home = home_with(tmp_path)
    env = shim_env(home, PATH="/nonexistent")
    r = run_shim(payload("git status && ls"), env)
    assert (r.returncode, r.stdout) == (0, "")


@skip_no_uv
def test_shim_prints_nothing_and_exits_zero_when_the_package_is_missing(tmp_path):
    home = home_with(tmp_path)
    env = shim_env(home, CLAUDE_GUARD_HOME=str(tmp_path / "nowhere"))
    r = run_shim(payload("git status && ls"), env)
    assert (r.returncode, r.stdout) == (0, "")


# The shims resolve their interpreter through one shared library, not inline.
LOOKUP_LIB = HOOKS / "lib" / "guard-python.sh"


def shim_lookup_argv(shim_path: Path) -> list[str]:
    """Extract the `uv python find ...` argv straight from the lookup's own source text, so
    this test tracks whatever flags the shims actually pass rather than a hand-copied
    duplicate that could silently drift out of sync with them."""
    text = shim_path.read_text()
    m = re.search(r"uv python find ((?:\S+\s*)+)", text)
    assert m, f"no `uv python find` invocation found in {shim_path}"
    tokens = []
    for tok in m.group(1).split():
        if tok.startswith("2>") or tok in ("||", ")"):
            break
        tokens.append(tok)
    return ["uv", "python", "find", *tokens]


@skip_no_uv
@skip_no_managed_python_on_windows
def test_the_shims_lookup_ignores_a_real_cwd_venv_only_because_of_system(tmp_path):
    # A *dangling* or wrong-version cwd venv is not the risk `--system` guards against: uv
    # already probes a discovered venv's interpreter and falls back to the managed toolchain
    # on its own regardless of `--system` (measured directly against this shim before adding
    # this test). The one shape that actually differs is a REAL, version-matching venv found
    # by walking up from cwd -- exactly what a project's own `.venv` is -- which uv prefers
    # over the managed install unless `--system` is present.
    argv = shim_lookup_argv(LOOKUP_LIB)
    assert "--system" in argv, argv

    venv = tmp_path / ".venv"
    created = subprocess.run(
        ["uv", "venv", "--python", "3.15", str(venv)], capture_output=True, text=True
    )
    if created.returncode != 0:
        pytest.skip(f"uv venv --python 3.15 unavailable: {created.stderr}")

    # This test file itself runs under `uv run --no-project --python 3.15 ...`, which sets
    # VIRTUAL_ENV to ITS OWN ephemeral build env -- an explicit activation that would outrank
    # cwd discovery either way and mask what we're testing. The real hook shim never runs
    # inside a `uv run` wrapper, so strip it to match that ambient reality.
    clean_env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}

    r = subprocess.run(argv, capture_output=True, text=True, cwd=tmp_path, env=clean_env)
    assert r.returncode == 0, r.stderr
    found = Path(r.stdout.strip())
    assert tmp_path not in found.parents, f"got the cwd venv instead of managed: {found}"
    managed_dir = subprocess.run(
        ["uv", "python", "dir"], capture_output=True, text=True, env=clean_env, check=True
    ).stdout.strip()
    managed = Path(managed_dir).resolve()
    assert managed in found.parent.resolve().parents, f"{found} is not under {managed}"
    assert found.is_file(), found

    # Control: the fixture must actually discriminate -- without --system the same lookup,
    # from the same cwd, must prefer the venv it just proved --system skips. If uv's own
    # preference for a cwd venv ever changes, skip visibly rather than pass for no reason.
    argv_no_system = [a for a in argv if a != "--system"]
    r2 = subprocess.run(argv_no_system, capture_output=True, text=True, cwd=tmp_path, env=clean_env)
    if r2.returncode != 0:
        pytest.skip("uv python find without --system did not return 0; behaviour changed")
    found2 = Path(r2.stdout.strip())
    if tmp_path not in found2.parents:
        pytest.skip(
            "uv no longer prefers a cwd venv without --system; the control no longer discriminates"
        )
    assert tmp_path in found2.parents


# =============================================================================================
# The PreToolUse side (slice 4): deny rules and the deny-path failure contract. Live only:
# slice 6 deleted the block-dangerous-bash.sh this side shadowed and the shadow with it.
# =============================================================================================


def denv(home: Path, **extra: str) -> dict[str, str]:
    return env_for(home, **extra)


# --- the stdout contract (:601-611, hook-input.sh:83, :1133-1140) -----------------------------


def test_pre_tool_use_json_prints_the_deny_shape_the_bash_prints():
    out = json.loads(pre_tool_use_json(Verdict("deny", "rm-root", "Blocked: x")))
    assert out == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "Blocked: x",
        }
    }


def test_pre_tool_use_json_prints_nothing_for_none():
    assert pre_tool_use_json(NONE) is None


def test_ask_json_is_the_ask_shape():
    out = json.loads(ASK_JSON)["hookSpecificOutput"]
    assert (out["hookEventName"], out["permissionDecision"]) == ("PreToolUse", "ask")
    assert "could not be evaluated" in out["permissionDecisionReason"]


def test_a_rewrite_alone_prints_updated_input_with_no_decision():
    """No permissionDecision: the cc-wait rewrite changes how a call runs, never approves it."""
    updated = {"command": "cc-wait land 1", "run_in_background": True}
    out = json.loads(pre_tool_use_json(NONE, None, updated))["hookSpecificOutput"]
    assert out == {"hookEventName": "PreToolUse", "updatedInput": updated}


def test_a_deny_prints_no_rewrite():
    out = json.loads(pre_tool_use_json(Verdict("deny", "x", "Blocked: x"), None, {"command": "y"}))
    assert "updatedInput" not in out["hookSpecificOutput"]


def wait_call(command: str) -> str:
    return json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})


def test_live_mode_backgrounds_a_cc_wait_call_in_a_wakeable_session(tmp_path, monkeypatch):
    monkeypatch.setattr(hook.waits, "claude_argv", lambda _pid, _ps: ["claude"])
    out = json.loads(pre_tool_use(wait_call("cc-wait land 1"), denv(home_with(tmp_path))))
    assert out["hookSpecificOutput"]["updatedInput"]["run_in_background"] is True


@pytest.mark.parametrize("mode", ["auto", "plan"])
@pytest.mark.parametrize("command", ["cc-wait land 1", "node --test"])
def test_a_call_auto_mode_reviewed_is_never_rewritten(tmp_path, monkeypatch, mode, command):
    """Claude Code refuses a call whose input a hook changed after the review."""
    monkeypatch.setattr(hook.waits, "claude_argv", lambda _pid, _ps: ["claude"])
    monkeypatch.setattr(hook.tq_wrap, "rewrite", lambda *_args: "tq " + command)
    payload = json.loads(wait_call(command))
    env = denv(home_with(tmp_path))
    assert "updatedInput" in pre_tool_use(json.dumps(payload), env)
    assert pre_tool_use(json.dumps({**payload, "permission_mode": mode}), env) is None


def test_live_mode_denies_a_reviewed_wait_that_nothing_can_wake(tmp_path, monkeypatch):
    monkeypatch.setattr(hook.waits, "claude_argv", lambda _pid, _ps: ["claude", "-p"])
    payload = {**json.loads(wait_call("cc-wait land 1")), "permission_mode": "auto"}
    out = json.loads(pre_tool_use(json.dumps(payload), denv(home_with(tmp_path))))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_live_mode_denies_a_foreground_sleep(tmp_path):
    out = json.loads(pre_tool_use(wait_call("sleep 30"), denv(home_with(tmp_path))))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "cc-wait" in out["hookSpecificOutput"]["permissionDecisionReason"]


# --- live mode ---------------------------------------------------------------------------------


def test_live_mode_prints_the_deny_line_for_a_dangerous_command(tmp_path):
    home = home_with(tmp_path)
    out = pre_tool_use(payload("rm -rf /"), denv(home))
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_live_mode_prints_nothing_for_a_benign_command(tmp_path):
    home = home_with(tmp_path)
    assert pre_tool_use(payload("ls -la"), denv(home)) is None


def test_live_mode_denies_a_feature_branch_force_push_without_rewriting_it(tmp_path):
    # #701: the hook used to answer allow with updatedInput --force-with-lease here.
    home = home_with(tmp_path)
    out = json.loads(pre_tool_use(payload("git push origin feat -f"), denv(home)))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "updatedInput" not in out["hookSpecificOutput"]


@pytest.mark.parametrize("command", ["git push -uf origin feat", "git push origin +HEAD:feat"])
def test_live_mode_denies_a_clustered_or_refspec_force_push(tmp_path, command):
    # #706: neither spelling carries `-f` as a word of its own.
    out = json.loads(pre_tool_use(payload(command), denv(home_with(tmp_path))))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_live_mode_prints_nothing_for_unparseable_stdin(tmp_path):
    # :22-23: jq yields an empty command and the bash exits 0 with no decision.
    home = home_with(tmp_path)
    assert pre_tool_use("not json", denv(home)) is None


def test_live_mode_turns_an_exception_into_ask(tmp_path, monkeypatch):
    # The deny side fails CLOSED to ask (spec, Failure contracts). A crash must never read as
    # "nothing to worry about here".
    def boom(command, cwd, env, background):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(hook.decider, "deny_py", boom)
    home = home_with(tmp_path)
    assert pre_tool_use(payload("ls"), denv(home)) == ASK_JSON


# --- a needless dangerouslyDisableSandbox (claude_guard.bypass) --------------------------------

BYPASS_PERMS = {
    "allow": [
        "Bash(git log:*)",
        "Bash(git fetch:*)",
        "Bash(cat:*)",
        "Bash(mkdir:*)",
        "Bash(ls:*)",
        "Bash(dig:*)",
        "Bash(tail:*)",
    ],
    "deny": [],
    "ask": [],
}


def sandboxed_home(tmp_path: Path, enabled: bool = True) -> Path:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    settings = {
        "permissions": BYPASS_PERMS,
        "sandbox": {
            "enabled": enabled,
            "excludedCommands": ["docker"],
            "filesystem": {"denyRead": ["~/private-notes"]},
        },
    }
    (home / ".claude" / "settings.json").write_text(json.dumps(settings))
    return home


def bypassed(command: str) -> str:
    return json.dumps({"tool_input": {"command": command, "dangerouslyDisableSandbox": True}})


def test_a_needless_bypass_of_a_local_read_is_denied(tmp_path):
    out = pre_tool_use(bypassed("git log -1 | cat"), denv(sandboxed_home(tmp_path)))
    decided = json.loads(out)["hookSpecificOutput"]
    assert decided["permissionDecision"] == "deny"
    assert "without dangerouslyDisableSandbox" in decided["permissionDecisionReason"]
    # The same read without the flag is untouched.
    assert pre_tool_use(payload("git log -1 | cat"), denv(sandboxed_home(tmp_path / "b"))) is None


def test_a_needless_bypass_of_a_backgrounded_wait_is_denied(tmp_path):
    tool_input = {"command": "tail -f build.log", "dangerouslyDisableSandbox": True}
    stdin = json.dumps({"tool_input": {**tool_input, "run_in_background": True}})
    decided = json.loads(pre_tool_use(stdin, denv(sandboxed_home(tmp_path))))["hookSpecificOutput"]
    assert decided["permissionDecision"] == "deny"
    assert "without dangerouslyDisableSandbox" in decided["permissionDecisionReason"]


@pytest.mark.parametrize(
    "command",
    [
        "git fetch origin",  # needs the network
        "dig example.com",  # a read, but over the network
        "cat ~/private-notes/todo.md",  # the sandbox refuses this read
        "mkdir build",  # judge allows it, but it writes
        "frobnicate",  # judge does not allow it
    ],
)
def test_a_bypass_the_command_may_need_is_left_alone(tmp_path, command):
    assert pre_tool_use(bypassed(command), denv(sandboxed_home(tmp_path))) is None


def test_a_bypass_is_left_alone_when_the_sandbox_is_off(tmp_path):
    home = sandboxed_home(tmp_path, enabled=False)
    assert pre_tool_use(bypassed("git log -1"), denv(home)) is None


def test_the_bypass_check_fails_open_not_closed(tmp_path, monkeypatch):
    def boom(command, home):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(hook.bypass, "stages_read_only", boom)
    assert pre_tool_use(bypassed("git log -1"), denv(sandboxed_home(tmp_path))) is None


# --- the PreToolUse shim, driven as the harness drives it --------------------------------------

DENY_SHIM = HOOKS / "executable_guard-pre-tool-use.sh"


def run_deny_shim(stdin_text: str, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [BASH, str(DENY_SHIM)], input=stdin_text, capture_output=True, text=True, env=env
    )


def decision(stdout: str) -> str | None:
    if not stdout.strip():
        return None
    return json.loads(stdout)["hookSpecificOutput"]["permissionDecision"]


@skip_no_uv
@skip_no_managed_python_on_windows
def test_deny_shim_prints_the_deny_line(tmp_path):
    home = home_with(tmp_path)
    r = run_deny_shim(payload("rm -rf /"), shim_env(home))
    assert r.returncode == 0, r.stderr
    assert decision(r.stdout) == "deny"


@skip_no_uv
@skip_no_managed_python_on_windows
def test_deny_shim_prints_nothing_for_a_benign_command(tmp_path):
    home = home_with(tmp_path)
    r = run_deny_shim(payload("ls -la"), shim_env(home))
    assert (r.returncode, r.stdout) == (0, "")


def test_deny_shim_asks_without_an_interpreter(tmp_path):
    # Spec, Failure contracts, claude-guard deny path: the shim emits ask ITSELF, without
    # Python. PATH has no uv and no python; only bash builtins run.
    home = home_with(tmp_path)
    env = shim_env(home, PATH="/nonexistent")
    r = run_deny_shim(payload("rm -rf /"), env)
    assert r.returncode == 0
    assert decision(r.stdout) == "ask"


def test_deny_shim_asks_when_the_package_is_missing(tmp_path):
    home = home_with(tmp_path)
    env = shim_env(home, CLAUDE_GUARD_HOME=str(tmp_path / "nowhere"))
    r = run_deny_shim(payload("rm -rf /"), env)
    assert (r.returncode, decision(r.stdout)) == (0, "ask")


@skip_no_uv
def test_deny_shim_asks_when_python_exits_non_zero(tmp_path):
    # A package whose cli.py dies before the hook's own try/except: the shim, not Python,
    # owns the ask. Built as a real package so the shim's own `-f cli.py` check passes.
    fake = tmp_path / "fake" / "claude_guard"
    fake.mkdir(parents=True)
    (fake / "__init__.py").write_text("")
    (fake / "cli.py").write_text("import sys\nsys.exit(3)\n")
    home = home_with(tmp_path)
    env = shim_env(home, CLAUDE_GUARD_HOME=str(tmp_path / "fake"))
    r = run_deny_shim(payload("rm -rf /"), env)
    assert (r.returncode, decision(r.stdout)) == (0, "ask")


def test_deny_shim_asks_on_failure_whatever_a_stale_shadow_variable_says(tmp_path):
    # Slice 4's CLAUDE_GUARD_DENY_SHADOW made a failure silent when set to anything but "0".
    # Slice 6 retired the switch with the bash it shadowed; a settings.json generated before
    # that may still export it, and it must not turn the ask back into silence.
    home = home_with(tmp_path)
    for env in (
        shim_env(home, PATH="/nonexistent", CLAUDE_GUARD_DENY_SHADOW="1"),
        shim_env(home, CLAUDE_GUARD_HOME=str(tmp_path / "nowhere"), CLAUDE_GUARD_DENY_SHADOW="1"),
    ):
        r = run_deny_shim(payload("rm -rf /"), env)
        assert (r.returncode, decision(r.stdout)) == (0, "ask")
