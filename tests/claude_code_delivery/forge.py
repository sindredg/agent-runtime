"""The run's Gitea: a repository of its own, and what the job left in it.

Set up and read with the admin's login and with git, never through the runtime.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .record import Delivery, ForgeRead


@dataclass(frozen=True)
class Forge:
    repository: str  # owner/name
    base_sha: str
    token: str = field(repr=False)  # the bot's

    def settings(self) -> dict[str, str]:
        """The three DELIVERY_FORGE_ variables of compose.delivery.yml."""
        raise NotImplementedError


def start() -> None:
    """Gitea up and healthy. The caller has taken the key out of this process first."""
    raise NotImplementedError


def set_up(name: str) -> Forge:
    """The admin, the bot, a new repository and the bot's new token.

    The repository's one commit on `main` holds the file BASE and nothing else,
    so a missing README of the job shows as missing. A repository that exists is
    an error. The token has the scopes write:repository and read:user only.
    """
    raise NotImplementedError


def read(
    forge: Forge, operations: Sequence[str], sample: bytes, work: Path
) -> tuple[ForgeRead, Delivery | None]:
    """What the repository holds after the job. No delivery without one new branch.

    Writes a bare mirror, `delivery.bundle` (both branches, clonable),
    `delivery.diff` (base to head) and `pull-request.md` (title and body) into
    `work`. `operations` are the job's operation ids: a marker counts only as the
    last line and only with one of them.
    """
    raise NotImplementedError
