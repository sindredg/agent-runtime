"""The push and open_pull_request tools against the fake forge's app: runs, checks, texts.

A check finds its call by the marker line and the token's user. Only the
tools' own texts reach the container: never the forge's body, a URL or the token.
"""

import asyncio
import gzip
import json
import re
import time
from pathlib import Path
from typing import Any

import httpx2
import pytest

from fake_forge.app import USER
from fake_forge_client import FORGE, TOKEN, URL, FakeForge
from forge_tools import push as push_module
from forge_tools import runtime_tools
from forge_tools.config import ForgeConfig
from forge_tools.forge import CHECK_WITHIN, MARGIN, MAX_ANSWER, fetch
from forge_tools.names import branch_problem
from forge_tools.pull_request import (
    ENTRY_FIELDS,
    MAX_PULLS,
    MAX_TITLE,
    PULL_WITHIN,
    PULLS,
    pull_request_tool,
)
from forge_tools.push import COMMITS, FILES_LINE, PUSH_WITHIN, push_tool
from forge_tools.snapshot import WALK_WITHIN, snapshot
from runtime.config import ConfigError
from runtime.tools.base import CheckAnswer, CheckOutcome, Tool, ToolCall, ToolResult
from runtime.tools.registration import load_tools
from runtime.tools.trackers import marked
from runtime.worker.runtime_tools import MAX_INPUT

OPERATION = "job-1:0123456789abcdef"
OTHER = "job-1:fedcba9876543210"
PUSH = {"branch": "app/one", "message": "Add the app"}
PULL = {"head": "app/one", "base": "main", "title": "Add the app", "body": "Tested."}
ENV = {"FORGE_URL": URL, "FORGE_REPO": "acme/app", "FORGE_TOKEN": TOKEN}
SECRET = "SECRET-BODY-TEXT"  # noqa: S105 - a text a result must not hold


@pytest.fixture
def forge() -> FakeForge:
    return FakeForge()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "app.py").write_text("print('hi')\n")
    return tmp_path


def tools(forge: FakeForge, **within: float) -> tuple[Tool, Tool]:
    push = {key: value for key, value in within.items() if key != "pull_within"}
    pull = {key: value for key, value in within.items() if key != "push_within"}
    return (
        push_tool(FORGE, transport=forge.transport, **push),
        pull_request_tool(FORGE, transport=forge.transport, **pull),
    )


def call(workspace: Path, value: dict[str, Any], operation: str = OPERATION) -> ToolCall:
    return ToolCall(workspace, value, operation, 1)


def check(tool: Tool, made: ToolCall) -> CheckAnswer:
    assert tool.check is not None
    return tool.check(made)


def pushed(forge: FakeForge, branch: str = "app/one", count: int = 1) -> ToolResult:
    head = forge.branches()[branch]["head"]
    return ToolResult(f"pushed {count} files to {branch} as {head[:10]}")


# Settings and registration


def test_the_entry_point_offers_both_tools_with_bounds_the_route_takes() -> None:
    offered = load_tools(ENV, [_Point()])
    assert [tool.name for tool in offered] == ["push", "open_pull_request"]
    assert [tool.ends_within for tool in offered] == [32.0, 12.0]
    assert all(not tool.idempotent and tool.check is not None for tool in offered)


class _Point:
    name = "forge"
    value = "forge_tools:runtime_tools"

    def load(self) -> Any:
        return runtime_tools


CLI = Path(__file__).resolve().parents[2] / "skills" / "runtime-tools" / "runtime-tool.pl"


def test_a_repeat_ends_before_the_cli_gives_up() -> None:
    # A repeat waits out the first call's ends_within, then asks the check;
    # on "not done" the rerun sends within its bound, then asks its own check.
    found = re.search(r"^my \$LIMIT = (\d+);$", CLI.read_text(), re.MULTILINE)
    assert found is not None
    limit = int(found.group(1))
    push, pull = runtime_tools(ENV)
    worst = {}
    for tool, within in ((push, PUSH_WITHIN), (pull, PULL_WITHIN)):
        assert tool.ends_within is not None
        worst[tool.name] = tool.ends_within + CHECK_WITHIN + within + CHECK_WITHIN
    assert all(seconds < limit for seconds in worst.values()), (worst, limit)
    # The numbers docs/claude-code/forge-tools.md states.
    assert (worst, limit) == ({"push": 92.0, "open_pull_request": 52.0}, 110)
    # The walk is inside the push's own bound.
    assert WALK_WITHIN < PUSH_WITHIN
    assert (push.ends_within, pull.ends_within) == (PUSH_WITHIN + MARGIN, PULL_WITHIN + MARGIN)


def test_no_setting_offers_no_tool() -> None:
    assert runtime_tools({}) == []


@pytest.mark.parametrize("missing", ["FORGE_URL", "FORGE_REPO", "FORGE_TOKEN"])
def test_a_setting_without_the_others_refuses_the_start(missing: str) -> None:
    env = {key: value for key, value in ENV.items() if key != missing}
    with pytest.raises(ConfigError, match=f"{missing} must be set"):
        ForgeConfig.from_env(env)


@pytest.mark.parametrize(
    ("name", "value", "text"),
    [
        ("FORGE_URL", "ftp://forge", "must be an http or https URL"),
        ("FORGE_URL", "http://user:pw@forge", "must not hold a user name"),
        ("FORGE_REPO", "acme", "must be owner/name"),
        ("FORGE_REPO", "../x", "must be owner/name"),
        ("FORGE_TOKEN", "a b", "letters and digits only"),
    ],
)
def test_a_setting_that_does_not_fit_refuses_the_start(name: str, value: str, text: str) -> None:
    with pytest.raises(ConfigError, match=text) as raised:
        ForgeConfig.from_env({**ENV, name: value})
    if name == "FORGE_TOKEN":
        assert value not in str(raised.value)


def test_the_token_is_not_in_the_settings_repr() -> None:
    assert TOKEN not in repr(ForgeConfig.from_env(ENV))


def test_the_token_is_not_in_the_forges_repr() -> None:
    assert TOKEN not in repr(FORGE)
    assert TOKEN not in str(FORGE)


@pytest.mark.parametrize(
    "name",
    ["app/one", "a", "release-1.2", "feature/x_y", "a" * 100],
)
def test_a_branch_name_inside_the_rule_is_taken(name: str) -> None:
    assert branch_problem(name) is None


@pytest.mark.parametrize(
    "name",
    ["", "a" * 101, "-x", "/x", "x/", "x.", "x..y", "x//y", ".x", "a/.b", "x.lock", "a.lock/b",
     "HEAD", "a b", "a@{b", "a~1", "a^", "a:b", "a\\b", "é", 7, None],
)  # fmt: skip
def test_a_branch_name_outside_the_rule_is_refused(name: Any) -> None:
    assert branch_problem(name) is not None


# Input


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ({"branch": "app/one"}, "must have `branch` and `message`"),
        ({**PUSH, "force_push": True}, "nothing else"),
        ({**PUSH, "branch": "../x"}, "`branch`:"),
        ({**PUSH, "base": "a b"}, "`base`:"),
        ({**PUSH, "message": ""}, "1 to 4000 characters"),
        ({**PUSH, "message": "m" * 4001}, "1 to 4000 characters"),
        ({**PUSH, "branch": "main"}, "must differ from `base`"),
        ({**PUSH, "branch": "dev", "base": "dev"}, "must differ from `base`"),
    ],
)
def test_push_sends_nothing_for_input_outside_its_schema(
    forge: FakeForge, workspace: Path, value: dict[str, Any], text: str
) -> None:
    push, _ = tools(forge)
    result = push.run(call(workspace, value))
    assert forge.seen == []
    assert result.is_error
    assert text in result.content


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ({k: v for k, v in PULL.items() if k != "body"}, "must have `head`"),
        ({**PULL, "extra": 1}, "nothing else"),
        ({**PULL, "head": "x..y"}, "`head`:"),
        ({**PULL, "base": "release/1"}, "without '/'"),
        ({**PULL, "head": "main"}, "must differ from `base`"),
        ({**PULL, "title": ""}, "1 to 200 characters"),
        ({**PULL, "title": "t" * 201}, "1 to 200 characters"),
        ({**PULL, "body": "b" * (32 * 1024 + 1)}, "at most 32768 characters"),
        ({**PULL, "body": None}, "at most 32768 characters"),
    ],
)
def test_open_pull_request_sends_nothing_for_input_outside_its_schema(
    forge: FakeForge, workspace: Path, value: dict[str, Any], text: str
) -> None:
    _, pull = tools(forge)
    result = pull.run(call(workspace, value))
    assert forge.seen == []
    assert result.is_error
    assert text in result.content


@pytest.mark.parametrize("name", ["push", "open_pull_request"])
def test_an_operation_id_a_marker_cannot_match_sends_nothing(
    forge: FakeForge, workspace: Path, name: str
) -> None:
    push, pull = tools(forge)
    tool, value = (push, PUSH) if name == "push" else (pull, PULL)
    result = tool.run(call(workspace, value, "job 1\nx"))
    assert forge.seen == []
    assert result == ToolResult("the call's id has characters the forge cannot match", True)


# The runs


def test_a_push_makes_one_commit_on_a_new_branch_with_the_marker_last(
    forge: FakeForge, workspace: Path
) -> None:
    push, _ = tools(forge)
    result = push.run(call(workspace, PUSH))
    assert result == pushed(forge)
    branch = forge.branches()["app/one"]
    assert branch["commits"] == 2
    assert branch["author"] == USER
    assert branch["message"].rstrip().endswith(f"{FILES_LINE}1\n\n{marked('', OPERATION)[2:]}")
    (sent,) = forge.requests()
    assert (sent["route"], sent["status"], sent["operation_id"]) == ("contents", 201, OPERATION)


def test_a_push_to_a_branch_that_exists_is_refused_by_the_forge(
    forge: FakeForge, workspace: Path
) -> None:
    push, _ = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    result = push.run(call(workspace, PUSH))
    assert result == ToolResult(
        "not pushed: the forge refused the push (422). The branch 'app/one' may exist already,"
        " or a path may be a file in the base and a directory in the workspace, or the"
        " reverse. A new push needs a new branch.",
        is_error=True,
    )
    assert forge.branches()["app/one"]["commits"] == 2


def test_a_push_from_a_missing_base_names_it(forge: FakeForge, workspace: Path) -> None:
    push, _ = tools(forge)
    result = push.run(call(workspace, {**PUSH, "base": "nope"}))
    assert result == ToolResult(
        "not pushed: the forge found no base 'nope' or no repository (404)", is_error=True
    )


def test_a_pull_request_body_ends_with_the_marker(forge: FakeForge, workspace: Path) -> None:
    push, pull = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    result = pull.run(call(workspace, PULL))
    assert result == ToolResult("opened pull request 1: Add the app")
    (opened,) = forge.pulls()
    assert opened["body"] == marked("Tested.", OPERATION)


def test_a_second_pull_request_for_a_head_and_base_is_refused_by_the_forge(
    forge: FakeForge, workspace: Path
) -> None:
    push, pull = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    pull.run(call(workspace, PULL, OTHER))
    result = pull.run(call(workspace, PULL))
    assert result == ToolResult(
        "not opened: a pull request from 'app/one' into 'main' is open already (409)",
        is_error=True,
    )
    assert len(forge.pulls()) == 1


def test_a_run_started_too_late_sends_nothing(
    forge: FakeForge, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def read(top: Path, within: float) -> Any:
        raise AssertionError("the push read the workspace although it started too late")

    # The push returns before it reads the workspace.
    monkeypatch.setattr(push_module, "snapshot", read)
    push, pull = tools(forge)
    late = time.monotonic() - 60
    for tool, value in ((push, PUSH), (pull, PULL)):
        result = tool.run(ToolCall(workspace, value, OPERATION, 1, started=late))
        assert forge.seen == []
        assert result.is_error
        assert "started too late" in result.content


# The checks


def test_the_push_check_finds_the_call_by_its_marker_and_answers_the_runs_result(
    forge: FakeForge, workspace: Path
) -> None:
    push, _ = tools(forge)
    first = push.run(call(workspace, PUSH))
    (workspace / "later.txt").write_text("the workspace changed since")
    assert check(push, call(workspace, PUSH)) == first


def test_the_push_check_without_the_branch_is_not_done(forge: FakeForge, workspace: Path) -> None:
    push, _ = tools(forge)
    assert check(push, call(workspace, PUSH)) is CheckOutcome.NOT_DONE


def test_the_push_check_on_a_branch_without_the_marker_is_not_done(
    forge: FakeForge, workspace: Path
) -> None:
    push, _ = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    assert check(push, call(workspace, PUSH)) is CheckOutcome.NOT_DONE


def test_another_users_commit_with_the_marker_is_not_the_calls(
    forge: FakeForge, workspace: Path
) -> None:
    push, _ = tools(forge)
    message = marked(f"m\n\n{FILES_LINE}1", OPERATION)
    forge.seed(kind="commit", user="someone", branch="app/one", message=message)
    assert check(push, call(workspace, PUSH)) is CheckOutcome.NOT_DONE


def test_the_push_check_finds_the_commit_under_a_later_one(
    forge: FakeForge, workspace: Path
) -> None:
    push, _ = tools(forge)
    first = push.run(call(workspace, PUSH))
    forge.seed(kind="commit", user="someone", branch="app/one", message="on top")
    assert check(push, call(workspace, PUSH)) == first


@pytest.mark.parametrize(
    ("on_top", "outcome"), [(48, CheckOutcome.NOT_DONE), (49, CheckOutcome.UNKNOWN)]
)
def test_commits_past_the_bound_without_the_marker_are_unknown(
    forge: FakeForge, workspace: Path, on_top: int, outcome: CheckOutcome
) -> None:
    # The branch holds main's first commit, another call's push and `on_top`
    # more: 50 are all read, 51 one more than the COMMITS the check reads.
    assert COMMITS == 50
    push, _ = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    for number in range(on_top):
        forge.seed(kind="commit", user="someone", branch="app/one", message=f"c{number}")
    assert check(push, call(workspace, PUSH)) is outcome


@pytest.mark.parametrize("page_items", [1, 10, 20])
def test_the_push_check_reads_on_when_the_forges_page_is_smaller(
    forge: FakeForge, workspace: Path, monkeypatch: pytest.MonkeyPatch, page_items: int
) -> None:
    # The call's commit under 30 later ones: past the first page of a forge
    # whose page holds fewer than the check asks for, in every case.
    monkeypatch.setattr("fake_forge.app.PAGE_ITEMS", page_items)
    push, _ = tools(forge)
    first = push.run(call(workspace, PUSH))
    for number in range(30):
        forge.seed(kind="commit", user="someone", branch="app/one", message=f"c{number}")
    assert check(push, call(workspace, PUSH)) == first
    # The call's commit is the 31st, newest first: the check stops at its page.
    asked = [r for r in forge.seen if r.url.path.endswith("/commits")]
    assert len(asked) == -(-31 // page_items) > 1
    assert {r.url.params["limit"] for r in asked} == {"50"}


def commits_hook(entry: dict[str, Any]) -> Any:
    """A hook that lists `entry` as the branch's one commit."""

    def hook(request: httpx2.Request) -> httpx2.Response | None:
        if "/commits" in request.url.path:
            return httpx2.Response(200, json=[entry], headers={"X-Total-Count": "1"})
        return None

    return hook


def paged(*pages: tuple[list[dict[str, Any]], str | None]) -> Any:
    """A hook that lists the commits a page at a time: entries and `X-Total-Count`.

    Past the pages given, every page is empty, with the last page's count.
    Each answer waits for the event loop once, as a network answer does, so
    the check's deadline can end a list that never ends.
    """

    def hook(request: httpx2.Request) -> Any:
        if "/commits" not in request.url.path:
            return None
        number = int(request.url.params["page"])
        entries, total = pages[number - 1] if number <= len(pages) else ([], pages[-1][1])
        headers = {} if total is None else {"X-Total-Count": total}

        async def later() -> httpx2.Response:
            await asyncio.sleep(0)
            return httpx2.Response(200, json=entries, headers=headers)

        return later()

    return hook


def other(number: int) -> dict[str, Any]:
    """A commit of another user's, without a marker."""
    return {"sha": f"{number:040x}", "commit": {"message": "m"}, "author": {"login": "someone"}}


@pytest.mark.parametrize(
    ("hook", "pages"),
    [
        (paged(([other(1)], None)), 1),
        (paged(([other(1)], "abc")), 1),
        # Each of these would add up to the count without its guard.
        (paged(([other(1)], "3"), ([other(2)], "2")), 2),
        (paged(([other(1)], "2"), ([other(1), other(2)], "2")), 2),
        (paged(([other(1), other(2)], "1")), 2),
        (paged(([other(1)], "3")), 2),
    ],
    ids=["no-count", "count-not-a-number", "count-changed", "listed-twice", "over-the-count",
         "empty-page-early"],
)  # fmt: skip
def test_a_list_the_push_check_cannot_read_whole_is_unknown(
    forge: FakeForge, workspace: Path, hook: Any, pages: int
) -> None:
    push, _ = tools(forge, check_within=2.0)
    push.run(call(workspace, PUSH, OTHER))
    forge.hook = hook
    assert check(push, call(workspace, PUSH)) is CheckOutcome.UNKNOWN
    # An empty page ends the list: a forge that answers empty pages is not asked on.
    asked = [r for r in forge.seen if r.url.path.endswith("/commits")]
    assert len(asked) == pages, f"asked {len(asked)} pages"


def test_the_calls_commit_on_a_page_without_a_count_is_done(
    forge: FakeForge, workspace: Path
) -> None:
    # A found entry answers before the page's count is read.
    push, _ = tools(forge)
    first = push.run(call(workspace, PUSH))
    head = forge.branches()["app/one"]["head"]
    entry = commit(marked(f"Add the app\n\n{FILES_LINE}1", OPERATION), {"login": USER})
    forge.hook = paged(([{**entry, "sha": head}, other(1)], None))
    assert check(push, call(workspace, PUSH)) == first


def test_a_found_branch_with_no_commits_listed_is_unknown(
    forge: FakeForge, workspace: Path
) -> None:
    # A branch holds a commit: a count of 0 is a forge answer that cannot be right.
    push, _ = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    forge.hook = paged(([], "0"))
    assert check(push, call(workspace, PUSH)) is CheckOutcome.UNKNOWN


@pytest.mark.parametrize(
    ("sha", "outcome"),
    [
        ("a" * 40, CheckOutcome.NOT_DONE),
        ("a" * 64, CheckOutcome.NOT_DONE),
        ("a" * 39, CheckOutcome.UNKNOWN),
        ("a" * 41, CheckOutcome.UNKNOWN),
        ("a" * 63, CheckOutcome.UNKNOWN),
        ("A" * 40, CheckOutcome.UNKNOWN),
        ("g" * 40, CheckOutcome.UNKNOWN),
        (40, CheckOutcome.UNKNOWN),
        (None, CheckOutcome.UNKNOWN),
    ],
)
def test_a_listed_commit_is_told_apart_by_an_id_of_40_or_64_hex_characters(
    forge: FakeForge, workspace: Path, sha: Any, outcome: CheckOutcome
) -> None:
    # The list's one entry is another commit: read whole with a valid id,
    # unclear with any other key.
    push, _ = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    forge.hook = commits_hook({**other(1), "sha": sha})
    assert check(push, call(workspace, PUSH)) is outcome


def test_a_list_read_whole_over_two_pages_is_not_done(forge: FakeForge, workspace: Path) -> None:
    # The hooks above against one that reads well: the same shapes, only consistent.
    push, _ = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    forge.hook = paged(([other(1)], "2"), ([other(2)], "2"))
    assert check(push, call(workspace, PUSH)) is CheckOutcome.NOT_DONE


def commit(message: str, author: Any) -> dict[str, Any]:
    sha = "0123456789abcdef0123456789abcdef01234567"
    return {"sha": sha, "commit": {"message": message}, "author": author}


def test_a_marked_commit_of_the_user_without_the_files_line_is_unknown(
    forge: FakeForge, workspace: Path
) -> None:
    push, _ = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    forge.hook = commits_hook(commit(marked("m", OPERATION), {"login": USER}))
    assert check(push, call(workspace, PUSH)) is CheckOutcome.UNKNOWN


def test_a_marked_commit_whose_author_gitea_cannot_match_is_not_the_calls(
    forge: FakeForge, workspace: Path
) -> None:
    # Gitea lists `author: null` for a commit email it matches to no user.
    push, _ = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    forge.hook = commits_hook(commit(marked(f"m\n\n{FILES_LINE}1", OPERATION), None))
    assert check(push, call(workspace, PUSH)) is CheckOutcome.NOT_DONE


def test_a_marked_commit_of_the_user_named_in_another_case_is_the_calls(
    forge: FakeForge, workspace: Path
) -> None:
    # Gitea's user names ignore case: the check compares them in lower case.
    push, _ = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    entry = commit(marked(f"m\n\n{FILES_LINE}1", OPERATION), {"login": USER.upper()})
    forge.hook = commits_hook(entry)
    assert check(push, call(workspace, PUSH)) == ToolResult(
        f"pushed 1 files to app/one as {entry['sha'][:10]}"
    )


def test_the_pull_request_check_finds_the_call_and_answers_the_runs_result(
    forge: FakeForge, workspace: Path
) -> None:
    push, pull = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    first = pull.run(call(workspace, PULL))
    assert check(pull, call(workspace, PULL)) == first


def test_the_pull_request_check_without_one_is_not_done(forge: FakeForge, workspace: Path) -> None:
    _, pull = tools(forge)
    assert check(pull, call(workspace, PULL)) is CheckOutcome.NOT_DONE


def test_another_users_pull_request_with_the_marker_is_not_the_calls(
    forge: FakeForge, workspace: Path
) -> None:
    push, pull = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    forge.seed(kind="pull", user="someone", branch="app/one", body=marked("b", OPERATION))
    assert check(pull, call(workspace, PULL)) is CheckOutcome.NOT_DONE


def test_the_users_pull_request_without_the_marker_is_not_the_calls(
    forge: FakeForge, workspace: Path
) -> None:
    push, pull = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    pull.run(call(workspace, PULL, OTHER))
    assert check(pull, call(workspace, PULL)) is CheckOutcome.NOT_DONE


@pytest.mark.parametrize("closed_by", [USER, "someone"])
def test_the_pull_request_check_finds_the_call_after_a_closed_one_of_the_pair(
    forge: FakeForge, workspace: Path, closed_by: str
) -> None:
    push, pull = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    forge.seed(kind="pull", user=closed_by, branch="app/one", body=marked("b", OTHER))
    forge.close(1)
    first = pull.run(call(workspace, PULL))
    assert first == ToolResult("opened pull request 2: Add the app")
    # Gitea answers the closed one for the head and base: the check lists on.
    oldest = forge.client.get(
        "/api/v1/repos/acme/app/pulls/main/app/one", headers={"Authorization": f"token {TOKEN}"}
    )
    assert (oldest.json()["number"], oldest.json()["state"]) == (1, "closed")
    assert check(pull, call(workspace, PULL)) == first
    assert check(pull, call(workspace, PULL, "job-2:never")) is CheckOutcome.NOT_DONE


def test_the_pull_request_check_finds_a_closed_one_of_the_call(
    forge: FakeForge, workspace: Path
) -> None:
    # Another user's closed pull request of the pair, the call's closed after
    # it, and another call's open one: the call's is neither the oldest nor open.
    push, pull = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    forge.seed(kind="pull", user="someone", branch="app/one", body="b")
    forge.close(1)
    first = pull.run(call(workspace, PULL))
    assert first == ToolResult("opened pull request 2: Add the app")
    forge.close(2)
    pull.run(call(workspace, PULL, OTHER))
    assert check(pull, call(workspace, PULL)) == first
    assert check(pull, call(workspace, PULL, OTHER)) == ToolResult(
        "opened pull request 3: Add the app"
    )


@pytest.mark.parametrize("page_items", [50, 1])
def test_the_pull_request_check_lists_only_the_users_into_the_base(
    forge: FakeForge, workspace: Path, monkeypatch: pytest.MonkeyPatch, page_items: int
) -> None:
    monkeypatch.setattr("fake_forge.app.PAGE_ITEMS", page_items)
    push, pull = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    pull.run(call(workspace, PULL, OTHER))
    forge.close(1)
    # Three more of the user's into main, and another user's with the call's marker.
    for number in range(3):
        forge.seed(kind="commit", user=USER, branch=f"b{number}", message="m")
        forge.seed(kind="pull", user=USER, branch=f"b{number}", body="b")
    forge.seed(kind="pull", user="someone", branch="app/one", body=marked("b", OPERATION))
    assert check(pull, call(workspace, PULL)) is CheckOutcome.NOT_DONE
    listed = [
        r for r in forge.seen if r.method == "GET" and r.url.path == "/api/v1/repos/acme/app/pulls"
    ]
    assert len(listed) == (1 if page_items == 50 else 4)
    assert {(r.url.params["state"], r.url.params["base_branch"]) for r in listed} == {
        ("all", "main")
    }
    assert {r.url.params["poster"] for r in listed} == {USER}
    assert {r.url.params["limit"] for r in listed} == {str(PULLS)} == {"10"}


@pytest.mark.parametrize("earlier", [False, True])
def test_the_pull_request_check_finds_the_call_after_its_head_branch_is_deleted(
    forge: FakeForge, workspace: Path, earlier: bool
) -> None:
    # Gitea 28.4.0 answers `refs/pull/<n>/head` as the head's ref once the
    # branch is gone: the marker and the user decide, not the ref. With an
    # earlier closed one of the pair, the call's is found in the list.
    push, pull = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    if earlier:
        forge.seed(kind="pull", user="someone", branch="app/one", body="b")
        forge.close(1)
    first = pull.run(call(workspace, PULL))
    forge.delete_branch("app/one")
    assert forge.pulls()[-1]["head"]["ref"].startswith("refs/pull/")
    assert check(pull, call(workspace, PULL)) == first
    assert check(pull, call(workspace, PULL, "job-2:never")) is CheckOutcome.NOT_DONE


def test_the_calls_pull_request_on_a_page_before_the_count_changes_is_done(
    forge: FakeForge, workspace: Path
) -> None:
    # The oldest of the pair is another call's; the list's first page holds
    # the call's, and its second page another count. A found entry answers.
    push, pull = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    pull.run(call(workspace, PULL, OTHER))
    forge.close(1)
    first = pull.run(call(workspace, PULL))
    ours = forge.pulls()[1]

    def hook(request: httpx2.Request) -> httpx2.Response | None:
        if request.method == "GET" and request.url.path.endswith("/pulls"):
            number = int(request.url.params["page"])
            entries, count = ([forge.pulls()[0], ours], "3") if number == 1 else ([], "4")
            return httpx2.Response(200, json=entries, headers={"X-Total-Count": count})
        return None

    forge.hook = hook
    assert check(pull, call(workspace, PULL)) == first


def compact(value: object) -> bytes:
    """`value` as the fewest bytes of JSON: the input the route takes at its bound."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def worst_pull(number: int, body_end: str) -> dict[str, Any]:
    """A pull request this tool can open at its largest in Gitea's list.

    Gitea writes the title and body as sent (UTF-8, measured on 28.4.0), so
    together they are at most the route's MAX_INPUT bytes of input; its own
    fields took about 6.4 KB there, padded here to ENTRY_FIELDS.
    """
    value = {"head": "h" * 100, "base": "b" * 100, "title": "\u00e9" * MAX_TITLE, "body": ""}
    room = MAX_INPUT - len(compact({**value, "body": body_end}))
    body = "\u00e9" * (room // 2) + body_end
    sent = {**value, "body": body}
    assert MAX_INPUT - 2 < len(compact(sent)) <= MAX_INPUT
    entry = {"number": number, "title": value["title"], "body": body, "state": "closed",
             "user": {"login": USER}, "head": {"ref": "h" * 100, "label": "h" * 100},
             "base": {"ref": "b" * 100}}  # fmt: skip
    pad = ENTRY_FIELDS - len(json.dumps({**entry, "title": "", "body": ""}).encode())
    return {**entry, "fields": "x" * pad}


def test_a_page_of_the_largest_pull_requests_the_tool_opens_is_read(
    forge: FakeForge, workspace: Path
) -> None:
    # Two full pages of the largest pull requests this tool can open, the
    # call's last: every page fits in MAX_ANSWER, and the call's is found.
    push, pull = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    pull.run(call(workspace, PULL, OTHER))
    forge.close(1)
    first = pull.run(call(workspace, PULL))
    entries = [worst_pull(100 + n, "\n\nb") for n in range(2 * PULLS - 1)]
    entries.append(worst_pull(2, "\n\n" + marked("", OPERATION).strip()))
    sizes = []

    def hook(request: httpx2.Request) -> httpx2.Response | None:
        if request.method == "GET" and request.url.path.endswith("/pulls"):
            size = int(request.url.params["limit"])
            number = int(request.url.params["page"])
            shown = entries[(number - 1) * size : number * size]
            content = json.dumps(shown, ensure_ascii=False).encode()
            sizes.append(len(content))
            headers = {"X-Total-Count": str(len(entries))}
            return httpx2.Response(200, content=content, headers=headers)
        return None

    forge.hook = hook
    assert check(pull, call(workspace, PULL)) == first
    assert len(sizes) == 2
    assert max(sizes) <= MAX_ANSWER, sizes


@pytest.mark.parametrize(
    ("more", "outcome"), [(MAX_PULLS - 1, CheckOutcome.NOT_DONE), (MAX_PULLS, CheckOutcome.UNKNOWN)]
)
def test_pull_requests_past_the_bound_without_the_calls_are_unknown(
    forge: FakeForge, workspace: Path, more: int, outcome: CheckOutcome
) -> None:
    # Another call's closed pull request of the pair and `more` of the user's
    # into main: MAX_PULLS are all read, MAX_PULLS + 1 one more than the bound.
    assert MAX_PULLS == 100
    push, pull = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    pull.run(call(workspace, PULL, OTHER))
    forge.close(1)
    for number in range(more):
        forge.seed(kind="commit", user=USER, branch=f"b{number}", message="m")
        forge.seed(kind="pull", user=USER, branch=f"b{number}", body="b")
    assert check(pull, call(workspace, PULL)) is outcome


def answer(status: int, content: bytes = b"", *, on: str = "") -> Any:
    """A hook that answers every request whose path holds `on` with `status`."""

    def hook(request: httpx2.Request) -> httpx2.Response | None:
        if on in request.url.path:
            return httpx2.Response(status, content=content)
        return None

    return hook


@pytest.mark.parametrize(
    "hook",
    [
        answer(500, on="/user"),
        answer(500, on="/branches/"),
        answer(500, on="/commits"),
        answer(200, b"{}", on="/commits"),
        commits_hook({"sha": "0123456789abcdef0123456789abcdef01234567", "commit": 3}),
        commits_hook({**other(1), "commit": {"message": None}}),
        commits_hook({**other(1), "commit": {"message": 3}}),
        answer(200, b"not json", on="/commits"),
        answer(200, b"{}", on="/user"),
    ],
    ids=[
        "user-500",
        "branch-500",
        "commits-500",
        "not-a-list",
        "bad-entry",
        "message-null",
        "message-not-text",
        "not-json",
        "no-login",
    ],
)
def test_an_unclear_answer_to_the_push_check_is_unknown(
    forge: FakeForge, workspace: Path, hook: Any
) -> None:
    push, _ = tools(forge)
    push.run(call(workspace, PUSH))
    forge.hook = hook
    assert check(push, call(workspace, PUSH)) is CheckOutcome.UNKNOWN


@pytest.mark.parametrize(
    "hook",
    [
        answer(500, on="/user"),
        answer(500, on="/pulls/"),
        answer(200, b"[]", on="/pulls/"),
        answer(200, b'{"body": 1}', on="/pulls/"),
        answer(200, b"not json", on="/pulls/"),
    ],
    ids=["user-500", "pull-500", "a-list", "body-not-text", "not-json"],
)
def test_an_unclear_answer_to_the_pull_request_check_is_unknown(
    forge: FakeForge, workspace: Path, hook: Any
) -> None:
    push, pull = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    pull.run(call(workspace, PULL))
    forge.hook = hook
    assert check(pull, call(workspace, PULL)) is CheckOutcome.UNKNOWN


@pytest.mark.parametrize(
    ("status", "content", "count"),
    [
        (500, b"", "1"),
        (200, b"{}", "1"),
        (200, b"[]", None),
        (200, b'[{"number": 2}]', "1"),
        (200, b'[{"number": 2, "head": {"ref": "app/one"}, "base": {"ref": "main"}, "body": 1}]',
         "1"),
    ],
    ids=["list-500", "not-a-list", "no-count", "not-a-pull", "body-not-text"],
)  # fmt: skip
def test_an_unclear_list_to_the_pull_request_check_is_unknown(
    forge: FakeForge, workspace: Path, status: int, content: bytes, count: str | None
) -> None:
    # The oldest of the pair is another call's, closed: the check reads the list.
    push, pull = tools(forge)
    push.run(call(workspace, PUSH, OTHER))
    pull.run(call(workspace, PULL, OTHER))
    forge.close(1)
    pull.run(call(workspace, PULL))

    def hook(request: httpx2.Request) -> httpx2.Response | None:
        if request.url.path.endswith("/pulls") and request.method == "GET":
            headers = {} if count is None else {"X-Total-Count": count}
            return httpx2.Response(status, content=content, headers=headers)
        return None

    forge.hook = hook
    assert check(pull, call(workspace, PULL)) is CheckOutcome.UNKNOWN


# The checks of a call the run sends nothing for


def no_request(request: httpx2.Request) -> None:
    raise AssertionError(f"the check asked the forge: {request.url.path}")


@pytest.mark.parametrize(
    ("value", "operation"),
    [
        ({"branch": "app/one"}, OPERATION),
        ({**PUSH, "base": "app/one"}, OPERATION),
        ({**PUSH, "branch": "../x"}, OPERATION),
        (PUSH, "job 1:0123"),
    ],
    ids=["no-message", "branch-is-base", "bad-branch", "id-with-a-space"],
)
def test_the_push_check_of_a_call_the_run_refuses_is_not_done_without_asking(
    forge: FakeForge, workspace: Path, value: dict[str, Any], operation: str
) -> None:
    push, _ = tools(forge)
    forge.hook = no_request
    assert check(push, call(workspace, value, operation)) is CheckOutcome.NOT_DONE
    assert forge.seen == []


@pytest.mark.parametrize(
    ("value", "operation"),
    [
        ({"head": "app/one", "base": "main"}, OPERATION),
        ({**PULL, "base": "app/one"}, OPERATION),
        ({**PULL, "title": ""}, OPERATION),
        (PULL, "job 1:0123"),
    ],
    ids=["no-title", "head-is-base", "empty-title", "id-with-a-space"],
)
def test_the_pull_request_check_of_a_call_the_run_refuses_is_not_done_without_asking(
    forge: FakeForge, workspace: Path, value: dict[str, Any], operation: str
) -> None:
    _, pull = tools(forge)
    forge.hook = no_request
    assert check(pull, call(workspace, value, operation)) is CheckOutcome.NOT_DONE
    assert forge.seen == []


def test_a_check_past_its_deadline_is_unknown(forge: FakeForge, workspace: Path) -> None:
    push, pull = tools(forge, check_within=0.2)
    push.run(call(workspace, PUSH))
    push.run(call(workspace, {**PUSH, "branch": "app/two"}, OTHER))
    pull.run(call(workspace, {**PULL, "head": "app/two"}))

    forge.delay = ("GET", 0.15)
    started = time.monotonic()
    assert check(push, call(workspace, PUSH)) is CheckOutcome.UNKNOWN
    assert check(pull, call(workspace, {**PULL, "head": "app/two"})) is CheckOutcome.UNKNOWN
    assert time.monotonic() - started < 1.5


# An answer that does not say: the run asks the check


def made_then(forge: FakeForge, lost: str) -> Any:
    """A hook that lets the forge make the change, then answers the create as `lost` says."""

    def hook(request: httpx2.Request) -> Any:
        if request.method != "POST":
            return None
        assert forge.store(request) == 201
        match lost:
            case "deadline":

                async def late() -> httpx2.Response:
                    await asyncio.sleep(1.0)
                    raise AssertionError("answered after the deadline")

                return late()
            case "no-answer":
                raise httpx2.ReadError(SECRET)
            case "unreadable":
                return httpx2.Response(201, content=SECRET.encode())
            case "over-long":
                return httpx2.Response(201, content=padded(b'{"number": 1}'))
            case "no-id":
                return httpx2.Response(201, content=b'{"commit": {"sha": 1}, "number": "x"}')
            case _:
                return httpx2.Response(502, content=SECRET.encode())

    return hook


LOST = ["deadline", "no-answer", "unreadable", "over-long", "no-id", "server-error"]


@pytest.mark.parametrize("lost", LOST)
def test_a_push_whose_answer_does_not_say_answers_from_the_check(
    forge: FakeForge, workspace: Path, lost: str
) -> None:
    push, _ = tools(forge, push_within=0.3)
    forge.hook = made_then(forge, lost)
    result = push.run(call(workspace, PUSH))
    # Only the check can know the commit: the run had no answer that names it.
    assert result == pushed(forge)
    asked = [r.url.path for r in forge.seen]
    assert asked[0].endswith("/contents")
    assert asked[-1].endswith("/commits")


@pytest.mark.parametrize("lost", LOST)
def test_a_pull_request_whose_answer_does_not_say_answers_from_the_check(
    forge: FakeForge, workspace: Path, lost: str
) -> None:
    push, pull = tools(forge, pull_within=0.3)
    push.run(call(workspace, PUSH, OTHER))
    forge.seen.clear()
    forge.hook = made_then(forge, lost)
    result = pull.run(call(workspace, PULL))
    assert result == ToolResult("opened pull request 1: Add the app")
    asked = [r.url.path for r in forge.seen]
    assert asked[0].endswith("/pulls")
    assert asked[-1].endswith("/pulls/main/app/one")


def test_a_push_past_its_deadline_asks_the_check(forge: FakeForge, workspace: Path) -> None:
    push, _ = tools(forge, push_within=0.3)
    forge.delay = ("POST", 1.0)
    result = push.run(call(workspace, PUSH))
    assert result == ToolResult(
        "the forge did not answer within 0.3 s. The branch may exist all the same.",
        is_error=True,
    )
    # The check was asked after the deadline: the branch.
    assert [r.url.path for r in forge.seen if r.method == "GET"][-1].endswith("/branches/app/one")


def test_a_pull_request_past_its_deadline_asks_the_check(forge: FakeForge, workspace: Path) -> None:
    _, pull = tools(forge, pull_within=0.3)
    forge.delay = ("POST", 1.0)
    started = time.monotonic()
    result = pull.run(call(workspace, PULL))
    assert result == ToolResult(
        "the forge did not answer within 0.3 s. The pull request may exist all the same.",
        is_error=True,
    )
    assert time.monotonic() - started < 1.0
    # The check was asked after the deadline: the pull request of the head and base.
    assert [r.url.path for r in forge.seen if r.method == "GET"][-1].endswith("/pulls/main/app/one")


def test_a_push_whose_workspace_is_read_too_late_sends_nothing(
    forge: FakeForge, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow(top: Path, within: float) -> Any:
        files = snapshot(top, within)
        time.sleep(0.4)
        return files

    monkeypatch.setattr(push_module, "snapshot", slow)
    push, _ = tools(forge, push_within=0.3)
    result = push.run(ToolCall(workspace, PUSH, OPERATION, 1, started=time.monotonic()))
    assert result == ToolResult(
        "not sent: the workspace was read too late to send within 0.3 s", is_error=True
    )
    assert forge.seen == []


# Only the tools' own texts


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 413, 422, 500, 502, 503])
@pytest.mark.parametrize("tool", ["push", "open_pull_request"])
def test_no_forge_body_url_or_token_reaches_a_result(
    forge: FakeForge, workspace: Path, status: int, tool: str
) -> None:
    push, pull = tools(forge)
    used, value = (push, PUSH) if tool == "push" else (pull, PULL)
    body = f'{{"message": "{SECRET}", "url": "{URL}/api/swagger"}}'.encode()
    forge.hook = answer(status, body)
    result = used.run(call(workspace, value))
    assert result.is_error
    for leaked in (SECRET, URL, "fake-forge", TOKEN, "swagger"):
        assert leaked not in result.content


@pytest.mark.parametrize(
    "error",
    [httpx2.ConnectError(SECRET), httpx2.ReadTimeout(SECRET), OSError(SECRET)],
    ids=["connect", "read-timeout", "os"],
)
def test_a_network_error_reaches_a_result_by_its_type_only(
    forge: FakeForge, workspace: Path, error: Exception
) -> None:
    push, pull = tools(forge)

    def fail(request: httpx2.Request) -> None:
        raise error

    forge.hook = fail
    for used, value in ((push, PUSH), (pull, PULL)):
        result = used.run(call(workspace, value))
        assert result.is_error
        assert SECRET not in result.content
        assert type(error).__name__ in result.content


@pytest.mark.parametrize(
    "content",
    [b'{"commit": {"sha": "SECRET"}}', b'{"number": "SECRET"}', b'{"number": 0}', b"SECRET"],
)
def test_a_created_answer_without_a_valid_id_asks_the_check(
    forge: FakeForge, workspace: Path, content: bytes
) -> None:
    push, pull = tools(forge)
    forge.hook = answer(201, content, on="")
    for used, value in ((push, PUSH), (pull, PULL)):
        result = used.run(call(workspace, value))
        assert result.is_error
        assert "SECRET" not in result.content
        assert "was not a" in result.content


@pytest.mark.parametrize(
    ("count", "total"),
    [
        ("9" * 18, 10**18 - 1),
        ("1" + "0" * 18, None),
        ("12a", None),
        ("", None),
        # Arabic-Indic one and two: digits to `isdigit`, not ASCII.
        ("\u0661\u0662", None),
    ],
)
def test_a_count_is_up_to_18_ascii_digits(count: str, total: int | None) -> None:
    def answer_with(request: httpx2.Request) -> httpx2.Response:
        # Sent as UTF-8 bytes, as a forge would.
        return httpx2.Response(200, json=[], headers={b"X-Total-Count": count.encode()})

    async def fetched() -> int | None:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(answer_with)) as http:
            return (await fetch(http, "GET", "http://fake-forge:8000/list")).total

    assert asyncio.run(fetched()) == total


# Answers past the bound


def padded(content: bytes) -> bytes:
    """`content` as JSON still, one byte past the bound with whitespace."""
    return content + b" " * (MAX_ANSWER + 1 - len(content))


def listed_commits(forge: FakeForge) -> bytes:
    listing = forge.client.get(
        "/api/v1/repos/acme/app/commits",
        params={"sha": "app/one", "limit": 50},
        headers={"Authorization": f"token {TOKEN}"},
    )
    return listing.content


def test_a_check_answer_over_the_bound_is_unknown(forge: FakeForge, workspace: Path) -> None:
    push, _ = tools(forge)
    push.run(call(workspace, PUSH))
    forge.hook = answer(200, padded(listed_commits(forge)), on="/commits")
    assert check(push, call(workspace, PUSH)) is CheckOutcome.UNKNOWN


def test_a_check_answer_both_compressed_and_past_the_bound_is_unknown(
    forge: FakeForge, workspace: Path
) -> None:
    # The layered case: either guard alone ends it. Each guard's own tests are the others.
    push, _ = tools(forge)
    push.run(call(workspace, PUSH))
    small = gzip.compress(padded(listed_commits(forge)))
    assert len(small) < MAX_ANSWER // 100

    def compressed(request: httpx2.Request) -> httpx2.Response | None:
        if "/commits" in request.url.path:
            return httpx2.Response(200, content=small, headers={"Content-Encoding": "gzip"})
        return None

    forge.hook = compressed
    assert check(push, call(workspace, PUSH)) is CheckOutcome.UNKNOWN


def test_the_tools_ask_for_answers_uncompressed(forge: FakeForge, workspace: Path) -> None:
    push, _ = tools(forge)
    push.run(call(workspace, PUSH))
    assert {request.headers["Accept-Encoding"] for request in forge.seen} == {"identity"}


def test_a_created_answer_over_the_bound_asks_the_check(forge: FakeForge, workspace: Path) -> None:
    push, pull = tools(forge)
    sha = "0123456789abcdef0123456789abcdef01234567"
    commit = padded(f'{{"commit": {{"sha": "{sha}"}}}}'.encode())
    forge.hook = answer(201, commit, on="/contents")
    result = push.run(call(workspace, PUSH))
    assert result.is_error
    assert "was not a commit" in result.content
    forge.hook = answer(201, padded(b'{"number": 7}'), on="/pulls")
    result = pull.run(call(workspace, PULL))
    assert result.is_error
    assert "was not a pull request" in result.content


class Unread(httpx2.AsyncByteStream):
    """A body that records whether anything read it."""

    def __init__(self) -> None:
        self.read = False

    async def __aiter__(self) -> Any:
        self.read = True
        yield gzip.compress(b"[]")


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "br", "GZIP"])
def test_an_answer_sent_compressed_is_refused_before_its_body_is_read(
    forge: FakeForge, workspace: Path, encoding: str
) -> None:
    push, _ = tools(forge)
    push.run(call(workspace, PUSH))
    body = Unread()

    def compressed(request: httpx2.Request) -> httpx2.Response | None:
        if "/commits" in request.url.path:
            return httpx2.Response(200, headers={"Content-Encoding": encoding}, stream=body)
        return None

    forge.hook = compressed
    assert check(push, call(workspace, PUSH)) is CheckOutcome.UNKNOWN
    assert not body.read


def test_a_created_answer_sent_compressed_asks_the_check(forge: FakeForge, workspace: Path) -> None:
    push, _ = tools(forge)
    sha = "0123456789abcdef0123456789abcdef01234567"
    small = gzip.compress(f'{{"commit": {{"sha": "{sha}"}}}}'.encode())

    def compressed(request: httpx2.Request) -> httpx2.Response | None:
        if "/contents" in request.url.path:
            return httpx2.Response(201, content=small, headers={"Content-Encoding": "gzip"})
        return None

    forge.hook = compressed
    result = push.run(call(workspace, PUSH))
    assert result.is_error
    assert "was not a commit" in result.content
