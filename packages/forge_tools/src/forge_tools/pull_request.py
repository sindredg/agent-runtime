"""open_pull_request: open a pull request on the forge, from one branch into another.

The body ends with the call's marker line (`runtime.tools.trackers.marked`).
One by the token's user whose body ends with this call's marker is this
call's, and its result is the run's: the operation id in the marker comes
from the call's input, head and base included. The head's name is not
compared: once the head branch is deleted, Gitea 28.4.0 answers
`refs/pull/<n>/head` as its ref. The check asks Gitea for the pull request
of the head and base (`GET /repos/{repo}/pulls/{base}/{head}`), which
answers the oldest of the pair, a closed one too. When that is not the
call's, it lists the user's pull requests into the base, open and closed.
Gitea refuses to open a second pull request of the same head and base
while one is open.
"""

import asyncio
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
from runtime.tools.base import CheckAnswer, CheckOutcome, Tool, ToolCall, ToolResult
from runtime.tools.trackers import MAX_ISSUE_NUMBER, Network, marked, marks

# Seconds for the request, counted from before the intent.
PULL_WITHIN = 10.0
MAX_TITLE = 200
# Characters. The route takes at most 64 KiB of input as sent, escapes included.
MAX_BODY = 32 * 1024
# Bytes of Gitea's own fields in a pull request of its list: about 6.4 KB on
# Gitea 28.4.0, rounded up. Gitea writes a title and body as sent, so an
# entry of this tool's is at most the route's 64 KiB of input and these.
ENTRY_FIELDS = 8 * 1024
# Pull requests a page of the check's list asks for, and the most it reads.
# A page of pull requests this tool opened always fits in MAX_ANSWER: 10 of
# 72 KiB are 720 KiB, which leaves room for longer fields.
PULLS = 10
MAX_PULLS = 100
_KEYS = frozenset({"head", "base", "title", "body"})


def _parsed(value: Mapping[str, Any]) -> tuple[str, str, str, str] | str:
    """The head, base, title and body of the input, or why the run sends nothing for it."""
    if set(value) != _KEYS:
        return "input must have `head`, `base`, `title` and `body`, nothing else"
    head, base, title, body = value["head"], value["base"], value["title"], value["body"]
    for name, given in (("head", head), ("base", base)):
        if (problem := branch_problem(given)) is not None:
            return f"`{name}`: {problem}"
    if "/" in base:
        # The check asks for `pulls/{base}/{head}`, where the base is one path part.
        return "`base` of a pull request is one name, without '/'"
    if head == base:
        return "`head` must differ from `base`"
    if not isinstance(title, str) or not 0 < len(title) <= MAX_TITLE:
        return f"`title` must be a string of 1 to {MAX_TITLE} characters"
    if not isinstance(body, str) or len(body) > MAX_BODY:
        return f"`body` must be a string of at most {MAX_BODY} characters"
    return head, base, title, body


def _number(entry: Any) -> int:
    """A pull request's number from Gitea's answer. Raises if it has none."""
    number = entry["number"]
    # bool is an int in Python, and JSON true is no number.
    if not isinstance(number, int) or isinstance(number, bool):
        raise TypeError("a pull request number is a whole number")
    if not 0 < number <= MAX_ISSUE_NUMBER:
        raise ValueError("a pull request number is out of range")
    return number


def _ours(entry: Any, operation_id: str, login: str) -> bool:
    """Whether a pull request of Gitea's is this call's. Raises Unclear for one it cannot read."""
    try:
        body = entry["body"]
    except (LookupError, TypeError) as error:
        raise Unclear("an entry is not a pull request") from error
    if not isinstance(body, str):
        raise Unclear("a pull request's body is not text")
    return marks(body, operation_id) and same_user(entry, "user", login)


def _opened(number: int, title: str) -> ToolResult:
    # The title is the call's own: whoever can edit the pull request would
    # otherwise write into the model's conversation.
    return ToolResult(f"opened pull request {number}: {title}")


def pull_request_tool(
    forge: Forge,
    *,
    transport: Network | None = None,
    pull_within: float = PULL_WITHIN,
    check_within: float = CHECK_WITHIN,
) -> Tool:
    """The tool, for `forge`. `transport` replaces the network in tests."""

    async def send(sent: Any, within: float) -> tuple[int, Any]:
        async with asyncio.timeout(within), forge.client(transport) as http:
            response = await fetch(http, "POST", f"/repos/{forge.repo}/pulls", json=sent)
            return response.status_code, response.json() if response.status_code == 201 else None

    def run(call: ToolCall) -> ToolResult:
        parsed = _parsed(call.input)
        if isinstance(parsed, str):
            return ToolResult(parsed, is_error=True)
        head, base, title, body = parsed
        if not SENDABLE_ID.fullmatch(call.operation_id):
            return ToolResult("the call's id has characters the forge cannot match", True)
        left = time_left(call, pull_within)
        if left <= 0:
            return ToolResult(
                f"not sent: the call started too late to end within {pull_within:g} s", True
            )
        sent = {"head": head, "base": base, "title": title, "body": marked(body, call.operation_id)}
        try:
            status, answer = asyncio.run(send(sent, left))
        except TimeoutError:
            return look_up(call, f"the forge did not answer within {pull_within:g} s")
        except (httpx2.HTTPError, OSError) as error:
            return look_up(call, f"the forge could not be reached: {type(error).__name__}")
        except ValueError, LookupError, TypeError, RecursionError:
            return look_up(call, "the forge's answer was not a pull request")
        if status == 201:
            try:
                return _opened(_number(answer), title)
            except ValueError, LookupError, TypeError:
                return look_up(call, "the forge's answer was not a pull request")
        if status == 409:
            return ToolResult(
                f"not opened: a pull request from {head!r} into {base!r} is open already (409)",
                is_error=True,
            )
        if status == 404:
            return ToolResult(
                f"not opened: the forge found no branch {head!r} or {base!r}, or no repository"
                " (404)",
                is_error=True,
            )
        if 400 <= status < 500:
            return ToolResult(f"not opened: the forge answered {status}", is_error=True)
        return look_up(call, f"the forge answered {status}")

    def look_up(call: ToolCall, failure: str) -> ToolResult:
        """After an answer that does not say whether the pull request exists: ask first."""
        found = check(call)
        if isinstance(found, ToolResult):
            return found
        return ToolResult(f"{failure}. The pull request may exist all the same.", is_error=True)

    def check(call: ToolCall) -> CheckAnswer:
        """Ask the forge for this call's pull request.

        None of the head and base: not done. The oldest of them, or one of
        the token's user's into the base, whose body ends with this call's
        marker: done, with the run's result. Not among all the user's into
        the base: not done; the forge refuses a second open one anyway. More
        than MAX_PULLS without it, or anything else: unknown.
        """
        parsed = _parsed(call.input)
        if isinstance(parsed, str) or not SENDABLE_ID.fullmatch(call.operation_id):
            # The run sends nothing for such a call.
            return CheckOutcome.NOT_DONE
        head, base, title, _ = parsed

        async def find(http: httpx2.AsyncClient) -> CheckAnswer:
            login = await user(http)
            oldest = await fetch(http, "GET", f"/repos/{forge.repo}/pulls/{base}/{head}")
            if oldest.status_code == 404:
                # Gitea holds no pull request of the head and base, in any state.
                return CheckOutcome.NOT_DONE
            if oldest.status_code != 200:
                return CheckOutcome.UNKNOWN
            entry = oldest.json()
            if _ours(entry, call.operation_id, login):
                return _opened(_number(entry), title)

            def ours(entry: Any) -> ToolResult | None:
                return (
                    _opened(_number(entry), title)
                    if _ours(entry, call.operation_id, login)
                    else None
                )

            # The call's may be a later one of the pair: Gitea has no list by head.
            pulls = await search(
                http,
                f"/repos/{forge.repo}/pulls",
                {"state": "all", "base_branch": base, "poster": login},
                page=PULLS,
                most=MAX_PULLS,
                key=_number,
                match=ours,
            )
            if pulls.found is not None:
                found: ToolResult = pulls.found
                return found
            return CheckOutcome.NOT_DONE if pulls.whole else CheckOutcome.UNKNOWN

        return ask(forge, transport, check_within, find)

    return Tool(
        name="open_pull_request",
        description=(
            "Open a pull request on the forge from branch `head` into branch `base`, after a"
            " push. Returns the pull request's number."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "head": {"type": "string", "description": "The pushed branch"},
                "base": {"type": "string", "description": "The branch to merge into: main"},
                "title": {"type": "string", "description": "One line, at most 200 characters"},
                "body": {"type": "string", "description": "What was built and how it was tested"},
            },
            "required": ["head", "base", "title", "body"],
            "additionalProperties": False,
        },
        run=run,
        # Running it twice opens two pull requests, or fails on the first.
        idempotent=False,
        check=check,
        ends_within=pull_within + MARGIN,
    )
