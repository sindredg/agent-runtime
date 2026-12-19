"""A directory tree read without following links: the skill check's walk and a push's.

The walk opens every entry relative to its parent's descriptor and follows
no link. It looks at an entry with `lstat` before it opens it, so it never
opens a FIFO, a device or a socket, and checks each opened descriptor with
`fstat`. It lists the tree first, bounded, then reads each listed file by
opening its path again from the top, exactly its listed size.

What it refuses is raised as a `Found`, with the entry's path parts. The
caller writes the text: a skill and a push name the same finding in their
own words.
"""

import errno
import os
import stat
import threading
import time
from collections.abc import Callable, Container, Sequence
from dataclasses import dataclass, field

from runtime.sandbox.workspace import OPEN_DIRECTORY

# A file opened to read: never through a link, never a wait on a FIFO.
_OPEN_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_CHUNK = 1024 * 1024
# The characters of an entry's path that a refusal shows.
SHOWN_PATH = 200


class Changed(OSError):
    """An entry changed between two looks at it."""


class Found(Exception):
    """Something in the tree the walk refuses, at `parts` below its top."""

    def __init__(self, parts: tuple[str, ...]) -> None:
        super().__init__(parts)
        self.parts = parts


class LinkFound(Found):
    """A symbolic link."""


class NotPlain(Found):
    """A FIFO, a device or a socket: not a regular file or directory."""


class SetId(Found):
    """A regular file with setuid or setgid."""


class Unreadable(Found):
    """An entry the walk cannot look at or open: the parts name where it stopped."""


class TooDeep(Found):
    """An entry more levels down than the bound."""


class TooMany(Found):
    """More entries than the bound."""


class TooLarge(Found):
    """More bytes of files than the bound."""


class PathTooLong(Found):
    """An entry whose path, in bytes, is longer than the bound."""


class PathsTooLong(Found):
    """More bytes of paths, all entries together, than the bound."""


@dataclass(frozen=True, slots=True)
class Entry:
    # The path below the top, as the file system's bytes.
    path: bytes
    parts: tuple[str, ...]
    directory: bool
    executable: bool = False
    size: int = 0


def cut(text: str) -> str:
    return text if len(text) <= SHOWN_PATH else f"{text[:SHOWN_PATH]}..."


def shown(parts: Sequence[str]) -> str:
    """A path for a refusal: cut, quoted, with what is not printable escaped."""
    # repr escapes what is not printable, also a name that is not UTF-8.
    return repr(cut("/".join(parts) or "."))


@dataclass
class Walk:
    """One walk's bounds and counts. The counts go on across calls of `list`."""

    # time.monotonic() after which the walk raises TimeoutError.
    deadline: float
    # Set from another thread to end the walk early, with OSError.
    stop: threading.Event
    max_entries: int
    max_bytes: int
    max_depth: int
    # Refuse a file with setuid or setgid.
    plain_only: bool = True
    # Names at the top that the walk passes over without a look.
    skip_top: Container[str] = ()
    # Called with each entry's parts before it is looked at. Raises to refuse it.
    check_name: Callable[[tuple[str, ...]], None] | None = None
    # Bytes of one entry's path below the top, and of all entries' paths
    # together, files and directories. None: no bound.
    max_path: int | None = None
    max_paths: int | None = None
    entries: int = field(default=0, init=False)
    bytes: int = field(default=0, init=False)
    path_bytes: int = field(default=0, init=False)

    def tick(self) -> None:
        """Raise OSError once the walk was stopped or passed its deadline."""
        if self.stop.is_set():
            raise OSError(errno.ECANCELED, "the check was stopped")
        if time.monotonic() > self.deadline:
            raise TimeoutError(errno.ETIMEDOUT, "the check took too long")

    def _count(self, here: tuple[str, ...], size: int) -> None:
        self.entries += 1
        self.bytes += size
        if self.entries > self.max_entries:
            raise TooMany(here)
        if self.bytes > self.max_bytes:
            raise TooLarge(here)

    def names(self, fd: int, parts: tuple[str, ...]) -> list[str]:
        """The names in the open directory `fd`, at `parts`, sorted.

        Read one at a time and counted against the entries bound as they are
        read: a directory with more names than the bound leaves is refused
        before the rest are read.
        """
        names: list[str] = []
        left = self.max_entries - self.entries
        with os.scandir(fd) as listing:
            for entry in listing:
                if not parts and entry.name in self.skip_top:
                    continue
                names.append(entry.name)
                if len(names) > left:
                    raise TooMany((*parts, entry.name))
        return sorted(names)

    def list_tree(self, fd: int, parts: tuple[str, ...], found: list[Entry]) -> None:
        """Add every entry below the open directory `fd`, at `parts`, to `found`."""
        for child in self.names(fd, parts):
            self.tick()
            here = (*parts, child)
            if self.check_name is not None:
                self.check_name(here)
            if len(here) > self.max_depth:
                raise TooDeep(here)
            path = os.fsencode("/".join(here))
            self.path_bytes += len(path)
            if self.max_path is not None and len(path) > self.max_path:
                raise PathTooLong(here)
            if self.max_paths is not None and self.path_bytes > self.max_paths:
                raise PathsTooLong(here)
            try:
                info = os.stat(child, dir_fd=fd, follow_symlinks=False)
            except PermissionError:
                raise Unreadable(parts) from None
            if stat.S_ISLNK(info.st_mode):
                raise LinkFound(here)
            if stat.S_ISDIR(info.st_mode):
                self._count(here, 0)
                found.append(Entry(path, here, directory=True))
                try:
                    inner = open_entry(child, fd, directory=True)
                except PermissionError:
                    raise Unreadable(here) from None
                try:
                    self.list_tree(inner, here, found)
                finally:
                    os.close(inner)
            elif stat.S_ISREG(info.st_mode):
                if self.plain_only and info.st_mode & (stat.S_ISUID | stat.S_ISGID):
                    raise SetId(here)
                self._count(here, info.st_size)
                executable = bool(info.st_mode & 0o111)
                found.append(Entry(path, here, False, executable, info.st_size))
            else:
                raise NotPlain(here)


def open_entry(name: str, parent: int, *, directory: bool) -> int:
    """Open what `lstat` just saw at `name` again, and check it is still that kind."""
    try:
        fd = os.open(name, OPEN_DIRECTORY if directory else _OPEN_FILE, dir_fd=parent)
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            raise Changed(error.errno, "an entry changed during the check", name) from error
        raise
    mode = os.fstat(fd).st_mode
    if not (stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode)):
        os.close(fd)
        raise Changed(errno.EINVAL, "an entry changed during the check", name)
    return fd


def read_into(update: Callable[[bytes], object], top: int, entry: Entry) -> None:
    """Pass the file at `entry.parts` below the open folder `top` to `update`, exactly its
    listed size."""
    *directories, name = entry.parts
    fd = os.dup(top)
    try:
        for part in directories:
            inner = open_entry(part, fd, directory=True)
            os.close(fd)
            fd = inner
        file = open_entry(name, fd, directory=False)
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
            raise Changed(errno.EINVAL, "a file changed size during the check", name)
    finally:
        os.close(file)
