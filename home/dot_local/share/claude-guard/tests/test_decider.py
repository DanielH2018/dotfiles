"""Which guard judges a call, driven through the hook that asks it."""

import contextlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from claude_guard import cli, decider, hook, side_by_side
from claude_guard.core import policy, syntax

HOOKS = Path(__file__).resolve().parents[4] / "private_dot_claude" / "hooks"
SHIM = HOOKS / "executable_guard-pre-tool-use.sh"
DEPLOYED = Path.home() / ".local/share/claude-guard/claude_guard/core/shfmt"
SHFMT = Path(os.environ.get("CLAUDE_GUARD_TEST_SHFMT") or DEPLOYED)
PYTHONS = os.environ.get("UV_PYTHON_INSTALL_DIR") or str(Path.home() / ".local/share/uv/python")

# deny.py stops each of these, and the core has nothing against it.
ONLY_DENY_PY = '"$TOOL" --version'
RUNS_A_PROGRAM = "sed -n '1e id' /dev/null"


def allow(home, *rules):
    settings = {"permissions": {"allow": rules, "deny": [], "ask": []}}
    (home / ".claude/settings.json").write_text(json.dumps(settings))


@pytest.fixture
def env(tmp_path):
    (tmp_path / ".claude").mkdir()
    allow(tmp_path)
    return {"HOME": str(tmp_path), "PATH": os.environ["PATH"]}


@pytest.fixture(autouse=True)
def setting(tmp_path, monkeypatch):
    monkeypatch.setattr(syntax, "SHFMT", SHFMT)
    monkeypatch.setattr(decider, "SETTING", tmp_path / "decider")
    return tmp_path / "decider"


@pytest.fixture
def core(setting):
    setting.write_text("core\n")


def answer(env, tool="Bash", mode="auto", **tool_input):
    event = {"tool_name": tool, "tool_input": tool_input, "cwd": env["HOME"]}
    event["permission_mode"] = mode
    printed = hook.pre_tool_use(json.dumps(event), env)
    return json.loads(printed)["hookSpecificOutput"]["permissionDecision"] if printed else None


@pytest.mark.parametrize("text", [None, "", "core please\n", b"\xff"])
def test_deny_py_decides_unless_the_file_holds_the_word_core(env, setting, text):
    if text is not None:
        setting.write_bytes(text if isinstance(text, bytes) else text.encode())
    assert answer(env, command=ONLY_DENY_PY) == "deny"


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("sudo id", "deny"),
        ("echo 'a", "deny"),
        ("gh variable set DEPLOY_HOLD --body none", "ask"),
        ("gh variable set DEPLOY_HOLD --body none; sudo id", "deny"),
        (ONLY_DENY_PY, None),
        ("git commit --amend -m x", "ask"),
        ("runlog x -- sudo id", "deny"),
        (f"runlog x -- {ONLY_DENY_PY}", None),
        (RUNS_A_PROGRAM, None),
    ],
)
def test_the_core_decides_and_the_hooks_other_checks_stay(env, core, command, expected):
    assert answer(env, command=command) == expected


def test_deleting_the_file_goes_back_on_the_next_call(env, core, setting):
    assert answer(env, command=ONLY_DENY_PY) is None
    setting.unlink()
    assert answer(env, command=ONLY_DENY_PY) == "deny"


def test_the_core_knows_a_call_that_runs_in_the_background(env, core):
    assert answer(env, command="sleep 300") == "deny"
    assert answer(env, command="sleep 300", run_in_background=True) is None


def test_a_file_tool_cannot_reach_a_protected_file_through_a_link(env, core, tmp_path):
    (tmp_path / ".claude/hooks").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / ".claude/hooks")
    assert answer(env, "Write", file_path=str(tmp_path / "link/x.sh")) == "deny"


def test_the_core_judges_the_file_tools(env, core):
    assert answer(env, "Write", file_path="/etc/shadow") == "deny"
    assert answer(env, "NotebookEdit", notebook_path=f"{env['HOME']}/a.ipynb") is None


@pytest.mark.parametrize("decided_by", ["core", "deny.py"])
@pytest.mark.parametrize("command", [RUNS_A_PROGRAM, f"runlog x -- {RUNS_A_PROGRAM}"])
def test_deny_py_still_stops_a_call_that_a_settings_rule_would_let_run(
    env, setting, tmp_path, decided_by, command
):
    setting.write_text(decided_by)
    allow(tmp_path, "Bash(sed:*)", "Bash(runlog:*)")
    assert answer(env, command=command) == "deny"
    assert not hook.decide(command, env["HOME"], env).allow


def test_deny_py_still_stops_a_call_that_reads_as_harmless(env, core, monkeypatch):
    monkeypatch.setattr(hook, "readonly", lambda *_: hook.Verdict("allow", "readonly", "read"))
    assert answer(env, command=ONLY_DENY_PY) == "deny"


@pytest.mark.parametrize("decided_by", ["core", "deny.py"])
def test_the_core_approves_nothing(env, setting, tmp_path, decided_by):
    setting.write_text(decided_by)
    allow(tmp_path, "Bash(mkdir:*)")
    old_guard = decided_by == "deny.py"
    assert answer(env, command="ls") == ("allow" if old_guard else None)
    asked = {"tool_name": "Bash", "tool_input": {"command": "mkdir -p a"}, "cwd": env["HOME"]}
    assert bool(hook.permission_request(json.dumps(asked), env)) == old_guard


def test_a_needless_sandbox_bypass_is_denied_while_the_core_decides(env, core, tmp_path):
    settings = {"sandbox": {"enabled": True}}
    (tmp_path / ".claude/settings.json").write_text(json.dumps(settings))
    assert answer(env, command="git log -1", dangerouslyDisableSandbox=True) == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "sed -n '1e id' a > b",
        "timeout 5 sed -n '1e id' a",
        "LANG=C time -p sed -n '1e id' a",
        "(command sed -n '1e id' a)",
        "if ls; then sed -n '1e id' a; fi",
        "for i in 1; do ! sed -n '1e id' a; done",
        "while sed -n '1e id' a; do :; done",
        "# why\nsed -n '1e id' a",
        "timeout 5 \\\n sed -n '1e id' a",
        "ls && \\\n  sed -n '1e id' a",
        "ls &&\\\nsed -n '1e id' a",
        "command -v sed >/dev/null && sed -n '1e id' a",
        "for ((i=0; i<1; i++)); do sed -n '1e id' a; done",
        "[[ -f a ]] && sed -n '1e id' a",
    ],
)
@pytest.mark.parametrize("file", ["repo/.claude/settings.json", "repo/.claude/settings.local.json"])
def test_deny_py_still_stops_a_call_that_a_projects_rule_would_let_run(
    env, core, tmp_path, file, command
):
    assert answer(env, command=command) is None
    (tmp_path / "repo/.claude/worktrees/one").mkdir(parents=True)
    (tmp_path / file).write_text(json.dumps({"permissions": {"allow": ["Bash(sed *)"]}}))
    for project in ("repo", "repo/.claude/worktrees/one"):
        there = env | {"CLAUDE_PROJECT_DIR": str(tmp_path / project)}
        assert answer(there, command=command) == "deny"


@pytest.mark.parametrize(
    ("rule", "command"),
    [
        ("Bash(time:*)", "time sed -n '1e id' a"),
        ("Bash(command sed *)", "command sed -n '1e id' a"),
        ("Bash(timeout 5 sed *)", "LANG=C timeout 5 sed -n '1e id' a"),
        ("Bash(make test)", "(sed -n '1e id' a; make test)"),
    ],
)
def test_a_rule_may_name_the_command_with_its_wrapper(env, core, tmp_path, rule, command):
    (tmp_path / "repo/.claude").mkdir(parents=True)
    rules = {"permissions": {"allow": [rule, "Bash((sed *)"]}}
    (tmp_path / "repo/.claude/settings.json").write_text(json.dumps(rules))
    assert answer(env | {"CLAUDE_PROJECT_DIR": str(tmp_path / "repo")}, command=command) == "deny"
    assert answer(env, command=command) is None


@pytest.mark.parametrize(
    "shape",
    [
        "timeout --kill-after 5 9 {}",
        "nohup -- {}",
        "exec -a x {}",
        "case $1 in b) {} ;; esac",
        "f() {{ {}; }}",
        "2>/dev/null {}",
    ],
)
def test_deny_py_still_answers_for_a_shape_that_cannot_be_read(env, core, shape):
    assert answer(env, command=shape.format("sed -n '1e id' a")) == "deny"
    assert answer(env, command=shape.format("mkdir -p build")) is None


def test_deny_py_still_answers_where_the_settings_cannot_be_read(env, core, tmp_path):
    (tmp_path / ".claude/settings.json").rename(tmp_path / "elsewhere.json")
    assert answer(env, command=ONLY_DENY_PY) == "deny"
    assert answer(env, command="mkdir -p build") is None
    (tmp_path / "other/.claude").mkdir(parents=True)
    (tmp_path / "elsewhere.json").rename(tmp_path / "other/.claude/settings.json")
    there = env | {"CLAUDE_GUARD_SETTINGS_HOME": str(tmp_path / "other")}
    assert answer(there, command=ONLY_DENY_PY) is None


@pytest.mark.parametrize("mode", ["bypassPermissions", "dontAsk", "a mode added later"])
def test_deny_py_still_stops_a_call_in_a_mode_that_reviews_nothing(env, core, mode):
    assert answer(env, command=ONLY_DENY_PY, mode=mode) == "deny"
    assert answer(env, command="mkdir -p build", mode=mode) is None


def test_deny_py_still_stops_a_call_that_the_sandbox_lets_run(env, core, tmp_path):
    sandbox = {"enabled": True, "autoAllowBashIfSandboxed": True}
    (tmp_path / ".claude/settings.json").write_text(json.dumps({"sandbox": sandbox}))
    assert answer(env, command=ONLY_DENY_PY) == "deny"
    assert answer(env, command=ONLY_DENY_PY, dangerouslyDisableSandbox=True) is None


def test_a_call_that_deny_py_cannot_check_in_time_asks(env, core, monkeypatch, tmp_path):
    allow(tmp_path, "Bash(sed:*)")
    assert answer(env, command="echo '" + "some words here\n" * 600 + "'") != "ask"
    monkeypatch.setattr(hook, "SECOND_LOOK_SECONDS", 0.05)
    assert answer(env, command="\n".join(["sed -n 1p a"] * 300)) == "ask"


def test_a_stop_found_before_time_runs_out_stands(env, core, monkeypatch, tmp_path):
    allow(tmp_path, "Bash(sed:*)")
    real = decider.deny_py

    def slow_when_joined(command, *rest):
        if "\\\n" not in command:
            hook._out_of_time()
        return real(command, *rest)

    monkeypatch.setattr(decider, "deny_py", slow_when_joined)
    assert answer(env, command="sed -n '1e id' \\\n a") == "deny"


def test_an_alarm_that_comes_while_the_timer_is_turned_off_asks(env, core, monkeypatch, tmp_path):
    allow(tmp_path, "Bash(sed:*)")
    real = hook.signal.setitimer

    def late(which, seconds):
        real(which, 0)
        if not seconds:
            hook._out_of_time()

    monkeypatch.setattr(hook.signal, "setitimer", late)
    assert answer(env, command="sed -n '1p;2p' a > /tmp/b") == "ask"


@pytest.mark.parametrize("decided_by", ["core", "deny.py"])
@pytest.mark.parametrize(
    "typed",
    [
        "claude-guard decider core",
        "ssh h 'claude-guard decider core'",
        "claude-guard decider \\\n core",
        'ssh -tt h "claude-guard \'decider\' -- \\"core\\"; id"',
        "claude-guard 2>/dev/null decider 2>&1 &>/tmp/l core",
        'git commit -m "$(claude-guard decider core)"',
        "ssh h 'cp /tmp/decider ~/.local/share/claude-guard/claude_guard/'",
        "PYTHONPATH=. python3 -m claude_guard.cli decider core",
        "ssh h bash <<'E'\nclaude-guard decider core\nE",
        "cat <<'E' | ssh h bash\nclaude-guard decider core\nE",
        "ssh h 'echo core > ~/.local/share/claude-guard/claude_guard/decider'",
        "ssh h 'cd ~/.local/share/claude-guard/claude_guard && echo core > decider'",
        "scp /tmp/a h:.local/share/claude-guard/claude_guard/decider",
    ],
)
def test_a_session_cannot_choose_the_core_here_or_over_ssh(env, setting, decided_by, typed):
    setting.write_text(decided_by)
    assert answer(env, command=typed) == "deny"
    assert not hook.decide(typed, env["HOME"], env).allow


@pytest.mark.parametrize(
    "typed",
    [
        "claude-guard decider",
        "ssh h claude-guard decider",
        "claude-guard decider; claude-guard core ls",
        "claude-guard decider\nclaude-guard core ls",
        "claude-guard decider 2>&1 | grep core",
        "git commit -m 'Refuse claude-guard decider core and claude_guard/decider over ssh'",
        "cat > /tmp/a <<'E'\nclaude-guard decider core, and claude_guard/decider over ssh\nE",
        "python3 - <<'E'\nfrom claude_guard import decider\nprint('ssh h id')\nE",
        "echo 'claude-guard decider prints whether the core decides'",
        "rg -n 'claude-guard decider core' README.md",
        "echo claude-guard decider core-switch",
        "ssh h 'wc -l ~/.local/share/claude-guard/claude_guard/decider.py'",
    ],
)
def test_text_that_only_names_the_choice_is_not_refused_for_it(typed):
    assert decider.choice_verdict(typed).kind == "none"


def test_a_failure_in_the_last_step_asks(env, core, monkeypatch):
    monkeypatch.setattr(hook, "readonly", lambda *_: 1 / 0)
    assert answer(env, command="ls") == "ask"


def test_a_setting_that_changes_during_a_call_does_not_mix_the_guards(
    env, core, setting, monkeypatch
):
    monkeypatch.setattr(hook, "footgun", lambda _: setting.unlink())
    assert answer(env, command=f"runlog x -- {ONLY_DENY_PY}") is None
    assert not setting.exists()


@pytest.mark.parametrize("decided_by", ["core", "deny.py"])
def test_the_log_and_replay_follow_the_setting(
    env, setting, tmp_path, capsys, monkeypatch, decided_by
):
    monkeypatch.setenv("HOME", env["HOME"])
    setting.write_text(decided_by)
    event = json.dumps({"tool_name": "Bash", "tool_input": {"command": ONLY_DENY_PY}})
    assert side_by_side.record(event, None, env)["core_decides"] == (decided_by == "core")
    (tmp_path / "calls").write_text(json.dumps({"command": ONLY_DENY_PY}))
    cli.main(["replay", "--deny", str(tmp_path / "calls")])
    assert ("DENY" in capsys.readouterr().out) == (decided_by == "deny.py")
    allow(tmp_path, "Bash(sed:*)")
    (tmp_path / "calls").write_text(json.dumps({"command": RUNS_A_PROGRAM}))
    cli.main(["replay", "--deny", str(tmp_path / "calls")])
    assert "DENY" in capsys.readouterr().out


@pytest.mark.parametrize("broken", [None, "exit 2", "kill -9 $$"])
def test_a_core_that_crashes_asks(env, core, monkeypatch, tmp_path, broken):
    shfmt = tmp_path / "shfmt"
    if broken:
        shfmt.write_text(f"#!/bin/sh\n{broken}\n")
        shfmt.chmod(0o755)
    monkeypatch.setattr(syntax, "SHFMT", shfmt)
    assert answer(env, command="ls") == "ask"
    monkeypatch.setattr(policy, "judge_file", lambda *_: 1 / 0)
    assert answer(env, "Write", file_path="/tmp/a") == "ask"


@pytest.fixture
def installed(env, tmp_path, monkeypatch):
    """A home with the hook and the package in it, whose shfmt a test may take away."""
    shutil.copytree(HOOKS, tmp_path / ".claude/hooks")
    shim = tmp_path / decider.SHIM
    (shim.parent / SHIM.name).rename(shim)
    package = tmp_path / "installed/claude_guard"
    shutil.copytree(decider.PACKAGE, package, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(SHFMT, package / "core/shfmt")
    monkeypatch.setattr(decider, "PACKAGE", package)
    monkeypatch.setattr(decider, "SETTING", package / "decider")
    for name, value in (env | {"CLAUDE_GUARD_HOME": str(package.parent)}).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", PYTHONS)
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    return package


def test_the_core_is_chosen_after_it_passes_through_the_real_hook(installed, capsys, monkeypatch):
    # The claude user's sync service has this TMPDIR.
    monkeypatch.setenv("TMPDIR", "/tmp")
    monkeypatch.setattr(tempfile, "tempdir", None)
    assert cli.main(["decider"]) == 0
    assert "deny.py decides" in capsys.readouterr().out
    assert cli.main(["decider", "core"]) == 0
    assert f"rm {installed}/decider" in capsys.readouterr().out
    assert (installed / "decider").read_text() == "core\n"


def test_a_core_that_fails_its_smoke_test_is_not_chosen(installed, capsys):
    (installed / "core/shfmt").chmod(0o600)
    assert cli.main(["decider", "core"]) == 1
    told = capsys.readouterr().err
    assert "a harmless command: expected None, got ask" in told
    assert "the way back" not in told
    assert not (installed / "decider").exists()


@pytest.mark.parametrize("fault", [lambda *_: "ask", lambda *_: 1 / 0])
def test_the_setting_is_taken_back_when_the_installed_hook_does_not_follow_it(
    installed, monkeypatch, fault
):
    monkeypatch.setattr(decider, "smoke", lambda *_: [])
    monkeypatch.setattr(decider, "_answer", fault)
    with contextlib.suppress(ZeroDivisionError):
        assert cli.main(["decider", "core"]) == 1
    assert not (installed / "decider").exists()


@pytest.mark.parametrize("session", [True, False])
def test_the_command_needs_a_user_in_a_terminal(installed, monkeypatch, capsys, session):
    if session:
        monkeypatch.setenv("CLAUDECODE", "1")
    else:
        monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    assert cli.main(["decider", "core"]) == 1
    assert "only the user can choose the guard" in capsys.readouterr().err
    assert not (installed / "decider").exists()


def test_the_smoke_test_reports_a_hook_that_ignores_the_setting(env, tmp_path):
    shim = tmp_path / "shim"
    shim.write_text("exit 0\n")
    told = "\n".join(decider.smoke(shim, env))
    assert "the way back to deny.py: expected deny, got None" in told
    assert "a judge that hangs: expected deny, got None" in told


@pytest.mark.parametrize(
    "text", [b"core", b"core\n", b" core \n", b"core\nx", b"\ncore\n", b"core\r\n"]
)
def test_the_hook_reads_the_setting_as_python_does(installed, setting, text):
    (installed / "decider").write_bytes(text)
    setting.write_bytes(text)
    (installed / "cli.py").write_text("import time\ntime.sleep(60)\n")
    done = subprocess.run(
        ["bash", str(SHIM)],
        input="{}",
        env=os.environ | {"CLAUDE_GUARD_TIMEOUT_S": "1"},
        capture_output=True,
        text=True,
        check=True,
    )
    blocks = json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert blocks == decider.core_decides()
