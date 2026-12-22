"""Which remote branches a `git push` certainly updates, and whether it certainly forces.

tests/core/test_pushes.py checks this against a dry run of real git.
"""

from collections.abc import Iterator
from dataclasses import dataclass

from claude_guard.core.invocation import Invocation
from claude_guard.core.words import Hole, Known, Word, parts, start


@dataclass(frozen=True)
class Update:
    """One branch a push updates. `branch` is None when only the run decides it."""

    branch: str | None
    force: bool


def updates(push: Invocation, current: str | None) -> Iterator[Update]:
    """The updates `push` certainly makes. `current` is the branch a plain push updates."""
    reading = push.reading
    if not reading.complete or reading.has("dry-run"):
        return
    configured = _configured(reading.values("config"))
    if configured is None:
        return
    force = _last(push, "force") or reading.has("mirror")
    refspecs = push.arguments[1:] or configured
    only_tags = reading.has("tags") and not push.arguments[1:]
    if only_tags or reading.has("all", "branches", "mirror"):
        if force:
            yield Update(None, force=True)
        return
    if not refspecs:
        yield Update(current, force)
    for refspec in refspecs:
        yield _update(refspec, force, current)


def _update(refspec: Word, force: bool, current: str | None) -> Update:
    force |= start(refspec).startswith("+")
    source, colon, target = start(refspec).removeprefix("+").partition(":")
    if not isinstance(refspec, Known):
        # `$SHA:main` updates main, whatever it pushes there.
        colon, target = str(parts(refspec)[-1]).rpartition(":")[1:]
        if not colon or isinstance(parts(refspec)[-1], Hole):
            return Update(None, force)
    name = target if colon else source
    if name in ("HEAD", "@"):
        return Update(current, force)
    return Update(name.removeprefix("refs/").removeprefix("heads/"), force)


def _last(push: Invocation, name: str) -> bool:
    """Whether an option that `--no-<name>` can take back is on in the end."""
    given = [each for each, _ in push.reading.options if each in (name, f"no-{name}")]
    return given[-1:] == [name]


def _configured(settings: tuple[Word, ...]) -> tuple[Word, ...] | None:
    """The refspecs that `git -c` sets for a push, or None when a setting may change what the
    push does in some other way, such as an alias, an include or a mirror."""
    found = []
    for setting in settings:
        key, _, value = start(setting).partition("=")
        key = key.lower()
        if key.endswith(".push") and isinstance(setting, Known):
            found.append(Known(value))
        elif not key or key.startswith(
            ("alias.", "remote.", "include", "url.", "push.", "branch.")
        ):
            return None
    return tuple(found)
