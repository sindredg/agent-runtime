"""What leaves the run: checked files, their hashes, and the raw files encrypted."""

import base64
import hashlib
import io
import os
import subprocess
import tarfile
import tempfile
from collections.abc import Iterator, Sequence
from pathlib import Path

from .forge import git


def _forms(secret: bytes) -> Iterator[bytes]:
    yield secret
    # Only keep base64 characters whose six bits all belong to the secret.
    # The next character on either side can depend on a neighbouring byte.
    for offset in range(3):
        padded = bytes(offset) + secret
        start = (offset * 8 + 5) // 6
        end = len(padded) * 8 // 6
        yield base64.b64encode(padded)[start:end]


def _objects(repo: Path) -> Iterator[bytes]:
    stream = io.BytesIO(git(repo, "cat-file", "--batch-all-objects", "--batch"))
    while header := stream.readline():
        size = int(header.split()[2])
        yield stream.read(size)
        if stream.read(1) != b"\n":
            raise ValueError("Incomplete git object.")


def hits(folder: Path, secrets: Sequence[str]) -> int:
    """Places in the folder's files, names and git objects that hold a secret.

    Looked for as it is and in base64 at its three offsets. Never says which or where.
    """
    needles = {form for secret in secrets if secret for form in _forms(secret.encode()) if form}

    def found(data: bytes) -> bool:
        return any(needle in data for needle in needles)

    count = 0
    for path in folder.rglob("*"):
        count += found(os.fsencode(path.name))
        if path.is_symlink():
            raise ValueError("Unexpected link in the evidence folder.")
        if path.is_file():
            count += found(path.read_bytes())
        if path.name == "HEAD" and (path.parent / "objects").is_dir():
            count += sum(found(data) for data in _objects(path.parent))
    return count


def seal(raw: Path, certificate: Path, out: Path) -> None:
    """`raw` as one file that only the holder of the certificate's key can read."""
    with tempfile.TemporaryFile() as data:
        with tarfile.open(fileobj=data, mode="w") as archive:
            archive.add(raw, arcname=raw.name)
        data.seek(0)
        encrypted = subprocess.run(  # noqa: S603 - fixed command, local certificate
            [  # noqa: S607
                "openssl",
                "cms",
                "-encrypt",
                "-binary",
                "-outform",
                "DER",
                "-aes256",
                str(certificate),
            ],
            stdin=data,
            capture_output=True,
            check=True,
            timeout=90,
        )
    out.write_bytes(encrypted.stdout)


def publish(work: Path, checked: Path, names: Sequence[str], secrets: Sequence[str]) -> int:
    """Copy the named files of `work` that exist to `checked`, and add SHA256SUMS.

    Returns the scan's hits. With a hit only `record.json` and SHA256SUMS are
    copied, so a finding leaves the hashes and no content. `checked` appears whole or not at all.
    """
    count = hits(work, secrets)
    with tempfile.TemporaryDirectory(dir=checked.parent) as temp:
        stage = Path(temp)
        hashes = []
        for name in names:
            if Path(name).name != name or not (work / name).is_file():
                continue
            data = (work / name).read_bytes()
            hashes.append(f"{hashlib.sha256(data).hexdigest()}  {name}\n")
            if not count or name == "record.json":
                (stage / name).write_bytes(data)
        (stage / "SHA256SUMS").write_text("".join(hashes))
        if hits(stage, secrets):
            raise ValueError("The checked files failed the scan.")
        stage.rename(checked)
    return count


def printed(checked: Path) -> list[str]:
    """The log's copy: every hash, then `delivery.bundle` in base64, if it is small enough."""
    lines = (checked / "SHA256SUMS").read_text().splitlines()
    bundle = checked / "delivery.bundle"
    if bundle.is_file():
        size = bundle.stat().st_size
        if 4 * ((size + 2) // 3) <= 200_000:
            lines.append(base64.b64encode(bundle.read_bytes()).decode())
        else:
            lines.append(f"delivery.bundle {size} bytes")
    return lines
