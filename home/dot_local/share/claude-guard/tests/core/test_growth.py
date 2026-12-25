"""The checks that keep the core small: one parser, one direction of imports, no unproven rule."""

import ast
from dataclasses import fields, replace
from functools import cache
from pathlib import Path

import pytest
from test_core_rules import HOST

from claude_guard.core import policy, syntax
from claude_guard.core.invocation import Runs
from claude_guard.core.policy import judge
from claude_guard.core.rules import RULES

CORE = Path(syntax.__file__).parent
# Each module may import only the ones before it.
ORDER = ["syntax", "words", "options", "wrappers", "commands", "facts", "specs", "invocation",
         "paths", "pushes", "effects", "policy", "rules", "explain"]  # fmt: skip
# Everything but the rules, whose examples are most of their lines. A feature that needs more
# room replaces something.
MOST_LINES = 2200
# The size of the rules and of the whole package on 2026-12-25. When either shrinks, lower it.
MOST_RULE_LINES = 740
MOST_PACKAGE_LINES = 24440
# Conditions that test_core_rules.py checks on every example of a rule at once.
PROMISED = ("shown", "foreground", "installed")


def trees() -> dict[str, ast.Module]:
    return {path.stem: ast.parse(path.read_text()) for path in CORE.glob("*.py")}


def test_no_stage_imports_a_later_one():
    found = trees()
    assert {*found} - {"__init__"} == {*ORDER}
    for name, tree in found.items():
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("claude_guard"):
                parent, _, module = (node.module or "").rpartition(".")
                assert parent in ("claude_guard", "claude_guard.core"), f"{name}: {node.module}"
                used = [each.name for each in node.names] if module == "core" else [module]
                assert all(ORDER.index(each) < ORDER.index(name) for each in used), name


def imported(tree: ast.Module) -> set[str]:
    """Every module a file imports, in either form."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {each.name for each in node.names}
        elif isinstance(node, ast.ImportFrom):
            found.add(node.module or "")
    return found


def test_only_two_modules_run_a_program():
    runs = {name for name, tree in trees().items() if "subprocess" in imported(tree)}
    assert runs == {"syntax", "facts"}  # shfmt, and git for the current branch
    assert "subprocess" in imported(ast.parse("from subprocess import run"))


def test_only_the_key_file_rule_reads_the_text_as_typed():
    readers = {
        (name, function.name)
        for name, tree in trees().items()
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef)
        for node in ast.walk(function)
        if ast.unparse(node) == "scene.text"
    }
    assert readers == {("effects", "names_key_file")}


def test_the_guard_stays_small():
    lines = {path: len(path.read_text().splitlines()) for path in CORE.parent.rglob("*.py")}
    core = {path.stem: count for path, count in lines.items() if path.parent == CORE}
    assert core.pop("rules") <= MOST_RULE_LINES
    assert sum(core.values()) <= MOST_LINES, core
    assert sum(lines.values()) <= MOST_PACKAGE_LINES


def loosened(when: object) -> list[object]:
    """`when` with one of its conditions gone, for each condition it has."""
    if not isinstance(when, Runs):
        return []
    elsewhere = ("programs", *PROMISED)
    plain = {field.name: field.default for field in fields(Runs) if field.name not in elsewhere}
    return [
        replace(when, **{name: default})
        for name, default in plain.items()
        if getattr(when, name) != default
    ]


@pytest.mark.parametrize("rule", RULES, ids=lambda rule: rule.id)
def test_an_example_proves_each_part_of_a_rule(rule, monkeypatch):
    monkeypatch.setattr(policy.syntax, "read", cache(syntax.read))

    def refused(changed) -> set[str]:
        return {text for text in (*rule.refuses, *rule.allows) if judge(text, HOST, (changed,))}

    unproven = []
    for index, when in enumerate(rule.when):
        others = rule.when[:index] + rule.when[index + 1 :]
        if refused(replace(rule, when=others)) >= {*rule.refuses}:
            unproven.append(f"no `refuses` needs {when}")
        for looser in loosened(when):
            if not refused(replace(rule, when=(*others, looser))) & {*rule.allows}:
                unproven.append(f"no `allows` stops {looser}")
    assert unproven == []
