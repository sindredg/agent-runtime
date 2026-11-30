"""The runtime image holds no installed distribution, package archive or pip outside
/app/.venv (issue 292).

Every service runs from /app/.venv. The base image also ships pip, which
carries packages of its own, and the wheel ensurepip installs it from. The
Dockerfile removes both. The test runs the image that `make up` builds and
lists, outside the environment, every `.dist-info`, `.egg-info`, `.egg` and
`.whl` its filesystem holds, whether `pip` imports, and any `pip` script.

What it does not see: a package or module copied in without metadata. Such
code would import, and the test would pass.
"""

import json
import os
import subprocess
from pathlib import Path
from typing import Any

IMAGE = os.environ.get("RUNTIME_IMAGE", "agent-runtime:dev")
VENV = "/app/.venv"

# Run by the base image's own Python, which sees its site-packages, as root so
# that no directory is left out. Prints one JSON line.
WALK = r"""
import glob, json, os, sys

PACKAGE = (".dist-info", ".egg-info", ".egg", ".whl")

def packages(top, skip):
    found = []
    for root, dirs, files in os.walk(top, onerror=lambda e: found.append(f"unread {e}")):
        dirs[:] = [d for d in dirs if os.path.join(root, d) not in skip]
        found += [os.path.join(root, n) for n in dirs + files if n.endswith(PACKAGE)]
    return sorted(found)

try:
    import pip
    imported = pip.__file__
except ImportError:
    imported = None
print(json.dumps({
    "outside": packages("/", {"/proc", "/sys", "/dev", sys.argv[1]}),
    "inside": packages(sys.argv[1], set()),
    "pip": imported,
    "scripts": sorted(glob.glob("/usr/local/bin/pip*") + glob.glob("/usr/bin/pip*")),
}))
"""


def in_image() -> dict[str, Any]:
    done = subprocess.run(  # noqa: S603 - fixed program, the script is the test's own
        [  # noqa: S607 - the docker CLI from PATH, as in the other suites
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--user",
            "0",
            "--entrypoint",
            "/usr/local/bin/python3",
            IMAGE,
            "-I",
            "-c",
            WALK,
            VENV,
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    found: dict[str, Any] = json.loads(done.stdout)
    return found


def test_the_runtime_image_holds_no_distribution_archive_or_pip_outside_its_environment() -> None:
    found = in_image()
    # The walk reads packages where they are: the runtime's own is in the environment.
    assert any(Path(path).name.startswith("agent_runtime-") for path in found["inside"])
    assert found["outside"] == []
    assert found["pip"] is None
    assert found["scripts"] == []
