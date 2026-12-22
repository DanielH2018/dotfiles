"""The pinned shfmt, and the Hypothesis profiles the property tests run under.

`ci` is the default. It fixes the seed, so a failure on a pull request repeats, and it finds
nothing new once a property has passed. `sweep` draws ten times as many fresh inputs, and
.github/workflows/property-sweep.yml runs it every night. To keep what a sweep finds, pin the
failing input as an `@example` on the test.

Run: pytest --hypothesis-profile=sweep tests/core
"""

import os
import platform
import re
from hashlib import sha256
from pathlib import Path

import pytest
from hypothesis import settings

from claude_guard.core import syntax

settings.register_profile("ci", derandomize=True, database=None, deadline=None, max_examples=300)
settings.register_profile("sweep", database=None, deadline=None, max_examples=3000, print_blob=True)
settings.load_profile("ci")

EXTERNALS = Path(__file__).resolve().parents[6] / "home" / ".chezmoiexternal.toml.tmpl"
DEPLOYED = Path.home() / ".local/share/claude-guard/claude_guard/core/shfmt"
FETCH = (
    "no pinned shfmt: run `chezmoi --source <this checkout> apply --parent-dirs "
    f"{DEPLOYED}`, or point CLAUDE_GUARD_TEST_SHFMT at the pinned build"
)


def pinned_digest() -> str:
    """The SHA-256 that .chezmoiexternal.toml.tmpl gives for this machine's shfmt."""
    machine = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine(), platform.machine())
    key = f"{platform.system().lower()}/{machine}"
    found = re.search(rf'"{key}" "([0-9a-f]{{64}})"', EXTERNALS.read_text())
    assert found, f"{EXTERNALS.name} pins no shfmt for {key}"
    return found[1]


@pytest.fixture(scope="session", autouse=True)
def shfmt() -> Path:
    """The pinned shfmt, in the place `syntax` looks for it.

    The source tree has no copy, because chezmoi would deploy it."""
    named = os.environ.get("CLAUDE_GUARD_TEST_SHFMT")
    binary = Path(named) if named else DEPLOYED
    assert binary.is_file(), FETCH
    assert sha256(binary.read_bytes()).hexdigest() == pinned_digest(), f"{binary}: {FETCH}"
    syntax.SHFMT = binary
    return binary
