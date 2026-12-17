"""The job workspace: the one directory a job's tools may read and write."""

import errno
import os
import re
import shutil
import stat
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from uuid import UUID, uuid4

from runtime.sandbox.workspace import CHANGED, OPEN_DIRECTORY
from runtime.tools.paths import check_relative

# A new file, made here and now: never one that is there already, never
# through a link, and never a wait on a FIFO.
_NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
# A file opened only to see what it is.
_LOOK = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
# A directory that cannot be opened for one of these is in the way: gone, a
# file, a link, or locked. Any other error is the worker's own.
_IN_THE_WAY = CHANGED | {errno.EACCES}


# A staging directory: `.<job id>.<32 hex digits>.new`, one per call of
# `prepare_workspace`. It starts with a dot, so it is never a job's directory.
# `.<job id>.new`, one per job, is the name before.
_STAGING_END = ".new"
_STAGING = re.compile(rf"\.(.+?)(?:\.[0-9a-f]{{32}})?{re.escape(_STAGING_END)}")


def staging_job(name: str) -> UUID | None:
    """The job whose staging directory has the name `name`, or None."""
    found = _STAGING.fullmatch(name)
    if found is None:
        return None
    try:
        job_id = UUID(found.group(1))
    except ValueError:
        return None
    # Only the canonical spelling is a job's.
    return job_id if str(job_id) == found.group(1) else None


def _stagings(root: Path, job_id: UUID) -> list[Path]:
    """The job's staging directories under `root`: those of claims that stopped half way."""
    try:
        names = os.listdir(root)
    except OSError:
        # Removal is best effort: the workspace itself still goes.
        return []
    return [root / name for name in names if staging_job(name) == job_id]


def _made(workspace: Path) -> bool:
    return workspace.is_dir() and not workspace.is_symlink()


def prepare_workspace(root: Path, job_id: UUID, files: Mapping[str, str]) -> Path:
    """Return `root/<job_id>`, made with the spec's files if it does not exist yet.

    The workspace is filled in a staging directory and renamed into place,
    so it appears whole or not at all. Once it exists it is left exactly as
    the job's tools left it: files changed, removed, replaced by links or
    made unreadable by a command do not stop a worker that claims the job
    later.
    """
    # Every name is checked before anything is created.
    relatives = {name: check_relative(name) for name in files}
    workspace = root / str(job_id)
    if _made(workspace):
        return workspace
    # This call's own. A worker paused past its lease may still prepare the
    # job's workspace beside the claim that took the job over: neither
    # writes to, removes or renames the other's staging directory. One left
    # by a worker that stopped half way is removed with the workspace.
    staging = root / f".{job_id}.{uuid4().hex}{_STAGING_END}"
    staging.mkdir(parents=True)
    try:
        for name, relative in relatives.items():
            target = staging / relative
            # The staging directory is new and only this call writes to it,
            # so nothing in it is a link.
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(files[name], encoding="utf-8")
        # The other claim's, made meanwhile from the same spec, is kept. A
        # rename replaces an empty directory: one made between this check
        # and the rename, by a job with no files, is the window left.
        if not _made(workspace):
            try:
                staging.rename(workspace)
            except OSError:
                # Not empty, so not replaced: the other claim's took the name.
                if not _made(workspace):
                    raise
    finally:
        # Gone when the rename moved it.
        shutil.rmtree(staging, ignore_errors=True)
    return workspace


def _give_owner_access(top: Path) -> None:
    """Let the owner into every directory under `top` again.

    A command runs as the worker's uid and can take its own permissions
    away, which would keep the directory from being removed.
    """
    with suppress(OSError):
        top.chmod(0o700)
    for directory, names, _ in os.walk(top):
        for name in names:
            path = os.path.join(directory, name)
            # A link is not followed: its target may be outside the workspace.
            if not os.path.islink(path):
                with suppress(OSError):
                    os.chmod(path, 0o700)


def remove_workspace(root: Path, job_id: UUID) -> None:
    """Delete `root/<job_id>` and its staging directories. One that is not there is not an error."""
    for path in (root / str(job_id), *_stagings(root, job_id)):
        shutil.rmtree(path, ignore_errors=True)
        if path.exists() and not path.is_symlink():
            _give_owner_access(path)
            shutil.rmtree(path, ignore_errors=True)


# A workspace whose command runs as the worker's uid: a coding agent's
# container. Between two of its containers it may have replaced any name in
# it with a link, a FIFO or a directory it locked. The worker's own reads and
# writes there, while it holds the job, go through directory descriptors,
# follow no link, and remove or walk no directory by path: the job could swap
# a link in between a check and the call. `remove_workspace` after a final
# status still walks by path (an accepted limit, docs/limits.md).


def open_workspace(root: Path, job_id: UUID) -> int:
    """Open `root/<job_id>` as a directory, mode 0700 again. Returns its descriptor.

    It is the mount point of the job's container, so the job cannot replace
    it, only change its mode. Raises OSError, also when it is a link.
    """
    path = root / str(job_id)
    if stat.S_ISLNK(os.lstat(path).st_mode):
        raise OSError(errno.ELOOP, "the workspace is a link", str(path))
    os.chmod(path, 0o700)
    return os.open(path, OPEN_DIRECTORY)


# A directory `_clear_name` moves aside: `.<name>.<32 hex digits>.old`.
_ASIDE_END = ".old"
_ASIDE = re.compile(rf"\.(.+)\.[0-9a-f]{{32}}{re.escape(_ASIDE_END)}")


def moved_aside(name: str) -> str | None:
    """The name a directory had before `_clear_name` moved it aside to `name`, or None."""
    found = _ASIDE.fullmatch(name)
    return found.group(1) if found else None


def _clear_name(parent_fd: int, name: str) -> None:
    """Free `name` in the open directory, without following it.

    A directory is renamed beside itself to `.<name>.<random>.old`, which
    moves the entry and needs no access to it. The workspace's removal at the
    job's end takes it. Anything else is unlinked.
    """
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode):
        aside = f".{name}.{uuid4().hex}{_ASIDE_END}"
        os.rename(name, aside, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
    else:
        os.unlink(name, dir_fd=parent_fd)


def _open_or_make(parent_fd: int, name: str) -> int:
    """Open the directory `name`, or clear the name and make it, mode 0700."""
    try:
        fd = os.open(name, OPEN_DIRECTORY, dir_fd=parent_fd)
    except OSError as error:
        if error.errno not in _IN_THE_WAY:
            raise
        _clear_name(parent_fd, name)
        os.mkdir(name, 0o700, dir_fd=parent_fd)
        fd = os.open(name, OPEN_DIRECTORY, dir_fd=parent_fd)
    try:
        os.fchmod(fd, 0o700)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _create(parent_fd: int, name: str) -> int:
    """A new file at `name`, mode 0600, whatever was there cleared first."""
    _clear_name(parent_fd, name)
    try:
        return os.open(name, _NEW_FILE, 0o600, dir_fd=parent_fd)
    except FileExistsError:
        # Made again between the clearing and the open: one more try.
        _clear_name(parent_fd, name)
        return os.open(name, _NEW_FILE, 0o600, dir_fd=parent_fd)


def write_private_file(workspace_fd: int, directory: str, name: str, content: bytes) -> None:
    """Write `content` to `<directory>/<name>` in the open workspace, as a new file.

    `directory` is opened, or made again when what is there cannot be
    opened as one, mode 0700. Whatever is at `name` is replaced by a new
    regular file, mode 0600. A directory in the way is moved aside, not
    removed. No link is followed. Raises OSError.
    """
    directory_fd = _open_or_make(workspace_fd, directory)
    try:
        fd = _create(directory_fd, name)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(errno.EINVAL, "not a regular file", name)
            view = memoryview(content)
            while view:
                view = view[os.write(fd, view) :]
        finally:
            os.close(fd)
    finally:
        os.close(directory_fd)


def holds_regular_file(workspace_fd: int, parts: Sequence[str]) -> bool:
    """Whether the path `parts` in the open workspace names a regular file.

    No link is followed: a link at any part, a part that is gone or not a
    directory, or a last part that is not a regular file is no file. Raises
    OSError on any other error, such as a directory the worker may not read.
    """
    *directories, name = parts
    fd = os.dup(workspace_fd)
    try:
        for part in directories:
            child = os.open(part, OPEN_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        found = os.open(name, _LOOK, dir_fd=fd)
        try:
            return stat.S_ISREG(os.fstat(found).st_mode)
        finally:
            os.close(found)
    except OSError as error:
        if error.errno in CHANGED:
            return False
        raise
    finally:
        os.close(fd)
