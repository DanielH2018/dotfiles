"""Every rule against its own examples, and the promises the whole guard makes about them."""

import shlex
from collections.abc import Iterator
from dataclasses import fields, is_dataclass, replace

import pytest
from hypothesis import given
from hypothesis import strategies as st

from claude_guard.core import syntax
from claude_guard.core.facts import Facts
from claude_guard.core.invocation import Runs
from claude_guard.core.policy import UNREADABLE, Rule, judge
from claude_guard.core.rules import RULES
from claude_guard.core.syntax import Script, read


class Host(Facts):
    """A host with every program installed, whose repositories are all on branch feat."""

    def has(self, program: str) -> bool:
        return True

    def push_branch(self, folder: str) -> str | None:
        return "feat"


HOST = Host(home="/home/u", cwd="/home/u/repo")
REFUSED = [(rule, text) for rule in RULES for text in rule.refuses]
ALLOWED = [(rule, text) for rule in RULES for text in rule.allows]
refused = st.sampled_from([(rule.id, text) for rule, text in REFUSED])
examples = st.sampled_from([text for _, text in REFUSED + ALLOWED])


def refusals(text: str, rules: tuple[Rule, ...] = RULES) -> set[str]:
    return {refusal.rule for refusal in judge(text, HOST, rules)}


@pytest.mark.parametrize(("rule", "text"), REFUSED, ids=lambda value: getattr(value, "id", value))
def test_a_rule_alone_refuses_its_examples(rule, text):
    assert refusals(text, (rule,)) == {rule.id}


@pytest.mark.parametrize(("rule", "text"), ALLOWED, ids=lambda value: getattr(value, "id", value))
def test_a_rule_alone_allows_its_near_misses(rule, text):
    assert refusals(text, (rule,)) == set()


def test_every_rule_has_a_name_of_its_own_and_examples_and_evidence():
    assert len({rule.id for rule in RULES} | {UNREADABLE}) == len(RULES) + 1
    for rule in RULES:
        assert rule.refuses and rule.allows and rule.evidence, rule.id
        assert rule.reason.endswith(".") and rule.instead.endswith("."), rule.id


def with_condition(name: str) -> list[tuple[Rule, str]]:
    """The examples of each rule that sets a condition in every one of its Runs."""
    return [
        (rule, text)
        for rule, text in REFUSED
        if all(getattr(when, name) for when in rule.when if isinstance(when, Runs))
        and any(isinstance(when, Runs) for when in rule.when)
    ]


def test_a_secret_kept_in_a_variable_is_not_shown():
    examples = with_condition("shown")
    assert {rule.id for rule, _ in examples} == {"print-credential", "unit-environment"}
    for rule, text in examples:
        assert refusals(f"x=$({text})", (rule,)) == set(), text
        assert refusals(f"{{ {text}; }} > /dev/null", (rule,)) == set(), text


def test_a_wait_in_the_background_holds_nobody_up():
    examples = with_condition("foreground")
    assert {rule.id for rule, _ in examples} == {"wait-by-hand"}
    background = replace(HOST, background=True)
    for rule, text in examples:
        assert judge(text, background, (rule,)) == (), text
    assert judge("sudo ls", background, RULES)


def test_a_rule_that_names_a_tool_needs_it_on_the_host():
    class Bare(Host):
        def has(self, program: str) -> bool:
            return False

    examples = with_condition("installed")
    assert {rule.id for rule, _ in examples} == {"use-ghread", "use-dockq"}
    for rule, text in examples:
        assert judge(text, Bare(HOST.home, HOST.cwd), (rule,)) == (), text
    assert judge("sudo ls", Bare(HOST.home, HOST.cwd), RULES)


def test_a_plain_push_is_judged_by_the_branch_its_folder_is_on():
    class OnMain(Host):
        def push_branch(self, folder: str) -> str | None:
            return {"/home/u/repo": "main", "/home/u/repo/sub": "feat"}.get(folder)

    host = OnMain(HOST.home, HOST.cwd)
    pushes = ("git push", "git push origin HEAD", "git status && git push", "cd sub/.. && git push",
              "git commit -m x && git push", "git -C sub/.. push", "ls && git push")  # fmt: skip
    for text in pushes:
        assert [refusal.rule for refusal in judge(text, host, RULES)] == ["push-main"], text
    for text in ("git -C sub push", "cd sub && git push", "cd $X && git push", "git -C $X push",
                 "git switch x && git push", "git $X && git push",
                 "$X && git push"):  # fmt: skip
        assert judge(text, host, RULES) == (), text


def test_a_rule_asks_only_where_its_mode_says_so():
    for rule, text in REFUSED:
        assert [each.ask for each in judge(text, HOST, (rule,))] == [rule.mode == "ask"], text


def test_a_rule_that_is_off_or_only_logged_refuses_nothing():
    for mode in ("off", "log"):
        for rule in RULES:
            quiet = Rule(**{**vars(rule), "mode": mode})
            assert refusals(rule.refuses[0], (quiet,)) == set()


@pytest.mark.parametrize(
    "text",
    ["if true", "echo a\r", "cat <<E\nx", "cat <<E\na \\\nb\nE\n", "time -- date"],
)
def test_a_command_the_guard_cannot_read_is_refused_with_a_way_out(text):
    (refusal,) = judge(text, HOST, RULES)
    assert refusal.rule == UNREADABLE
    assert refusal.message.count(".") >= 2


def test_a_message_holds_only_what_the_rule_says():
    (refusal,) = judge("GH_HOST=private.example gh auth token", HOST, RULES)
    assert "private.example" not in refusal.message


# --- Promises about every rule, checked on every example --------------------------------------


def arguments(text: str) -> list[tuple[int, int]]:
    """Where each word of each command in `text` starts and ends, in bytes."""

    def calls(node: object) -> Iterator[tuple[int, int]]:
        if isinstance(node, dict) and node.get("Type") == "CallExpr":
            for word in node.get("Args", ()):
                yield word["Pos"]["Offset"], word["End"]["Offset"]
        for child in syntax.children(node) if isinstance(node, dict | list) else ():
            yield from calls(child)

    script = read(text)
    assert isinstance(script, Script)
    return sorted(set(calls(script.root)))


def replaced(text: str, span: tuple[int, int], new: str) -> str:
    source = text.encode()
    return (source[: span[0]] + new.encode() + source[span[1] :]).decode()


@given(st.data())
def test_making_a_word_unknown_never_adds_a_refusal(data):
    text = data.draw(examples)
    if not (spans := arguments(text)):
        return
    span = data.draw(st.sampled_from(spans))
    first = _slice(text, span)[0]
    known_start = f"{first}$X" if first.isalnum() or first in "-/." else "$X"
    unknown = data.draw(st.sampled_from(['"$X"', "$X", '"$(date)"', known_start]))
    changed = replaced(text, span, unknown)
    assert refusals(changed) <= refusals(text), changed


@given(st.data())
def test_quoting_a_plain_word_never_changes_the_answer(data):
    text = data.draw(examples)
    spans = arguments(text)
    plain = [s for s in spans if shlex.quote(_slice(text, s)) == _slice(text, s)]
    if not plain:
        return
    span = data.draw(st.sampled_from(plain))
    word = _slice(text, span)
    cut = data.draw(st.integers(0, len(word)))
    spelled = data.draw(
        st.sampled_from([f"'{word}'", f'"{word}"', f"{word[:cut]}''{word[cut:]}", f"\\{word}"])
    )
    assert refusals(replaced(text, span, spelled)) == refusals(text), spelled


def _slice(text: str, span: tuple[int, int]) -> str:
    return text.encode()[span[0] : span[1]].decode()


CONTEXTS = [
    "true; {}",
    "true && {{ {}\n}}",
    "false || {{ {}\n}}",
    "{{ {}\n}}",
    "( {}\n)",
    "if true; then {}\nfi",
    "for i in 1 2; do {}\ndone",
    "while true; do {}\ndone",
    "case x in x) {}\n;; esac",
    "echo $( {}\n)",
    'echo "$( {}\n)"',
    "f() {{ {}\n}}; f",
    DETACHED := "{{ {}\n}} &",
]


@given(refused, st.lists(st.sampled_from(CONTEXTS), min_size=1, max_size=3))
def test_a_refused_command_stays_refused_inside_other_shell(example, contexts):
    name, text = example
    for context in contexts:
        text = context.format(text)
    # A wait that the shell goes on without holds nobody up.
    assert name in refusals(text) or (name == "wait-by-hand" and DETACHED in contexts), text


QUOTED = [
    "echo {}",
    "grep -rn {} docs",
    "git commit -m {}",
    "python3 -c {}",
    "x={}",
    "cat > notes.md <<'END-OF-TEXT'\n{}\nEND-OF-TEXT",
]


@given(refused, st.sampled_from(QUOTED))
def test_a_refused_command_as_text_is_not_refused(example, holder):
    _, text = example
    whole = "<<" in holder
    found = refusals(holder.format(text if whole else shlex.quote(text)))
    assert found <= {"key-file"}  # the one rule that reads text on purpose


@given(refused, st.permutations(RULES), st.integers(0, len(RULES)))
def test_rules_are_independent_of_their_order_and_of_each_other(example, rules, keep):
    _, text = example
    assert refusals(text, tuple(rules)) == refusals(text)
    kept = tuple(rules[:keep])
    assert refusals(text, kept) == refusals(text) & {rule.id for rule in kept}


def is_data(value: object) -> bool:
    """Whether a value is text, a number, or a tuple or dataclass of those."""
    if is_dataclass(value):
        return all(is_data(getattr(value, field.name)) for field in fields(value))
    if isinstance(value, tuple):
        return all(map(is_data, value))
    return isinstance(value, str | int)


def test_no_rule_holds_code():
    assert [rule.id for rule in RULES if not is_data(rule)] == []
    assert not is_data(replace(RULES[0], when=(lambda command: True,)))
