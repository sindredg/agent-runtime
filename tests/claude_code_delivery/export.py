"""What leaves the run: checked files, their hashes, and the raw files encrypted."""

import base64
import hashlib
import io
import os
import shutil
import subprocess
import tarfile
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

from time_limit import at_most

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


def _needles(secrets: Sequence[str]) -> set[bytes]:
    return {form for secret in secrets if secret for form in _forms(secret.encode()) if form}


def _found(data: bytes, needles: set[bytes]) -> bool:
    joined = b"".join(data.split())  # a line break inside a secret hides nothing
    return any(needle in data or needle in joined for needle in needles)


def holds(data: bytes, secrets: Sequence[str]) -> bool:
    """Whether the data hold a secret in one of the forms that `hits` looks for."""
    return _found(data, _needles(secrets))


def _objects(repo: Path) -> Iterator[bytes]:
    stream = io.BytesIO(git(repo, "cat-file", "--batch-all-objects", "--batch"))
    while header := stream.readline():
        size = int(header.split()[2])
        yield stream.read(size)
        if stream.read(1) != b"\n":
            raise ValueError("Incomplete git object.")


def hits(folder: Path, secrets: Sequence[str]) -> int:
    """Places in the folder's files, names and git objects that hold a secret.

    Looked for as it is and in base64 at its three offsets, with and without the
    whitespace between. Never says which or where. Not seen: a secret in hex, in
    compressed data other than git's objects, or in any other encoding.
    """
    needles = _needles(secrets)
    count = 0
    for path in folder.rglob("*"):
        count += _found(os.fsencode(path.name), needles)
        if path.is_symlink():
            raise ValueError("Unexpected link in the evidence folder.")
        if path.is_file():
            count += _found(path.read_bytes(), needles)
        if path.name == "HEAD" and (path.parent / "objects").is_dir():
            count += sum(_found(data, needles) for data in _objects(path.parent))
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
            timeout=at_most(90),
        )
    out.write_bytes(encrypted.stdout)


def partial(files: Mapping[str, bytes], certificate: Path, folder: Path) -> None:
    """Seal these files as `folder`/raw.cms. An earlier one is replaced whole or not at all.

    A folder that is gone was withheld: a copy that comes late fails, and does not make it again.
    """
    with tempfile.TemporaryDirectory(dir=folder.parent) as temp:
        raw, sealed = Path(temp) / "raw", Path(temp) / "raw.cms"
        raw.mkdir()
        for name, data in files.items():
            (raw / name).write_bytes(data)
        seal(raw, certificate, sealed)
        sealed.replace(folder / sealed.name)


def withhold(folder: Path) -> None:
    """Remove a sealed copy, if there is one."""
    if folder.exists():
        shutil.rmtree(folder)


def set_aside(work: Path, *, scanned: bool) -> bool:
    """Move the bundle and its mirror out of `work`: what cannot be checked does not leave.

    Without a scan of the mirror the diff goes too. It has the same files in another form, in
    which a secret can be hidden from the scan. Says whether there was anything to move.
    """
    aside = work.parent / "unchecked"
    names = ("delivery.bundle", "mirror.git", *(() if scanned else ("delivery.diff",)))
    found = [work / name for name in names if (work / name).exists()]
    for path in found:
        aside.mkdir(mode=0o700, exist_ok=True)
        path.rename(aside / path.name)
    return bool(found)


def _mirrored(work: Path) -> None:
    """Refuse a bundle with an object that the scan did not read. It reads the mirror's only."""
    heads = git(work, "bundle", "list-heads", "delivery.bundle").decode().splitlines()
    # Fails without a mirror, and when one lacks any commit, tree or file of the bundle.
    git(work / "mirror.git", "rev-list", "--objects", "--quiet", *(h.split()[0] for h in heads))


def publish(
    work: Path, checked: Path, names: Sequence[str], secrets: Sequence[str], found: int = 0
) -> int:
    """Copy the named files of `work` that exist to `checked`, and add SHA256SUMS.

    Returns the scan's hits, or `found`, the hits of an earlier scan, if that is more. With a
    hit only `record.json` and SHA256SUMS are copied, so a finding leaves the hashes and no
    content. `checked` appears whole or not at all. A bundle is refused without the scanned
    mirror that holds all of it.
    """
    count = max(found, hits(work, secrets))
    if not count and "delivery.bundle" in names and (work / "delivery.bundle").is_file():
        _mirrored(work)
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
