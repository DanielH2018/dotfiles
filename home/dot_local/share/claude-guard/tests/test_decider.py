"""Which guard judges a call, driven through the hook that asks it."""

import json
import os
import shutil
import stat
from pathlib import Path

import pytest

from claude_guard import cli, decider, hook
from claude_guard.core import policy, syntax

HOOKS = Path(__file__).resolve().parents[4] / "private_dot_claude" / "hooks"
SHIM = HOOKS / "executable_guard-pre-tool-use.sh"
DEPLOYED = Path.home() / ".local/share/claude-guard/claude_guard/core/shfmt"
SHFMT = Path(os.environ.get("CLAUDE_GUARD_TEST_SHFMT") or DEPLOYED)
PYTHONS = os.environ.get("UV_PYTHON_INSTALL_DIR") or str(Path.home() / ".local/share/uv/python")

# deny.py stops each of these, and the core has nothing against it.
ONLY_DENY_PY = '"$TOOL" --version'
ONLY_DENY_PY_ASKS = 'cd "$dir" && cat Foo.SECRET'


@pytest.fixture
def env(tmp_path):
    allow = ["Bash(cat:*)", "Bash(cd:*)"]
    (tmp_path / ".claude").mkdir()
    settings = {"permissions": {"allow": allow, "deny": [], "ask": []}}
    (tmp_path / ".claude/settings.json").write_text(json.dumps(settings))
    return {"HOME": str(tmp_path), "PATH": os.environ["PATH"]}


@pytest.fixture(autouse=True)
def setting(tmp_path, monkeypatch):
    monkeypatch.setattr(syntax, "SHFMT", SHFMT)
    monkeypatch.setattr(decider, "SETTING", tmp_path / "decider")
    return tmp_path / "decider"


@pytest.fixture
def core(setting):
    setting.write_text("core\n")


def answer(env, tool="Bash", **tool_input):
    event = {"tool_name": tool, "tool_input": tool_input, "cwd": env["HOME"]}
    printed = hook.pre_tool_use(json.dumps(event), env)
    return json.loads(printed)["hookSpecificOutput"]["permissionDecision"] if printed else None


@pytest.mark.parametrize("text", [None, "", "old\n", "core please\n", b"\xff"])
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
        ("mkdir -p build", None),
        ("git commit --amend -m x", "ask"),
        ("runlog x -- sudo id", "deny"),
    ],
)
def test_the_core_decides_and_the_hooks_other_checks_stay(env, core, command, expected):
    assert answer(env, command=command) == expected


def test_deleting_the_file_goes_back_on_the_next_call(env, core, setting):
    assert answer(env, command=ONLY_DENY_PY) is None
    setting.unlink()
    assert answer(env, command=ONLY_DENY_PY) == "deny"


def test_the_core_judges_the_file_tools(env, core):
    assert answer(env, "Write", file_path="/etc/shadow") == "deny"
    assert answer(env, "NotebookEdit", notebook_path=f"{env['HOME']}/a.ipynb") is None


@pytest.mark.parametrize("decided_by", ["core", "deny.py"])
def test_no_check_approves_a_command_deny_py_stops(env, setting, monkeypatch, decided_by):
    setting.write_text(decided_by)
    assert not hook.decide(ONLY_DENY_PY_ASKS, env["HOME"], env).allow
    assert hook.decide("cat Foo", env["HOME"], env).allow
    monkeypatch.setattr(hook, "readonly", lambda *_: hook.Verdict("allow", "readonly", "read"))
    assert answer(env, command=ONLY_DENY_PY) in (None, "deny")
    assert answer(env, command="cat Foo") == "allow"


def test_a_core_that_crashes_or_has_no_shfmt_asks(env, core, monkeypatch, tmp_path):
    monkeypatch.setattr(syntax, "SHFMT", tmp_path / "gone")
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
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", PYTHONS)
    return package


def test_the_core_is_chosen_after_it_passes_through_the_real_hook(installed, capsys):
    assert cli.main(["decider"]) == 0
    assert "deny.py decides" in capsys.readouterr().out
    assert cli.main(["decider", "core"]) == 0
    assert f"rm {installed}/decider" in capsys.readouterr().out
    assert (installed / "decider").read_text() == "core\n"


def test_a_core_that_fails_its_smoke_test_is_not_chosen(installed, capsys):
    shfmt = installed / "core/shfmt"
    shfmt.chmod(shfmt.stat().st_mode & ~stat.S_IXUSR & ~stat.S_IXGRP & ~stat.S_IXOTH)
    assert cli.main(["decider", "core"]) == 1
    told = capsys.readouterr().err
    assert "a harmless command: expected None, got ask" in told
    assert "the way back" not in told
    assert not (installed / "decider").exists()
