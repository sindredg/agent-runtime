"""The files a push sends: the job's workspace as it is, read without following links.

The walk is the skill check's (`runtime.walk`): every entry opened relative
to its parent, `lstat` before `open`, only directories and regular files.
The top-level names the runtime keeps for itself (`.home`, `.runtime`) are
passed over, and so are the copies of them the worker moved aside
(`runtime.worker.workspace.moved_aside`). Empty directories are not sent: git keeps none.

Refused, with nothing sent: a link, a FIFO, a device or a socket anywhere;
an entry the worker cannot read; a name that is not UTF-8, holds `\\`, a
control character (Unicode category Cc, C1 included), a format character
(Cf) or a line or paragraph separator (Zl, Zp), starts or ends with
whitespace, or ends with `.`, which a forge may trim or drop and so write
as another name; a part named `.git`; a `.gitattributes` or `.gitmodules`
anywhere; a workflow directory at the top (`.gitea`, `.github`,
`.forgejo`), whose files could run on the forge's runners; no file at all;
and each bound, the length of a path in bytes among them.
"""

import os
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from runtime.api.models import RESERVED_PATHS
from runtime.sandbox.workspace import OPEN_DIRECTORY
from runtime.store.kinds import JobKind
from runtime.walk import (
    Changed,
    Entry,
    Found,
    LinkFound,
    NotPlain,
    PathsTooLong,
    PathTooLong,
    TooDeep,
    TooLarge,
    TooMany,
    Unreadable,
    Walk,
    read_into,
    shown,
)
from runtime.worker.workspace import moved_aside

# Files and directories, bytes of files, and levels below the top.
MAX_ENTRIES = 10_000
MAX_BYTES = 32 * 1024 * 1024
MAX_DEPTH = 32
# Bytes of one path below the workspace, and of the paths of all files and
# directories together: the sent paths are a part of them.
MAX_PATH = 4096
MAX_PATHS = 1024 * 1024
# Seconds the walk and the reads may take together.
WALK_WITHIN = 5.0
SKIPPED = frozenset(RESERVED_PATHS[JobKind.CLAUDE_CODE])
# Directories at the top whose files a forge may run as workflows. Compared
# without case: a forge on a file system that ignores case reads them so.
WORKFLOWS = frozenset({".gitea", ".github", ".forgejo"})
# Files that change how the forge shows or resolves the tree, at any depth.
# Compared without case, as WORKFLOWS.
GIT_FILES = frozenset({".gitattributes", ".gitmodules"})


class _Skipped:
    """The top-level names not sent: SKIPPED, and a copy of one the worker moved aside."""

    def __contains__(self, name: object) -> bool:
        if not isinstance(name, str):
            return False
        return name in SKIPPED or moved_aside(name) in SKIPPED


class NotPushed(Exception):
    """The workspace cannot be sent. The text is the call's error result."""


class _BadName(Found):
    def __init__(self, parts: tuple[str, ...], why: str) -> None:
        super().__init__(parts)
        self.why = why


@dataclass(frozen=True, slots=True)
class File:
    # The path below the workspace, parts joined by `/`.
    path: str
    content: bytes


def _check_name(parts: tuple[str, ...]) -> None:
    name = parts[-1]
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        raise _BadName(parts, "a name that is not UTF-8") from None
    if "\\" in name:
        raise _BadName(parts, "a name that holds '\\'")
    # Category Cc: C0, DEL and C1 (U+0080 to U+009F).
    if any(unicodedata.category(char) == "Cc" for char in name):
        raise _BadName(parts, "a name that holds a control character")
    if any(unicodedata.category(char) == "Cf" for char in name):
        raise _BadName(parts, "a name that holds a format character")
    # Categories Zl and Zp: U+2028 and U+2029 break a line where a name is shown.
    if any(unicodedata.category(char) in ("Zl", "Zp") for char in name):
        raise _BadName(parts, "a name that holds a line or paragraph separator")
    if name[0].isspace() or name[-1].isspace():
        raise _BadName(parts, "a name that starts or ends with whitespace")
    if name.endswith("."):
        raise _BadName(parts, "a name that ends with '.'")
    if name.lower() == ".git":
        raise _BadName(parts, "a part named .git")
    if name.lower() in GIT_FILES:
        raise _BadName(parts, "a file that changes how the forge reads the tree")
    if len(parts) == 1 and name.lower() in WORKFLOWS:
        raise _BadName(parts, "a workflow directory, whose files could run on the forge")


def _text(found: Found) -> str:
    where = shown(found.parts)
    match found:
        case _BadName(why=why):
            return f"not pushed: the workspace holds {where}, {why}"
        case LinkFound():
            return f"not pushed: the workspace holds a link at {where}"
        case NotPlain():
            return f"not pushed: the workspace holds {where}, not a regular file or directory"
        case Unreadable():
            return f"not pushed: the workspace holds {where}, which the worker cannot read"
        case PathTooLong():
            return f"not pushed: the workspace holds a path over {MAX_PATH} bytes at {where}"
        case PathsTooLong():
            mib = MAX_PATHS // 1024 // 1024
            return f"not pushed: the workspace's paths hold more than {mib} MiB together"
        case TooDeep():
            return f"not pushed: the workspace is nested deeper than {MAX_DEPTH} levels at {where}"
        case TooMany():
            return f"not pushed: the workspace holds more than {MAX_ENTRIES} files and directories"
        case TooLarge():
            mib = MAX_BYTES // 1024 // 1024
            return f"not pushed: the workspace holds more than {mib} MiB of files"
    return "not pushed: the workspace could not be read"


def snapshot(workspace: Path, within: float = WALK_WITHIN) -> list[File]:
    """Every file to send, in the byte order of its path. Raises NotPushed. Blocks."""
    walk = Walk(
        time.monotonic() + within,
        threading.Event(),
        max_entries=MAX_ENTRIES,
        max_bytes=MAX_BYTES,
        max_depth=MAX_DEPTH,
        max_path=MAX_PATH,
        max_paths=MAX_PATHS,
        # The mode is not sent: every file is 100644 on the forge.
        plain_only=False,
        skip_top=_Skipped(),
        check_name=_check_name,
    )
    try:
        top = os.open(workspace, OPEN_DIRECTORY)
        try:
            found: list[Entry] = []
            walk.list_tree(top, (), found)
            files = []
            for entry in sorted(found, key=lambda each: each.path):
                if entry.directory:
                    continue
                walk.tick()
                chunks: list[bytes] = []
                try:
                    read_into(chunks.append, top, entry)
                except PermissionError:
                    raise Unreadable(entry.parts) from None
                files.append(File("/".join(entry.parts), b"".join(chunks)))
        finally:
            os.close(top)
    except Found as found_one:
        raise NotPushed(_text(found_one)) from None
    except TimeoutError:
        raise NotPushed(f"not pushed: reading the workspace took over {within:g} s") from None
    except Changed:
        raise NotPushed("not pushed: the workspace changed while it was read") from None
    except OSError:
        # The error's text is the system's, with a path: not passed on.
        raise NotPushed("not pushed: the workspace could not be read") from None
    if not files:
        raise NotPushed("not pushed: the workspace holds no file to push")
    return files
