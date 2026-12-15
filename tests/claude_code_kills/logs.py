"""What a failed build or stale run leaves behind: its workers' logs and the fakes' request logs.

Each failure writes to `.claude-code-kills/<session time>/<name>/` in the
repository, with the failure itself in `failure.txt`, and prints the
directory. CI uploads `.claude-code-kills/` when the job fails.
"""

import json
import subprocess
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx2

from claude_code_workers import Workers
from integration.conftest import REPO_ROOT

ROOT = REPO_ROOT / ".claude-code-kills" / datetime.now(UTC).strftime("%Y-%m-%dT%H%M%SZ")


def save(workers: Workers, fake_forge_url: str, name: str) -> Path:
    """Write every test worker's log, an exited one's too, and both fakes' request logs."""
    directory = ROOT / name
    directory.mkdir(parents=True, exist_ok=True)
    listed = workers.compose("ps", "--all", "--format", "{{.Names}}", "worker").split()
    for worker in sorted(listed):
        logged = subprocess.run(  # noqa: S603 - fixed command, a name from compose
            ["docker", "logs", "--timestamps", worker],  # noqa: S607
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
            timeout=60,
        ).stdout
        (directory / f"{worker}.log").write_text(logged, encoding="utf-8")
    fakes = {
        "fake-provider.json": f"{workers.fake_provider_url}/_fake/requests",
        "fake-forge.json": f"{fake_forge_url}/_fake/requests",
    }
    for file, url in fakes.items():
        try:
            text = json.dumps(httpx2.get(url, timeout=30).json(), indent=1)
        except (httpx2.HTTPError, ValueError) as error:
            text = json.dumps({"not read": repr(error)})
        (directory / file).write_text(text, encoding="utf-8")
    return directory


@contextmanager
def kept_on_failure(workers: Workers, fake_forge_url: str, name: str) -> Iterator[None]:
    """On any failure inside, save the logs under `name` and print where; the failure goes on."""
    try:
        yield
    except BaseException as failure:
        # A failure to save is printed: the test's own failure is the one raised.
        try:
            directory = save(workers, fake_forge_url, name)
            # With a failed compose command's stderr (ComposeFailed).
            text = "".join(traceback.format_exception(failure))
            (directory / "failure.txt").write_text(text, encoding="utf-8")
        except Exception as error:
            print(json.dumps({"logs not kept": repr(error)}))
        else:
            print(json.dumps({"logs": str(directory)}))
        raise
