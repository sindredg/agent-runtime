"""push: commit the job's workspace as one commit on a new branch of the forge.

The files go through Gitea's files API (`POST /repos/{repo}/contents`) as
one commit, each an `upload`: the branch is the base with the workspace laid
over it. Neither the container nor the worker runs git. The tool never
updates a branch: it sends `new_branch` always, and refuses a branch equal
to its base in any case, onto which Gitea would commit.

The commit message is the call's message, a line with the number of files,
and the call's marker line (`runtime.tools.trackers.marked`). The check
finds the commit by that marker and its author, the token's user, and
answers with the result the run gave.
"""

import asyncio
import base64
import re
from collections.abc import Mapping
from typing import Any

import httpx2

from forge_tools.forge import (
    CHECK_WITHIN,
    MARGIN,
    SENDABLE_ID,
    Forge,
    Unclear,
    ask,
    fetch,
    same_user,
    search,
    time_left,
    user,
)
from forge_tools.names import branch_problem
from forge_tools.snapshot import WALK_WITHIN, File, NotPushed, snapshot
from runtime.tools.base import CheckAnswer, CheckOutcome, Tool, ToolCall, ToolResult
from runtime.tools.trackers import MARKER, Network, marked, marks

# Seconds for the walk and the request together, counted from before the intent.
PUSH_WITHIN = 30.0
MAX_MESSAGE = 4_000
# Hex digits of the commit's id in the result.
SHORT_SHA = 10
# The line before the marker: the number of files the run sent.
FILES_LINE = "agent-runtime files: "
# Commits of the branch the check reads, newest first: one page, or more when
# the forge holds fewer on a page.
COMMITS = 50
_KEYS = frozenset({"branch", "message", "base"})
_SHA = re.compile(r"[0-9a-f]{40}")
# A commit id in a list: SHA-1 or SHA-256.
_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_FILES = re.compile(rf"{re.escape(FILES_LINE)}([0-9]{{1,6}})")


def _parsed(value: Mapping[str, Any]) -> tuple[str, str, str] | str:
    """The branch, base and message of the input, or why the run sends nothing for it."""
    if not set(value) <= _KEYS or not {"branch", "message"} <= set(value):
        return "input must have `branch` and `message`, and may have `base`, nothing else"
    branch, message, base = value["branch"], value["message"], value.get("base", "main")
    for name, given in (("branch", branch), ("base", base)):
        if (problem := branch_problem(given)) is not None:
            return f"`{name}`: {problem}"
    if not isinstance(message, str) or not 0 < len(message) <= MAX_MESSAGE:
        return f"`message` must be a string of 1 to {MAX_MESSAGE} characters"
    # In any case: on a file system that ignores case, `Main` may be the base's ref.
    if branch.casefold() == base.casefold():
        return "`branch` must differ from `base`, in any case: a push makes a new branch"
    return branch, base, message


def _pushed(count: int, branch: str, sha: str) -> ToolResult:
    return ToolResult(f"pushed {count} files to {branch} as {sha[:SHORT_SHA]}")


def _sha(answer: Any) -> str:
    """The new commit's id from Gitea's answer. Raises if it has none."""
    sha = answer["commit"]["sha"]
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        raise ValueError("the answer has no commit id")
    return sha


def _id(entry: Any) -> str:
    """A listed commit's id, the key that tells entries apart. Raises Unclear."""
    try:
        sha = entry["sha"]
    except (LookupError, TypeError) as error:
        raise Unclear("an entry is not a commit") from error
    if not isinstance(sha, str) or not _ID.fullmatch(sha):
        raise Unclear("a commit's id is not 40 or 64 hex characters")
    return sha


def _count(message: str) -> int | None:
    """The number of files in a commit message of the tool's, or None."""
    lines = [line for line in message.rstrip().splitlines() if line.strip()]
    if len(lines) < 2 or not lines[-1].startswith(MARKER):
        return None
    found = _FILES.fullmatch(lines[-2].strip())
    return int(found.group(1)) if found else None


def push_tool(
    forge: Forge,
    *,
    transport: Network | None = None,
    push_within: float = PUSH_WITHIN,
    check_within: float = CHECK_WITHIN,
) -> Tool:
    """The tool, for `forge`. `transport` replaces the network in tests."""

    def body(branch: str, base: str, message: str, files: list[File], operation: str) -> Any:
        return {
            "branch": base,
            "new_branch": branch,
            "message": marked(f"{message}\n\n{FILES_LINE}{len(files)}", operation),
            "files": [
                {
                    "operation": "upload",
                    "path": file.path,
                    "content": base64.b64encode(file.content).decode("ascii"),
                }
                for file in files
            ],
        }

    async def send(sent: Any, within: float) -> tuple[int, Any]:
        # One deadline for the whole request. Past it the request is
        # cancelled and its connection reset: what was not sent yet is dropped.
        async with asyncio.timeout(within), forge.client(transport) as http:
            response = await fetch(http, "POST", f"/repos/{forge.repo}/contents", json=sent)
            return response.status_code, response.json() if response.status_code == 201 else None

    def run(call: ToolCall) -> ToolResult:
        parsed = _parsed(call.input)
        if isinstance(parsed, str):
            return ToolResult(parsed, is_error=True)
        branch, base, message = parsed
        if not SENDABLE_ID.fullmatch(call.operation_id):
            return ToolResult("the call's id has characters the forge cannot match", True)
        left = time_left(call, push_within)
        if left <= 0:
            return ToolResult(
                f"not sent: the call started too late to end within {push_within:g} s", True
            )
        try:
            files = snapshot(call.workspace, min(WALK_WITHIN, left))
        except NotPushed as refused:
            return ToolResult(str(refused), is_error=True)
        sent = body(branch, base, message, files, call.operation_id)
        left = time_left(call, push_within)
        if left <= 0:
            return ToolResult(
                f"not sent: the workspace was read too late to send within {push_within:g} s", True
            )
        try:
            # This runs in a thread of the worker, which has no event loop of its own.
            status, answer = asyncio.run(send(sent, left))
        except TimeoutError:
            # Given up at the deadline. The forge may have made the branch.
            return look_up(call, f"the forge did not answer within {push_within:g} s")
        # The error's type only: its text can hold what the forge answered.
        # OSError: the client lets a TLS error through as it is.
        except (httpx2.HTTPError, OSError) as error:
            return look_up(call, f"the forge could not be reached: {type(error).__name__}")
        except ValueError, LookupError, TypeError, RecursionError:
            return look_up(call, "the forge's answer was not a commit")
        if status == 201:
            try:
                return _pushed(len(files), branch, _sha(answer))
            except ValueError, LookupError, TypeError:
                return look_up(call, "the forge's answer was not a commit")
        if status == 422:
            # Gitea 28.4.0 answers 422 for a branch that exists, and for a path
            # that is a file on one side and a directory on the other.
            return ToolResult(
                f"not pushed: the forge refused the push (422). The branch {branch!r} may"
                " exist already, or a path may be a file in the base and a directory in the"
                " workspace, or the reverse. A new push needs a new branch.",
                is_error=True,
            )
        if status == 404:
            return ToolResult(
                f"not pushed: the forge found no base {base!r} or no repository (404)", True
            )
        if 400 <= status < 500:
            return ToolResult(f"not pushed: the forge answered {status}", is_error=True)
        # Any other answer, a server error above all, can come after the commit.
        return look_up(call, f"the forge answered {status}")

    def look_up(call: ToolCall, failure: str) -> ToolResult:
        """After an answer that does not say whether the branch was made: ask first."""
        found = check(call)
        if isinstance(found, ToolResult):
            return found
        return ToolResult(f"{failure}. The branch may exist all the same.", is_error=True)

    def check(call: ToolCall) -> CheckAnswer:
        """Ask the forge for this call's commit on its branch.

        The branch missing: not done. Found, with a commit by the token's
        user whose message ends with this call's marker among its latest
        COMMITS: done, with the run's result. Found without one, all its
        commits read: not done; the forge refuses the branch again anyway.
        More than COMMITS without one, or anything else: unknown.
        """
        parsed = _parsed(call.input)
        if isinstance(parsed, str) or not SENDABLE_ID.fullmatch(call.operation_id):
            # The run sends nothing for such a call.
            return CheckOutcome.NOT_DONE
        branch = parsed[0]

        async def find(http: httpx2.AsyncClient) -> CheckAnswer:
            login = await user(http)
            head = await fetch(http, "GET", f"/repos/{forge.repo}/branches/{branch}")
            if head.status_code == 404:
                return CheckOutcome.NOT_DONE
            if head.status_code != 200:
                return CheckOutcome.UNKNOWN

            def ours(entry: Any) -> CheckAnswer | None:
                message = entry["commit"]["message"]
                if not isinstance(message, str):
                    # As a pull request's body: an entry it cannot read is no answer.
                    raise Unclear("a commit's message is not text")
                if not marks(message, call.operation_id):
                    return None
                if not same_user(entry, "author", login):
                    # Another user's commit with this marker is not this call's.
                    return None
                count = _count(message)
                if count is None:
                    return CheckOutcome.UNKNOWN
                return _pushed(count, branch, _sha({"commit": entry}))

            commits = await search(
                http,
                f"/repos/{forge.repo}/commits",
                {"sha": branch, "stat": "false", "verification": "false", "files": "false"},
                page=COMMITS,
                most=COMMITS,
                key=_id,
                match=ours,
            )
            if commits.found is not None:
                found: CheckAnswer = commits.found
                return found
            if commits.total == 0:
                # A branch has a commit: an empty list of one is no answer.
                return CheckOutcome.UNKNOWN
            # Not all of them read: the call's commit may be further down.
            return CheckOutcome.NOT_DONE if commits.whole else CheckOutcome.UNKNOWN

        return ask(forge, transport, check_within, find)

    return Tool(
        name="push",
        description=(
            "Commit the workspace as it is now as one commit on a new branch of the forge,"
            " from `base` (default main). Never updates a branch: a new push needs a new"
            " branch name. Returns the number of files and the commit's id."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "branch": {"type": "string", "description": "The new branch, such as app/todo"},
                "message": {"type": "string", "description": "The commit message"},
                "base": {"type": "string", "description": "The branch to start from: main"},
            },
            "required": ["branch", "message"],
            "additionalProperties": False,
        },
        run=run,
        # Running it twice makes a second branch, or fails on the first.
        idempotent=False,
        check=check,
        ends_within=push_within + MARGIN,
    )
