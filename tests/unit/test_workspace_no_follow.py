"""The worker's reads and writes in a workspace whose command runs as the worker's uid.

Between two containers the job can leave a link, a FIFO, a directory or a
locked mode at any name the worker uses. Nothing it leaves may send a write
outside the workspace, hang the worker, or make a link count as a file.
"""

import contextlib
import errno
import os
import shutil
import stat
import threading
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from runtime.worker.workspace import holds_regular_file, open_workspace, write_private_file

SESSION = (".home", ".claude", "projects", "-workspace", "s.jsonl")
# Seconds a call may take before the test counts it as hung.
HUNG = 2.0
# Taken before any test replaces it.
WALK = os.walk


@pytest.fixture
def job(tmp_path: Path) -> tuple[Path, uuid.UUID]:
    root = tmp_path / "workspaces"
    job_id = uuid.uuid4()
    (root / str(job_id)).mkdir(parents=True)
    return root, job_id


@pytest.fixture(autouse=True)
def _owner_access_back(tmp_path: Path) -> Iterator[None]:
    """Give every directory back to the owner, so pytest can remove the tree."""
    yield
    for directory, names, _ in WALK(tmp_path):
        for name in names:
            path = os.path.join(directory, name)
            if not os.path.islink(path):
                os.chmod(path, 0o700)


@pytest.fixture(autouse=True)
def _no_removal_by_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any removal or walk of a tree by its path: a link swapped in would be followed."""

    def refused(*args: object, **kwargs: object) -> None:
        raise AssertionError(f"a tree was removed or walked by its path: {args}")

    # The module uses both through these modules.
    monkeypatch.setattr(shutil, "rmtree", refused)
    monkeypatch.setattr(os, "walk", refused)


def aside(directory: Path, name: str) -> Path:
    """The one entry `name` was moved to in `directory`, given back to its owner."""
    (moved,) = directory.glob(f".{name}.*.old")
    for path in (moved, *(p for p in moved.rglob("*") if p.is_dir())):
        path.chmod(0o700)
    return moved


def within(seconds: float, call: Callable[[], object]) -> object:
    """Run `call` in a thread. Fails the test if it has not returned in `seconds`."""
    outcome: list[object] = []

    def run() -> None:
        try:
            outcome.append(call())
        except BaseException as error:
            outcome.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), f"the call did not return within {seconds:g} s"
    if isinstance(outcome[0], BaseException):
        raise outcome[0]
    return outcome[0]


def write(root: Path, job_id: uuid.UUID, text: str = "the task") -> None:
    fd = open_workspace(root, job_id)
    try:
        write_private_file(fd, ".runtime", "prompt", text.encode())
    finally:
        os.close(fd)


def present(root: Path, job_id: uuid.UUID) -> bool:
    fd = open_workspace(root, job_id)
    try:
        return holds_regular_file(fd, SESSION)
    finally:
        os.close(fd)


def release(fifo: Path, flags: int = os.O_RDONLY) -> None:
    """Open the other end of a FIFO, so that a call stuck on it goes on."""
    with contextlib.suppress(OSError):
        os.close(os.open(fifo, flags | os.O_NONBLOCK))


def written(root: Path, job_id: uuid.UUID) -> Path:
    prompt = root / str(job_id) / ".runtime" / "prompt"
    runtime = prompt.parent
    assert not runtime.is_symlink() and runtime.is_dir()
    assert stat.S_IMODE(runtime.stat().st_mode) == 0o700
    assert not prompt.is_symlink() and prompt.is_file()
    assert stat.S_IMODE(prompt.stat().st_mode) == 0o600
    return prompt


# The prompt


def test_the_prompt_is_written_into_a_new_runtime_directory(job: tuple[Path, uuid.UUID]) -> None:
    root, job_id = job
    write(root, job_id, "-starts with a dash")
    assert written(root, job_id).read_text() == "-starts with a dash"


def test_a_prompt_written_again_replaces_the_old_one(job: tuple[Path, uuid.UUID]) -> None:
    root, job_id = job
    write(root, job_id, "a long first prompt")
    write(root, job_id, "short")
    assert written(root, job_id).read_text() == "short"


def test_a_runtime_link_to_outside_is_not_followed(
    job: tuple[Path, uuid.UUID], tmp_path: Path
) -> None:
    root, job_id = job
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / str(job_id) / ".runtime").symlink_to(outside)

    write(root, job_id)

    assert list(outside.iterdir()) == []
    assert written(root, job_id).read_text() == "the task"


def test_a_prompt_link_to_outside_is_not_followed(
    job: tuple[Path, uuid.UUID], tmp_path: Path
) -> None:
    root, job_id = job
    outside = tmp_path / "outside.txt"
    outside.write_text("kept")
    runtime = root / str(job_id) / ".runtime"
    runtime.mkdir()
    (runtime / "prompt").symlink_to(outside)

    write(root, job_id)

    assert outside.read_text() == "kept"
    assert written(root, job_id).read_text() == "the task"


def test_a_file_at_runtime_is_replaced_by_the_directory(job: tuple[Path, uuid.UUID]) -> None:
    root, job_id = job
    (root / str(job_id) / ".runtime").write_text("not a directory")
    write(root, job_id)
    assert written(root, job_id).read_text() == "the task"


def test_a_fifo_at_runtime_is_replaced_by_the_directory(job: tuple[Path, uuid.UUID]) -> None:
    root, job_id = job
    fifo = root / str(job_id) / ".runtime"
    os.mkfifo(fifo)
    try:
        within(HUNG, lambda: write(root, job_id))
    finally:
        release(fifo)
    assert written(root, job_id).read_text() == "the task"


def test_a_fifo_at_the_prompt_does_not_hold_the_worker(job: tuple[Path, uuid.UUID]) -> None:
    root, job_id = job
    runtime = root / str(job_id) / ".runtime"
    runtime.mkdir()
    fifo = runtime / "prompt"
    os.mkfifo(fifo)
    try:
        within(HUNG, lambda: write(root, job_id))
    finally:
        release(fifo)
    assert written(root, job_id).read_text() == "the task"


def test_a_directory_at_the_prompt_is_moved_aside_not_removed(
    job: tuple[Path, uuid.UUID],
) -> None:
    root, job_id = job
    locked = root / str(job_id) / ".runtime" / "prompt" / "inside"
    locked.mkdir(parents=True)
    (locked / "file").write_text("x")
    locked.chmod(0)
    write(root, job_id)
    assert written(root, job_id).read_text() == "the task"
    moved = aside(root / str(job_id) / ".runtime", "prompt")
    assert (moved / "inside" / "file").read_text() == "x"


def test_an_unreadable_file_at_the_prompt_is_replaced(job: tuple[Path, uuid.UUID]) -> None:
    root, job_id = job
    runtime = root / str(job_id) / ".runtime"
    runtime.mkdir()
    (runtime / "prompt").write_text("old")
    (runtime / "prompt").chmod(0)
    write(root, job_id)
    assert written(root, job_id).read_text() == "the task"


def test_a_locked_workspace_is_opened_to_the_owner_again(job: tuple[Path, uuid.UUID]) -> None:
    root, job_id = job
    (root / str(job_id)).chmod(0)
    write(root, job_id)
    assert written(root, job_id).read_text() == "the task"


def test_a_runtime_directory_without_write_access_gets_it_back(
    job: tuple[Path, uuid.UUID],
) -> None:
    root, job_id = job
    runtime = root / str(job_id) / ".runtime"
    runtime.mkdir()
    runtime.chmod(0o500)
    write(root, job_id)
    assert written(root, job_id).read_text() == "the task"


def test_a_locked_runtime_directory_is_moved_aside_and_made_again(
    job: tuple[Path, uuid.UUID],
) -> None:
    root, job_id = job
    runtime = root / str(job_id) / ".runtime"
    (runtime / "deep").mkdir(parents=True)
    (runtime / "kept").write_text("x")
    runtime.chmod(0)
    write(root, job_id)
    assert written(root, job_id).read_text() == "the task"
    moved = aside(root / str(job_id), ".runtime")
    assert (moved / "kept").read_text() == "x" and (moved / "deep").is_dir()


def test_an_error_of_the_worker_itself_leaves_runtime_in_place(
    job: tuple[Path, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, job_id = job
    runtime = root / str(job_id) / ".runtime"
    runtime.mkdir()
    real = os.open

    def no_descriptors_left(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if path == ".runtime":
            raise OSError(errno.EMFILE, "Too many open files")
        return real(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", no_descriptors_left)
    with pytest.raises(OSError) as raised:
        write(root, job_id)

    assert raised.value.errno == errno.EMFILE
    # Not moved aside: the workspace holds `.runtime` and nothing else.
    assert [entry.name for entry in runtime.parent.iterdir()] == [".runtime"]


def test_a_workspace_that_is_a_link_is_refused(job: tuple[Path, uuid.UUID], tmp_path: Path) -> None:
    root, _ = job
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o750)
    elsewhere.chmod(0o750)
    linked = uuid.uuid4()
    (root / str(linked)).symlink_to(elsewhere)

    with pytest.raises(OSError) as refused:
        open_workspace(root, linked)

    assert refused.value.errno == errno.ELOOP
    # Its mode is not changed through the link.
    assert stat.S_IMODE(elsewhere.stat().st_mode) == 0o750


# The session file


def session_file(root: Path, job_id: uuid.UUID) -> Path:
    path = root / str(job_id)
    for part in SESSION:
        path = path / part
    return path


def test_a_session_file_is_found(job: tuple[Path, uuid.UUID]) -> None:
    root, job_id = job
    assert not present(root, job_id)
    found = session_file(root, job_id)
    found.parent.mkdir(parents=True)
    found.write_text("{}\n")
    assert present(root, job_id)


def test_a_home_link_to_a_directory_with_a_session_file_counts_as_absent(
    job: tuple[Path, uuid.UUID], tmp_path: Path
) -> None:
    root, job_id = job
    elsewhere = tmp_path / "elsewhere"
    planted = elsewhere.joinpath(*SESSION[1:])
    planted.parent.mkdir(parents=True)
    planted.write_text("{}\n")
    (root / str(job_id) / ".home").symlink_to(elsewhere)

    assert not present(root, job_id)


def test_a_session_file_that_is_a_link_counts_as_absent(
    job: tuple[Path, uuid.UUID], tmp_path: Path
) -> None:
    root, job_id = job
    target = tmp_path / "target.jsonl"
    target.write_text("{}\n")
    link = session_file(root, job_id)
    link.parent.mkdir(parents=True)
    link.symlink_to(target)

    assert not present(root, job_id)


def test_a_session_path_with_a_file_for_a_directory_counts_as_absent(
    job: tuple[Path, uuid.UUID],
) -> None:
    root, job_id = job
    (root / str(job_id) / ".home").write_text("not a directory")
    assert not present(root, job_id)


def test_a_directory_at_the_session_file_counts_as_absent(job: tuple[Path, uuid.UUID]) -> None:
    root, job_id = job
    session_file(root, job_id).mkdir(parents=True)
    assert not present(root, job_id)


def test_a_fifo_at_the_session_file_counts_as_absent_without_a_wait(
    job: tuple[Path, uuid.UUID],
) -> None:
    root, job_id = job
    fifo = session_file(root, job_id)
    fifo.parent.mkdir(parents=True)
    os.mkfifo(fifo)
    try:
        assert within(HUNG, lambda: present(root, job_id)) is False
    finally:
        release(fifo, os.O_WRONLY)


def test_a_session_directory_the_worker_may_not_read_is_an_error(
    job: tuple[Path, uuid.UUID],
) -> None:
    root, job_id = job
    found = session_file(root, job_id)
    found.parent.mkdir(parents=True)
    found.write_text("{}\n")
    (root / str(job_id) / ".home" / ".claude").chmod(0)

    with pytest.raises(PermissionError):
        present(root, job_id)
