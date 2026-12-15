"""The fake forge: the part of Gitea's API that the `push` and `open_pull_request` tools use.

It answers in Gitea's shapes, so the same client runs against both, and
refuses as Gitea 28.4.0 does: 422 for a `new_branch` that exists, 404 for a
base or head it does not hold, 409 for a second open pull request of one
head and base. Without `new_branch`, or with it equal to `branch`, the
commit goes onto the base, as in Gitea. A pull request can be closed and
opened again, beside an open one of its pair too, as Gitea 28.4.0 takes it.
A branch can be deleted, which closes the open pull requests from it; one
whose head branch is gone answers `refs/pull/<n>/head` as its head's ref
and keeps the name in its label, as Gitea 28.4.0 does. A list holds at
most PAGE_ITEMS entries a page, newest first, with its whole count in
`X-Total-Count`.

It records every create request it is sent (`POST .../contents`,
`POST .../pulls`), whatever it answers, with its status, the client's
address, the time, and the operation id of the marker line it carried, or
none when it has no readable one (401, 413, a body it cannot read):
`GET /_fake/requests`. Reads are not recorded. A test counts the
creates per operation id there, apart from the runtime's log. Past
MAX_REQUESTS kept it answers 507 and counts the request as dropped, in the
header `X-Fake-Dropped` of that list.
`POST /_fake/seed` adds a commit or a pull request by another user, and
`POST /_fake/clear` starts over: one repository, REPO, whose `main` holds
one commit with MAIN_FILES.

Every token is the user USER. Everything is kept in memory.
"""

import base64
import binascii
import hashlib
import json
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import FastAPI, Header, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from allowed_hosts import AllowedHosts

# The names the stack and the tests reach it by. Any other Host is refused.
HOSTS = ("fake-forge", "localhost", "127.0.0.1")
REPO = "acme/app"
USER = "forge-bot"
OWNER = "acme-owner"
# The files of the first commit on `main`.
MAIN_FILES = {"README.md": b"# app\n", "LICENSE": b"Apache-2.0\n"}
# The tool's marker line, as `runtime.tools.trackers.MARKER` writes it.
MARKER = "agent-runtime operation-id: "
# Gitea lists at most this many files in a push's answer.
LISTED_FILES = 30
# Entries of one page of a list: a larger `limit` is cut to it, as Gitea
# cuts it to its MAX_RESPONSE_ITEMS. 30 when no `limit` is given.
PAGE_ITEMS = 50
DEFAULT_LIMIT = 30
# Bounds on what a test run can store: bytes of a request, requests kept.
MAX_REQUEST = 64 * 1024 * 1024
MAX_REQUESTS = 10_000


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class FileOperation(_Strict):
    operation: Literal["create", "upload"]
    path: str = Field(min_length=1, max_length=4096)
    content: str = ""


class ChangeFiles(_Strict):
    branch: str | None = None
    new_branch: str | None = None
    message: str = ""
    files: list[FileOperation]


class NewPull(_Strict):
    head: str
    base: str
    title: str = Field(min_length=1, max_length=255)
    body: str = ""


class PullState(_Strict):
    state: Literal["open", "closed"]


class Seed(_Strict):
    """A commit on `branch` (made from main if missing), or a pull request, by `user`."""

    kind: Literal["commit", "pull"]
    user: str = Field(min_length=1, max_length=40)
    branch: str = "main"
    base: str = "main"
    message: str = ""
    body: str = ""


@dataclass
class Commit:
    sha: str
    message: str
    author: str
    parent: str | None
    # The whole tree: path -> bytes.
    files: dict[str, bytes]
    at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


@dataclass
class Forge:
    # branch -> its commits, oldest first.
    branches: dict[str, list[Commit]] = field(default_factory=dict)
    pulls: list[dict[str, Any]] = field(default_factory=list)
    requests: list[dict[str, Any]] = field(default_factory=list)
    # Create requests answered 507 because MAX_REQUESTS were kept.
    dropped: int = 0
    serial: int = 0

    def commit(
        self, message: str, author: str, parent: Commit | None, files: dict[str, bytes]
    ) -> Commit:
        self.serial += 1
        sha = hashlib.sha1(f"{self.serial}:{message}".encode(), usedforsecurity=False).hexdigest()
        return Commit(sha, message, author, parent.sha if parent else None, files)


def _fresh() -> Forge:
    forge = Forge()
    forge.branches["main"] = [forge.commit("Initial commit\n", OWNER, None, dict(MAIN_FILES))]
    return forge


def _json(content: Any, status: int = 200, headers: dict[str, str] | None = None) -> Response:
    # json.dumps escapes everything outside ASCII.
    return Response(
        content=json.dumps(content), status_code=status, media_type="application/json",
        headers=headers,
    )  # fmt: skip


def _error(message: str, status: int) -> Response:
    """Gitea's error shape."""
    return _json({"message": message, "url": "http://fake-forge/api/swagger"}, status)


def marker(text: str) -> str | None:
    """The operation id of the text's last line, when it is a marker line."""
    lines = text.rstrip().splitlines()
    last = lines[-1] if lines else ""
    return last.removeprefix(MARKER) if last.startswith(MARKER) else None


def _identity(login: str, at: str) -> dict[str, Any]:
    return {"name": login, "email": f"{login}@forge.invalid", "date": at}


def _commit_entry(commit: Commit) -> dict[str, Any]:
    """A commit as `GET /repos/{repo}/commits` lists it."""
    return {
        "sha": commit.sha,
        "commit": {
            "message": commit.message,
            "author": _identity(commit.author, commit.at),
            "committer": _identity(commit.author, commit.at),
        },
        "author": {"login": commit.author},
        "committer": {"login": commit.author},
        "parents": [{"sha": commit.parent}] if commit.parent else [],
    }


def _page(entries: list[Any], limit: int, page: int) -> Response:
    """One page of `entries`, as Gitea pages a list: the limit cut to PAGE_ITEMS."""
    size = min(limit if limit > 0 else DEFAULT_LIMIT, PAGE_ITEMS)
    start = (max(page, 1) - 1) * size
    return _json(entries[start : start + size], headers={"X-Total-Count": str(len(entries))})


def create_app() -> FastAPI:
    # No schema, Swagger UI or ReDoc page: the pages load a script from a
    # CDN, and a script at this origin passes the Origin check.
    app = FastAPI(title="fake-forge", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(AllowedHosts, hosts=HOSTS)
    state = {"forge": _fresh()}

    def forge() -> Forge:
        return state["forge"]

    def full() -> Response | None:
        """507 once MAX_REQUESTS are kept: the request is counted as dropped, not kept."""
        if len(forge().requests) < MAX_REQUESTS:
            return None
        forge().dropped += 1
        return _error("the fake forge keeps no more requests", 507)

    def record(
        request: Request, route: str, status: int, operation: str | None, **detail: Any
    ) -> None:
        # The client's address and the time: a test tells which worker sent it, and when.
        client = request.client.host if request.client is not None else None
        forge().requests.append(
            {"route": route, "status": status, "operation_id": operation, "client": client,
             "at": time.time(), **detail}
        )  # fmt: skip

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, error: RequestValidationError) -> Response:
        """422, as Gitea answers a body it cannot bind, without echoing the input back."""
        return _error("the request body is not valid", 422)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    def authorized(authorization: str | None) -> bool:
        return (
            authorization is not None
            and authorization.startswith("token ")
            and len(authorization) > 6
        )

    def ours(owner: str, name: str) -> bool:
        return f"{owner}/{name}" == REPO

    @app.get("/api/v1/user")
    async def get_user(authorization: Annotated[str | None, Header()] = None) -> Response:
        if not authorized(authorization):
            return _error("token is required", 401)
        return _json({"id": 1, "login": USER, "email": f"{USER}@forge.invalid"})

    @app.post("/api/v1/repos/{owner}/{name}/contents")
    async def change_files(
        owner: str, name: str, request: Request,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Response:  # fmt: skip
        if (refused := full()) is not None:
            return refused
        if not authorized(authorization):
            record(request, "contents", 401, None, branch=None, files=0, bytes=None)
            return _error("token is required", 401)
        raw = await request.body()
        if len(raw) > MAX_REQUEST:
            record(request, "contents", 413, None, branch=None, files=0, bytes=len(raw))
            return _error("request too large", 413)
        try:
            change = ChangeFiles.model_validate_json(raw)
        except ValueError:
            record(request, "contents", 422, None, branch=None, files=0, bytes=len(raw))
            return _error("the request body is not valid", 422)
        operation = marker(change.message)
        base = change.branch or "main"
        target = change.new_branch or base

        def done(status: int) -> None:
            record(request, "contents", status, operation, branch=target,
                   files=len(change.files), bytes=len(raw))  # fmt: skip

        if not ours(owner, name):
            done(404)
            return _error("repository does not exist", 404)
        branches = forge().branches
        if base not in branches:
            done(404)
            return _error(f"branch does not exist [name: {base}]", 404)
        if target != base and target in branches:
            done(422)
            return _error(f"branch already exists [name: {target}]", 422)
        parent = branches[base][-1]
        tree = dict(parent.files)
        for each in change.files:
            try:
                content = base64.b64decode(each.content, validate=True)
            except binascii.Error, ValueError:
                done(422)
                return _error("content is not base64", 422)
            if each.operation == "create" and each.path in tree:
                done(422)
                return _error(f"repository file already exists [path: {each.path}]", 422)
            tree[each.path] = content
        # Gitea ends a commit message with a line break.
        message = change.message if change.message.endswith("\n") else f"{change.message}\n"
        commit = forge().commit(message, USER, parent, tree)
        if target == base:
            branches[base].append(commit)
        else:
            branches[target] = [*branches[base], commit]
        done(201)
        listed = [
            {"path": each.path, "name": each.path.rsplit("/", 1)[-1]} for each in change.files
        ]
        return _json(
            {
                "files": listed[:LISTED_FILES] or None,
                "commit": {
                    "sha": commit.sha,
                    "message": commit.message,
                    "author": _identity(USER, commit.at),
                    "committer": _identity(USER, commit.at),
                    "parents": [{"sha": parent.sha}],
                },
            },
            201,
        )

    @app.get("/api/v1/repos/{owner}/{name}/branches/{branch:path}")
    async def get_branch(
        owner: str, name: str, branch: str,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Response:  # fmt: skip
        if not authorized(authorization):
            return _error("token is required", 401)
        commits = forge().branches.get(branch) if ours(owner, name) else None
        if not commits:
            return _error("branch does not exist", 404)
        head = commits[-1]
        return _json({"name": branch, "commit": {"id": head.sha, "message": head.message}})

    @app.get("/api/v1/repos/{owner}/{name}/commits")
    async def list_commits(
        owner: str, name: str,
        sha: Annotated[str, Query()] = "main",
        limit: Annotated[int, Query()] = DEFAULT_LIMIT,
        page: Annotated[int, Query()] = 1,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Response:  # fmt: skip
        if not authorized(authorization):
            return _error("token is required", 401)
        commits = forge().branches.get(sha) if ours(owner, name) else None
        if not commits:
            return _error(f"object does not exist [id: {sha}]", 404)
        return _page([_commit_entry(each) for each in reversed(commits)], limit, page)

    def pull_entry(pull: dict[str, Any]) -> dict[str, Any]:
        there = pull["head"] in forge().branches
        ref = pull["head"] if there else f"refs/pull/{pull['number']}/head"
        return {
            "number": pull["number"], "title": pull["title"], "body": pull["body"],
            "state": pull["state"], "user": {"login": pull["user"]},
            "head": {"ref": ref, "label": pull["head"]}, "base": {"ref": pull["base"]},
        }  # fmt: skip

    def open_pull(user: str, head: str, base: str, title: str, body: str) -> dict[str, Any]:
        pulls = forge().pulls
        pull = {"number": len(pulls) + 1, "title": title, "body": body, "state": "open",
                "user": user, "head": head, "base": base}  # fmt: skip
        pulls.append(pull)
        return pull

    @app.post("/api/v1/repos/{owner}/{name}/pulls")
    async def create_pull(
        owner: str, name: str, request: Request,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Response:  # fmt: skip
        if (refused := full()) is not None:
            return refused
        if not authorized(authorization):
            record(request, "pulls", 401, None, head=None, base=None)
            return _error("token is required", 401)
        raw = await request.body()
        if len(raw) > MAX_REQUEST:
            record(request, "pulls", 413, None, head=None, base=None)
            return _error("request too large", 413)
        try:
            new = NewPull.model_validate_json(raw)
        except ValueError:
            record(request, "pulls", 422, None, head=None, base=None)
            return _error("the request body is not valid", 422)
        operation = marker(new.body)

        def done(status: int) -> None:
            record(request, "pulls", status, operation, head=new.head, base=new.base)

        branches = forge().branches
        if not ours(owner, name):
            done(404)
            return _error("repository does not exist", 404)
        for ref in (new.head, new.base):
            if ref not in branches:
                done(404)
                return _error(f'ref "{ref}" does not exist', 404)
        if new.head == new.base:
            done(422)
            return _error("head and base are the same", 422)
        for pull in forge().pulls:
            if (pull["head"], pull["base"], pull["state"]) == (new.head, new.base, "open"):
                done(409)
                return _error(
                    f"pull request already exists for these targets [id: {pull['number']}]", 409
                )
        pull = open_pull(USER, new.head, new.base, new.title, new.body)
        done(201)
        return _json(pull_entry(pull), 201)

    @app.get("/api/v1/repos/{owner}/{name}/pulls")
    async def list_pulls(
        owner: str, name: str,
        state: Annotated[Literal["open", "closed", "all"], Query()] = "open",
        base_branch: Annotated[str | None, Query()] = None,
        poster: Annotated[str | None, Query()] = None,
        limit: Annotated[int, Query()] = DEFAULT_LIMIT,
        page: Annotated[int, Query()] = 1,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Response:  # fmt: skip
        """The repository's pull requests, newest first, as Gitea lists them without `sort`."""
        if not authorized(authorization):
            return _error("token is required", 401)
        if not ours(owner, name):
            return _error("repository does not exist", 404)
        shown = [
            pull_entry(pull)
            for pull in reversed(forge().pulls)
            if state in ("all", pull["state"])
            and base_branch in (None, pull["base"])
            and (poster is None or poster.lower() == pull["user"].lower())
        ]
        return _page(shown, limit, page)

    @app.patch("/api/v1/repos/{owner}/{name}/pulls/{index}")
    async def edit_pull(
        owner: str, name: str, index: int, change: PullState,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Response:  # fmt: skip
        """Close a pull request, or open it again. 201, as Gitea 28.4.0 answers an edit.

        Gitea 28.4.0 opens one again beside an open one of its pair: so does the fake.
        """
        if not authorized(authorization):
            return _error("token is required", 401)
        pulls = forge().pulls if ours(owner, name) else []
        if not 0 < index <= len(pulls):
            return _error("pull request does not exist", 404)
        pull = pulls[index - 1]
        pull["state"] = change.state
        return _json(pull_entry(pull), 201)

    @app.delete("/api/v1/repos/{owner}/{name}/branches/{branch:path}")
    async def delete_branch(
        owner: str, name: str, branch: str,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Response:  # fmt: skip
        """Delete a branch, as Gitea 28.4.0 does: 204, the open pull requests from it closed."""
        if not authorized(authorization):
            return _error("token is required", 401)
        if not ours(owner, name) or branch not in forge().branches:
            return _error("branch does not exist", 404)
        if branch == "main":
            # The fake's own rule: every test starts from main.
            return _error("the default branch is not deleted", 403)
        del forge().branches[branch]
        for pull in forge().pulls:
            if pull["head"] == branch and pull["state"] == "open":
                pull["state"] = "closed"
        return Response(status_code=204)

    @app.get("/api/v1/repos/{owner}/{name}/pulls/{base}/{head:path}")
    async def pull_by_branches(
        owner: str, name: str, base: Annotated[str, Path()], head: str,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Response:  # fmt: skip
        """The first pull request of the head and base, in any state, as Gitea 28.4.0 answers."""
        if not authorized(authorization):
            return _error("token is required", 401)
        for pull in forge().pulls if ours(owner, name) else []:
            if (pull["head"], pull["base"]) == (head, base):
                return _json(pull_entry(pull))
        return _error("pull request does not exist", 404)

    # The test's side.

    @app.get("/_fake/requests")
    async def requests() -> Response:
        """Every create request kept, whatever it was answered, oldest first."""
        return _json(forge().requests, headers={"X-Fake-Dropped": str(forge().dropped)})

    @app.get("/_fake/branches")
    async def branches() -> Response:
        """Each branch: its head commit and its whole tree, contents as base64."""
        return _json(
            {
                name: {
                    "head": commits[-1].sha,
                    "message": commits[-1].message,
                    "author": commits[-1].author,
                    "commits": len(commits),
                    "files": {
                        path: base64.b64encode(content).decode("ascii")
                        for path, content in sorted(commits[-1].files.items())
                    },
                }
                for name, commits in forge().branches.items()
            }
        )

    @app.get("/_fake/pulls")
    async def pulls() -> Response:
        return _json([pull_entry(pull) for pull in forge().pulls])

    @app.post("/_fake/seed", status_code=201)
    async def seed(new: Seed) -> Response:
        """A commit or a pull request by `user`, as if another client made it."""
        branches = forge().branches
        if new.kind == "pull":
            for ref in (new.branch, new.base):
                if ref not in branches:
                    return _error(f'ref "{ref}" does not exist', 404)
            return _json(
                pull_entry(open_pull(new.user, new.branch, new.base, "seeded", new.body)), 201
            )
        commits = branches.setdefault(new.branch, list(branches["main"]))
        commits.append(forge().commit(new.message, new.user, commits[-1], dict(commits[-1].files)))
        return _json(_commit_entry(commits[-1]), 201)

    @app.post("/_fake/clear", status_code=204)
    async def clear() -> None:
        """Start over: `main` with its first commit, no pull request, no request kept."""
        state["forge"] = _fresh()

    return app


app = create_app()
