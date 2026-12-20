"""The lab demo's stack: the compose stack with Gitea, set up from scratch or reused.

`make lab` builds the images and runs these tests. The setup is idempotent:
a second run finds the users and the repository, sets new passwords and makes
a new token. At the end Gitea stops and the stack goes back to `make up`'s.

What happened is read from Gitea with the admin login, not through the
runtime's tracker code, and from the workers' own logs.
"""

import base64
import os
import secrets
import subprocess
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest

import stack_helpers
from runtime.logs import text_safe
from stack_helpers import FINAL, docker

COMPOSE = ["docker", "compose", "-f", "docker-compose.yml", "-f", "compose/docker-compose.lab.yml"]
GITEA_URL = f"http://127.0.0.1:{os.environ.get('LAB_GITEA_PORT', '3000')}"
API_URL = os.environ.get("RUNTIME_API_URL", "http://127.0.0.1:8000")
DATABASE_URL = os.environ.get(
    "RUNTIME_DATABASE_URL", "postgresql://runtime_app:runtime-app-dev@127.0.0.1:5432/runtime"
)
# The repository owner, who also reads the issues back, and the user the
# worker's token belongs to. The names match compose/docker-compose.lab.yml.
ADMIN, BOT, REPO = "lab-admin", "lab-bot", "shop"
# New on each run unless the operator sets one. Not printed by a passing
# run; the repository is public, so its issues can be read without it. A
# failing `gitea admin user` call can show it in pytest's traceback.
ADMIN_PASSWORD = os.environ.get("LAB_GITEA_PASSWORD") or secrets.token_urlsafe(24)
TOKEN_NAME = "lab-demo"  # noqa: S105 - the token's name, not a secret
WORKERS = 2


def show(text: str) -> None:
    """Print text of the demo, with its workflow-command markers escaped."""
    print(text_safe(text), flush=True)


def say(text: str) -> None:
    show(f"  {text}")


class Lab:
    def __init__(self) -> None:
        self.api = httpx2.Client(base_url=API_URL, timeout=10)
        # The admin reads Gitea's list for the record. The worker never uses this login.
        self.gitea = httpx2.Client(
            base_url=f"{GITEA_URL}/api/v1", auth=(ADMIN, ADMIN_PASSWORD), timeout=10
        )

    # Setup

    def gitea_up(self) -> None:
        docker(*COMPOSE, "up", "--detach", "--wait", "gitea")

    def user(self, name: str, password: str, *, admin: bool) -> None:
        """Make the user if it is missing, and set its password either way."""
        gitea = [*COMPOSE, "exec", "-T", "gitea", "gitea", "admin", "user"]
        found = docker(*gitea, "list", check=True)
        if not any(line.split()[1:2] == [name] for line in found.splitlines()[1:]):
            docker(*gitea, "create", "--username", name, "--password", password,
                   "--email", f"{name}@lab.invalid", "--must-change-password=false",
                   *(["--admin"] if admin else []))  # fmt: skip
        docker(*gitea, "change-password", "--username", name, "--password", password,
               "--must-change-password=false")  # fmt: skip

    def repository(self) -> None:
        """The repository, with a `main` the push starts from, and the bot as a writer.

        A repository a lab volume kept from before may have no `main`: a first
        commit through the files API makes it.
        """
        made = self.gitea.post(
            "/user/repos",
            json={"name": REPO, "private": False, "auto_init": True, "default_branch": "main"},
        )
        if made.status_code not in (201, 409):
            raise RuntimeError(f"creating the repository: {made.status_code} {made.text}")
        main = self.gitea.get(f"/repos/{ADMIN}/{REPO}/branches/main")
        if main.status_code == 404:
            readme = base64.b64encode(f"# {REPO}\n".encode()).decode()
            self.gitea.post(
                f"/repos/{ADMIN}/{REPO}/contents",
                json={"message": "Initial commit", "new_branch": "main",
                      "files": [{"operation": "upload", "path": "README.md", "content": readme}]},
            ).raise_for_status()  # fmt: skip
        elif main.status_code != 200:
            raise RuntimeError(f"reading the main branch: {main.status_code}")
        self.gitea.put(
            f"/repos/{ADMIN}/{REPO}/collaborators/{BOT}", json={"permission": "write"}
        ).raise_for_status()

    def new_token(self, bot_password: str) -> str:
        """A new token for the bot. It can write issues and the repository, and read its user."""
        bot = httpx2.Client(base_url=f"{GITEA_URL}/api/v1", auth=(BOT, bot_password), timeout=10)
        with bot:
            gone = bot.delete(f"/users/{BOT}/tokens/{TOKEN_NAME}")
            if gone.status_code not in (204, 404):
                raise RuntimeError(f"removing the old token: {gone.status_code}")
            made = bot.post(
                f"/users/{BOT}/tokens",
                json={
                    "name": TOKEN_NAME,
                    # Account-wide in Gitea: lab-bot can write shop only as its one
                    # repository, a collaborator there.
                    "scopes": ["write:issue", "write:repository", "read:user"],
                },
            ).raise_for_status()
        token: str = made.json()["sha1"]
        return token

    def set_up(self) -> None:
        self.gitea_up()
        self.user(ADMIN, ADMIN_PASSWORD, admin=True)
        # The bot's password is only used to make its token, so a new one each run.
        bot_password = secrets.token_urlsafe(24)
        self.user(BOT, bot_password, admin=False)
        self.repository()
        # In the process environment, which compose inherits. Never an
        # argument of docker(): pytest prints a failing call's arguments.
        os.environ["LAB_GITEA_TOKEN"] = self.new_token(bot_password)

    def workers_up(self, failpoint: str = "") -> None:
        """The whole stack, with the workers stopping at `failpoint`. Matching containers stay."""
        docker(*COMPOSE, "up", "--detach", "--wait", "--no-build", "--scale", f"worker={WORKERS}",
               env={"FAILPOINT": failpoint})  # fmt: skip
        for container in docker(*COMPOSE, "ps", "--quiet", "worker").split():
            provider = docker("docker", "exec", container, "printenv", "ANTHROPIC_BASE_URL").strip()
            if provider != "http://fake-provider:8000":
                raise RuntimeError(f"a worker is not on the fake provider: {provider!r}")

    # Reading what happened

    def worker_logs(self, since: datetime) -> str:
        containers = docker(*COMPOSE, "ps", "--all", "--quiet", "worker").split()
        return "".join(
            docker("docker", "logs", "--since", since.isoformat(), c, check=False, both=True)
            for c in containers
        )

    def submit(self, job: dict[str, Any]) -> str:
        job_id: str = self.api.post("/jobs", json=job).raise_for_status().json()["id"]
        return job_id

    def job(self, job_id: str) -> dict[str, Any]:
        return stack_helpers.job(self.api, job_id)

    def steps(self, job_id: str) -> list[dict[str, Any]]:
        return stack_helpers.steps(self.api, job_id)

    def finish(self, job_id: str, timeout: float = 90.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while (job := self.job(job_id))["status"] not in FINAL:
            if time.monotonic() > deadline:
                raise AssertionError(f"job {job_id} was not final after {timeout:g} s: {job}")
            time.sleep(0.2)
        return job

    def issues(self) -> list[dict[str, Any]]:
        """Every issue in the repository, by anyone, newest first."""
        found: list[dict[str, Any]] = []
        page = 1
        while True:
            params: dict[str, str | int] = {
                "state": "all",
                "type": "issues",
                "limit": 50,
                "page": page,
            }
            response = self.gitea.get(f"/repos/{ADMIN}/{REPO}/issues", params=params)
            entries = response.raise_for_status().json()
            found += entries
            if len(entries) < 50:
                return found
            page += 1

    def main_head(self) -> str:
        """The id of main's head commit."""
        main = self.gitea.get(f"/repos/{ADMIN}/{REPO}/branches/main").raise_for_status()
        head: str = main.json()["commit"]["id"]
        return head

    def pulls_of(self, branch: str) -> list[dict[str, Any]]:
        """Every pull request in the repository from `branch`, in any state.

        By the head's label: once the branch is deleted, Gitea 28.4.0 answers
        `refs/pull/<n>/head` as its ref and keeps the name in the label.
        """
        found: list[dict[str, Any]] = []
        page = 1
        while True:
            params: dict[str, str | int] = {"state": "all", "limit": 50, "page": page}
            response = self.gitea.get(f"/repos/{ADMIN}/{REPO}/pulls", params=params)
            entries = response.raise_for_status().json()
            found += [each for each in entries if each["head"]["label"] == branch]
            if len(entries) < 50:
                return found
            page += 1

    def last_issue_number(self) -> int:
        return max((issue["number"] for issue in self.issues()), default=0)

    def issues_after(self, number: int) -> list[dict[str, Any]]:
        """The issues opened after issue `number`. Read without the marker the tool writes."""
        return [issue for issue in self.issues() if issue["number"] > number]


@pytest.fixture(scope="session")
def lab(request: pytest.FixtureRequest) -> Iterator[Lab]:
    print(f"\nSetting up Gitea at {GITEA_URL} ({ADMIN}/{REPO}, token for {BOT})", flush=True)
    started = datetime.now(UTC)
    lab = Lab()
    ready = False
    try:
        # Inside the `try`: a setup that fails still stops Gitea.
        lab.set_up()
        ready = True
        yield lab
    finally:
        lab.api.close()
        lab.gitea.close()
        try:
            if request.session.testsfailed:
                # The lab workers are replaced below, and their logs with them.
                # A log that cannot be read still leaves Gitea stopped.
                show(f"\nLab worker logs:\n{lab.worker_logs(started)}")
        finally:
            try:
                # Gitea stops, with its data kept for a restart (docs/guides/lab-demo.md).
                docker(*COMPOSE, "stop", "gitea")
            finally:
                if ready or lab_workers_running():
                    # A failed setup may have inherited an earlier session's workers.
                    docker("docker", "compose", "up", "--detach", "--wait", "--no-build")
        print("\nGitea is stopped. docs/guides/lab-demo.md says how to start it again.", flush=True)


def lab_workers_running() -> bool:
    workers = docker(*COMPOSE, "ps", "--status", "running", "--quiet", "worker").split()
    # A worker can disappear after ps. Another may still need replacing.
    failure: Exception | None = None
    for worker in workers:
        try:
            kind = docker("docker", "exec", worker, "sh", "-c", 'echo "${TRACKER_KIND-}"')
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
            failure = failure or error
            continue
        if kind.strip() == "gitea":
            return True
    if failure is not None:
        raise failure
    return False
