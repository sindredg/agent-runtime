"""The check and the hash of a job's skill folders, on a temporary skills volume."""

import asyncio
import contextlib
import os
import shutil
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from runtime.worker import skills
from runtime.worker.skills import (
    MAX_SKILL_BYTES,
    MAX_SKILL_DEPTH,
    MAX_SKILL_ENTRIES,
    SkillChanged,
    SkillRefused,
    check_skills,
    skill_hashes,
)
from skill_hash import skill_hash

SKILL = "---\nname: hello\ndescription: Say hello.\n---\nWrite hello.txt.\n"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A skills volume with one skill, `hello`, that holds a script and a folder."""
    volume = tmp_path / "skills"
    hello = volume / "hello"
    (hello / "scripts").mkdir(parents=True)
    (hello / "SKILL.md").write_text(SKILL)
    script = hello / "scripts" / "run.sh"
    script.write_text("#!/bin/sh\necho hello > hello.txt\n")
    script.chmod(0o755)
    (hello / "empty").mkdir()
    return volume


def hashes(root: Path, *names: str) -> dict[str, str]:
    """`check_skills` as the worker runs it: in a thread, within 10 s."""
    return asyncio.run(check_skills(root, names, 10.0))


def refused(root: Path, *names: str) -> str:
    with pytest.raises(SkillRefused) as error:
        hashes(root, *names)
    return str(error.value)


# The hash


def test_the_hash_equals_one_computed_apart(root: Path) -> None:
    assert hashes(root, "hello") == {"hello": skill_hash(root / "hello")}


def test_the_hash_of_a_folder_does_not_change_when_nothing_does(root: Path) -> None:
    assert hashes(root, "hello") == hashes(root, "hello")


def test_each_named_skill_has_its_own_hash(root: Path) -> None:
    other = root / "other"
    other.mkdir()
    (other / "SKILL.md").write_text("---\nname: other\ndescription: Other.\n---\n")

    found = hashes(root, "hello", "other")

    assert found == {"hello": skill_hash(root / "hello"), "other": skill_hash(other)}
    assert found["hello"] != found["other"]


def flip_one_byte(folder: Path) -> None:
    path = folder / "SKILL.md"
    data = bytearray(path.read_bytes())
    data[-2] ^= 1
    path.write_bytes(bytes(data))


def add_a_file(folder: Path) -> None:
    (folder / "notes.md").write_text("")


def rename_a_file(folder: Path) -> None:
    (folder / "scripts" / "run.sh").rename(folder / "scripts" / "run2.sh")


def flip_the_exec_bit(folder: Path) -> None:
    (folder / "scripts" / "run.sh").chmod(0o644)


def add_an_empty_folder(folder: Path) -> None:
    (folder / "more").mkdir()


@pytest.mark.parametrize(
    "change", [flip_one_byte, add_a_file, rename_a_file, flip_the_exec_bit, add_an_empty_folder]
)
def test_the_hash_changes_with_the_folder(root: Path, change: object) -> None:
    before = hashes(root, "hello")["hello"]
    change(root / "hello")  # type: ignore[operator]

    after = hashes(root, "hello")["hello"]

    assert after != before
    assert after == skill_hash(root / "hello")


def test_a_path_and_its_content_cannot_trade_bytes(tmp_path: Path) -> None:
    """`a` holding `bc` and `ab` holding `c` are two hashes."""
    for name, (path, content) in {"one": ("a", "bc"), "two": ("ab", "c")}.items():
        folder = tmp_path / name
        folder.mkdir()
        (folder / "SKILL.md").write_text(SKILL)
        (folder / path).write_text(content)

    found = hashes(tmp_path, "one", "two")

    assert found["one"] != found["two"]


# What the check refuses, by name and reason


def test_a_missing_skill_is_refused(root: Path) -> None:
    assert refused(root, "hello", "gone") == "the skill 'gone' is missing"


def test_a_link_in_place_of_the_folder_is_refused(root: Path) -> None:
    (root / "linked").symlink_to(root / "hello")
    assert refused(root, "linked") == "the skill 'linked' is a link"


@pytest.mark.parametrize("target", ["/etc/passwd", "/etc", "SKILL.md", "no-such-file"])
def test_a_link_inside_the_folder_is_refused(root: Path, target: str) -> None:
    (root / "hello" / "scripts" / "out").symlink_to(target)
    assert refused(root, "hello") == "the skill 'hello' holds a link at 'scripts/out'"


def test_a_link_as_skill_md_is_refused(root: Path) -> None:
    (root / "hello" / "SKILL.md").unlink()
    (root / "hello" / "SKILL.md").symlink_to(root / "hello" / "scripts" / "run.sh")
    assert refused(root, "hello") == "the skill 'hello' holds a link at 'SKILL.md'"


def test_a_skill_md_that_is_a_folder_is_refused(root: Path) -> None:
    (root / "hello" / "SKILL.md").unlink()
    (root / "hello" / "SKILL.md").mkdir()
    assert refused(root, "hello") == "the skill 'hello' has no SKILL.md"


def test_a_skill_md_only_further_down_is_refused(root: Path) -> None:
    (root / "hello" / "SKILL.md").rename(root / "hello" / "scripts" / "SKILL.md")
    assert refused(root, "hello") == "the skill 'hello' has no SKILL.md"


def test_a_file_in_place_of_the_folder_is_refused(root: Path) -> None:
    (root / "plain").write_text(SKILL)
    assert refused(root, "plain") == "the skill 'plain' is not a directory"


def test_a_fifo_is_refused_and_never_waited_on(root: Path) -> None:
    """Opened for reading, a FIFO without a writer would block: the check ends within its 10 s."""
    os.mkfifo(root / "hello" / "pipe")
    started = time.monotonic()

    reason = refused(root, "hello")

    assert reason == "the skill 'hello' holds 'pipe', not a regular file or directory"
    assert time.monotonic() - started < 5


@pytest.mark.parametrize(("bit", "shown"), [(stat.S_ISUID, "setuid"), (stat.S_ISGID, "setgid")])
def test_a_file_with_setuid_or_setgid_is_refused(root: Path, bit: int, shown: str) -> None:
    script = root / "hello" / "scripts" / "run.sh"
    script.chmod(0o755 | bit)
    assert script.stat().st_mode & bit, f"the file system kept no {shown} bit"

    reason = refused(root, "hello")

    assert reason == "the skill 'hello' holds 'scripts/run.sh', not a plain file: setuid or setgid"


def test_more_entries_than_the_limit_are_refused(root: Path) -> None:
    many = root / "hello" / "many"
    many.mkdir()
    # hello holds 4 entries, then `many` and its files: one over the limit.
    for number in range(MAX_SKILL_ENTRIES - 4):
        (many / str(number)).touch()

    reason = refused(root, "hello")

    assert reason == (
        "the skill 'hello' passes the job's limit of 10000 files and directories in its skills"
    )


def test_a_directory_past_the_limit_is_refused_before_its_other_names_are_read(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    many = root / "hello" / "many"
    many.mkdir()
    inode = many.stat().st_ino
    listing = os.scandir
    read = [0]

    def names() -> Iterator[SimpleNamespace]:
        """Three times the limit of names, each counted as it is read."""
        for number in range(3 * MAX_SKILL_ENTRIES):
            read[0] += 1
            yield SimpleNamespace(name=f"{number:05}")

    def scandir(fd: Any) -> Any:
        if isinstance(fd, int) and os.fstat(fd).st_ino == inode:
            return contextlib.nullcontext(names())
        return listing(fd)

    monkeypatch.setattr(os, "scandir", scandir)

    try:
        hashes(root, "hello")
    except Exception as error:
        # Kept, not raised: the count is checked first, then the error.
        reason = str(error)
    else:
        reason = ""

    # hello's SKILL.md, empty and many itself are counted first.
    assert read[0] == MAX_SKILL_ENTRIES - 3 + 1
    assert reason == (
        "the skill 'hello' passes the job's limit of 10000 files and directories in its skills"
    )


def test_the_entry_limit_counts_every_skill_of_the_job(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = root / "other"
    other.mkdir()
    (other / "SKILL.md").write_text(SKILL)
    # hello holds 4 entries, other 1: each fits alone.
    monkeypatch.setattr(skills, "MAX_SKILL_ENTRIES", 4)

    assert hashes(root, "hello")
    assert refused(root, "hello", "other").startswith("the skill 'other' passes the job's limit")


def test_more_bytes_than_the_limit_are_refused(root: Path) -> None:
    with (root / "hello" / "big").open("wb") as big:
        # Sparse: the size counts, not the blocks.
        big.truncate(MAX_SKILL_BYTES)

    reason = refused(root, "hello")

    assert reason == "the skill 'hello' passes the job's limit of 64 MiB in its skills"


def test_folders_deeper_than_the_limit_are_refused(root: Path) -> None:
    deep = root / "hello"
    for _ in range(MAX_SKILL_DEPTH):
        deep /= "d"
    deep.mkdir(parents=True)
    assert hashes(root, "hello")
    (deep / "f").touch()

    reason = refused(root, "hello")

    assert reason.startswith("the skill 'hello' is nested deeper than 32 levels at 'd/d/")


def test_a_name_that_is_not_utf8_is_shown_escaped(root: Path) -> None:
    os.symlink("x", os.path.join(os.fsencode(root / "hello"), b"bad\xff"))
    assert refused(root, "hello") == "the skill 'hello' holds a link at 'bad\\udcff'"


@pytest.mark.parametrize("name", ["..", "a/b", "", "Hello", "a\n"])
def test_a_name_that_is_not_a_skill_name_is_refused_before_the_volume_is_read(
    tmp_path: Path, name: str
) -> None:
    """The walk does not rely on the spec's check: no volume is there to read."""
    with pytest.raises(SkillRefused) as error:
        hashes(tmp_path / "nothing", name)
    assert str(error.value) == f"{name!r} is not a skill name"


def test_a_refusal_shows_at_most_200_characters_of_the_path(root: Path) -> None:
    folder = root / "hello" / ("d" * 150)
    folder.mkdir()
    (folder / ("l" * 100)).symlink_to("x")

    reason = refused(root, "hello")

    assert reason == f"the skill 'hello' holds a link at '{'d' * 150}/{'l' * 49}...'"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file of mode 000")
@pytest.mark.parametrize("path", ["scripts/run.sh", "empty"])
def test_an_entry_the_worker_cannot_read_is_refused(root: Path, path: str) -> None:
    """Another start would find the same: the job fails with the path, not at the takeover limit."""
    entry = root / "hello" / path
    entry.chmod(0)
    try:
        reason = refused(root, "hello")
    finally:
        entry.chmod(0o755)

    assert reason == f"the skill 'hello' holds '{path}', which the worker cannot read"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a folder of mode 000")
def test_a_skill_folder_the_worker_cannot_read_is_refused(root: Path) -> None:
    (root / "hello").chmod(0)
    try:
        reason = refused(root, "hello")
    finally:
        (root / "hello").chmod(0o755)

    assert reason == "the skill 'hello' holds '.', which the worker cannot read"


# What may pass: an error that is not the skill's


def grow(hello: Path) -> None:
    with (hello / "SKILL.md").open("a") as file:
        file.write("more\n")


def file_to_link(hello: Path) -> None:
    (hello / "SKILL.md").unlink()
    (hello / "SKILL.md").symlink_to("/etc/passwd")


def file_to_fifo(hello: Path) -> None:
    (hello / "SKILL.md").unlink()
    os.mkfifo(hello / "SKILL.md")


def file_to_directory(hello: Path) -> None:
    (hello / "SKILL.md").unlink()
    (hello / "SKILL.md").mkdir()


def directory_to_file(hello: Path) -> None:
    shutil.rmtree(hello / "scripts")
    (hello / "scripts").write_text("")


def changed_after_listing(
    monkeypatch: pytest.MonkeyPatch, hello: Path, change: Callable[[Path], None]
) -> None:
    """Make the walk's listing of `hello` end with `change` to it, before any file is read."""
    listing = skills._Walk.list

    def list_then_change(walk: skills._Walk, name: str, fd: int, parts: Any, found: Any) -> None:
        listing(walk, name, fd, parts, found)
        if parts == ():
            change(hello)

    monkeypatch.setattr(skills._Walk, "list", list_then_change)


CHANGES = [grow, file_to_link, file_to_fifo, file_to_directory, directory_to_file]


@pytest.mark.parametrize("change", CHANGES)
def test_an_entry_changed_after_the_listing_is_an_error_not_a_refusal(
    root: Path, monkeypatch: pytest.MonkeyPatch, change: Callable[[Path], None]
) -> None:
    """A load in progress: the next claim tries again, the job does not fail."""
    changed_after_listing(monkeypatch, root / "hello", change)
    started = time.monotonic()

    with pytest.raises(OSError) as raised:
        hashes(root, "hello")

    assert isinstance(raised.value, SkillChanged)
    assert "changed" in str(raised.value)
    assert time.monotonic() - started < 5


def test_a_directory_changed_to_a_link_after_the_listing_is_not_read_through(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The link's target holds a file of the listed name and size: only the link differs."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "run.sh").write_bytes(b"x" * len("#!/bin/sh\necho hello > hello.txt\n"))

    def directory_to_outside(hello: Path) -> None:
        shutil.rmtree(hello / "scripts")
        (hello / "scripts").symlink_to(outside)

    changed_after_listing(monkeypatch, root / "hello", directory_to_outside)

    with pytest.raises(OSError) as raised:
        hashes(root, "hello")

    assert isinstance(raised.value, SkillChanged)


def test_a_walk_past_its_deadline_is_an_error_not_a_refusal(root: Path) -> None:
    with pytest.raises(TimeoutError):
        skill_hashes(root, ["hello"], deadline=time.monotonic() - 1, stop=threading.Event())


def test_a_stopped_walk_is_an_error_not_a_refusal(root: Path) -> None:
    stop = threading.Event()
    stop.set()
    with pytest.raises(OSError, match="stopped"):
        skill_hashes(root, ["hello"], deadline=time.monotonic() + 10, stop=stop)


def test_a_volume_that_is_not_there_is_an_error_not_a_refusal(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        hashes(tmp_path / "nothing", "hello")


def test_a_volume_root_that_is_a_link_is_not_followed(root: Path, tmp_path: Path) -> None:
    (tmp_path / "elsewhere").symlink_to(root)
    with pytest.raises(NotADirectoryError):
        hashes(tmp_path / "elsewhere", "hello")


def test_a_check_that_takes_too_long_raises_and_stops_its_walk(
    monkeypatch: pytest.MonkeyPatch, root: Path
) -> None:
    stopped = threading.Event()

    def slow(root: Path, names: list[str], *, deadline: float, stop: threading.Event) -> None:
        if stop.wait(10):
            stopped.set()

    monkeypatch.setattr(skills, "skill_hashes", slow)

    with pytest.raises(TimeoutError):
        asyncio.run(check_skills(root, ["hello"], 0.1))

    assert stopped.wait(5)


# Loading the volume: `make skills-load`, with a stand-in for docker

ROOT = Path(__file__).resolve().parents[2]


# The line the stand-in writes after each call's arguments.
CALL_END = "--call-end--"
# The write run's first command.
EMPTIES = "find /to -mindepth 1 -delete"


def skills_load(
    tmp_path: Path, found: str = "empty", **given: str
) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    """Run the target with `docker` a script that records each call's arguments.

    Each call prints `found`, as the look at the volume does.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    record = tmp_path / "docker-calls"
    docker = bin_dir / "docker"
    docker.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@" {CALL_END} >> {record}\nprintf "%s\\n" "{found}"\n'
    )
    docker.chmod(0o755)
    done = subprocess.run(  # noqa: S603 - the test's own arguments
        ["make", "--no-print-directory", "skills-load", *(f"{k}={v}" for k, v in given.items())],  # noqa: S607
        cwd=ROOT,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    calls: list[list[str]] = [[]]
    for line in record.read_text().splitlines() if record.exists() else []:
        if line == CALL_END:
            calls.append([])
        else:
            calls[-1].append(line)
    return done, calls[:-1]


def test_the_load_looks_read_only_then_copies_as_root_and_clears_write_setuid_and_setgid(
    tmp_path: Path,
) -> None:
    done, calls = skills_load(tmp_path, SKILLS_VOLUME="test_skills.1", SKILLS_DIR="skills")

    assert done.returncode == 0, done.stderr
    look, load = calls
    assert "type=volume,source=test_skills.1,target=/to,readonly" in look
    assert look[look.index("--user") + 1] == "65534:65534"
    assert f"type=bind,source={ROOT / 'skills'},target=/from,readonly" in load
    assert "type=volume,source=test_skills.1,target=/to" in load
    assert load[-1].startswith(f"{EMPTIES} && cp -a /from/. /to/ && ")
    # The marker last, after the copy and the modes.
    assert load[-1].endswith("chmod -R a+rX,go-w,ug-s /to && : > /to/.skills-load")


@pytest.mark.parametrize("found", ["marked", "empty", "skills"])
def test_the_load_empties_a_volume_it_filled_before_or_an_empty_one(
    tmp_path: Path, found: str
) -> None:
    done, calls = skills_load(tmp_path, found, SKILLS_VOLUME="test_skills.1")

    assert done.returncode == 0, done.stderr
    assert len(calls) == 2
    assert calls[-1][-1].startswith(EMPTIES)


@pytest.mark.parametrize("found", ["other", ""])
def test_the_load_refuses_a_volume_with_more_than_skills_and_no_marker(
    tmp_path: Path, found: str
) -> None:
    done, calls = skills_load(tmp_path, found, SKILLS_VOLUME="agent-runtime_pgdata")

    # Only the read-only look ran: nothing emptied the volume.
    emptied = [arg for call in calls for arg in call if EMPTIES in arg]
    assert emptied == []
    assert len(calls) == 1
    assert done.returncode != 0
    assert "The volume agent-runtime_pgdata holds more than skill folders" in done.stderr


def test_the_load_refuses_a_volume_the_look_cannot_read_and_says_so(tmp_path: Path) -> None:
    done, calls = skills_load(tmp_path, "unreadable", SKILLS_VOLUME="agent-runtime_pgdata")

    assert [arg for call in calls for arg in call if EMPTIES in arg] == []
    assert done.returncode != 0
    assert "The volume agent-runtime_pgdata cannot be read by the look: not emptied" in done.stderr


@pytest.mark.parametrize("kind", ["file", "folder", "link"])
def test_the_load_refuses_a_skills_dir_that_holds_the_markers_name_before_docker(
    tmp_path: Path, kind: str
) -> None:
    """Copied, it would replace the marker, or fail the copy after the volume was emptied."""
    source = tmp_path / "source"
    skill_folder(source, "a")
    marker = source / ".skills-load"
    match kind:
        case "file":
            marker.write_text("")
        case "folder":
            marker.mkdir()
        case "link":
            marker.symlink_to(tmp_path / "nowhere")

    done, calls = skills_load(tmp_path, SKILLS_VOLUME="test_skills.1", SKILLS_DIR=str(source))

    assert calls == []
    assert done.returncode != 0
    assert "SKILLS_DIR holds .skills-load, the name of the load's own marker" in done.stderr


def look_at(folder: Path) -> str:
    """The target's look at a volume, run here on `folder`."""
    script = subprocess.run(
        [  # noqa: S607
            "make",
            "-s",
            "--no-print-directory",
            "--eval",
            "show-look: ; $(info $(SKILLS_LOAD_LOOK))",
            "show-look",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout.strip()
    done = subprocess.run(  # noqa: S603 - the target's own script
        ["/bin/sh", "-c", script, "look", str(folder)],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return done.stdout.strip()


def skill_folder(volume: Path, name: str) -> None:
    (volume / name).mkdir(parents=True)
    (volume / name / "SKILL.md").write_text(SKILL)


@pytest.mark.parametrize(
    ("layout", "found"),
    [
        ([], "empty"),
        (["skill a", "skill b"], "skills"),
        (["skill a", "marker"], "marked"),
        (["skill a", "file README.md", "marker"], "marked"),
        (["file PG_VERSION", "folder base"], "other"),
        (["skill a", "folder b"], "other"),
        (["skill a", "file .hidden"], "other"),
        (["skill a", "link b"], "other"),
        (["skill a", "skill-link b"], "other"),
        (["marker-folder"], "other"),
    ],
)
def test_the_look_tells_skills_and_its_marker_from_anything_else(
    tmp_path: Path, layout: list[str], found: str
) -> None:
    volume = tmp_path / "volume"
    volume.mkdir()
    for item in layout:
        what, _, name = item.partition(" ")
        match what:
            case "skill":
                skill_folder(volume, name)
            case "file":
                (volume / name).write_text("x")
            case "folder":
                (volume / name).mkdir()
            case "link":
                (volume / name).symlink_to(volume / "a")
            case "skill-link":
                # A folder whose SKILL.md is a link to another skill's.
                (volume / name).mkdir()
                (volume / name / "SKILL.md").symlink_to(volume / "a" / "SKILL.md")
            case "marker":
                (volume / ".skills-load").write_text("")
            case "marker-folder":
                (volume / ".skills-load").mkdir()

    assert look_at(volume) == found


@pytest.mark.parametrize("mode", [0o000, 0o311, 0o111])
def test_the_look_calls_a_volume_it_cannot_enter_or_list_unreadable(
    tmp_path: Path, mode: int
) -> None:
    """A folder it may enter but not list (0311, 0111 to its owner; 0711 to nobody) would
    look empty."""
    volume = tmp_path / "volume"
    skill_folder(volume, "a")
    volume.chmod(mode)
    try:
        if os.access(volume, os.R_OK):
            pytest.skip("runs as a user that reads any folder")
        assert look_at(volume) == "unreadable"
    finally:
        volume.chmod(0o755)


@pytest.mark.parametrize("volume", ["", "a b", "-x", "_x", "a/b"])
def test_the_load_refuses_a_volume_name_out_of_form_before_docker(
    tmp_path: Path, volume: str
) -> None:
    done, calls = skills_load(tmp_path, SKILLS_VOLUME=volume)

    assert done.returncode != 0
    assert "Name the volume" in done.stderr
    assert calls == []


@pytest.mark.parametrize(
    "given",
    [
        {"SKILLS_VOLUME": "v,readonly=false"},
        {"SKILLS_VOLUME": "v'x"},
        {"SKILLS_VOLUME": "v", "SKILLS_DIR": "a,target=/etc"},
        {"SKILLS_VOLUME": "v", "SKILLS_DIR": "a'b"},
        {"SKILLS_VOLUME": "v", "SKILLS_DIR": 'a"b'},
        {"SKILLS_VOLUME": "v", "SKILLS_DIR": "a`id`"},
        {"SKILLS_VOLUME": "v", "SKILLS_DIR": "a$(id)"},
        {"SKILLS_VOLUME": "v", "SKILLS_DIR": "a$$b"},
    ],
)
def test_the_load_refuses_a_comma_quote_dollar_or_backtick_before_docker(
    tmp_path: Path, given: dict[str, str]
) -> None:
    done, calls = skills_load(tmp_path, **given)

    assert done.returncode != 0
    assert "take no comma or quote or $ or backtick" in done.stderr
    assert calls == []
