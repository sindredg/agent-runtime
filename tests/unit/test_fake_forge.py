"""The fake forge refuses as Gitea 28.4.0 does, and records every create request."""

import base64
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fake_forge.app import MAIN_FILES, USER, create_app

AUTH = {"Authorization": "token abc"}
REPO = "/api/v1/repos/acme/app"


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app(), base_url="http://fake-forge:8000")


def change(new_branch: str | None, message: str = "m", **more: Any) -> dict[str, Any]:
    files = [{"operation": "upload", "path": "a.txt", "content": base64.b64encode(b"a").decode()}]
    body = {"branch": "main", "message": message, "files": files, **more}
    if new_branch is not None:
        body["new_branch"] = new_branch
    return body


def heads(client: TestClient) -> dict[str, str]:
    return {name: each["head"] for name, each in client.get("/_fake/branches").json().items()}


def test_an_api_call_without_a_token_is_401(client: TestClient) -> None:
    assert client.get("/api/v1/user").status_code == 401
    assert client.post(f"{REPO}/contents", json=change("x")).status_code == 401
    assert client.get("/api/v1/user", headers=AUTH).json()["login"] == USER


def test_main_starts_with_one_commit_of_its_files(client: TestClient) -> None:
    main = client.get("/_fake/branches").json()["main"]
    assert main["commits"] == 1
    assert {k: base64.b64decode(v) for k, v in main["files"].items()} == MAIN_FILES


def test_a_new_branch_that_exists_is_422_and_changes_nothing(client: TestClient) -> None:
    assert client.post(f"{REPO}/contents", json=change("x"), headers=AUTH).status_code == 201
    before = heads(client)
    answer = client.post(f"{REPO}/contents", json=change("x"), headers=AUTH)
    assert answer.status_code == 422
    assert answer.json()["message"] == "branch already exists [name: x]"
    assert heads(client) == before


@pytest.mark.parametrize("new_branch", [None, "main"])
def test_without_a_new_branch_the_commit_goes_onto_the_base(
    client: TestClient, new_branch: str | None
) -> None:
    before = heads(client)["main"]
    answer = client.post(f"{REPO}/contents", json=change(new_branch), headers=AUTH)
    assert answer.status_code == 201
    assert heads(client)["main"] != before


def test_an_unknown_base_is_404(client: TestClient) -> None:
    body = {**change("x"), "branch": "nope"}
    assert client.post(f"{REPO}/contents", json=body, headers=AUTH).status_code == 404


def test_create_over_a_path_of_the_base_is_422_and_upload_replaces_it(client: TestClient) -> None:
    readme = {"path": "README.md", "content": base64.b64encode(b"new").decode()}
    created = {**change("x"), "files": [{"operation": "create", **readme}]}
    assert client.post(f"{REPO}/contents", json=created, headers=AUTH).status_code == 422
    uploaded = {**change("y"), "files": [{"operation": "upload", **readme}]}
    assert client.post(f"{REPO}/contents", json=uploaded, headers=AUTH).status_code == 201
    files = client.get("/_fake/branches").json()["y"]["files"]
    assert base64.b64decode(files["README.md"]) == b"new"
    assert base64.b64decode(files["LICENSE"]) == MAIN_FILES["LICENSE"]


def test_a_commit_message_gets_a_final_line_break_and_the_list_shows_its_author(
    client: TestClient,
) -> None:
    client.post(f"{REPO}/contents", json=change("x", "one"), headers=AUTH)
    listed = client.get(f"{REPO}/commits", params={"sha": "x", "limit": 50}, headers=AUTH)
    first = listed.json()[0]
    assert first["commit"]["message"] == "one\n"
    assert first["author"]["login"] == USER
    assert listed.headers["X-Total-Count"] == "2"


def test_every_create_request_is_recorded_with_its_marker_refused_or_not(
    client: TestClient,
) -> None:
    marked = "m\n\nagent-runtime operation-id: job:1"
    client.post(f"{REPO}/contents", json=change("x", marked), headers=AUTH)
    client.post(f"{REPO}/contents", json=change("x", marked), headers=AUTH)
    pull = {
        "head": "x",
        "base": "main",
        "title": "t",
        "body": "b\n\nagent-runtime operation-id: job:2",
    }
    client.post(f"{REPO}/pulls", json=pull, headers=AUTH)
    client.post(f"{REPO}/pulls", json=pull, headers=AUTH)
    seen = [
        (r["route"], r["status"], r["operation_id"]) for r in client.get("/_fake/requests").json()
    ]
    assert seen == [
        ("contents", 201, "job:1"),
        ("contents", 422, "job:1"),
        ("pulls", 201, "job:2"),
        ("pulls", 409, "job:2"),
    ]


def test_each_create_request_is_logged_with_its_senders_address_and_time() -> None:
    """So a test can tell which worker sent it, and when; a refused one too."""
    app = create_app()
    first = TestClient(app, base_url="http://fake-forge:8000", client=("10.9.0.2", 40000))
    second = TestClient(app, base_url="http://fake-forge:8000", client=("10.9.0.3", 40000))
    before = time.time()
    first.post(f"{REPO}/contents", json=change("x"), headers=AUTH)
    second.post(f"{REPO}/pulls", json={"head": "x", "base": "main", "title": "t"})
    log = first.get("/_fake/requests").json()
    assert [(entry["route"], entry["status"], entry["client"]) for entry in log] == [
        ("contents", 201, "10.9.0.2"),
        ("pulls", 401, "10.9.0.3"),
    ]
    assert all(before <= entry["at"] <= time.time() for entry in log)


def test_a_pull_request_needs_both_branches(client: TestClient) -> None:
    pull = {"head": "nope", "base": "main", "title": "t", "body": ""}
    assert client.post(f"{REPO}/pulls", json=pull, headers=AUTH).status_code == 404


def open_pull(client: TestClient, head: str, body: str = "b") -> int:
    pull = {"head": head, "base": "main", "title": "t", "body": body}
    opened = client.post(f"{REPO}/pulls", json=pull, headers=AUTH)
    assert opened.status_code == 201
    number: int = opened.json()["number"]
    return number


def close(client: TestClient, number: int) -> None:
    closed = client.patch(f"{REPO}/pulls/{number}", json={"state": "closed"}, headers=AUTH)
    assert (closed.status_code, closed.json()["state"]) == (201, "closed")


def test_the_pull_of_a_head_and_base_is_the_first_one_in_any_state(client: TestClient) -> None:
    client.post(f"{REPO}/contents", json=change("x/y"), headers=AUTH)
    first = open_pull(client, "x/y", "first")
    close(client, first)
    second = open_pull(client, "x/y", "second")
    found = client.get(f"{REPO}/pulls/main/x/y", headers=AUTH)
    assert found.status_code == 200
    assert (found.json()["number"], found.json()["state"]) == (first, "closed")
    listed = client.get(f"{REPO}/pulls", params={"state": "all"}, headers=AUTH).json()
    assert [(each["number"], each["state"]) for each in listed] == [
        (second, "open"),
        (first, "closed"),
    ]
    assert client.get(f"{REPO}/pulls/main/other", headers=AUTH).status_code == 404


def test_a_closed_pull_request_lets_another_open_and_opens_again_beside_it(
    client: TestClient,
) -> None:
    # Gitea 28.4.0 refuses a second create of the pair while one is open, and
    # takes a reopen beside it.
    client.post(f"{REPO}/contents", json=change("x"), headers=AUTH)
    first = open_pull(client, "x")
    close(client, first)
    second = open_pull(client, "x")
    pull = {"head": "x", "base": "main", "title": "t", "body": "b"}
    assert client.post(f"{REPO}/pulls", json=pull, headers=AUTH).status_code == 409
    again = client.patch(f"{REPO}/pulls/{first}", json={"state": "open"}, headers=AUTH)
    assert (again.status_code, again.json()["state"]) == (201, "open")
    listed = client.get(f"{REPO}/pulls", headers=AUTH).json()
    assert [each["number"] for each in listed] == [second, first]
    closing = {"state": "closed"}
    assert client.patch(f"{REPO}/pulls/9", json=closing, headers=AUTH).status_code == 404
    assert client.patch(f"{REPO}/pulls/{first}", json=closing).status_code == 401


def test_a_pull_request_whose_head_branch_is_gone_is_closed_and_keeps_its_label(
    client: TestClient,
) -> None:
    client.post(f"{REPO}/contents", json=change("x/y"), headers=AUTH)
    number = open_pull(client, "x/y")
    assert client.delete(f"{REPO}/branches/x/y").status_code == 401
    assert client.delete(f"{REPO}/branches/x/y", headers=AUTH).status_code == 204
    assert client.get(f"{REPO}/branches/x/y", headers=AUTH).status_code == 404
    found = client.get(f"{REPO}/pulls/main/x/y", headers=AUTH)
    listed = client.get(f"{REPO}/pulls", params={"state": "all"}, headers=AUTH).json()
    for entry in (found.json(), listed[0]):
        assert entry["number"] == number
        assert entry["head"] == {"ref": f"refs/pull/{number}/head", "label": "x/y"}
        # Gitea 28.4.0 closes it once its head branch is deleted.
        assert entry["state"] == "closed"
    assert client.delete(f"{REPO}/branches/x/y", headers=AUTH).status_code == 404
    assert client.delete(f"{REPO}/branches/main", headers=AUTH).status_code == 403


def test_the_pull_list_filters_by_state_base_and_poster(client: TestClient) -> None:
    client.post(f"{REPO}/contents", json=change("x"), headers=AUTH)
    client.post(f"{REPO}/contents", json=change("y"), headers=AUTH)
    mine = open_pull(client, "x")
    close(client, mine)
    client.post("/_fake/seed", json={"kind": "pull", "user": "someone", "branch": "y"})
    client.post("/_fake/seed", json={"kind": "pull", "user": USER, "branch": "y", "base": "x"})

    def numbers(**params: str) -> list[int]:
        listed = client.get(f"{REPO}/pulls", params=params, headers=AUTH)
        assert listed.headers["X-Total-Count"] == str(len(listed.json()))
        return [each["number"] for each in listed.json()]

    assert numbers() == [3, 2]
    assert numbers(state="all") == [3, 2, 1]
    assert numbers(state="closed") == [1]
    assert numbers(state="all", base_branch="main") == [2, 1]
    assert numbers(state="all", poster=USER.upper()) == [3, 1]


@pytest.mark.parametrize("route", ["commits", "pulls"])
def test_a_page_is_cut_to_the_forges_page_size_and_counts_the_whole_list(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    for number in range(4):
        client.post(f"{REPO}/contents", json=change(f"b{number}"), headers=AUTH)
        client.post("/_fake/seed", json={"kind": "commit", "user": USER, "branch": "b0"})
        open_pull(client, f"b{number}")
    monkeypatch.setattr("fake_forge.app.PAGE_ITEMS", 3)
    params = {"sha": "b0", "state": "all"}
    pages = [
        client.get(f"{REPO}/{route}", params={**params, "limit": 50, "page": page}, headers=AUTH)
        for page in (1, 2, 3)
    ]
    # b0: main's commit, the push and four seeded commits. Four pull requests.
    total = 6 if route == "commits" else 4
    assert [len(page.json()) for page in pages] == [3, total - 3, 0]
    assert {page.headers["X-Total-Count"] for page in pages} == {str(total)}
    keys = [each.get("sha", each.get("number")) for page in pages for each in page.json()]
    assert len(set(keys)) == total


def test_a_branch_with_a_slash_is_found(client: TestClient) -> None:
    client.post(f"{REPO}/contents", json=change("app/one"), headers=AUTH)
    assert client.get(f"{REPO}/branches/app/one", headers=AUTH).status_code == 200
    assert client.get(f"{REPO}/branches/app/two", headers=AUTH).status_code == 404


def test_another_repository_is_404(client: TestClient) -> None:
    other = "/api/v1/repos/acme/other"
    assert client.post(f"{other}/contents", json=change("x"), headers=AUTH).status_code == 404
    assert client.get(f"{other}/branches/main", headers=AUTH).status_code == 404


def test_clear_starts_over(client: TestClient) -> None:
    client.post(f"{REPO}/contents", json=change("x"), headers=AUTH)
    assert client.post("/_fake/clear").status_code == 204
    assert set(heads(client)) == {"main"}
    assert client.get("/_fake/requests").json() == []
    assert client.get("/_fake/pulls").json() == []


def recorded(client: TestClient) -> list[tuple[str, int, str | None]]:
    return [
        (r["route"], r["status"], r["operation_id"]) for r in client.get("/_fake/requests").json()
    ]


def test_a_create_request_it_cannot_read_is_recorded_with_its_status(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    pull = {"head": "x", "base": "main", "title": "t", "body": "b"}
    client.post(f"{REPO}/contents", json=change("x"))
    client.post(f"{REPO}/pulls", json=pull)
    client.post(f"{REPO}/pulls", json={"head": "x"}, headers=AUTH)
    client.post(f"{REPO}/contents", content=b"{", headers=AUTH)
    monkeypatch.setattr("fake_forge.app.MAX_REQUEST", 10)
    client.post(f"{REPO}/contents", json=change("y"), headers=AUTH)
    client.post(f"{REPO}/pulls", json=pull, headers=AUTH)
    assert recorded(client) == [
        ("contents", 401, None),
        ("pulls", 401, None),
        ("pulls", 422, None),
        ("contents", 422, None),
        ("contents", 413, None),
        ("pulls", 413, None),
    ]


def test_past_its_bound_a_create_request_is_refused_and_counted_as_dropped(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("fake_forge.app.MAX_REQUESTS", 1)
    pull = {"head": "x", "base": "main", "title": "t", "body": "b"}
    assert client.post(f"{REPO}/contents", json=change("x"), headers=AUTH).status_code == 201
    assert client.post(f"{REPO}/pulls", json=pull, headers=AUTH).status_code == 507
    assert client.post(f"{REPO}/contents", json=change("y")).status_code == 507
    listed = client.get("/_fake/requests")
    assert len(listed.json()) == 1
    assert listed.headers["X-Fake-Dropped"] == "2"
    assert set(heads(client)) == {"main", "x"}
