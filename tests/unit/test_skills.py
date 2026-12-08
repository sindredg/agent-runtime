"""The check and the hash of a job's skill folders, on a temporary skills volume."""

import asyncio
import os
import threading
import time
from pathlib import Path

import pytest

from runtime.worker import skills
from runtime.worker.skills import (
    MAX_SKILL_BYTES,
    MAX_SKILL_DEPTH,
    MAX_SKILL_ENTRIES,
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


# What may pass: an error that is not the skill's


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
