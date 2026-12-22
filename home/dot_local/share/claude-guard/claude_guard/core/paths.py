"""Which files are off limits, and whether a path is certainly one of them."""

import json
import posixpath
import re
from fnmatch import fnmatchcase
from functools import cache
from pathlib import Path

from claude_guard.core.commands import within
from claude_guard.core.facts import Facts
from claude_guard.core.words import HOME, WILDCARD, Word, parts

# Stands for a stretch of a path that is only known at run time. No pattern names it, so a
# pattern matches it only through a `*`, which means the match holds whatever it turns out to be.
UNKNOWN = "\ue000"

# The deployed files a session must change through chezmoi. A folder covers what is under it.
GUARD = (
    ".claude/hooks", ".claude/agents", ".claude/skills", ".claude/rules", ".claude/commands",
    ".claude/output-styles", ".claude/scripts", ".claude/workflows", ".claude/plugins",
    ".claude/settings.json", ".claude/settings.local.json", ".claude/CLAUDE.md",
    ".claude/CLAUDE.local.md", ".claude/keybindings.json", ".claude/statusline-command.sh",
    ".local/bin", ".local/share/claude-guard",
)  # fmt: skip
_GIT = (
    "*/.git/config", "*/.git/config.worktree", "*/.git/worktrees/*/config*", "*/.git/hooks",
    "*/.git/hooks/*", "*/.git/modules/*/config", "*/.git/modules/*/hooks/*", "/etc/gitconfig",
    "~/.gitconfig", "~/.config/git/*",
)  # fmt: skip
_STARTUP = (
    "~/.bashrc", "~/.bash_profile", "~/.bash_login", "~/.bash_logout", "~/.profile", "~/.zshrc",
    "~/.zshenv", "~/.zprofile", "~/.zlogin", "~/.zlogout", "~/.config/fish/config.fish",
    "/etc/profile", "/etc/bash.bashrc", "*/.ssh/authorized_keys",
)  # fmt: skip
_DEVICE = ("/dev/sd*", "/dev/nvme*", "/dev/vd*", "/dev/mmcblk*", "/dev/dm-*", "/dev/mapper/*",
           "/dev/disk/*", "/dev/loop*", "/dev/md*")  # fmt: skip
# SOPS checks a file's integrity, so an edit that goes around `sops` breaks it.
_SOPS = ("*/secret.yaml", "*/secrets.yaml", "*/secret.yml", "*/secrets.yml", "*?.sops.yaml",
         "*?.sops.yml", "*?.sops.json", "*?.sops.env", "*?.sops.ini")  # fmt: skip
_SECRETS = Path(__file__).parents[1] / "secret_paths.json"
# Committed templates, which hold placeholder values.
_TEMPLATES = (".env.example", ".env.sample", ".env.template")


def resolved(word: Word, folder: Word | None, facts: Facts) -> str:
    """The absolute path a word names, with UNKNOWN for what only the run decides."""
    fill = {HOME: facts.home, WILDCARD: "*"}
    text = "".join(
        part if isinstance(part, str) else fill.get(part, UNKNOWN)
        for part in parts(within(folder, word))
    )
    if not text.startswith(("/", UNKNOWN)):
        text = posixpath.join(facts.cwd, text)
    return posixpath.normpath(text).replace("//", "/")  # normpath keeps two leading slashes


def groups(path: str, facts: Facts, *, writes: bool) -> set[str]:
    """Which protected groups the path certainly belongs to: any of "secret", "guard", "git",
    "startup" and "device". A scratch copy under /tmp belongs to none, but a name in an
    unknown folder counts."""
    if path.startswith(("/tmp/", "/var/tmp/", "/private/tmp/")):
        return set()
    arms = _secret_arms() if writes else (*_secret_arms(), "*.env")
    secret = _matches(path.lower(), arms, facts) and not _may_be_public(path)
    found = {"secret"} if secret else set()
    if writes:
        found |= {"guard"} if any(_under(path, f"~/{each}", facts) for each in GUARD) else set()
        named = {"secret": _SOPS, "git": _GIT, "startup": _STARTUP, "device": _DEVICE}
        found |= {name for name, arms in named.items() if _matches(path, arms, facts)}
    return found


def is_everything(path: str, facts: Facts) -> bool:
    """Whether deleting the path deletes the root or the home folder."""
    whole = ("/", facts.home, posixpath.dirname(facts.home))
    return path in whole or path in [posixpath.join(folder, "*") for folder in whole]


def _matches(path: str, arms: tuple[str, ...], facts: Facts) -> bool:
    """Whether an arm matches. Its `*` crosses folders, but its last part matches only a name."""
    name = path.rpartition("/")[2]
    return any(
        fnmatchcase(path, arm.replace("~", facts.home, 1))
        and fnmatchcase(name, arm.rpartition("/")[2])
        for arm in arms
    )


def _under(path: str, name: str, facts: Facts) -> bool:
    folder = name.replace("~", facts.home, 1)
    return path == folder or path.startswith(folder + "/")


def _may_be_public(path: str) -> bool:
    """Whether some value of its unknown parts makes it a public key, ciphertext or a template."""
    name = path.rpartition("/")[2].replace("*", UNKNOWN)
    pattern = "".join(".*" if c == UNKNOWN else re.escape(c) for c in name)
    public = name.endswith((".pub", ".sops.env", f"{UNKNOWN}.env"))
    return public or any(re.fullmatch(pattern, each) for each in _TEMPLATES)


@cache
def _secret_arms() -> tuple[str, ...]:
    entries = json.loads(_SECRETS.read_text())["entries"]
    return tuple(arm.lower() for entry in entries for arm in entry["case_arms"])
