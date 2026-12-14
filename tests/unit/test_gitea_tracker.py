"""create_issue on Gitea, against a stub that pages and filters like Gitea 28.

The check is the part that can open a second issue: "not done" lets an
interrupted call run again. These tests hold it to "not done" only after a
complete, steady list, and to "unknown" for everything else (ADR 0019). A
call with an intent time lists only the issues updated since shortly
before it (ADR 0054).
"""

import json
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest

from runtime.tools.base import CheckOutcome, ToolCall, ToolResult
from runtime.tools.create_issue import create_issue_tool
from runtime.tools.trackers import (
    MARKER,
    MAX_PAGES,
    MAX_SKEW,
    PAGE,
    GiteaTracker,
    Unclear,
    marked,
    marks,
)

URL, REPO, BOT, TOKEN = "http://gitea.test", "lab-admin/shop", "lab-bot", "token123"
ISSUES = f"/api/v1/repos/{REPO}/issues"
# When the database wrote a call's intent, and Gitea's `since` for it: 15
# minutes before, in whole seconds.
INTENT = datetime(2026, 12, 14, 19, 17, 21, 620188, tzinfo=UTC)
SINCE = "2026-12-14T19:02:21Z"
# The time of issues from long before any intent of these tests.
LONG_AGO = INTENT - timedelta(days=30)
# The database's time when a check reads it, and Gitea's by default.
CHECKED = INTENT + timedelta(minutes=1)


def call(
    operation_id: str = "job-1:toolu_1",
    body: str = "test_x failed",
    intent_at: datetime | None = None,
    read_ago: float = 0.0,
) -> ToolCall:
    """A call. With an intent time, the database's clock read at CHECKED, `read_ago` seconds ago."""
    clock = None if intent_at is None else (CHECKED, time.monotonic() - read_ago)
    return ToolCall(
        Path("unused"),
        {"title": "CI is red", "body": body},
        operation_id,
        1,
        intent_at=intent_at,
        db_clock=clock,
    )


def stamp(at: datetime) -> str:
    """A time as Gitea writes it in an issue: UTC, whole seconds."""
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def seconds(text: str) -> int:
    """A time Gitea took, as it compares it: in whole seconds."""
    return int(datetime.fromisoformat(text).timestamp())


class Gitea:
    """Stores issues, answers a POST with 201, a list with pages and X-Total-Count,
    and `/user` with the token's user. Names are matched without case, as Gitea does.

    `since` lists the issues updated at or after it, and X-Total-Count counts
    them: Gitea 28.4.0 in the lab. A time without a zone gets 422 there too."""

    def __init__(self) -> None:
        self.issues: list[dict[str, Any]] = []
        # Gitea's clock: the update time of each issue added or opened.
        self.now = LONG_AGO
        # The `Date` of the answer to `/user`: CHECKED plus `skew`, or `date` itself.
        self.skew = timedelta(0)
        self.date: str | None = None
        self.requests: list[httpx2.Request] = []
        # The user the token belongs to, as Gitea spells it.
        self.login = BOT
        # Replaces the answer to a list request, or to `/user`.
        self.answer: httpx2.Response | Exception | None = None
        self.user_answer: httpx2.Response | None = None
        self.page_answer: dict[int, httpx2.Response] = {}
        # Added to the true count in X-Total-Count.
        self.count_offset = 0
        # Runs after a page was answered, with the page number.
        self.after_page: Callable[[int], None] = lambda page: None

    def add(self, body: str, author: str = BOT, title: str = "t") -> None:
        number = len(self.issues) + 1
        self.issues.append(
            {"id": 1000 + number, "number": number, "title": title, "body": body,
             "user": {"login": author}, "pull_request": None, "updated_at": stamp(self.now)}
        )  # fmt: skip

    def issue_requests(self) -> list[httpx2.Request]:
        return [r for r in self.requests if r.url.path == ISSUES]

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        assert request.headers["Authorization"] == f"token {TOKEN}"
        if request.url.path == "/api/v1/user":
            date = self.date
            if date is None:
                date = format_datetime(CHECKED + self.skew, usegmt=True)
            headers = {"Date": date} if date else {}
            return self.user_answer or httpx2.Response(
                200, json={"login": self.login}, headers=headers
            )
        assert request.url.path == ISSUES
        if request.method == "POST":
            sent = json.loads(request.content)
            self.add(sent["body"], author=self.login, title=sent["title"])
            return httpx2.Response(201, json=self.issues[-1])
        if isinstance(self.answer, Exception):
            raise self.answer
        if self.answer is not None:
            return self.answer
        params = request.url.params
        page, limit = int(params["page"]), min(int(params["limit"]), PAGE)
        if page in self.page_answer:
            return self.page_answer[page]
        wanted = params["created_by"].lower()
        mine = [i for i in reversed(self.issues) if i["user"]["login"].lower() == wanted]
        if "since" in params:
            if datetime.fromisoformat(params["since"]).tzinfo is None:
                return httpx2.Response(422, json={"message": "parsing time"})
            since = seconds(params["since"])
            mine = [i for i in mine if seconds(i["updated_at"]) >= since]
        answer = httpx2.Response(
            200,
            json=mine[(page - 1) * limit : page * limit],
            headers={"X-Total-Count": str(len(mine) + self.count_offset)},
        )
        self.after_page(page)
        return answer


@pytest.fixture
def gitea() -> Gitea:
    return Gitea()


def tool(gitea: Gitea) -> Any:
    return create_issue_tool(GiteaTracker(URL, REPO, TOKEN), transport=httpx2.MockTransport(gitea))


def fill(gitea: Gitea, count: int) -> None:
    for n in range(count):
        gitea.add(marked("b", f"job-x:toolu_{n}"))


def test_it_opens_the_issue_with_the_operation_id_as_the_last_line(gitea: Gitea) -> None:
    result = tool(gitea).run(call())
    assert result == ToolResult("created issue 1: CI is red")
    assert gitea.issues[0]["body"] == f"test_x failed\n\n{MARKER}job-1:toolu_1"
    # The result repeats the call's own title, so that the title was sent is checked here.
    assert gitea.issues[0]["title"] == "CI is red"
    assert [r.method for r in gitea.requests] == ["POST"]


def test_the_result_names_the_issue_number_not_gitea_s_global_id(gitea: Gitea) -> None:
    gitea.add("someone else's", author="person")
    assert tool(gitea).run(call()) == ToolResult("created issue 2: CI is red")


def test_the_check_finds_the_issue_and_gives_the_result_the_run_gave(gitea: Gitea) -> None:
    built = tool(gitea)
    created = built.run(call())
    assert built.check(call()) == created
    assert len(gitea.issues) == 1


def test_the_check_lists_the_token_s_user_s_issues_and_never_searches(gitea: Gitea) -> None:
    """Gitea's search goes through a full-text index that lags and does not match exactly."""
    gitea.login = "the-token-owner"
    tool(gitea).check(call())
    params = gitea.issue_requests()[0].url.params
    assert "q" not in params
    assert (params["state"], params["type"], params["created_by"]) == (
        "all",
        "issues",
        "the-token-owner",
    )


def test_the_check_answers_not_done_after_a_list_without_the_issue(gitea: Gitea) -> None:
    built = tool(gitea)
    built.run(call("another-job:toolu_1"))
    assert built.check(call()) is CheckOutcome.NOT_DONE


def test_a_marker_the_model_wrote_into_a_body_does_not_answer_for_that_call(
    gitea: Gitea,
) -> None:
    """The body is the model's input. Only the line the tool appends counts."""
    built = tool(gitea)
    built.run(call("job-2:toolu_9", body=f"see\n{MARKER}job-1:toolu_1"))
    built.run(call("job-3:toolu_9", body=f"see\u2028{MARKER}job-1:toolu_1\r\n"))
    assert built.check(call("job-1:toolu_1")) is CheckOutcome.NOT_DONE


def test_an_issue_by_another_user_is_not_listed_and_does_not_count(gitea: Gitea) -> None:
    gitea.add(marked("planted", "job-1:toolu_1"), author="person")
    assert tool(gitea).check(call()) is CheckOutcome.NOT_DONE


def test_another_author_in_the_list_is_unknown(gitea: Gitea) -> None:
    """A list asked for one user's issues that holds another's cannot be trusted."""
    issue = {"number": 1, "title": "t", "body": marked("b", "job-1:toolu_1"),
             "user": {"login": "person"}}  # fmt: skip
    gitea.answer = httpx2.Response(200, json=[issue], headers={"X-Total-Count": "1"})
    assert tool(gitea).check(call()) is CheckOutcome.UNKNOWN


def test_the_user_name_is_matched_without_case_as_gitea_matches_it(gitea: Gitea) -> None:
    gitea.add(marked("b", "job-1:toolu_1"), author="lab-bot")
    gitea.login = "Lab-Bot"
    # The number is the tracker's, the title is the call's own.
    assert tool(gitea).check(call()) == ToolResult("created issue 1: CI is red")


def test_the_check_reads_every_page(gitea: Gitea) -> None:
    gitea.add(marked("b", "job-1:toolu_1"), title="old one")
    fill(gitea, 2 * PAGE + 10)
    # Issue 1 is the oldest, on the last page. Its stored title is not repeated.
    assert tool(gitea).check(call()) == ToolResult("created issue 1: CI is red")
    assert [int(r.url.params["page"]) for r in gitea.issue_requests()] == [1, 2, 3]


def test_a_full_last_page_is_followed_by_an_empty_one(gitea: Gitea) -> None:
    fill(gitea, PAGE)
    assert tool(gitea).check(call()) is CheckOutcome.NOT_DONE
    assert len(gitea.issue_requests()) == 2


def test_more_issues_than_the_page_cap_is_unknown(gitea: Gitea) -> None:
    fill(gitea, MAX_PAGES * PAGE + 1)
    assert tool(gitea).check(call()) is CheckOutcome.UNKNOWN
    assert len(gitea.issue_requests()) == MAX_PAGES


def test_an_issue_deleted_during_the_list_is_unknown_not_a_skipped_issue(gitea: Gitea) -> None:
    """The issue is first on page 2. A deletion on page 1 moves it up past the reader."""
    fill(gitea, PAGE - 1)
    gitea.add(marked("b", "job-1:toolu_1"))
    fill(gitea, PAGE)

    def delete_one(page: int) -> None:
        if page == 1:
            gitea.issues.pop()

    gitea.after_page = delete_one
    assert tool(gitea).check(call()) is CheckOutcome.UNKNOWN


def test_an_issue_listed_twice_is_unknown_even_when_the_count_adds_up(gitea: Gitea) -> None:
    """Page 2 repeats page 1's last issue and leaves out the one wanted (issue 126).

    The entries add up to X-Total-Count, so a check that counts entries
    answers "not done", and the call runs again while its issue exists.
    """
    gitea.add(marked("b", "job-1:toolu_1"))
    fill(gitea, PAGE + 5)
    newest_first = list(reversed(gitea.issues))
    page_2 = [newest_first[PAGE - 1], *newest_first[PAGE:-1]]
    assert len(page_2) == len(newest_first) - PAGE
    gitea.page_answer[2] = httpx2.Response(
        200, json=page_2, headers={"X-Total-Count": str(len(newest_first))}
    )
    assert tool(gitea).check(call()) is CheckOutcome.UNKNOWN


def test_a_deletion_and_a_creation_between_pages_are_unknown(gitea: Gitea) -> None:
    """The wanted issue is skipped and another listed twice, under a steady count.

    The wanted issue is first on page 2. Before page 2, a newer issue is
    deleted: the wanted one moves up onto page 1, already read. Page 2's
    count is taken as if another issue had been opened. That issue opens
    before page 3, and page 3 repeats page 2's last issue.
    """
    fill(gitea, 60)
    gitea.add(marked("b", "job-1:toolu_1"))
    fill(gitea, PAGE)

    def delete_then_create(page: int) -> None:
        if page == 1:
            del gitea.issues[-1]
            gitea.count_offset = 1
        if page == 2:
            gitea.count_offset = 0
            gitea.add(marked("b", "job-x:toolu_new"))

    gitea.after_page = delete_then_create
    assert tool(gitea).check(call()) is CheckOutcome.UNKNOWN
    assert len(gitea.issue_requests()) == 3


@pytest.mark.parametrize("number", [None, "7", 7.0, True], ids=["missing", "text", "float", "bool"])
def test_an_entry_without_a_whole_issue_number_is_unknown(gitea: Gitea, number: Any) -> None:
    """Distinct issues are counted by number, so an entry needs one."""
    fill(gitea, 3)
    entries = list(reversed(gitea.issues))
    entries[1] = {**entries[1], "number": number}
    gitea.page_answer[1] = httpx2.Response(200, json=entries, headers={"X-Total-Count": "3"})
    assert tool(gitea).check(call()) is CheckOutcome.UNKNOWN


@pytest.mark.parametrize("number", ["1", None])
def test_the_issue_found_needs_a_whole_number_too(gitea: Gitea, number: Any) -> None:
    gitea.add(marked("b", "job-1:toolu_1"))
    entries = [{**gitea.issues[0], "number": number}]
    gitea.page_answer[1] = httpx2.Response(200, json=entries, headers={"X-Total-Count": "1"})
    assert tool(gitea).check(call()) is CheckOutcome.UNKNOWN


@pytest.mark.parametrize("offset", [1, -1], ids=["more-than-seen", "fewer-than-seen"])
def test_a_count_that_does_not_match_the_issues_seen_is_unknown(gitea: Gitea, offset: int) -> None:
    fill(gitea, 3)
    gitea.count_offset = offset
    assert tool(gitea).check(call()) is CheckOutcome.UNKNOWN


def test_a_page_capped_lower_than_asked_is_unknown(gitea: Gitea) -> None:
    """A server that gives 30 per page looks like a last page with issues missing."""
    fill(gitea, 40)
    first_30 = list(reversed(gitea.issues))[:30]
    gitea.page_answer[1] = httpx2.Response(200, json=first_30, headers={"X-Total-Count": "40"})
    assert tool(gitea).check(call()) is CheckOutcome.UNKNOWN


GOOD = {"number": 1, "title": "t", "body": "b", "user": {"login": BOT}}


def listed(entries: Any, count: str | None = "1") -> httpx2.Response:
    headers = {} if count is None else {"X-Total-Count": count}
    return httpx2.Response(200, json=entries, headers=headers)


@pytest.mark.parametrize(
    "answer",
    [
        httpx2.ConnectError("refused"),
        httpx2.ReadTimeout("slow"),
        httpx2.Response(404, json={"message": "repository does not exist"}),
        httpx2.Response(500, text="boom"),
        httpx2.Response(200, text="not json", headers={"X-Total-Count": "0"}),
        listed({"not": "a list"}, "0"),
        listed([], None),
        listed([], "many"),
        listed([], "-1"),
        listed([], "+0"),
        listed([{"title": "t"}]),
        listed([{**GOOD, "body": None}]),
        listed([{**GOOD, "user": None}]),
        listed([{**GOOD, "user": {"login": 5}}]),
        listed(["not an issue"]),
        listed([{**GOOD, "body": marked("b", "job-1:toolu_1"), "number": "x"}]),
        httpx2.Response(200, content=b'[{"number": 1e400}]', headers={"X-Total-Count": "1"}),
    ],
    ids=["connect-error", "timeout", "404", "500", "not-json", "not-a-list", "no-count",
         "count-not-a-number", "count-negative", "count-signed", "no-body", "body-not-text",
         "no-user", "login-not-text", "entry-not-an-object", "found-with-bad-number",
         "number-overflows"],
)  # fmt: skip
def test_the_check_answers_unknown_without_a_clear_answer(gitea: Gitea, answer: Any) -> None:
    gitea.add(marked("b", "job-1:toolu_1"))
    gitea.answer = answer
    assert tool(gitea).check(call()) is CheckOutcome.UNKNOWN


@pytest.mark.parametrize(
    "answer",
    [httpx2.Response(401, json={"message": "token is required"}),
     httpx2.Response(403, json={"message": "token does not have scope read:user"}),
     httpx2.Response(200, json={"login": ""}),
     httpx2.Response(200, json={"id": 1})],
    ids=["401", "403-no-scope", "empty-name", "no-name"],
)  # fmt: skip
def test_a_token_whose_user_cannot_be_read_gives_unknown(
    gitea: Gitea, answer: httpx2.Response
) -> None:
    gitea.add(marked("b", "job-1:toolu_1"))
    gitea.user_answer = answer
    assert tool(gitea).check(call()) is CheckOutcome.UNKNOWN
    assert gitea.issue_requests() == []


def test_an_issue_gitea_stored_without_answering_is_reported_as_created(gitea: Gitea) -> None:
    """Told that the call failed, the model may make it again: a new call, a second issue."""

    def store_then_lose_the_answer(request: httpx2.Request) -> httpx2.Response:
        answer = gitea(request)
        if request.method == "POST":
            raise httpx2.ReadTimeout("slow")
        return answer

    lost = create_issue_tool(
        GiteaTracker(URL, REPO, TOKEN), transport=httpx2.MockTransport(store_then_lose_the_answer)
    )
    assert lost.run(call()) == ToolResult("created issue 1: CI is red")
    assert len(gitea.issues) == 1


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (f"x\n\n{MARKER}job-1:toolu_1", True),
        (f"x\n\n{MARKER}job-1:toolu_1\n", True),
        (f"x\r\n\r\n{MARKER}job-1:toolu_1", True),
        (f"{MARKER}job-1:toolu_1", True),
        (f"{MARKER}job-1:toolu_1\nmore", False),
        (f"x\n\n{MARKER}job-1:toolu_12", False),
        (f"x\n\nsee {MARKER}job-1:toolu_1", False),
        (f"x\n\n{MARKER}job-1:toolu_1 and more", False),
        ("", False),
    ],
)
def test_only_a_body_ending_in_the_marker_line_marks_a_call(body: str, expected: bool) -> None:
    assert marks(body, "job-1:toolu_1") is expected


def test_the_token_is_not_in_the_tracker_s_repr() -> None:
    assert TOKEN not in repr(GiteaTracker(URL, REPO, TOKEN))


@pytest.mark.parametrize("number", [0, -1, 2**63])
def test_an_issue_number_out_of_range_is_an_unclear_answer(gitea: Gitea, number: int) -> None:
    gitea.add(marked("b", "job-1:toolu_1"))
    gitea.issues[-1]["number"] = number
    tracker = GiteaTracker(URL, REPO, TOKEN)
    with tracker.client(httpx2.MockTransport(gitea)) as http, pytest.raises(Unclear):
        tracker.find(http, "job-1:toolu_1")


# The window: issues updated since the intent, less the margin


def test_a_call_with_an_intent_time_lists_issues_since_15_minutes_before_it(gitea: Gitea) -> None:
    fill(gitea, PAGE + 1)
    tool(gitea).check(call(intent_at=INTENT))
    asked = [r.url.params for r in gitea.issue_requests()]
    assert [params.get("since") for params in asked] == [SINCE]


def test_the_since_time_is_sent_in_utc_whatever_the_intent_time_s_zone(gitea: Gitea) -> None:
    """Gitea 28.4.0 takes any RFC 3339 offset. UTC keeps the text one shape."""
    two_hours_east = INTENT.astimezone(timezone(timedelta(hours=2)))
    tool(gitea).check(call(intent_at=two_hours_east))
    assert gitea.issue_requests()[0].url.params["since"] == SINCE


def test_a_call_without_an_intent_time_lists_all_the_user_s_issues(gitea: Gitea) -> None:
    fill(gitea, 3)
    assert tool(gitea).check(call()) is CheckOutcome.NOT_DONE
    assert "since" not in gitea.issue_requests()[0].url.params


def test_the_call_s_issue_is_found_on_the_first_page_whatever_the_history(gitea: Gitea) -> None:
    """Gitea lists the newest first, and the call's issue is the newest.

    Found with or without `since`: the bound guards the "not done" answer.
    """
    fill(gitea, MAX_PAGES * PAGE + 1)
    gitea.now = INTENT + timedelta(seconds=2)
    gitea.add(marked("b", "job-1:toolu_1"))
    assert tool(gitea).check(call(intent_at=INTENT)) == ToolResult(
        f"created issue {MAX_PAGES * PAGE + 2}: CI is red"
    )
    assert len(gitea.issue_requests()) == 1


def test_a_window_without_the_issue_answers_not_done_past_the_page_cap_of_older_ones(
    gitea: Gitea,
) -> None:
    """The bound of issue 442: listed whole, 1,001 older issues answer "cannot tell"."""
    fill(gitea, MAX_PAGES * PAGE + 1)
    gitea.now = INTENT + timedelta(seconds=2)
    gitea.add(marked("b", "job-2:toolu_1"))
    assert tool(gitea).check(call(intent_at=INTENT)) is CheckOutcome.NOT_DONE
    assert len(gitea.issue_requests()) == 1


def test_an_empty_window_answers_not_done(gitea: Gitea) -> None:
    fill(gitea, 3)
    assert tool(gitea).check(call(intent_at=INTENT)) is CheckOutcome.NOT_DONE


def test_more_issues_in_the_window_than_the_page_cap_is_unknown(gitea: Gitea) -> None:
    gitea.now = INTENT
    fill(gitea, MAX_PAGES * PAGE + 1)
    assert tool(gitea).check(call(intent_at=INTENT)) is CheckOutcome.UNKNOWN
    assert len(gitea.issue_requests()) == MAX_PAGES


@pytest.mark.parametrize(
    ("stamped", "found"),
    [
        # Gitea's clock 10 minutes behind the database's: inside the margin.
        (INTENT - timedelta(minutes=10), True),
        # At the bound: Gitea lists an issue updated at `since` itself.
        (datetime.fromisoformat(SINCE), True),
        # Past the bound: a clock skewed more than 15 minutes misses the issue.
        (datetime.fromisoformat(SINCE) - timedelta(seconds=1), False),
    ],
    ids=["inside-the-margin", "at-the-bound", "past-the-bound"],
)
def test_the_margin_covers_a_tracker_clock_up_to_15_minutes_behind(
    gitea: Gitea, stamped: datetime, found: bool
) -> None:
    fill(gitea, 2)
    gitea.now = stamped
    gitea.add(marked("b", "job-1:toolu_1"))
    answer = tool(gitea).check(call(intent_at=INTENT))
    assert answer == (ToolResult("created issue 3: CI is red") if found else CheckOutcome.NOT_DONE)


def test_an_older_issue_edited_during_the_list_is_unknown(gitea: Gitea) -> None:
    """An edit or a comment puts the issue in the window: the count rises between pages."""
    fill(gitea, 1)
    gitea.now = INTENT + timedelta(seconds=1)
    fill(gitea, PAGE + 5)

    def edit_the_oldest(page: int) -> None:
        if page == 1:
            gitea.issues[0]["updated_at"] = stamp(INTENT + timedelta(seconds=3))

    gitea.after_page = edit_the_oldest
    assert tool(gitea).check(call(intent_at=INTENT)) is CheckOutcome.UNKNOWN
    assert len(gitea.issue_requests()) == 2


def test_a_run_s_own_lookup_lists_the_window_too(gitea: Gitea) -> None:
    """After a create that got no answer, with more older issues than the page cap."""
    fill(gitea, MAX_PAGES * PAGE + 1)
    gitea.now = INTENT + timedelta(seconds=1)

    def store_then_lose_the_answer(request: httpx2.Request) -> httpx2.Response:
        answer = gitea(request)
        if request.method == "POST":
            raise httpx2.ReadTimeout("slow")
        return answer

    lost = create_issue_tool(
        GiteaTracker(URL, REPO, TOKEN), transport=httpx2.MockTransport(store_then_lose_the_answer)
    )
    result = lost.run(call(intent_at=INTENT))
    assert result == ToolResult(f"created issue {MAX_PAGES * PAGE + 2}: CI is red")
    listed = [r for r in gitea.issue_requests() if r.method == "GET"]
    assert [r.url.params["since"] for r in listed] == [SINCE]


# Gitea's clock, against the database's, when the lookup uses `since`


@pytest.mark.parametrize(
    ("skew", "answer"),
    [
        (-timedelta(minutes=6), CheckOutcome.UNKNOWN),
        (-timedelta(minutes=4), "found"),
        (timedelta(hours=1), "found"),
    ],
    ids=["6-min-behind", "4-min-behind", "1-hour-ahead"],
)
def test_a_gitea_clock_more_than_5_minutes_behind_cannot_tell(
    gitea: Gitea, skew: timedelta, answer: Any
) -> None:
    """Behind, Gitea could stamp the issue before the window. Ahead only widens it."""
    gitea.skew = skew
    gitea.now = INTENT + timedelta(seconds=2)
    gitea.add(marked("b", "job-1:toolu_1"))
    found = tool(gitea).check(call(intent_at=INTENT))
    if answer == "found":
        assert found == ToolResult("created issue 1: CI is red")
    else:
        assert found is answer
        assert gitea.issue_requests() == []
    assert timedelta(minutes=5) == MAX_SKEW


def test_the_database_s_time_counts_on_from_its_reading(gitea: Gitea) -> None:
    """Read 6 minutes ago at CHECKED, the database is now at CHECKED plus 6 minutes."""
    gitea.now = INTENT + timedelta(seconds=2)
    gitea.add(marked("b", "job-1:toolu_1"))
    assert tool(gitea).check(call(intent_at=INTENT, read_ago=360)) is CheckOutcome.UNKNOWN
    assert tool(gitea).check(call(intent_at=INTENT, read_ago=0)) == ToolResult(
        "created issue 1: CI is red"
    )


@pytest.mark.parametrize(
    "date",
    ["", "not a date", "Mon, 14 Dec 2026 19:18:21 -0000"],
    ids=["missing", "unreadable", "no-zone"],
)
def test_a_user_answer_without_a_readable_date_cannot_tell(gitea: Gitea, date: str) -> None:
    gitea.date = date
    assert tool(gitea).check(call(intent_at=INTENT)) is CheckOutcome.UNKNOWN
    assert gitea.issue_requests() == []


@pytest.mark.parametrize(
    ("date", "why"),
    [
        ("not a date", "Gitea's answer has no readable Date"),
        ("Mon, 14 Dec 2026 19:18:21 -0000", "Gitea's Date has no time zone"),
    ],
    ids=["unreadable", "no-zone"],
)
def test_each_unusable_date_is_refused_for_its_own_reason(
    gitea: Gitea, date: str, why: str
) -> None:
    """Asked of the tracker itself: the tool's check would turn any error into "cannot tell"."""
    gitea.date = date
    tracker = GiteaTracker(URL, REPO, TOKEN)
    checked = call(intent_at=INTENT)
    with tracker.client(httpx2.MockTransport(gitea)) as http, pytest.raises(Unclear) as refused:
        tracker.find(http, checked.operation_id, INTENT, checked.db_clock)
    assert str(refused.value) == why


def test_since_without_a_database_time_cannot_tell(gitea: Gitea) -> None:
    unread = ToolCall(
        Path("unused"), {"title": "t", "body": "b"}, "job-1:toolu_1", 1, intent_at=INTENT
    )
    assert tool(gitea).check(unread) is CheckOutcome.UNKNOWN


def test_without_since_gitea_s_clock_is_not_checked(gitea: Gitea) -> None:
    """The whole list does not depend on Gitea's clock."""
    gitea.skew = -timedelta(days=1)
    fill(gitea, 3)
    assert tool(gitea).check(call()) is CheckOutcome.NOT_DONE
