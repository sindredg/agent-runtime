"""Compare image digests and the packaged CLI version with their registry tags.

Images are pinned by digest, with the tag kept for readability. A tag moves
when its image is rebuilt, for example with a fixed package, and the pin
stays behind until it is moved by hand. This prints every pin and exits 1
when a tag has moved past its pin, 2 when a pin or a digest cannot be read.
`.github/workflows/image-pins.yml` runs it every week.

A dated tag, such as debian's `trixie-20261123-slim`, names one build and
never moves. It is compared with the same tag without the date, which moves
to each new build.

Reads the Dockerfiles and compose files git tracks and asks the registry
through `docker buildx imagetools`, which needs no pull and no login for a
public image. curl reads the CLI package tags from npm.
Run from anywhere: `python3 -I scripts/image_pins.py`.
"""

import json
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# name:tag@digest. The name keeps a registry's host and port when it has
# them. The unit test fails on a digest in a pin file that this does not match.
PIN = re.compile(
    r"(?P<name>(?:[a-z0-9][a-z0-9.-]*:\d{1,5}/)?[a-z0-9][a-z0-9._/-]*)"
    r":(?P<tag>\w[\w.-]{0,127})@(?P<digest>sha256:[0-9a-f]{64})",
    re.ASCII,
)
DATE = re.compile(r"-\d{8}(?=-|$)", re.ASCII)
# Asks the registry for a tag's digest; pulls nothing. Docker from PATH, as in CI.
INSPECT = ["docker", "buildx", "imagetools", "inspect", "--format", "{{json .Manifest}}"]
# A lookup with no answer by then, like one where docker does not start,
# leaves its pin not read; the other pins are still asked.
LOOKUP_SECONDS = 120

CLI_IMAGE = Path("images/claude-code/Dockerfile")
PACKAGE = "@anthropic-ai/claude-code"
TAGS_URL = f"https://registry.npmjs.org/-/package/{PACKAGE}/dist-tags"
TAGS_BYTES = 16384
IDENTIFIERS = r"[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*"
VERSION = rf"[0-9]+\.[0-9]+\.[0-9]+(?:-{IDENTIFIERS})?(?:\+{IDENTIFIERS})?"
CLI_ADD = re.compile(
    r"^ADD\s+(?:--\S+\s+)*https://registry\.npmjs\.org/@anthropic-ai/"
    r"claude-code-linux-(x64|arm64)/-/claude-code-linux-\1-(" + VERSION + r")\.tgz\s+\S+$"
)


@dataclass(frozen=True)
class Pin:
    name: str
    tag: str
    digest: str

    @property
    def follows(self) -> str:
        """The reference whose digest the pin should equal."""
        return f"{self.name}:{DATE.sub('', self.tag)}"


def pin_files(root: Path = ROOT) -> list[Path]:
    """Every tracked Dockerfile and compose file."""
    listed = subprocess.run(
        ["git", "ls-files", "-z"],  # noqa: S607 - git from PATH, as in CI
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout.split("\0")
    names = [Path(name) for name in sorted(listed) if name]
    return [
        root / name
        for name in names
        if name.name == "Dockerfile" or re.fullmatch(r".*compose.*\.ya?ml", name.name)
    ]


def read_pins(files: list[Path], root: Path = ROOT) -> dict[Pin, list[str]]:
    """Each pin and the lines that hold it, as `path:line`."""
    found: dict[Pin, list[str]] = {}
    for path in files:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            for match in PIN.finditer(line):
                pin = Pin(match["name"], match["tag"], match["digest"])
                found.setdefault(pin, []).append(f"{path.relative_to(root)}:{number}")
    return found


def current(reference: str) -> str:
    """The digest the registry gives for `reference` now: an index's, for a multi-platform image."""
    try:
        done = subprocess.run(  # noqa: S603 - fixed program, the reference comes from the repository
            [*INSPECT, reference],
            capture_output=True,
            text=True,
            check=False,
            timeout=LOOKUP_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise LookupError(f"no answer in {LOOKUP_SECONDS} s") from None
    except OSError as error:
        raise LookupError(f"docker did not start: {error}") from None
    if done.returncode != 0:
        raise LookupError(done.stderr.strip() or f"exit {done.returncode}")
    try:
        digest = json.loads(done.stdout)["digest"]
    except (ValueError, KeyError, TypeError) as error:
        raise LookupError(f"no digest in the answer: {error}") from None
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise LookupError("no digest in the answer")
    return digest


def compare(pins: dict[Pin, list[str]], lookup: Callable[[str], str] = current) -> int:
    """Print one line per pin and a total. 0: none moved, 1: one moved, 2: one not read."""
    moved = unread = 0
    for pin, places in sorted(pins.items(), key=lambda item: item[1]):
        where = ", ".join(places)
        try:
            now = lookup(pin.follows)
        except LookupError as error:
            unread += 1
            print(f"NOT READ {pin.name}:{pin.tag} as {pin.follows} ({where}): {error}")
            continue
        if now == pin.digest:
            print(f"same     {pin.name}:{pin.tag} {pin.digest} ({where})")
        else:
            moved += 1
            print(f"MOVED    {pin.name}:{pin.tag} {pin.digest}, {pin.follows} is {now} ({where})")
    print(f"{len(pins)} pins: {moved} moved, {unread} not read")
    return 2 if unread or not pins else 1 if moved else 0


def packaged_version(path: Path) -> str:
    lines = path.read_text(encoding="utf-8").splitlines()
    instructions = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
    pins = [
        match.groups()
        for line in instructions.replace("\\\n", " ").splitlines()
        if (match := CLI_ADD.fullmatch(line.strip()))
    ]
    if sorted(arch for arch, _ in pins) != ["arm64", "x64"] or pins[0][1] != pins[1][1]:
        raise LookupError("expected one matching version for x64 and arm64")
    return pins[0][1]


def stable_version() -> str:
    try:
        done = subprocess.run(  # noqa: S603 - fixed program, arguments and registry
            [  # noqa: S607 - curl from PATH, as in CI
                "curl",
                "--disable",
                "--silent",
                "--fail",
                "--max-time",
                str(LOOKUP_SECONDS),
                "--max-filesize",
                str(TAGS_BYTES),
                TAGS_URL,
            ],
            capture_output=True,
            check=False,
            timeout=LOOKUP_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise LookupError("could not read npm dist-tags") from error
    if done.returncode or len(done.stdout) > TAGS_BYTES:
        raise LookupError("could not read npm dist-tags")
    try:
        stable = json.loads(done.stdout)["stable"]
    except (ValueError, KeyError, TypeError, RecursionError) as error:
        raise LookupError("invalid npm dist-tags") from error
    if not isinstance(stable, str) or not re.fullmatch(VERSION, stable):
        raise LookupError("invalid npm stable version")
    return stable


def compare_cli() -> int:
    try:
        pinned = packaged_version(ROOT / CLI_IMAGE)
        stable = stable_version()
    except (LookupError, OSError, UnicodeError) as error:
        print(f"NOT READ {PACKAGE} ({CLI_IMAGE}): {error}")
        return 2
    if stable != pinned:
        print(f"MOVED    {PACKAGE} {pinned}, stable is {stable} ({CLI_IMAGE})")
        return 1
    print(f"same     {PACKAGE} {pinned} ({CLI_IMAGE})")
    return 0


def main() -> int:
    return max(compare(read_pins(pin_files())), compare_cli())


if __name__ == "__main__":
    sys.exit(main())
