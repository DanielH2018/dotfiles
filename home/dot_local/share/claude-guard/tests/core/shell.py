"""Harmless random bash, and what bash really ran.

The only program a generated script starts is `rec`, which records its own arguments. No test
runs a dangerous command or a recorded one.
"""

import os
import re
import shlex
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path

from hypothesis import strategies as st

from claude_guard.core.words import HOME, Hole, Known, Partial, Word

BASH = os.environ.get("CLAUDE_GUARD_TEST_BASH", "bash")
FOLDER = Path(tempfile.mkdtemp(prefix="claude-guard-core-"))
LOG = FOLDER / "log"
VARIABLES = {"HOME": str(FOLDER), "V": "v w", "E": ""}
(FOLDER / "rec").write_text('#!/bin/sh\nprintf "%s\\0" "$#" "$@" >> "$RECLOG"\n')
(FOLDER / "rec").chmod(0o755)


def ran(script: str) -> tuple[list[tuple[str, ...]], int]:
    """The arguments of each `rec` that bash ran for `script`, and bash's exit status."""
    LOG.write_text("")
    done = subprocess.run(
        [BASH, "--norc", "--noprofile", "-c", script],
        env={"PATH": f"{FOLDER}:/usr/bin:/bin", "RECLOG": str(LOG), **VARIABLES},
        cwd=FOLDER,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=20,
        check=False,
    )
    fields, runs = LOG.read_text().split("\0")[:-1], []
    while fields:
        count = int(fields.pop(0))
        runs.append(tuple(fields[:count]))
        del fields[:count]
    return runs, done.returncode


def covers(words: Sequence[Word], argv: Sequence[str]) -> bool:
    """Whether bash could have turned `words` into exactly `argv`."""
    if not words:
        return not argv
    match words[0]:
        case Partial(count="any"):
            return any(covers(words[1:], argv[n:]) for n in range(len(argv) + 1))
        case Known(text):
            return argv[:1] == (text,) and covers(words[1:], argv[1:])
        case Partial(parts):
            pattern = "".join(map(_pattern, parts))
            matches = argv and re.fullmatch(pattern, argv[0], re.S)
            return bool(matches) and covers(words[1:], argv[1:])


def _pattern(part: str | Hole) -> str:
    if isinstance(part, Hole):
        return re.escape(VARIABLES["HOME"]) if part == HOME else ".*"
    return re.escape(part)


def double_quoted(text: str) -> str:
    return '"' + "".join("\\" + c if c in '$`"\\' else c for c in text) + '"'


def _backslashed(text: str) -> str:
    return "".join("\\" + c for c in text) or "''"


def _mixed(text: str) -> str:
    each = (shlex.quote(c) if i % 2 else double_quoted(c) for i, c in enumerate(text))
    return "".join(each) or "''"


QUOTINGS = st.sampled_from([shlex.quote, double_quoted, _backslashed, _mixed])
PLAIN = st.text(alphabet="ab -=/.$`\"'\\*?~#{},!&;|<>()[]\t%é", max_size=7)
quoted = st.builds(lambda text, quoting: quoting(text), PLAIN, QUOTINGS)
EXPANDING = r"""$V "$V" $E "$E" ${V}x "a$V" * r?c [r]ec {a,b} x{1..3} ~ ~/z ~"/z" $'a\tb' $'\x41'
$"q" a$E $((1+1)) `echo\ q` a=~ '*' "{a,b}" \~ \* --o=$V \{a,b} {a} {a,b a#b $HOME "$HOME/a"
${HOME}/b "\a" "\*" ${V#v} "${V:-a}" [ ] [a "$@" a\=~/b"""
expanding = st.sampled_from(EXPANDING.split())
joined_lines = st.sampled_from(["a\\\nb", '"a\\\nb"', "'a\\\nb'"])
argument = st.one_of(quoted, expanding, joined_lines)
name = st.sampled_from(["rec", "'rec'", '"rec"', "r\\ec", "re''c", 'r"e"c'])
PREFIXES = """|A=1 |>/dev/null |2>&1 |A='x y' B=2 |env |env A=1 |env -u A |timeout 5 |
timeout -k 1 5 |timeout -s TERM 5 |command |nice |nice -n 1 |nohup |builtin command |! |exec |
env - PATH="$PATH" RECLOG="$RECLOG" |env --unset=A |env -uA A=1 |timeout --signal=KILL 5 |
timeout --kill-after 1 5 |nice -5 |exec -a x |command -- |A+=1 |A=$V |{fd}>&1 |</dev/null """
prefix = st.sampled_from([p.lstrip("\n") for p in PREFIXES.split("|")])
leaf = st.builds(
    lambda before, program, args: before + " ".join([program, *args]),
    prefix,
    name,
    st.lists(argument, max_size=3),
)

# Every shape that holds two scripts, `A` and `B`. `DECOY` marks text bash never runs.
FORMS = {
    "sequence": "A; B",
    "lines": "A\nB",
    "and": "{ A\n} && { B\n}",
    "or": "{ A\n} || { B\n}",
    "pipe": "{ A\n} | { B\n}",
    "background": "{ A\n} & wait; B",
    "group": "{ A; }\nB",
    "subshell": "( A ); B",
    "for": "for i in 1; do A\ndone; B",
    "arithmetic for": "for ((i=0;i<1;i++)); do A\ndone; B",
    "if": "if A; then B\nfi",
    "else": "if false; then rec NEVER; elif A; then B\nelse B\nfi",
    "while": "while A; do B; break; done",
    "until": "until A; do B; break; done",
    "case": "case x in x) A;; esac; B",
    "function": "f() { A; }; f; B",
    "substitution": "true $(A\n); B",
    "quoted substitution": 'true "x$(A\n)y"; B',
    "assignment": "x=$(A\n); B",
    "array": "x=(1 $(A\n)); B",
    "export": "export Q=$(A\n); B",
    "default": "true ${zz:-$(A\n)}; B",
    "arithmetic": "true $(( 1 + $({ A\n} >/dev/null; echo 1) )); B",
    "test": "[[ x$(A\n) == x ]]; B",
    "process": "cat <(A\n) >/dev/null; B",
    "redirect": "{ A; } >/dev/null 2>&1; B",
    "herestring": "cat <<< $(A\n); B",
    "heredoc": "cat <<EOF\n$(A\n)\nEOF\nB",
    "quoted heredoc": "cat <<'EOF'\nrec DECOY $(rec DECOY)\nEOF\nA\nB",
    "comment": "true # rec DECOY\nA\nB",
    "quoted text": "true 'rec DECOY; $(rec DECOY)'\nA; B",
    "time": "time A; B",
    "for over output": "for i in $(A\n); do :; done; B",
    "select": "select i in 1; do A\nbreak; done <<< 1; B",
    "subshell function": "f() ( A\n); f; B",
    "local": "f() { local q=$(A\n); }; f; B",
    "array element": "x[0]=$(A\n); B",
    "array index": "x[$({ A\n} >/dev/null; echo 0)]=1; B",
    "append": "x+=$(A\n); B",
    "assigned default": ": ${zy:=$(A\n)}; B",
    "replacement": "true ${HOME/x/$(A\n)}; B",
    "read": "while read -r q; do :; done < <(A\n); B",
    "pattern": "case x in $(A\n)) ;; *) B;; esac",
    "output to a process": "true > >(A\n); wait; B",
    "tested output": "[[ $(A\n) == * ]]; B",
    "coproc": "coproc { A\n}; wait; B",
}
NESTED = {
    "bash -c": lambda a: f"bash -c {shlex.quote(a)}",
    "bash -c in double quotes": lambda a: f"bash -ec {double_quoted(a)}",
    "eval": lambda a: f"eval {shlex.quote(a)}",
    "bash heredoc": lambda a: f"bash <<'EOS'\n{a}\nEOS",
    "bash with an option": lambda a: f"bash -o pipefail -c {shlex.quote(a)}",
    "bash fed through bash -c": lambda a: f"bash -c bash <<'EOS'\n{a}\nEOS",
    "backticks": lambda a: a if "`" in a else "true `" + re.sub(r"([\\$])", r"\\\1", a) + "\n`",
}


def _fill(form: str, a: str, b: str) -> str:
    return re.sub(r"\b[AB]\b", lambda m: a if m[0] == "A" else b, FORMS[form])


def _grow(smaller: st.SearchStrategy[str]) -> st.SearchStrategy[str]:
    forms = st.builds(_fill, st.sampled_from(sorted(FORMS)), smaller, smaller)
    nested = st.builds(lambda kind, a: NESTED[kind](a), st.sampled_from(sorted(NESTED)), smaller)
    return st.one_of(forms, forms, nested)


scripts = st.recursive(leaf, _grow, max_leaves=5)
