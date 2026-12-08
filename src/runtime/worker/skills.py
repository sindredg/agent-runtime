"""The skill folders a `claude_code` job names: checked and hashed at every start (ADR 0050).

The worker sees the skills volume read-only at `skills_root`. Each named
folder must be a directory with a regular `SKILL.md`, and hold only
directories and regular files without setuid or setgid. The walk opens every entry relative to its
parent's descriptor and follows no link. It looks at an entry with `lstat`
before it opens it, so it never opens a FIFO, a device or a socket, and
checks each opened descriptor with `fstat`. It reads the tree twice: once to
list and bound it, once in the hash's order to read the files.

The hash of a folder is SHA-256 over its entries, in the byte order of their
relative paths. Each entry is a type byte (`d` or `f`), the path's length as
8 bytes big-endian, then the path's bytes as the file system holds them. A
file adds one byte for its exec bit (any of 0o111), its size as 8 bytes
big-endian, then its bytes. The folder itself is not an entry. Written `sha256:<hex>`.
"""

import asyncio
import errno
import hashlib
import os
import re
import stat
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from runtime.sandbox.workspace import OPEN_DIRECTORY
from runtime.spec import MAX_SKILL_NAME_LENGTH, SKILL_NAME

# Bounds over all of one job's skills together, and levels below each one.
MAX_SKILL_ENTRIES = 10_000
MAX_SKILL_BYTES = 64 * 1024 * 1024
MAX_SKILL_DEPTH = 32
SKILL_FILE = "SKILL.md"
# A file opened to read: never through a link, never a wait on a FIFO.
_OPEN_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_CHUNK = 1024 * 1024
# The characters of an entry's path that a refusal shows.
SHOWN_PATH = 200


class SkillRefused(Exception):
    """A named skill fails the check. Another start would find the same."""


class SkillChanged(OSError):
    """An entry changed between two looks at it: the volume is being loaded."""


@dataclass(frozen=True, slots=True)
class Entry:
    # The path below the skill's folder, as the file system's bytes.
    path: bytes
    parts: tuple[str, ...]
    directory: bool
    executable: bool = False
    size: int = 0


def _cut(text: str) -> str:
    return text if len(text) <= SHOWN_PATH else f"{text[:SHOWN_PATH]}..."


def _shown(parts: Sequence[str]) -> str:
    # repr escapes what is not printable, also a name that is not UTF-8.
    return repr(_cut("/".join(parts) or "."))


def _unreadable(name: str, parts: Sequence[str]) -> SkillRefused:
    # Another start would find the same: a refusal, not an error that may pass.
    return SkillRefused(f"the skill {name!r} holds {_shown(parts)}, which the worker cannot read")


class _Walk:
    def __init__(self, deadline: float, stop: threading.Event) -> None:
        self.deadline = deadline
        self.stop = stop
        self.entries = 0
        self.bytes = 0

    def tick(self) -> None:
        """Raise OSError once the walk was stopped or passed its deadline."""
        if self.stop.is_set():
            raise OSError(errno.ECANCELED, "the check was stopped")
        if time.monotonic() > self.deadline:
            raise TimeoutError(errno.ETIMEDOUT, "the check took too long")

    def _count(self, name: str, size: int) -> None:
        self.entries += 1
        self.bytes += size
        if self.entries > MAX_SKILL_ENTRIES:
            raise SkillRefused(
                f"the skill {name!r} passes the job's limit of {MAX_SKILL_ENTRIES}"
                " files and directories in its skills"
            )
        if self.bytes > MAX_SKILL_BYTES:
            raise SkillRefused(
                f"the skill {name!r} passes the job's limit of"
                f" {MAX_SKILL_BYTES // 1024 // 1024} MiB in its skills"
            )

    def list(self, name: str, fd: int, parts: tuple[str, ...], found: list[Entry]) -> None:
        """Add every entry below the open directory `fd`, at `parts`, to `found`."""
        for child in sorted(os.listdir(fd)):
            self.tick()
            here = (*parts, child)
            if len(here) > MAX_SKILL_DEPTH:
                raise SkillRefused(
                    f"the skill {name!r} is nested deeper than {MAX_SKILL_DEPTH} levels"
                    f" at {_shown(here)}"
                )
            try:
                info = os.stat(child, dir_fd=fd, follow_symlinks=False)
            except PermissionError:
                raise _unreadable(name, parts) from None
            path = os.fsencode("/".join(here))
            if stat.S_ISLNK(info.st_mode):
                raise SkillRefused(f"the skill {name!r} holds a link at {_shown(here)}")
            if stat.S_ISDIR(info.st_mode):
                self._count(name, 0)
                found.append(Entry(path, here, directory=True))
                try:
                    inner = _open(child, fd, directory=True)
                except PermissionError:
                    raise _unreadable(name, here) from None
                try:
                    self.list(name, inner, here, found)
                finally:
                    os.close(inner)
            elif stat.S_ISREG(info.st_mode):
                if info.st_mode & (stat.S_ISUID | stat.S_ISGID):
                    raise SkillRefused(
                        f"the skill {name!r} holds {_shown(here)}, not a plain file:"
                        " setuid or setgid"
                    )
                self._count(name, info.st_size)
                executable = bool(info.st_mode & 0o111)
                found.append(Entry(path, here, False, executable, info.st_size))
            else:
                raise SkillRefused(
                    f"the skill {name!r} holds {_shown(here)}, not a regular file or directory"
                )


def _open(name: str, parent: int, *, directory: bool) -> int:
    """Open what `lstat` just saw at `name` again, and check it is still that kind."""
    try:
        fd = os.open(name, OPEN_DIRECTORY if directory else _OPEN_FILE, dir_fd=parent)
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            raise SkillChanged(error.errno, "an entry changed during the check", name) from error
        raise
    mode = os.fstat(fd).st_mode
    if not (stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode)):
        os.close(fd)
        raise SkillChanged(errno.EINVAL, "an entry changed during the check", name)
    return fd


def _read_into(update: Callable[[bytes], object], top: int, entry: Entry) -> None:
    """Pass the file at `entry.parts` below the open folder `top` to `update`, exactly its
    listed size."""
    *directories, name = entry.parts
    fd = os.dup(top)
    try:
        for part in directories:
            inner = _open(part, fd, directory=True)
            os.close(fd)
            fd = inner
        file = _open(name, fd, directory=False)
    finally:
        os.close(fd)
    try:
        left = entry.size
        while left:
            chunk = os.read(file, min(left, _CHUNK))
            if not chunk:
                break
            update(chunk)
            left -= len(chunk)
        if left or os.read(file, 1):
            raise SkillChanged(errno.EINVAL, "a file changed size during the check", name)
    finally:
        os.close(file)


def _header(entry: Entry) -> bytes:
    """An entry's header in the hash: its type, its path, and a file's exec bit and size."""
    head = (b"d" if entry.directory else b"f") + len(entry.path).to_bytes(8, "big") + entry.path
    if entry.directory:
        return head
    return head + (b"\x01" if entry.executable else b"\x00") + entry.size.to_bytes(8, "big")


def _skill(walk: _Walk, root: int, name: str) -> str:
    try:
        info = os.stat(name, dir_fd=root, follow_symlinks=False)
    except FileNotFoundError:
        raise SkillRefused(f"the skill {name!r} is missing") from None
    if stat.S_ISLNK(info.st_mode):
        raise SkillRefused(f"the skill {name!r} is a link")
    if not stat.S_ISDIR(info.st_mode):
        raise SkillRefused(f"the skill {name!r} is not a directory")
    try:
        top = _open(name, root, directory=True)
    except PermissionError:
        raise _unreadable(name, ()) from None
    try:
        found: list[Entry] = []
        walk.list(name, top, (), found)
        if not any(entry.parts == (SKILL_FILE,) and not entry.directory for entry in found):
            raise SkillRefused(f"the skill {name!r} has no {SKILL_FILE}")
        digest = hashlib.sha256()
        for entry in sorted(found, key=lambda each: each.path):
            walk.tick()
            digest.update(_header(entry))
            if not entry.directory:
                try:
                    _read_into(digest.update, top, entry)
                except PermissionError:
                    raise _unreadable(name, entry.parts) from None
    finally:
        os.close(top)
    return f"sha256:{digest.hexdigest()}"


def skill_hashes(
    root: Path, names: Sequence[str], *, deadline: float, stop: threading.Event
) -> dict[str, str]:
    """Each named skill's hash, after its check. Blocks: run it in a thread.

    Raises SkillRefused when a name is not a skill name or a skill fails the
    check, and OSError when the volume cannot be read, changed meanwhile, or
    the walk passed `deadline` (time.monotonic()) or was stopped.
    """
    for name in names:
        # The spec checks the names; the walk does not rely on its caller.
        if len(name) > MAX_SKILL_NAME_LENGTH or not re.fullmatch(SKILL_NAME, name):
            raise SkillRefused(f"{_cut(name)!r} is not a skill name")
    walk = _Walk(deadline, stop)
    fd = os.open(root, OPEN_DIRECTORY)
    try:
        return {name: _skill(walk, fd, name) for name in names}
    finally:
        os.close(fd)


async def check_skills(root: Path, names: Sequence[str], within: float) -> dict[str, str]:
    """`skill_hashes` in a thread, within `within` seconds. Past it, or when cancelled, the
    walk is told to stop. Raises SkillRefused, or OSError (TimeoutError past `within`)."""
    stop = threading.Event()
    try:
        async with asyncio.timeout(within):
            return await asyncio.to_thread(
                skill_hashes, root, names, deadline=time.monotonic() + within, stop=stop
            )
    finally:
        stop.set()
