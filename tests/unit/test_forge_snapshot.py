"""What `push` sends of a workspace, and what it refuses with nothing sent.

The tool runs against the fake forge's app. A refusal is an error result,
and the fake records no request. A refusal about one entry names its path.
"""

import base64
import contextlib
import os
import shutil
import stat
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from fake_forge_client import FORGE, FakeForge
from forge_tools import snapshot as snapshot_module
from forge_tools.push import push_tool
from forge_tools.snapshot import (
    MAX_BYTES,
    MAX_DEPTH,
    MAX_ENTRIES,
    MAX_PATH,
    MAX_PATHS,
    NotPushed,
    snapshot,
)
from runtime.tools.base import ToolCall, ToolResult
from runtime.walk import Walk
from runtime.worker import workspace as worker_workspace
from runtime.worker.workspace import moved_aside

INPUT = {"branch": "app/one", "message": "Add the app"}
OPERATION = "job-1:0123456789abcdef"


@pytest.fixture
def forge() -> FakeForge:
    return FakeForge()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    top = tmp_path / "workspace"
    (top / "app").mkdir(parents=True)
    (top / "app" / "main.py").write_text("print('hi')\n")
    (top / ".home" / ".claude").mkdir(parents=True)
    (top / ".home" / ".claude" / "session.jsonl").write_text("{}\n")
    (top / ".runtime").mkdir()
    (top / ".runtime" / "prompt").write_text("Build it.\n")
    return top


def push(forge: FakeForge, workspace: Path, value: dict[str, Any] = INPUT) -> ToolResult:
    tool = push_tool(FORGE, transport=forge.transport)
    return tool.run(ToolCall(workspace, value, OPERATION, 1))


def refused(forge: FakeForge, workspace: Path, text: str) -> None:
    """The push is an error result holding `text`, and the forge got no request."""
    result = push(forge, workspace)
    assert result.is_error
    assert text in result.content
    assert forge.requests() == []
    assert set(forge.branches()) == {"main"}


# What is sent


def test_every_file_goes_with_its_bytes_and_nothing_of_home_or_runtime(
    forge: FakeForge, workspace: Path
) -> None:
    (workspace / "logo.bin").write_bytes(bytes(range(256)))
    (workspace / "README.md").write_text("# mine\n")
    (workspace / "empty").mkdir()
    (workspace / "deep" / ".github").mkdir(parents=True)
    (workspace / "deep" / ".github" / "x.yml").write_text("on: push\n")

    result = push(forge, workspace)

    tree = forge.branches()["app/one"]
    files = {path: base64.b64decode(content) for path, content in tree["files"].items()}
    assert files == {
        "LICENSE": b"Apache-2.0\n",
        "README.md": b"# mine\n",
        "app/main.py": b"print('hi')\n",
        "deep/.github/x.yml": b"on: push\n",
        "logo.bin": bytes(range(256)),
    }
    assert result.content == f"pushed 4 files to app/one as {tree['head'][:10]}"
    assert not result.is_error


def test_a_file_of_the_base_is_replaced_by_the_workspaces(
    forge: FakeForge, workspace: Path
) -> None:
    (workspace / "LICENSE").write_text("MIT\n")
    result = push(forge, workspace)
    assert not result.is_error
    files = forge.branches()["app/one"]["files"]
    assert base64.b64decode(files["LICENSE"]) == b"MIT\n"
    assert base64.b64decode(files["README.md"]) == b"# app\n"


def test_the_snapshot_is_sorted_and_reads_no_directory_as_a_file(workspace: Path) -> None:
    (workspace / "b").mkdir()
    (workspace / "b" / "z").write_text("z")
    (workspace / "a.txt").write_text("a")
    assert [file.path for file in snapshot(workspace)] == ["a.txt", "app/main.py", "b/z"]


@pytest.mark.parametrize("branch", ["main", "Main"])
def test_the_branch_equal_to_its_base_is_refused_and_main_is_unchanged(
    forge: FakeForge, workspace: Path, branch: str
) -> None:
    # `Main` too: on a file system that ignores case, it may be the base's ref.
    head = forge.branches()["main"]["head"]
    result = push(forge, workspace, {"branch": branch, "message": "m"})
    assert forge.requests() == []
    assert result.is_error
    assert "`branch` must differ from `base`" in result.content
    assert forge.branches()["main"]["head"] == head


def test_a_reserved_directory_the_worker_moved_aside_is_not_sent(
    forge: FakeForge, workspace: Path
) -> None:
    # The worker's own rename: `.runtime` and `.home` moved aside as it does.
    top = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in (".runtime", ".home"):
            worker_workspace._clear_name(top, name)
    finally:
        os.close(top)
    aside = sorted(path.name for path in workspace.iterdir() if path.name.endswith(".old"))
    assert [moved_aside(name) for name in aside] == [".home", ".runtime"]
    assert [file.path for file in snapshot(workspace)] == ["app/main.py"]


# Links and special files


@pytest.mark.parametrize(
    ("where", "target"),
    [
        ("link", "app/main.py"),
        ("link", "app"),
        ("app/deep/link", "../main.py"),
        ("app/deep/link", "/etc"),
    ],
)
def test_a_link_anywhere_is_refused(
    forge: FakeForge, workspace: Path, where: str, target: str
) -> None:
    path = workspace / where
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)
    refused(forge, workspace, f"holds a link at {where!r}")


def test_a_fifo_is_refused_without_a_wait(forge: FakeForge, workspace: Path) -> None:
    os.mkfifo(workspace / "app" / "pipe")
    refused(forge, workspace, "holds 'app/pipe', not a regular file or directory")


def test_a_file_changed_to_a_link_after_the_listing_is_refused(
    forge: FakeForge, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Outside the workspace, of the listed file's size: only the link tells them apart.
    outside = workspace.parent / "outside"
    outside.write_bytes(b"x" * len(b"print('hi')\n"))
    listing = Walk.list_tree

    def list_then_link(walk: Walk, fd: int, parts: Any, found: Any) -> None:
        listing(walk, fd, parts, found)
        if parts == ():
            (workspace / "app" / "main.py").unlink()
            (workspace / "app" / "main.py").symlink_to(outside)

    monkeypatch.setattr(Walk, "list_tree", list_then_link)
    refused(forge, workspace, "the workspace changed while it was read")


def test_a_directory_changed_to_a_link_after_the_listing_is_refused(
    forge: FakeForge, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Outside the workspace: a directory with a file of the listed name and size.
    outside = workspace.parent / "outside"
    outside.mkdir()
    (outside / "main.py").write_bytes(b"x" * len(b"print('hi')\n"))
    listing = Walk.list_tree

    def list_then_link(walk: Walk, fd: int, parts: Any, found: Any) -> None:
        listing(walk, fd, parts, found)
        if parts == ():
            shutil.rmtree(workspace / "app")
            (workspace / "app").symlink_to(outside)

    monkeypatch.setattr(Walk, "list_tree", list_then_link)
    refused(forge, workspace, "the workspace changed while it was read")


# Seconds a push in a test may take before it counts as blocked.
BLOCKED_AFTER = 5.0


def push_in_a_thread(run: Callable[[], None], unblock: Callable[[], None]) -> None:
    """Run `run` in a thread. Past BLOCKED_AFTER, `unblock` ends it and the test fails."""
    raised: list[BaseException] = []

    def target() -> None:
        try:
            run()
        except BaseException as error:
            # Raised again in the test's thread.
            raised.append(error)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(BLOCKED_AFTER)
    blocked = thread.is_alive()
    if blocked:
        unblock()
        thread.join(BLOCKED_AFTER)
    assert not blocked, f"the push blocked for over {BLOCKED_AFTER:g} s"
    if raised:
        raise raised[0]


def changed_after_listing(
    monkeypatch: pytest.MonkeyPatch, workspace: Path, change: Callable[[Path], None]
) -> None:
    """Make the walk's listing of `workspace` end with `change` to it, before any file is read."""
    listing = Walk.list_tree

    def list_then_change(walk: Walk, fd: int, parts: Any, found: Any) -> None:
        listing(walk, fd, parts, found)
        if parts == ():
            change(workspace)

    monkeypatch.setattr(Walk, "list_tree", list_then_change)


def test_a_file_changed_to_a_fifo_after_the_listing_is_refused_without_a_wait(
    forge: FakeForge, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A FIFO opened to read without O_NONBLOCK waits for a writer that never comes.
    fifo = workspace / "app" / "main.py"

    def to_fifo(top: Path) -> None:
        fifo.unlink()
        os.mkfifo(fifo)

    def write_end() -> None:
        # A writer lets a blocked open return, so the thread ends.
        with contextlib.suppress(OSError):
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))

    changed_after_listing(monkeypatch, workspace, to_fifo)
    push_in_a_thread(
        lambda: refused(forge, workspace, "the workspace changed while it was read"), write_end
    )


def test_a_file_that_shrinks_after_the_listing_is_refused(
    forge: FakeForge, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Read at its listed size, the file ends early: what is sent would be cut.
    def shrink(top: Path) -> None:
        os.truncate(top / "app" / "main.py", 3)

    changed_after_listing(monkeypatch, workspace, shrink)
    push_in_a_thread(
        lambda: refused(forge, workspace, "the workspace changed while it was read"), lambda: None
    )


# Names


@pytest.mark.parametrize(
    ("name", "text"),
    [
        (b"bad\xff", "not UTF-8"),
        (b"back\\slash", "a name that holds '\\'"),
        (b"bell\x07", "control character"),
    ],
)
def test_a_name_the_forge_may_rewrite_is_refused(
    forge: FakeForge, workspace: Path, name: bytes, text: str
) -> None:
    with open(os.path.join(os.fsencode(workspace / "app"), name), "w") as file:
        file.write("x")
    refused(forge, workspace, text)


@pytest.mark.parametrize(
    ("name", "text"),
    [
        (".gitattributes ", "starts or ends with whitespace"),
        (" .gitmodules", "starts or ends with whitespace"),
        ("main.py\u00a0", "starts or ends with whitespace"),
        ("\u3000x", "starts or ends with whitespace"),
        (".gitattributes.", "ends with '.'"),
        ("notes.", "ends with '.'"),
        (".gitattributes\u200b", "a format character"),
        (".git\u200dattributes", "a format character"),
        ("\ufeffREADME.md", "a format character"),
        ("main\u202e.py", "a format character"),
        ("a\x85b", "a control character"),
        ("\x9bx.py", "a control character"),
        ("x\x80", "a control character"),
        ("a\x9fb", "a control character"),
        ("a\u2028b", "a line or paragraph separator"),
        ("a\u2029b", "a line or paragraph separator"),
    ],
)
@pytest.mark.parametrize("where", ["top", "deep", "directory"])
def test_a_name_a_forge_may_trim_to_another_is_refused(
    forge: FakeForge, workspace: Path, name: str, text: str, where: str
) -> None:
    if where == "directory":
        # The name on a directory, its file's own name a plain one.
        (workspace / "app" / name).mkdir()
        (workspace / "app" / name / "x.txt").write_text("x")
    else:
        parent = workspace if where == "top" else workspace / "app"
        (parent / name).write_text("x")
    refused(forge, workspace, text)


# U+00A0 and U+00A1 sit just past C1: letters and spaces are sent inside a name.
@pytest.mark.parametrize(
    "name", ["a b.txt", "x.y", "étude.md", "日本.txt", ".env", "...x", "a\u00a0b", "\u00a1x", "~x"]
)
def test_a_name_with_inner_spaces_dots_or_letters_of_any_script_is_sent(
    workspace: Path, name: str
) -> None:
    (workspace / "app" / name).write_text("x")
    assert f"app/{name}" in [file.path for file in snapshot(workspace)]


@pytest.mark.parametrize("where", [".git/config", "app/.git/HEAD", "app/.GIT/HEAD"])
def test_a_part_named_git_is_refused(forge: FakeForge, workspace: Path, where: str) -> None:
    path = workspace / where
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x")
    refused(forge, workspace, "a part named .git")


@pytest.mark.parametrize(
    "where", [".gitattributes", "app/.gitattributes", ".gitmodules", "app/deep/.GitModules"]
)
def test_a_file_that_changes_how_the_forge_reads_the_tree_is_refused(
    forge: FakeForge, workspace: Path, where: str
) -> None:
    path = workspace / where
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("* linguist-generated\n")
    refused(forge, workspace, f"holds {where!r}, a file that changes how the forge reads")


@pytest.mark.parametrize("top", [".github", ".gitea", ".forgejo", ".GitHub"])
def test_a_workflow_directory_at_the_top_is_refused(
    forge: FakeForge, workspace: Path, top: str
) -> None:
    (workspace / top / "workflows").mkdir(parents=True)
    (workspace / top / "workflows" / "ci.yml").write_text("on: push\n")
    refused(forge, workspace, f"holds {top!r}, a workflow directory")


# Bounds and failures


def test_more_entries_than_the_bound_are_refused(forge: FakeForge, workspace: Path) -> None:
    many = workspace / "many"
    many.mkdir()
    # The workspace holds 3 entries already: app, app/main.py and many.
    for number in range(MAX_ENTRIES - 2):
        (many / str(number)).touch()
    refused(forge, workspace, f"more than {MAX_ENTRIES} files and directories")


def test_entries_up_to_the_bound_are_sent(workspace: Path) -> None:
    many = workspace / "many"
    many.mkdir()
    for number in range(MAX_ENTRIES - 3):
        (many / str(number)).touch()
    assert len(snapshot(workspace)) == MAX_ENTRIES - 2


def sent_bytes(workspace: Path) -> int:
    return sum(len(file.content) for file in snapshot(workspace))


def test_files_of_exactly_the_byte_bound_are_sent(workspace: Path) -> None:
    with (workspace / "big").open("wb") as file:
        file.truncate(MAX_BYTES - sent_bytes(workspace))
    assert sent_bytes(workspace) == MAX_BYTES


def test_one_byte_over_the_byte_bound_is_refused_before_a_read(
    forge: FakeForge, workspace: Path
) -> None:
    with (workspace / "big").open("wb") as file:
        file.truncate(MAX_BYTES - sent_bytes(workspace) + 1)
    refused(forge, workspace, "more than 32 MiB of files")


def test_a_path_deeper_than_the_bound_is_refused(forge: FakeForge, workspace: Path) -> None:
    deep = workspace.joinpath(*["d"] * MAX_DEPTH)
    deep.mkdir(parents=True)
    (deep / "file").write_text("x")
    refused(forge, workspace, f"nested deeper than {MAX_DEPTH} levels")


def test_the_deepest_path_within_the_bound_is_sent(workspace: Path) -> None:
    deep = workspace.joinpath(*["d"] * (MAX_DEPTH - 1))
    deep.mkdir(parents=True)
    (deep / "file").write_text("x")
    assert "/".join(["d"] * (MAX_DEPTH - 1) + ["file"]) in [f.path for f in snapshot(workspace)]


def path_of(size: int, name: str = "f") -> str:
    """A path of `size` bytes: directories of 200 `d`s, then a file of `name` repeated."""
    parts = []
    while size > 201:
        parts.append("d" * 200)
        size -= 201
    return "/".join([*parts, (name * size)[:size]])


def make_file(top: Path, path: str) -> None:
    """Write a file at `path` below `top`, a part at a time: the whole may be too long to open."""
    *directories, name = path.split("/")
    fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in directories:
            with contextlib.suppress(FileExistsError):
                os.mkdir(part, dir_fd=fd)
            inner = os.open(part, os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = inner
        file = os.open(name, os.O_WRONLY | os.O_CREAT, 0o644, dir_fd=fd)
        os.close(file)
    finally:
        os.close(fd)


def test_a_path_over_the_bound_is_refused(forge: FakeForge, workspace: Path) -> None:
    make_file(workspace, path_of(MAX_PATH + 1))
    refused(forge, workspace, f"a path over {MAX_PATH} bytes at 'dddd")


def test_a_path_of_exactly_the_bound_is_sent(workspace: Path) -> None:
    path = path_of(MAX_PATH)
    make_file(workspace, path)
    assert len(path.encode()) == MAX_PATH
    assert path in [file.path for file in snapshot(workspace)]


def listed_bytes(top: int, prefix: str = "") -> int:
    """Bytes of the paths of every file and directory a push lists below `top`."""
    total = 0
    for name in os.listdir(top):
        if not prefix and name in (".home", ".runtime"):
            continue
        path = f"{prefix}{name}"
        total += len(path.encode())
        if stat.S_ISDIR(os.stat(name, dir_fd=top, follow_symlinks=False).st_mode):
            inner = os.open(name, os.O_RDONLY | os.O_DIRECTORY, dir_fd=top)
            try:
                total += listed_bytes(inner, f"{path}/")
            finally:
                os.close(inner)
    return total


def workspace_bytes(workspace: Path) -> int:
    top = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY)
    try:
        return listed_bytes(top)
    finally:
        os.close(top)


def fill_paths(workspace: Path, over: int) -> None:
    """Add files, each path under MAX_PATH, until all paths hold MAX_PATHS + `over` bytes."""
    # The directories every added path runs through, made first.
    make_file(workspace, path_of(MAX_PATH - 100, "first-"))
    left = MAX_PATHS - workspace_bytes(workspace) + over
    number = 0
    while left > MAX_PATH - 100:
        make_file(workspace, path_of(MAX_PATH - 100, f"{number:x}-"))
        number += 1
        left -= MAX_PATH - 100
    make_file(workspace, path_of(left, "last"))


def test_paths_of_exactly_the_total_bound_are_sent(workspace: Path) -> None:
    fill_paths(workspace, 0)
    assert workspace_bytes(workspace) == MAX_PATHS
    assert snapshot(workspace)


def test_paths_one_byte_over_the_total_bound_are_refused(forge: FakeForge, workspace: Path) -> None:
    fill_paths(workspace, 1)
    assert workspace_bytes(workspace) == MAX_PATHS + 1
    refused(forge, workspace, "the workspace's paths hold more than 1 MiB together")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file without permissions")
@pytest.mark.parametrize("what", ["app/main.py", "app"])
def test_an_entry_the_worker_cannot_read_is_refused(
    forge: FakeForge, workspace: Path, what: str
) -> None:
    (workspace / what).chmod(0)
    try:
        refused(forge, workspace, "which the worker cannot read")
    finally:
        (workspace / what).chmod(0o700)


def test_a_walk_past_its_deadline_is_refused(forge: FakeForge, workspace: Path) -> None:
    with pytest.raises(NotPushed, match="took over 0 s"):
        snapshot(workspace, within=0)


def test_the_walk_takes_its_deadline_from_the_tool(
    forge: FakeForge, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(snapshot_module, "WALK_WITHIN", 0.0)
    monkeypatch.setattr("forge_tools.push.WALK_WITHIN", 0.0)
    refused(forge, workspace, "reading the workspace took over 0 s")


def test_a_workspace_of_home_and_runtime_only_is_nothing_to_push(
    forge: FakeForge, workspace: Path
) -> None:
    shutil.rmtree(workspace / "app")
    (workspace / "empty").mkdir()
    refused(forge, workspace, "holds no file to push")


def test_a_missing_workspace_says_so_without_its_path(forge: FakeForge, tmp_path: Path) -> None:
    result = push(forge, tmp_path / "gone")
    assert result == ToolResult("not pushed: the workspace could not be read", is_error=True)
    assert forge.requests() == []
