"""One submission, followed through takeover to the repository and the export."""

import asyncio
import json
import subprocess
import time
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from claude_code_keyed.verdicts import show
from claude_code_project import paths
from claude_code_workers import IMAGE, docker_cli

from . import export, probe, settings, verdicts
from .record import Key, Record
from .watch import Run, attempt

PUBLIC = ("record.json", "delivery.bundle", "delivery.diff", "pull-request.md")


def run_job(run: Run) -> None:
    record = run.record
    if not run.repository or record["errors"]:
        return
    record["run"]["commit"] = subprocess.run(
        ["git", "rev-parse", "HEAD"],  # noqa: S607
        env=paths(),
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout.strip()
    record["run"]["image"] = docker_cli("image", "inspect", "--format", "{{.Id}}", IMAGE).strip()
    for pause in (10, 30, 0):  # A busy provider can refuse a free question too.
        record["preflight"] = probe.check(run.workers, run.repository, run.refusals)
        if probe.ready(record["preflight"]):
            break
        time.sleep(pause)
    if probe.ready(record["preflight"]):
        record["key"]["holders_before"] = probe.holders(run.workers)
        if record["key"]["holders_before"] == settings.WORKERS:
            asyncio.run(run.submit(settings.JOB_FILE.read_bytes()))


def save(run: Run, work: Path) -> None:
    raw = work / "raw"
    raw.mkdir(mode=0o700)
    with attempt(run.record, "steps file"):
        (raw / "steps.json").write_text(json.dumps([asdict(s) for s in run.steps], default=str))
    with attempt(run.record, "session files"):
        for index, data in enumerate(run.sessions.values()):
            (raw / f"session-{index}.jsonl").write_bytes(data)
    with attempt(run.record, "refusals"):
        (raw / "refusals.json").write_text(json.dumps(run.refusals))
    with attempt(run.record, "worker logs"):
        (raw / "workers.json").write_text(json.dumps(run.workers.log()))


def report(record: Record) -> None:
    show(json.dumps(record, sort_keys=True))
    for line, problems in verdicts.judge(record).items():
        show(f"{line} {' '.join(problems) or 'PASS'}")


def finish(run: Run, work: Path) -> None:
    record = run.record
    checked = work.parent / "checked"
    secrets = [run.workers.env["CLAUDE_API_KEY"]]
    if run.repository:
        secrets.append(run.repository.token)
    with attempt(record, "raw"):
        save(run, work)
    with attempt(record, "scan"):
        record["key"]["hits"] = export.hits(work, secrets)
    with attempt(record, "record"):
        (work / "record.json").write_text(json.dumps(record, indent=2) + "\n")
    names: tuple[str, ...] = PUBLIC
    with attempt(record, "seal"):
        export.seal(work / "raw", settings.CERTIFICATE, work / "raw.cms")
        names = (*PUBLIC, "raw.cms")
    published = False
    if record["errors"]:
        with attempt(record, "update record"):
            (work / "record.json").write_text(json.dumps(record, indent=2) + "\n")
    with attempt(record, "publish"):
        record["key"]["hits"] = export.publish(work, checked, names, secrets)
        published = True
    with attempt(record, "print"):
        report(record)
        if published:
            for line in export.printed(checked):
                show(line)


def test_delivery(delivery: Run) -> None:
    record = delivery.record
    record["key"] = Key(holders_before=-1, holders_after=-1, hits=-1)
    folder = settings.RECORDS / delivery.provider
    work = folder / "work"
    with attempt(record, "folder"):
        if folder.exists():
            folder.rename(folder.with_name(f"{delivery.provider}-{uuid4()}"))
        work.mkdir(mode=0o700, parents=True)
    with attempt(record, "run"):
        run_job(delivery)
    with attempt(record, "read"):
        delivery.finish(work)
    finish(delivery, work)
    lines = verdicts.judge(record)
    assert not any(lines.values()), lines
    assert not record["errors"], record["errors"]
