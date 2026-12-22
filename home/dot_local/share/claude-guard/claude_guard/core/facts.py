"""What the host says. The only module in the core that looks past the command."""

import os
import shutil
import subprocess
from dataclasses import dataclass


@dataclass(frozen=True)
class Facts:
    """One session's surroundings.

    Attributes:
      home: the user's home folder.
      cwd: the session's folder.
      background: whether the call was sent to the background.
    """

    home: str
    cwd: str
    background: bool = False

    def has(self, program: str) -> bool:
        """Whether `program` is on the PATH."""
        return shutil.which(program) is not None

    def push_branch(self, folder: str) -> str | None:
        """The remote branch a plain `git push` from `folder` updates, or None when unknown."""
        for ref in ("@{push}", "HEAD"):
            found = self._git(folder, "rev-parse", "--symbolic-full-name", ref)
            if found and found.startswith("refs/heads/"):
                return found.removeprefix("refs/heads/")
            if found and found.startswith("refs/remotes/"):
                return found.split("/", 3)[-1]
        return None

    def _git(self, folder: str, *args: str) -> str | None:
        try:
            done = subprocess.run(
                ["git", "-C", folder, *args],
                capture_output=True,
                text=True,
                timeout=1,
                check=False,
            )
        except OSError, subprocess.SubprocessError:
            return None
        return done.stdout.strip() if done.returncode == 0 else None


def here() -> Facts:
    """The facts for this process."""
    return Facts(home=os.path.expanduser("~"), cwd=os.getcwd())
