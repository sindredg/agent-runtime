"""The skill folders a `claude_code` job names: checked and hashed at every start (ADR 0050).

The worker sees the skills volume read-only at `skills_root`. Each named
folder must be a directory with a regular `SKILL.md`, and hold only
directories and regular files without setuid or setgid. The walk
(`src/runtime/walk.py`) opens every entry relative to its parent's
descriptor and follows no link. It looks at an entry with `lstat`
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
import hashlib
import os
import re
import stat
import threading
import time
from collections.abc import Sequence
from pathlib import Path

from runtime.sandbox.workspace import OPEN_DIRECTORY
from runtime.spec import MAX_SKILL_NAME_LENGTH, SKILL_NAME
from runtime.walk import (
    Changed,
    Entry,
    LinkFound,
    NotPlain,
    SetId,
    TooDeep,
    TooLarge,
    TooMany,
    Unreadable,
    Walk,
    cut,
    open_entry,
    read_into,
    shown,
)

# Bounds over all of one job's skills together, and levels below each one.
MAX_SKILL_ENTRIES = 10_000
MAX_SKILL_BYTES = 64 * 1024 * 1024
MAX_SKILL_DEPTH = 32
SKILL_FILE = "SKILL.md"


class SkillRefused(Exception):
    """A named skill fails the check. Another start would find the same."""


# An entry changed between two looks at it: the volume is being loaded.
SkillChanged = Changed


def _unreadable(name: str, parts: Sequence[str]) -> SkillRefused:
    # Another start would find the same: a refusal, not an error that may pass.
    return SkillRefused(f"the skill {name!r} holds {shown(parts)}, which the worker cannot read")


def _refusal(name: str, found: Exception) -> SkillRefused:
    """The text of what the walk found in the skill `name`."""
    match found:
        case TooMany():
            return SkillRefused(
                f"the skill {name!r} passes the job's limit of {MAX_SKILL_ENTRIES}"
                " files and directories in its skills"
            )
        case TooLarge():
            return SkillRefused(
                f"the skill {name!r} passes the job's limit of"
                f" {MAX_SKILL_BYTES // 1024 // 1024} MiB in its skills"
            )
        case TooDeep(parts=here):
            return SkillRefused(
                f"the skill {name!r} is nested deeper than {MAX_SKILL_DEPTH} levels"
                f" at {shown(here)}"
            )
        case LinkFound(parts=here):
            return SkillRefused(f"the skill {name!r} holds a link at {shown(here)}")
        case SetId(parts=here):
            return SkillRefused(
                f"the skill {name!r} holds {shown(here)}, not a plain file: setuid or setgid"
            )
        case NotPlain(parts=here):
            return SkillRefused(
                f"the skill {name!r} holds {shown(here)}, not a regular file or directory"
            )
        case Unreadable(parts=here):
            return _unreadable(name, here)
    raise found


class _Walk(Walk):
    """The walk over one job's skills: the bounds count over all of them."""

    def __init__(self, deadline: float, stop: threading.Event) -> None:
        super().__init__(
            deadline,
            stop,
            max_entries=MAX_SKILL_ENTRIES,
            max_bytes=MAX_SKILL_BYTES,
            max_depth=MAX_SKILL_DEPTH,
        )

    def list(self, name: str, fd: int, parts: tuple[str, ...], found: list[Entry]) -> None:
        """Add every entry below the open directory `fd`, at `parts`, to `found`."""
        try:
            self.list_tree(fd, parts, found)
        except (TooMany, TooLarge, TooDeep, LinkFound, SetId, NotPlain, Unreadable) as error:
            raise _refusal(name, error) from None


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
        top = open_entry(name, root, directory=True)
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
                    read_into(digest.update, top, entry)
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
            raise SkillRefused(f"{cut(name)!r} is not a skill name")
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
