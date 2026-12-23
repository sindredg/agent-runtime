"""The run's Gitea: a repository of its own, and what the job left in it.

Set up and read with the admin's login and with git, never through the runtime.
"""

import base64
import hashlib
import os
import re
import secrets
import shutil
import subprocess
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2

from lab.conftest import ADMIN, ADMIN_PASSWORD, BOT, GITEA_URL, Lab
from runtime.tools.trackers import marks
from time_limit import at_most, whole

from .record import Delivery, File, ForgeRead
from .settings import Task


@dataclass(frozen=True)
class Forge:
    repository: str  # owner/name
    base_sha: str
    token: str = field(repr=False)  # the bot's
    bot: str = BOT

    def settings(self) -> dict[str, str]:
        """The three DELIVERY_FORGE_ variables of compose.delivery.yml."""
        return {
            "DELIVERY_FORGE_URL": "http://gitea:3000",
            "DELIVERY_FORGE_REPO": self.repository,
            "DELIVERY_FORGE_TOKEN": self.token,
        }


@contextmanager
def _lab() -> Iterator[Lab]:
    lab = Lab()
    with lab.api, lab.gitea:
        yield lab


def start() -> None:
    """Gitea up and healthy. The caller has taken the key out of this process first."""
    with _lab() as lab:
        lab.gitea_up()


def _sha(value: str) -> str:
    if not re.fullmatch("[0-9a-f]{40}", value):
        raise ValueError("Expected a full commit id.")
    return value


def set_up(name: str) -> Forge:
    """The admin, a new repository, and a bot of its own that can write to no other one.

    The repository's one commit on `main` holds the file BASE and nothing else,
    so a missing README of the job shows as missing. A repository that exists is
    an error. The token has the scopes write:repository and read:user only.
    """
    repository = f"{ADMIN}/{name}"
    path = f"/repos/{repository}"
    bot, password = f"{BOT}-{secrets.token_hex(4)}", secrets.token_urlsafe(24)
    with _lab() as lab:
        lab.user(ADMIN, ADMIN_PASSWORD, admin=True)
        lab.user(bot, password, admin=False)
        api = lab.gitea
        api.post(
            "/user/repos", json={"name": name, "private": False, "default_branch": "main"}
        ).raise_for_status()
        base = {
            "operation": "upload",
            "path": "BASE",
            "content": base64.b64encode(b"Base\n").decode(),
        }
        api.post(
            f"{path}/contents",
            json={"message": "Initial commit", "new_branch": "main", "files": [base]},
        ).raise_for_status()
        api.put(f"{path}/collaborators/{bot}", json={"permission": "write"}).raise_for_status()
        made = api.post(
            f"/users/{bot}/tokens",
            auth=(bot, password),
            json={"name": name, "scopes": ["write:repository", "read:user"]},
        ).raise_for_status()
        main = api.get(f"{path}/branches/main").raise_for_status()
        return Forge(repository, _sha(main.json()["commit"]["id"]), made.json()["sha1"], bot)


def git(folder: Path, *args: str) -> bytes:
    """Keep user settings, credentials and hooks out of the copy and all reads."""
    result = subprocess.run(  # noqa: S603 - git, without a shell
        ["git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null", *args],  # noqa: S607
        cwd=folder,
        env={
            "PATH": os.environ["PATH"],
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        },
        capture_output=True,
        timeout=at_most(90),
    )
    if result.returncode:
        raise RuntimeError("Could not copy or read the repository.")
    return result.stdout


def _listed(api: httpx2.Client, path: str, **filters: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for page in range(1, 1000):
        limit = at_most(10)
        asked: dict[str, str | int] = {**filters, "limit": 50, "page": page}
        response = whole(limit, api.get, path, params=asked, timeout=limit).raise_for_status()
        entries = response.json()
        rows.extend(entries)
        total = response.headers.get("X-Total-Count")
        if not entries or total == str(len(rows)):
            if total is not None and total != str(len(rows)):
                raise ValueError("Incomplete list from Gitea.")
            return rows
    raise ValueError("Too many pages from Gitea.")


def _delivery(
    work: Path, forge: Forge, task: Task, main: str, branch: str, head: str, sample: bytes
) -> Delivery:
    mirror = work / "mirror.git"
    for name, expected in (("main", main), (branch, head)):
        if git(mirror, "rev-parse", "--verify", f"refs/heads/{name}").strip() != expected.encode():
            raise ValueError("The mirror and Gitea disagree on a branch.")

    files: list[File] = []
    other = 0
    sample_matches = False
    for entry in git(mirror, "ls-tree", "-r", "-z", head).split(b"\0"):
        if not entry:
            continue
        info, _, raw_path = entry.partition(b"\t")
        path = os.fsdecode(raw_path)
        if path not in task.files:
            other += path != "BASE"
            continue
        mode, kind, oid = info.decode().split()
        # A gitlink names a commit in another repository. It has no blob here.
        data = git(mirror, "cat-file", "blob", oid) if kind == "blob" else b""
        files.append(
            File(path=path, mode=mode, size=len(data), sha256=hashlib.sha256(data).hexdigest())
        )
        if path == task.given:
            sample_matches = kind == "blob" and data == sample

    diff = git(
        mirror,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--no-color",
        "--full-index",
        "--binary",
        forge.base_sha,
        head,
        "--",
    )
    (work / "delivery.diff").write_bytes(diff)
    return Delivery(
        files=files,
        other_files=other,
        sample_as_submitted=sample_matches,
        bundle_sha256=hashlib.sha256((work / "delivery.bundle").read_bytes()).hexdigest(),
        diff_sha256=hashlib.sha256(diff).hexdigest(),
    )


def _clear(work: Path) -> None:
    """Remove what a try left under its own names."""
    shutil.rmtree(work / "fresh.git", ignore_errors=True)
    # The lock is of a bundle whose git was killed. It would block every later one.
    for name in ("fresh.bundle", "fresh.bundle.lock"):
        (work / name).unlink(missing_ok=True)


def _copy(repository: str, work: Path) -> None:
    """`mirror.git`, a bare mirror of the repository, and `delivery.bundle` of all it holds.

    They get these names once both are whole, and only then do the files of an earlier
    try go. A try that fails before that leaves the last whole one as it was.
    """
    _clear(work)
    mirror, bundle = work / "fresh.git", work / "fresh.bundle"
    try:
        git(work, "clone", "--mirror", f"{GITEA_URL}/{repository}.git", mirror.name)
        git(mirror, "bundle", "create", str(bundle.resolve()), "--all")
        shutil.rmtree(work / "mirror.git", ignore_errors=True)
        for older in (*work.glob("delivery.*"), work / "pull-request.md"):
            older.unlink(missing_ok=True)
        mirror.rename(work / "mirror.git")
        bundle.rename(work / "delivery.bundle")
    finally:
        _clear(work)


def read(
    forge: Forge, task: Task, operations: Sequence[str], sample: bytes, work: Path
) -> tuple[ForgeRead, Delivery | None]:
    """What the repository holds after the job. No delivery without one new branch.

    Writes a bare mirror and `delivery.bundle` (every branch, clonable) into `work`
    first, so that an unexpected repository leaves its commits too. Then
    `delivery.diff` (base to head) and `pull-request.md` (titles and bodies).
    `operations` are the job's operation ids: a marker counts only as the last
    line and only with one of them.
    """

    def operation(text: str) -> str | None:
        return next((op for op in operations if marks(text, op)), None)

    work.mkdir(parents=True, exist_ok=True)
    _copy(forge.repository, work)

    path = f"/repos/{forge.repository}"
    with _lab() as lab:
        api = lab.gitea
        branches = _listed(api, f"{path}/branches")
        tags = _listed(api, f"{path}/tags")
        pulls = _listed(api, f"{path}/pulls", state="all")
        issues = _listed(api, f"{path}/issues", state="all", type="issues")
        heads = {row["name"]: _sha(row["commit"]["id"]) for row in branches}
        main = heads.pop("main")
        branch, head = heads.popitem() if len(heads) == 1 else ("", None)
        commits = _listed(api, f"{path}/commits", sha=head, stat="false") if head else []

    commit = commits[0] if commits else None
    if head and (not commit or _sha(commit["sha"]) != head):
        raise ValueError("Gitea did not list the branch tip first.")
    pull = pulls[0] if len(pulls) == 1 else None
    if pulls:
        texts = [f"# {each['title']}\n\n{each['body']}\n" for each in pulls]
        (work / "pull-request.md").write_text("\n".join(texts))
    record = ForgeRead(
        repository=forge.repository,
        base_sha=forge.base_sha,
        main_sha=main,
        branches=len(branches),
        tags=len(tags),
        head_sha=head,
        branch_fits=bool(re.fullmatch(r"app/[^/]+-[a-zA-Z0-9]{6}", branch)),
        commits=len(commits),
        parents=[_sha(p["sha"]) for p in commit["parents"]] if commit else [],
        author_is_bot=commit is not None and (commit["author"] or {}).get("login") == forge.bot,
        commit_operation=operation(commit["commit"]["message"]) if commit else None,
        pulls=len(pulls),
        pull_number=pull["number"] if pull else None,
        pull_open=pull is not None and pull["state"] == "open",
        pull_into_main=pull is not None and pull["base"]["ref"] == "main",
        pull_by_bot=pull is not None and pull["user"]["login"] == forge.bot,
        pull_head_sha=_sha(pull["head"]["sha"]) if pull else None,
        pull_operation=operation(pull["body"]) if pull else None,
        issues=len(issues),
    )
    if not head:
        return record, None
    return record, _delivery(work, forge, task, main, branch, head, sample)
