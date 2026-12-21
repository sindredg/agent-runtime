"""What leaves the run: checked files, their hashes, and the raw files encrypted."""

from collections.abc import Sequence
from pathlib import Path


def hits(folder: Path, secrets: Sequence[str]) -> int:
    """Places in the folder's files, names and git objects that hold a secret.

    Looked for as it is and in base64 at its three offsets. Never says which or where.
    """
    raise NotImplementedError


def seal(raw: Path, certificate: Path, out: Path) -> None:
    """`raw` as one file that only the holder of the certificate's key can read."""
    raise NotImplementedError


def publish(work: Path, checked: Path, names: Sequence[str], secrets: Sequence[str]) -> int:
    """Copy the named files of `work` that exist to `checked`, and add SHA256SUMS.

    Returns the scan's hits. With a hit only `record.json` and SHA256SUMS are
    copied, so a finding leaves the hashes and no content. `checked` appears whole or not at all.
    """
    raise NotImplementedError


def printed(checked: Path) -> list[str]:
    """The log's copy: every hash, then `delivery.bundle` in base64, if it is small enough."""
    raise NotImplementedError
