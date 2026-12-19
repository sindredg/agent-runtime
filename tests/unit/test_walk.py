"""The walk's listing: the order it gives, whatever the file system's."""

import contextlib
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from runtime.walk import Entry, Walk


def test_the_walk_lists_a_directory_in_name_order_whatever_order_the_file_system_gives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("b", "c", "a"):
        (tmp_path / name).write_text(name)
    listing = os.scandir

    def scandir(fd: Any) -> Any:
        # A file system's own order is not fixed: give the reverse of sorted.
        with listing(fd) as real:
            names = sorted((entry.name for entry in real), reverse=True)
        return contextlib.nullcontext(SimpleNamespace(name=name) for name in names)

    monkeypatch.setattr(os, "scandir", scandir)
    walk = Walk(
        deadline=time.monotonic() + 10,
        stop=threading.Event(),
        max_entries=10,
        max_bytes=1000,
        max_depth=4,
    )
    found: list[Entry] = []
    top = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        walk.list_tree(top, (), found)
    finally:
        os.close(top)

    assert [entry.parts for entry in found] == [("a",), ("b",), ("c",)]
