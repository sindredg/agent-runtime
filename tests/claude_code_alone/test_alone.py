"""Each twin from its set-up to the files that leave the run."""

import asyncio
import json
import os
from pathlib import Path

import pytest

import claude_code_project as project
from claude_code_delivery import export, settings
from claude_code_keyed.verdicts import show
from runtime.sandbox.docker import Docker

from .twin import RECORDS, Series, Twin, problems, twins

PUBLIC = ("record.json", "delivery.bundle", "delivery.diff", "pull-request.md", "raw.cms")


async def run(twin: Twin) -> None:
    docker = Docker(project.SOCKET)
    try:
        await twin.run(docker)
    finally:
        await docker.aclose()


def finish(twin: Twin, work: Path) -> None:
    """The scan, then what passed it. With a hit only the record and the hashes leave."""
    record, secrets = twin.record, [twin.series.key]
    if hasattr(twin, "repository"):  # Not if its set-up failed.
        secrets.append(twin.repository.token)
    with twin.attempt("seal"):
        export.seal(work / "raw", settings.CERTIFICATE, work / "raw.cms")
    with twin.attempt("scan"):
        record["hits"] = export.hits(work, secrets)
    (work / "record.json").write_text(json.dumps(record, indent=2) + "\n")
    checked = work.parent / "checked"
    export.publish(work, checked, PUBLIC, secrets, record["hits"])
    show(json.dumps(json.loads((checked / "record.json").read_text())))


@pytest.mark.parametrize(
    ("number", "task"),
    list(enumerate(twins(os.environ), 1)),
    ids=lambda given: getattr(given, "name", given),
)
def test_twin(series: Series, number: int, task: settings.Task) -> None:
    work = RECORDS / series.provider / f"{number}-{task.name}" / "work"
    (work / "raw").mkdir(mode=0o700, parents=True)
    series.rest()
    twin = Twin(series, task)
    with twin.attempt("set-up or clean-up"), twin.up():
        with twin.attempt("run"):
            asyncio.run(run(twin))
        with twin.attempt("read"):
            twin.read(work)
    series.add(twin.record["cost"])
    finish(twin, work)
    assert not (found := problems(twin.record)), found
