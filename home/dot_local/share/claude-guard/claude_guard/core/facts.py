"""What the host says. The only module in the core that looks past the command."""

import os
import shutil
from dataclasses import dataclass


@dataclass(frozen=True)
class Facts:
    """One session's surroundings.

    Attributes:
      home: the user's home folder.
      cwd: the session's folder.
    """

    home: str
    cwd: str

    def has(self, program: str) -> bool:
        """Whether `program` is on the PATH."""
        return shutil.which(program) is not None


def here() -> Facts:
    """The facts for this process."""
    return Facts(home=os.path.expanduser("~"), cwd=os.getcwd())
