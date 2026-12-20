"""The weekly pin check reads every pinned image and fails when a tag moved (issue 293).

`scripts/image_pins.py` compares each digest pinned in a Dockerfile or
compose file with the digest its tag points to now. No test here reaches a
registry. Stand-ins on PATH answer all registry lookups.
"""

import importlib.util
import json
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
# Built here, so this file holds no pin that the completeness check would find.
OLD = "sha256:" + "a" * 64
NEW = "sha256:" + "b" * 64
IMAGE_DIGEST = re.compile(rb"@sha256:[0-9a-f]{64}")


@pytest.fixture(scope="module")
def pins() -> ModuleType:
    spec = importlib.util.spec_from_file_location("image_pins", ROOT / "scripts" / "image_pins.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Registered before it runs: its dataclass looks its module up.
    sys.modules["image_pins"] = module
    spec.loader.exec_module(module)
    return module


def tracked() -> list[Path]:
    listed = subprocess.run(
        ["git", "ls-files", "-z"],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout.split("\0")
    return [ROOT / name for name in listed if name and (ROOT / name).is_file()]


def test_every_pinned_image_of_the_repository_is_read(pins: ModuleType) -> None:
    files = pins.pin_files()
    found = pins.read_pins(files)
    # Every tracked file with an image digest is a pin file.
    with_digest = {path for path in tracked() if IMAGE_DIGEST.search(path.read_bytes())}
    assert with_digest <= set(files)
    # Every digest in those files is read as a pin.
    digests = sum(len(IMAGE_DIGEST.findall(path.read_bytes())) for path in files)
    assert sum(len(places) for places in found.values()) == digests == 10
    assert {pin.name for pin in found} == {
        "ghcr.io/astral-sh/uv",
        "python",
        "debian",
        "postgres",
        "docker.gitea.com/gitea",
    }
    # One pin in two files is one lookup that names both.
    debian = next(pin for pin in found if pin.name == "debian")
    assert [place.split(":")[0] for place in found[debian]] == [
        "images/claude-code/Dockerfile",
        "images/claude-code/Dockerfile",
        "images/guard/Dockerfile",
        "images/sandbox/Dockerfile",
    ]


# An ADD of a URL, its continued lines joined; BuildKit checks the sum it names.
DOWNLOAD = re.compile(r"^ADD\s.*\bhttps?://", re.IGNORECASE)
CHECKSUM = re.compile(r"^ADD\s+(?:--\S+\s+)*--checksum=sha256:[0-9a-f]{64}\s", re.IGNORECASE)


def instructions(text: str) -> list[str]:
    """A Dockerfile's instructions, each on one line, comments left out."""
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    joined = re.sub(r"\\\n", " ", "\n".join(lines))
    return [line.strip() for line in joined.splitlines() if line.strip()]


def test_every_download_in_a_dockerfile_names_its_sha256() -> None:
    downloads = {
        (path.relative_to(ROOT).as_posix(), line)
        for path in tracked()
        if path.name == "Dockerfile"
        for line in instructions(path.read_text())
        if DOWNLOAD.search(line)
    }
    assert [place for place, line in sorted(downloads) if not CHECKSUM.search(line)] == []
    # The coding agent's command line, one download per platform.
    assert sorted(place for place, _ in downloads) == ["images/claude-code/Dockerfile"] * 2


def test_a_dated_tag_is_compared_with_the_tag_that_moves(pins: ModuleType) -> None:
    def follows(tag: str) -> str:
        return str(pins.Pin("debian", tag, OLD).follows)

    assert follows("trixie-20261123-slim") == "debian:trixie-slim"
    assert follows("trixie-20261123") == "debian:trixie"
    assert follows("3.15.2-slim-trixie") == "debian:3.15.2-slim-trixie"
    assert follows("28.4.0-rootless") == "debian:28.4.0-rootless"


def test_a_registry_with_a_port_stays_in_the_name(pins: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "docker-compose.yml").write_text(
        f"    image: localhost:5000/team/app:1.2@{OLD}\n"
        f"    image: registry.example.com:443/app:3.4-slim@{NEW}\n"
    )
    found = pins.read_pins([tmp_path / "docker-compose.yml"], root=tmp_path)
    assert {(pin.follows, pin.digest) for pin in found} == {
        ("localhost:5000/team/app:1.2", OLD),
        ("registry.example.com:443/app:3.4-slim", NEW),
    }


def test_a_moved_tag_fails_with_both_digests_and_where_the_pin_is(
    pins: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "Dockerfile").write_text(
        f"FROM python:3.15.2-slim@{OLD}\nFROM debian:trixie-20261123-slim@{OLD} AS x\n"
    )
    found = pins.read_pins([tmp_path / "Dockerfile"], root=tmp_path)
    asked: list[str] = []

    def lookup(reference: str) -> str:
        asked.append(reference)
        return NEW if reference == "debian:trixie-slim" else OLD

    assert pins.compare(found, lookup) == 1
    assert asked == ["python:3.15.2-slim", "debian:trixie-slim"]
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        f"same     python:3.15.2-slim {OLD} (Dockerfile:1)",
        f"MOVED    debian:trixie-20261123-slim {OLD}, debian:trixie-slim is {NEW} (Dockerfile:2)",
        "2 pins: 1 moved, 0 not read",
    ]
    assert pins.compare(found, lambda reference: OLD) == 0


def test_a_digest_that_cannot_be_read_fails_and_so_does_no_pin(
    pins: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    def lookup(reference: str) -> str:
        raise LookupError("unauthorized")

    found = {pins.Pin("postgres", "18.7-trixie", OLD): ["docker-compose.yml:46"]}
    assert pins.compare(found, lookup) == 2
    assert "NOT READ postgres:18.7-trixie" in capsys.readouterr().out
    assert pins.compare({}, lookup) == 2


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (SimpleNamespace(returncode=1, stdout="", stderr="not found"), "not found"),
        (SimpleNamespace(returncode=0, stdout="not json", stderr=""), "no digest"),
        (SimpleNamespace(returncode=0, stdout='{"size": 1}', stderr=""), "no digest"),
        (SimpleNamespace(returncode=0, stdout='{"digest": "sha256:abc"}', stderr=""), "no digest"),
        (SimpleNamespace(returncode=0, stdout="[]", stderr=""), "no digest"),
    ],
)
def test_the_lookup_refuses_an_answer_without_a_digest(
    pins: ModuleType, monkeypatch: pytest.MonkeyPatch, answer: SimpleNamespace, error: str
) -> None:
    monkeypatch.setattr(pins.subprocess, "run", lambda *args, **kwargs: answer)
    with pytest.raises(LookupError, match=error):
        pins.current("python:3.15.2-slim-trixie")


@pytest.mark.parametrize(
    ("raised", "error"),
    [
        (subprocess.TimeoutExpired(["docker"], 120), "no answer in 120 s"),
        (FileNotFoundError(2, "No such file or directory", "docker"), "docker did not start"),
    ],
)
def test_a_lookup_without_an_answer_or_without_docker_is_not_read(
    pins: ModuleType, monkeypatch: pytest.MonkeyPatch, raised: Exception, error: str
) -> None:
    def run(*args: Any, **kwargs: Any) -> SimpleNamespace:
        raise raised

    monkeypatch.setattr(pins.subprocess, "run", run)
    with pytest.raises(LookupError, match=error):
        pins.current("python:3.15.2-slim-trixie")


def test_the_lookup_asks_buildx_for_the_tags_digest(
    pins: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []

    def run(args: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append(args)
        index = {"mediaType": "application/vnd.oci.image.index.v1+json", "digest": NEW}
        return SimpleNamespace(returncode=0, stdout=json.dumps(index), stderr="")

    monkeypatch.setattr(pins.subprocess, "run", run)
    assert pins.current("debian:trixie-slim") == NEW
    inspect = ["docker", "buildx", "imagetools", "inspect", "--format", "{{json .Manifest}}"]
    assert calls == [[*inspect, "debian:trixie-slim"]]


def stand_in_docker(directory: Path, answers: dict[str, str]) -> dict[str, str]:
    """A `docker` on PATH that answers each reference with the given digest."""
    cases = "".join(
        f'  {shlex.quote(reference)}) echo \'{{"digest": "{digest}"}}\' ;;\n'
        for reference, digest in answers.items()
    )
    script = directory / "docker"
    script.write_text(
        '#!/bin/sh\nfor last; do :; done\ncase "$last" in\n'
        f'{cases}  *) echo "no such tag: $last" >&2; exit 1 ;;\nesac\n'
    )
    script.chmod(0o755)
    return {"PATH": f"{directory}:/usr/bin:/bin"}


def stand_in_curl(directory: Path, stable: str) -> None:
    script = directory / "curl"
    script.write_text("#!/bin/sh\necho " + shlex.quote(json.dumps({"stable": stable})) + "\n")
    script.chmod(0o755)


def run_script(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - the repository's own script
        ["python3", "-I", str(ROOT / "scripts" / "image_pins.py")],  # noqa: S607
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_the_script_passes_only_when_every_tag_is_read_and_at_its_pin(
    pins: ModuleType, tmp_path: Path
) -> None:
    found = pins.read_pins(pins.pin_files())
    answers = {pin.follows: pin.digest for pin in found}
    pinned = pins.packaged_version(ROOT / pins.CLI_IMAGE)
    stand_in_curl(tmp_path, pinned)
    same = run_script(stand_in_docker(tmp_path, answers))
    assert (same.returncode, same.stdout.splitlines()[-2]) == (0, "5 pins: 0 moved, 0 not read")

    stand_in_curl(tmp_path, "98.76.54")
    cli_moved = run_script(stand_in_docker(tmp_path, answers))
    assert cli_moved.returncode == 1
    assert f"MOVED    @anthropic-ai/claude-code {pinned}, stable is 98.76.54" in cli_moved.stdout
    stand_in_curl(tmp_path, pinned)

    postgres = next(pin for pin in found if pin.name == "postgres")
    answers[postgres.follows] = NEW
    moved = run_script(stand_in_docker(tmp_path, answers))
    assert moved.returncode == 1
    assert [line for line in moved.stdout.splitlines() if line.startswith("MOVED")] == [
        f"MOVED    {postgres.name}:{postgres.tag} {postgres.digest}, {postgres.follows} is {NEW}"
        f" ({', '.join(found[postgres])})"
    ]

    stand_in_curl(tmp_path, "98.76.54")
    del answers[postgres.follows]
    unread = run_script(stand_in_docker(tmp_path, answers))
    assert unread.returncode == 2
    assert f"NOT READ {postgres.name}:{postgres.tag}" in unread.stdout
    assert f"no such tag: {postgres.follows}" in unread.stdout
    assert "stable is 98.76.54" in unread.stdout


def test_without_docker_every_pin_is_not_read_and_the_total_still_prints(
    pins: ModuleType, tmp_path: Path
) -> None:
    for program in ("git", "python3"):
        path = shutil.which(program)
        assert path is not None
        (tmp_path / program).symlink_to(path)
    found = pins.read_pins(pins.pin_files())
    stand_in_curl(tmp_path, pins.packaged_version(ROOT / pins.CLI_IMAGE))
    done = run_script({"PATH": str(tmp_path)})
    lines = done.stdout.splitlines()
    assert done.returncode == 2
    assert len([line for line in lines if line.startswith("NOT READ")]) == len(found) == 5
    assert "docker did not start" in lines[0]
    assert lines[-2] == "5 pins: 0 moved, 5 not read"


@pytest.mark.parametrize(
    "entries",
    [
        [],
        [("arm64", "2.3.4")],
        [("x64", "2.3.4"), ("x64", "2.3.4")],
        [("x64", "2.3.4"), ("arm64", "2.3.4"), ("arm64", "2.3.4")],
        [("x64", "2.3.4"), ("arm64", "2.3.5")],
    ],
)
def test_both_platforms_must_pin_the_same_version_once(
    pins: ModuleType, tmp_path: Path, entries: list[tuple[str, str]]
) -> None:
    path = tmp_path / "Dockerfile"
    path.write_text(
        "".join(
            f"ADD https://registry.npmjs.org/@anthropic-ai/claude-code-linux-{arch}/"
            f"-/claude-code-linux-{arch}-{version}.tgz /cli.tgz\n"
            for arch, version in entries
        )
    )
    with pytest.raises(LookupError, match="x64 and arm64"):
        pins.packaged_version(path)


def test_npm_lookup_uses_a_time_and_size_limit(
    pins: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = b'{"stable":"1.2.3","latest":"3.2.1"}'.ljust(16384)

    def run(args: list[str], *, timeout: int, **kwargs: Any) -> SimpleNamespace:
        assert args == [
            "curl",
            "--disable",
            "--silent",
            "--fail",
            "--max-time",
            "120",
            "--max-filesize",
            "16384",
            "https://registry.npmjs.org/-/package/@anthropic-ai/claude-code/dist-tags",
        ]
        assert timeout == 120
        return SimpleNamespace(stdout=body, returncode=0)

    monkeypatch.setattr(pins.subprocess, "run", run)
    assert pins.stable_version() == "1.2.3"
    body += b" "
    with pytest.raises(LookupError, match="could not read"):
        pins.stable_version()


@pytest.mark.parametrize(
    "answer",
    [
        SimpleNamespace(stdout=b'{"stable":"1.2.3"}', returncode=22),
        SimpleNamespace(stdout=b"private-body", returncode=0),
        SimpleNamespace(stdout=b'{"latest":"1.2.3"}', returncode=0),
        SimpleNamespace(stdout=b'{"stable":"private-body"}', returncode=0),
        SimpleNamespace(stdout=b'{"stable":"1.2.3-rc..1"}', returncode=0),
        SimpleNamespace(stdout=b'{"stable":"1.2.3+os+1"}', returncode=0),
        subprocess.TimeoutExpired(["curl"], 120),
        FileNotFoundError("curl"),
    ],
)
def test_an_unreadable_npm_tag_fails_without_printing_the_response(
    pins: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: SimpleNamespace | Exception,
) -> None:
    def run(*args: Any, **kwargs: Any) -> SimpleNamespace:
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(pins.subprocess, "run", run)
    assert pins.compare_cli() == 2
    out = capsys.readouterr().out
    assert "NOT READ @anthropic-ai/claude-code" in out
    assert "private-body" not in out


@pytest.mark.parametrize(("digests", "cli"), [({}, 1), ({"postgres": "moved"}, 2)])
def test_unread_status_takes_precedence(
    pins: ModuleType, monkeypatch: pytest.MonkeyPatch, digests: dict[str, str], cli: int
) -> None:
    found = {pins.Pin("postgres", "18", OLD): ["compose.yml:1"]} if digests else {}
    monkeypatch.setattr(pins, "read_pins", lambda files: found)
    compare = pins.compare
    monkeypatch.setattr(pins, "compare", lambda found: compare(found, lambda reference: NEW))
    monkeypatch.setattr(pins, "compare_cli", lambda: cli)
    assert pins.main() == 2


def test_npm_version_can_include_prerelease_and_build_identifiers(
    pins: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    version = "2.3.4-release-candidate.1+linux.2"
    result = SimpleNamespace(stdout=json.dumps({"stable": version}).encode(), returncode=0)
    monkeypatch.setattr(pins.subprocess, "run", lambda *args, **kwargs: result)
    assert pins.stable_version() == version
