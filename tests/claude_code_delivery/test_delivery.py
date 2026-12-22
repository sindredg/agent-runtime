"""One submission, followed through takeover to the repository and the export."""

import asyncio
import json
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path
from uuid import uuid4

from claude_code_keyed.verdicts import show
from claude_code_project import paths
from claude_code_workers import IMAGE, docker_cli
from time_limit import whole, within

from . import export, probe, settings, verdicts
from .record import Key, Record
from .watch import Run, attempt, session_files, steps_file, tried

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
        record["preflight"] = tried(probe.check, run.workers, run.repository, run.refusals)
        if probe.ready(record["preflight"]):
            break
        time.sleep(pause)
    if probe.ready(record["preflight"]):
        record["key"]["holders_before"] = tried(probe.holders, run.workers)
        if time.monotonic() - run.began > settings.SUBMIT_WITHIN_SECONDS:
            record["errors"].append(("setup", "TooSlow"))
        elif record["key"]["holders_before"] == settings.WORKERS:
            # `asyncio.run` waits for threads after the hard end, one that seals a copy for example.
            limit = settings.WAIT_SECONDS[run.provider] + 2 * settings.READ_SECONDS
            whole(limit, asyncio.run, followed(run))


async def followed(run: Run) -> None:
    """The submission and the watch, with one hard end: the time for the evidence is not theirs."""
    async with asyncio.timeout(settings.WAIT_SECONDS[run.provider] + settings.READ_SECONDS):
        await run.submit(settings.JOB_FILE.read_bytes())


def save(run: Run, work: Path) -> bool:
    """Each raw file by itself: one that cannot be written costs no other.

    Says whether all that the partial copy can hold was written: the steps and the sessions.
    """
    before = len(run.record["errors"])
    raw = work / "raw"
    raw.mkdir(mode=0o700)
    with attempt(run.record, "steps file"):
        (raw / "steps.json").write_bytes(steps_file(run.steps))
    for name, data in session_files(run.sessions).items():
        with attempt(run.record, "session file"):
            (raw / name).write_bytes(data)
    whole = len(run.record["errors"]) == before
    with attempt(run.record, "refusals"):
        (raw / "refusals.json").write_text(json.dumps(run.refusals))
    with attempt(run.record, "worker logs file"):
        (raw / "workers.json").write_text(json.dumps(run.logs))
    return whole


def held_hits(run: Run, secrets: Sequence[str]) -> int:
    """Hits in what the partial copy is made from, also when a file of it could not be written."""
    found = 0
    with attempt(run.record, "steps scan"):
        found += export.holds(steps_file(run.steps), secrets)
    for data in run.sessions.values():
        with attempt(run.record, "session scan"):
            found += export.holds(data, secrets)
    return found


def publish(run: Run, work: Path, checked: Path, names: Sequence[str]) -> int:
    """Publish the files, and those that can still leave when the bundle cannot be checked.

    `export.publish` leaves nothing behind when it fails, so it can be tried again.
    """
    record, secrets = run.record, run.secrets()
    try:
        return tried(export.publish, work, checked, names, secrets, record["key"]["hits"])
    except Exception as error:
        if not export.set_aside(work, scanned=record["key"]["hits"] >= 0):
            raise
        record["errors"].append(("bundle", type(error).__name__))
        (work / "record.json").write_text(json.dumps(record, indent=2) + "\n")
        return tried(export.publish, work, checked, names, secrets, record["key"]["hits"])


def report(record: Record, secrets: Sequence[str]) -> None:
    """The verdicts are fixed text. The record follows only without a secret in it."""
    for line, problems in verdicts.judge(record).items():
        show(f"{line} {' '.join(problems) or 'PASS'}")
    text = json.dumps(record, sort_keys=True)
    if export.holds(text.encode(), secrets):
        raise ValueError("The record failed the scan.")
    show(text)


def finish(run: Run, work: Path) -> None:
    record = run.record
    checked, partial = work.parent / "checked", work.parent / "partial"
    secrets = run.secrets()
    whole = False
    with attempt(record, "raw"):
        whole = save(run, work)
    if found := max(held_hits(run, secrets), int(run.leaked)):
        record["key"]["hits"] = found
        with attempt(record, "withhold"):
            export.withhold(partial)
    with attempt(record, "scan"):
        record["key"]["hits"] = max(found, tried(export.hits, work, secrets))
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
        record["key"]["hits"] = publish(run, work, checked, names)
        published = True
    with attempt(record, "partial"):
        # It goes once its files are published whole, and when a hit withholds them.
        # Else it can be the only copy of them that leaves the runner.
        published_whole = whole and (checked / "raw.cms").is_file()
        # A hit that was counted is enough: another scan could fail.
        if published_whole or record["key"]["hits"] > 0 or export.hits(work, secrets):
            export.withhold(partial)
    with attempt(record, "print"):
        report(record, secrets)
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
        (folder / "partial").mkdir(mode=0o700)
        delivery.partial = folder / "partial"
    wait = settings.WAIT_SECONDS[delivery.provider]
    end = delivery.began + settings.SUBMIT_WITHIN_SECONDS + wait + settings.EVIDENCE_SECONDS
    with within(end - time.monotonic()):
        with attempt(record, "run"):
            run_job(delivery)
        with attempt(record, "read"):
            delivery.finish(work)
    with within(settings.EXPORT_SECONDS):
        finish(delivery, work)
    lines = verdicts.judge(record)
    assert not any(lines.values()), lines
    assert not record["errors"], record["errors"]
