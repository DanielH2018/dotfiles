"""What each program that runs another command runs.

A program missing from `WRAPPERS` can run a command nobody sees. Auto mode's classifier covers
that gap, so an entry is added when recorded commands use the program.

Typical usage example:

  for run in opened(words, stdin_text):
      match run:
          case Words(words): ...    # the inner command, word for word
          case Text(words): ...     # shell text to parse again
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass

from claude_guard.core.options import Table, table
from claude_guard.core.words import ANY, UNKNOWN, Hole, Known, Partial, Word, made, parts, start


@dataclass(frozen=True)
class Words:
    """An inner command given as words.

    Attributes:
      words: the inner command.
      cwd: the folder the wrapper moves to first, or None when it stays.
      keeps_stdin: whether the inner command reads the wrapper's own input.
      assigns: the variables the wrapper sets for it, by name.
    """

    words: tuple[Word, ...]
    cwd: Word | None = None
    keeps_stdin: bool = True
    assigns: tuple[tuple[str, Word], ...] = ()


@dataclass(frozen=True)
class Text:
    """An inner command given as shell text, one word or several to join with spaces.

    Attributes:
      words: the text.
      cwd: the folder it starts in, or None for the wrapper's own.
      same_shell: whether a `cd` in it moves the commands after the wrapper.
    """

    words: tuple[Word, ...]
    cwd: Word | None = None
    same_shell: bool = False


type Run = Words | Text
type Opener = Callable[[tuple[Word, ...], Word | None], Iterator[Run]]


def opened(name: str, args: tuple[Word, ...], stdin: Word | None) -> Iterator[Run]:
    """What `name` runs when given `args`, with `stdin` as its heredoc if it has one."""
    if opener := WRAPPERS.get(name):
        yield from opener(args, stdin)


def _prefix(options: Table, *, skip: int = 0, assigns: bool = False, chdir: str = "") -> Opener:
    """A wrapper whose own options are followed by the command, such as `timeout`."""

    def opener(args: tuple[Word, ...], stdin: Word | None) -> Iterator[Run]:
        read = options.read(args)
        words = read.operands[skip:]
        found = []
        if assigns and words[:1] == (Known("-"),):  # `env -` is `env -i`
            words = words[1:]
        while assigns and words and "=" in start(words[0]):
            name, _, value = start(words[0]).partition("=")
            found.append((name, made([value, *parts(words[0])[1:]])))
            words = words[1:]
        own = args[: len(args) - len(read.operands)]
        # `command -$X a` may only look `a` up.
        unsure = any(isinstance(each, Partial) and start(each).startswith("-") for each in own)
        if words and not unsure and not read.has("opaque"):
            yield Words(words, next(iter(read.values(chdir)), None), assigns=tuple(found))

    return opener


def _after_dashes(args: tuple[Word, ...], stdin: Word | None) -> Iterator[Run]:
    if Known("--") in args:
        yield Words(args[args.index(Known("--")) + 1 :])


def _uv(args: tuple[Word, ...], stdin: Word | None) -> Iterator[Run]:
    before = _UV.read(args)
    if before.operands[:1] != (Known("run"),):
        return
    after = _UV.read(before.operands[1:])
    words = after.operands
    if after.has("module"):
        words = (Known("python"), Known("-m"), *words)
    if words:
        yield Words(
            words, next(iter((*after.values("directory"), *before.values("directory"))), None)
        )


def _container(args: tuple[Word, ...], stdin: Word | None) -> Iterator[Run]:
    """`docker exec C cmd` and `kubectl exec P -- cmd`, which run the command elsewhere."""
    if Known("--") in args and Known("exec") in args[: args.index(Known("--"))]:
        yield Words(args[args.index(Known("--")) + 1 :], UNKNOWN)
    elif args[:1] == (Known("exec"),) or args[:2] == (Known("compose"), Known("exec")):
        words = _EXEC.read(args[args.index(Known("exec")) + 1 :]).operands[1:]
        if words:
            yield Words(words, UNKNOWN)


def _shell(args: tuple[Word, ...], stdin: Word | None) -> Iterator[Run]:
    read = SHELL.read(args)
    if read.has("c"):
        yield Text(read.operands[:1])
    elif stdin and (not read.operands or read.has("s")):
        yield Text((stdin,))


def _eval(args: tuple[Word, ...], stdin: Word | None) -> Iterator[Run]:
    yield Text(args[1:] if args[:1] == (Known("--"),) else args, same_shell=True)


def _trap(args: tuple[Word, ...], stdin: Word | None) -> Iterator[Run]:
    if len(args) > 1 and args[0] not in (Known("-"), Known("-p"), Known("-l")):
        yield Text((args[1] if args[0] == Known("--") else args[0],), cwd=UNKNOWN)


def _ssh(args: tuple[Word, ...], stdin: Word | None) -> Iterator[Run]:
    read = _SSH.read(args)
    if words := _SSH.read(read.operands[1:]).operands:  # options may follow the host too
        yield Text(words, cwd=UNKNOWN)
    elif read.operands and stdin:
        yield Text((stdin,), cwd=UNKNOWN)


def _find(args: tuple[Word, ...], stdin: Word | None) -> Iterator[Run]:
    rest = list(args)
    while rest:
        flag = rest.pop(0)
        if flag not in map(Known, ("-exec", "-execdir", "-ok", "-okdir")):
            continue
        words = []
        while rest and rest[0] not in (Known(";"), Known("+")):
            words.append(_each(rest.pop(0), "{}"))
        yield Words(tuple(words), UNKNOWN if start(flag).endswith("dir") else None)


def _xargs(args: tuple[Word, ...], stdin: Word | None) -> Iterator[Run]:
    read = _XARGS.read(args)
    if not read.operands:
        return
    if marks := read.values("replace-word"):
        mark = marks[-1].text if isinstance(marks[-1], Known) else ""
        words = tuple(_each(word, mark or "{}") for word in read.operands)
    elif read.has("replace"):
        words = tuple(_each(word, "{}") for word in read.operands)
    else:
        words = (*read.operands, ANY)
    yield Words(words, keeps_stdin=False)


def _each(word: Word, mark: str) -> Word:
    """The word with `mark`, which the wrapper replaces for each item, turned into a hole."""
    found: list[str | Hole] = []
    for part in parts(word):
        if isinstance(part, Hole):
            found.append(part)
        else:
            for index, piece in enumerate(part.split(mark)):
                found += [Hole(), piece] if index else [piece]
    return made(found, word.count if isinstance(word, Partial) else "one")


SHELL = table(
    "-abcefhiklmnprstuvxBCDEHPT", "-oO=", "--rcfile,init-file=",
    "--norc,noprofile,login,posix,restricted,verbose", permutes=False,
)  # fmt: skip
SHELLS = ("bash", "sh", "zsh", "dash", "ksh")
_SSH = table("-BbcDEeFIiJLlmOoPpQRSWw=", "-46AaCfGgKkMNnqsTtVvXxYy", permutes=False)
_EXEC = table(
    "-dituT", "-euwn=", "--detach,interactive,tty,privileged,no-TTY,stdin",
    "--env,env-file,user,workdir,index,detach-keys,container,namespace=", permutes=False,
)  # fmt: skip
_XARGS = table(
    "-0rtpxo", "-adELnPs=", "--arg-file,delimiter,max-args,max-procs,max-chars=",
    "I replace-word=", "i replace[=]", "-el[=]", "--eof,max-lines[=]", permutes=False,
)  # fmt: skip
_UV = table(
    "m module", "-svqnU", "-wCPfip=",
    """--with,with-editable,with-requirements,extra,no-extra,group,no-group,only-group,
    no-editable-package,env-file,package,python,python-platform,index,default-index,index-url,
    extra-index-url,find-links,index-strategy,keyring-provider,upgrade-package,upgrade-group,
    resolution,prerelease,prerelease-package,fork-strategy,exclude-newer,exclude-newer-package,
    no-sources-package,reinstall-package,link-mode,config-setting,config-settings-package,
    no-build-isolation-package,no-build-package,no-binary-package,cache-dir,refresh-package,
    color,tls-ca-store,allow-insecure-host,directory,project,config-file=""",
    permutes=False,
)  # fmt: skip

WRAPPERS: dict[str, Opener] = {
    "timeout": _prefix(table("-fpv", "-ks=", "--kill-after,signal=", permutes=False), skip=1),
    "env": _prefix(
        table("-i0v", "u unset=", "C chdir=", "S split-string opaque=", permutes=False),
        assigns=True,
        chdir="chdir",
    ),
    "nice": _prefix(table("-0123456789", "n adjustment=", permutes=False)),
    **dict.fromkeys(("nohup", "setsid", "builtin"), _prefix(table(permutes=False))),
    "stdbuf": _prefix(table("-ioe=", "--input,output,error=", permutes=False)),
    "time": _prefix(table("-apv", "-fo=", "--format,output=", permutes=False)),
    "command": _prefix(table("-p", "v opaque", "V opaque", permutes=False)),
    "exec": _prefix(table("-cl", "-a=", permutes=False)),
    "uv": _uv,
    **dict.fromkeys(("redproof", "runlog"), _after_dashes),
    **dict.fromkeys(SHELLS, _shell),
    "eval": _eval,
    "trap": _trap,
    "ssh": _ssh,
    "find": _find,
    "xargs": _xargs,
    **dict.fromkeys(("docker", "kubectl"), _container),
}
