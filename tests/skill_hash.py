"""A skill folder's hash, computed apart from the worker's walk (docs/claude-code/skills.md).

By path, with `pathlib`: the tests' own trees hold no link. The pytest
setting `pythonpath` puts `tests/` on the path.
"""

import hashlib
import os
import struct
from pathlib import Path


def skill_hash(folder: Path) -> str:
    """SHA-256 over every entry below `folder`, in the byte order of its relative path."""
    entries = sorted(folder.rglob("*"), key=lambda path: os.fsencode(path.relative_to(folder)))
    digest = hashlib.sha256()
    for path in entries:
        name = os.fsencode(path.relative_to(folder))
        if path.is_dir():
            digest.update(b"d" + struct.pack(">Q", len(name)) + name)
            continue
        content = path.read_bytes()
        executable = path.stat().st_mode & 0o111 != 0
        digest.update(b"f" + struct.pack(">Q", len(name)) + name)
        digest.update(struct.pack(">?Q", executable, len(content)) + content)
    return "sha256:" + digest.hexdigest()
