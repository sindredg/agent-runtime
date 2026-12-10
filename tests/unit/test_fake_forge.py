"""The fake forge refuses as Gitea 28.4.0 does, and records every create request."""

import base64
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


def test_a_pull_request_needs_both_branches(client: TestClient) -> None:
    pull = {"head": "nope", "base": "main", "title": "t", "body": ""}
    assert client.post(f"{REPO}/pulls", json=pull, headers=AUTH).status_code == 404


def test_the_pull_of_a_head_and_base_is_the_first_one_in_any_state(client: TestClient) -> None:
    client.post(f"{REPO}/contents", json=change("x/y"), headers=AUTH)
    client.post("/_fake/seed", json={"kind": "pull", "user": "someone", "branch": "x/y"})
    found = client.get(f"{REPO}/pulls/main/x/y", headers=AUTH)
    assert (found.status_code, found.json()["user"]["login"]) == (200, "someone")
    assert client.get(f"{REPO}/pulls/main/other", headers=AUTH).status_code == 404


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
