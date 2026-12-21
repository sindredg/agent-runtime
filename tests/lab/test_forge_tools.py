"""The push and open_pull_request tools against Gitea 28.4.0, run directly.

A lab worker builds the two tools from its own FORGE_URL, FORGE_REPO and
FORGE_TOKEN, as a worker of `claude_code` jobs would, and runs them on a
temporary workspace in its container: one push and one pull request, then
each again under a new call, which Gitea refuses. Then it asks each call's
check as after an interruption, and for a call that never ran. A second case
opens a pull request after a closed one of the same head and base, beside
another user's with a call's marker, and asks the checks again once the head
branch is deleted; then it opens one at the route's bound and reads its size
in Gitea's list. The token never leaves the worker. What Gitea holds is
read with the admin login, which closes the pull requests and deletes the
branches at the end. A kept volume retains closed pull requests.

The end-to-end path through the coding agent's CLI runs on the fake forge
(`tests/integration/test_forge_tools.py`).
"""

import base64
import json
import secrets
import time
from typing import Any

from forge_tools.pull_request import ENTRY_FIELDS
from runtime.worker.runtime_tools import MAX_INPUT
from stack_helpers import docker

from .conftest import ADMIN, BOT, COMPOSE, REPO, Lab, say

# Runs in the worker's container, by the worker image's Python. Prints one
# JSON object: each answer's text, or the check's outcome.
SCRIPT = """
import json, os, sys, tempfile
from pathlib import Path
from forge_tools import runtime_tools
from runtime.tools.base import ToolCall, ToolResult

push, pull = runtime_tools(os.environ)
run, base = sys.argv[1:]
branch = f"lab/{run}"
with tempfile.TemporaryDirectory() as top:
    workspace = Path(top)
    (workspace / "app").mkdir()
    # New in each run: Gitea holds a change even if main has the other files.
    (workspace / "app" / "hello.py").write_text(f"print('hello {run}')\\n")
    (workspace / "app" / "__init__.py").write_bytes(b"")
    (workspace / "logo.bin").write_bytes(bytes(range(256)))
    (workspace / ".home").mkdir()
    (workspace / ".home" / "session").write_text("not pushed\\n")
    pushing = ToolCall(workspace, {"branch": branch, "message": "Add the hello app"},
                       f"lab-{run}:push", 1)
    pulling = ToolCall(workspace, {"head": branch, "base": base, "title": "Add the hello app",
                       "body": "Tested in the lab."}, f"lab-{run}:pull", 1)
    never_pushed = ToolCall(workspace, {"branch": f"{branch}-never", "message": "m"},
                            f"lab-{run}:never-push", 1)
    never_opened = ToolCall(workspace, pulling.input, f"lab-{run}:never-pull", 1)
    answers = {
        "push": push.run(pushing),
        "pull": pull.run(pulling),
        # The same branch, and the same head and base, under new calls.
        "push_again": push.run(ToolCall(workspace, pushing.input, f"lab-{run}:push-again", 1)),
        "pull_again": pull.run(ToolCall(workspace, pulling.input, f"lab-{run}:pull-again", 1)),
        "push_check": push.check(pushing),
        "pull_check": pull.check(pulling),
        "never_pushed": push.check(never_pushed),
        "never_opened": pull.check(never_opened),
    }
shown = {
    name: [answer.content, answer.is_error] if isinstance(answer, ToolResult) else answer.value
    for name, answer in answers.items()
}
print(json.dumps(shown))
"""


def test_the_forge_tools_push_and_open_one_pull_request_in_gitea_and_find_them_again(
    lab: Lab,
) -> None:
    print("\n\nForge tools: one push and one pull request in Gitea, then each check.", flush=True)
    lab.workers_up()
    run = secrets.token_hex(6)
    branch = f"lab/{run}"
    base = f"lab-pull-{run}"
    worker = docker(*COMPOSE, "ps", "--quiet", "worker").split()[0]
    repo = f"/repos/{ADMIN}/{REPO}"
    main_before = lab.main_head()
    lab.gitea.post(
        f"{repo}/branches", json={"old_branch_name": "main", "new_branch_name": base}
    ).raise_for_status()
    try:
        out = docker("docker", "exec", worker, "python", "-c", SCRIPT, run, base)
        answers = json.loads(out)
        for name, answer in answers.items():
            say(f"{name}: {answer}")
        # Gitea refuses a second push to a branch name, and a second open pull
        # request of a head and base. The texts are the tools' own.
        refused_push = (
            f"not pushed: the forge refused the push (422). The branch {branch!r} may"
            " exist already, or a path may be a file in the base and a directory in the"
            " workspace, or the reverse. A new push needs a new branch."
        )
        assert answers["push_again"] == [refused_push, True], "a second push was not refused"
        refused_pull = (
            f"not opened: a pull request from {branch!r} into {base!r} is open already (409)"
        )
        assert answers["pull_again"] == [refused_pull, True], "a second pull was not refused"
        found = lab.gitea.get(f"{repo}/branches/{branch}")
        never = lab.gitea.get(f"{repo}/branches/{branch}-never")
        head = found.raise_for_status().json()["commit"]["id"]
        tree = lab.gitea.get(f"{repo}/git/trees/{head}", params={"recursive": "true"}).json()
        sizes = {entry["path"]: entry["size"] for entry in tree["tree"] if entry["type"] == "blob"}
        hello = lab.gitea.get(f"{repo}/contents/app/hello.py", params={"ref": branch}).json()
        pull = lab.gitea.get(f"{repo}/pulls/{base}/{branch}").raise_for_status().json()
        main_after = lab.main_head()
        pulls = lab.pulls_of(branch)
        say(f"Gitea: branch {branch}, pull request {pull['number']}, files {sorted(sizes)}")

        # The branch's head is still the first push's commit, and main never moved.
        assert answers["push"] == [f"pushed 3 files to {branch} as {head[:10]}", False]
        assert main_after == main_before
        assert [each["number"] for each in pulls] == [pull["number"]]
        opened_text = f"opened pull request {pull['number']}: Add the hello app"
        assert answers["pull"] == [opened_text, False]
        # As after an interruption: each check finds its call and answers the run's result.
        assert answers["push_check"] == answers["push"]
        assert answers["pull_check"] == answers["pull"]
        # A call that never ran: not done, also with the pull request of its head
        # and base there. Other runs have different bases.
        assert answers["never_pushed"] == "not_done"
        into_base = lab.gitea.get(
            f"{repo}/pulls", params={"state": "all", "base_branch": base, "poster": BOT}
        )
        assert into_base.raise_for_status().headers["X-Total-Count"] == "1"
        assert pull["base"]["ref"] == base
        assert answers["never_opened"] == "not_done"
        assert never.status_code == 404
        assert "logo.bin" in sizes
        # An empty file is sent with empty content, and Gitea keeps it.
        assert sizes["app/__init__.py"] == 0
        assert not [path for path in sizes if path.startswith(".home")]
        assert base64.b64decode(hello["content"]) == f"print('hello {run}')\n".encode()
        assert pull["body"].rstrip().endswith(f"lab-{run}:pull")
    finally:
        opened = lab.gitea.get(f"{repo}/pulls/{base}/{branch}")
        if opened.status_code == 200:
            number = opened.json()["number"]
            lab.gitea.patch(f"{repo}/pulls/{number}", json={"state": "closed"}).raise_for_status()
        elif opened.status_code != 404:
            opened.raise_for_status()
        removed = lab.gitea.delete(f"{repo}/branches/{branch}")
        if removed.status_code != 404:
            removed.raise_for_status()
        lab.gitea.delete(f"{repo}/branches/{base}").raise_for_status()


# Runs in the worker's container. Step `open`: a push of a base and of a head
# branch from it, and a pull request. Step `again`, after that pull request is
# closed: a second one of the same head and base, a third beside it, then the
# checks. Step `gone`, after the head branch is deleted: the checks again.
# Step `large`: a pull request whose input is at the route's bound, in each
# form Gitea may write longer, and its entry's bytes in a page of the list.
AGAIN_SCRIPT = """
import json, os, sys, tempfile
from pathlib import Path
from forge_tools import runtime_tools
from runtime.tools.base import ToolCall, ToolResult

push, pull = runtime_tools(os.environ)
run, step = sys.argv[1], sys.argv[2]
base, head = f"lab-base-{run}", f"lab/{run}-again"
with tempfile.TemporaryDirectory() as top:
    workspace = Path(top)
    (workspace / "app.py").write_text(f"print('again {run}')\\n")

    def pulling(name):
        value = {"head": head, "base": base, "title": f"Pull {name}", "body": "Tested."}
        return ToolCall(workspace, value, f"lab-{run}:{name}", 1)

    def pushing(name, branch, start):
        value = {"branch": branch, "message": "m", "base": start}
        return ToolCall(workspace, value, f"lab-{run}:push-{name}", 1)

    if step == "open":
        answers = {"base": push.run(pushing("base", base, "main"))}
        # The head differs from its base, so the pull request has a change.
        (workspace / "head.py").write_text("print('head')\\n")
        answers["head"] = push.run(pushing("head", head, base))
        answers["first"] = pull.run(pulling("first"))
    elif step == "again":
        answers = {
            "second": pull.run(pulling("second")),
            "third": pull.run(pulling("third")),
            "second_check": pull.check(pulling("second")),
            "first_check": pull.check(pulling("first")),
            "never": pull.check(pulling("never")),
        }
    elif step == "gone":
        answers = {
            "second_check": pull.check(pulling("second")),
            "first_check": pull.check(pulling("first")),
            "never": pull.check(pulling("never")),
        }
    else:
        import httpx2
        from forge_tools.pull_request import MAX_BODY
        from runtime.worker.runtime_tools import MAX_INPUT

        large = f"lab/{run}-large"
        answers = {"branch": push.run(pushing("large", large, base))}
        value = {"head": large, "base": base, "title": "\\u00e9" * 200, "body": ""}

        def size(each):
            return len(json.dumps(each, ensure_ascii=False, separators=(",", ":")).encode())

        # '<' (an HTML escape), U+2028, a control character, an astral one,
        # a letter of two bytes and a short escape, to the route's bound.
        unit, body = "<\\u2028\\x01\\U0001f600\\u00e9\\b", ""
        while size({**value, "body": body + unit}) <= MAX_INPUT and len(body + unit) <= MAX_BODY:
            body += unit
        value["body"] = body
        answers["pull"] = pull.run(ToolCall(workspace, value, f"lab-{run}:large", 1))
        token = os.environ["FORGE_TOKEN"]
        with httpx2.Client(base_url=os.environ["FORGE_URL"] + "/api/v1",
                           headers={"Authorization": f"token {token}",
                                    "Accept-Encoding": "identity"}) as http:
            page = http.get(f"/repos/{os.environ['FORGE_REPO']}/pulls",
                            params={"state": "all", "base_branch": base, "limit": 1})
        entry = page.json()[0]
        answers["number"] = entry["number"]
        answers["body_kept"] = entry["body"].startswith(body)
        answers["input_bytes"] = size(value)
        # The page is `[` the entry `]`.
        answers["entry_bytes"] = len(page.content) - 2
shown = {
    name: [answer.content, answer.is_error] if isinstance(answer, ToolResult)
    else answer if isinstance(answer, (int, bool)) else answer.value
    for name, answer in answers.items()
}
print(json.dumps(shown))
"""


def listed_whole(lab: Lab, path: str, params: dict[str, str], page: int) -> list[Any]:
    """Every entry of a Gitea list, `page` a page, read until an empty page.

    Each page must carry the same `X-Total-Count`, and the entries add up to it.
    """
    entries: list[Any] = []
    counts = set()
    for number in range(1, 1000):
        answer = lab.gitea.get(path, params={**params, "limit": page, "page": number})
        found = answer.raise_for_status().json()
        counts.add(answer.headers["X-Total-Count"])
        if not found:
            break
        assert len(found) <= page
        entries += found
    assert counts == {str(len(entries))}, (counts, len(entries))
    return entries


def test_a_pull_request_after_a_closed_one_of_its_head_and_base_is_found_by_its_check(
    lab: Lab,
) -> None:
    print("\n\nForge tools: a pull request after a closed one of its head and base.", flush=True)
    lab.workers_up()
    run = secrets.token_hex(6)
    base, head, other = f"lab-base-{run}", f"lab/{run}-again", f"lab/{run}-admin"
    worker = docker(*COMPOSE, "ps", "--quiet", "worker").split()[0]
    repo = f"/repos/{ADMIN}/{REPO}"

    def step(name: str) -> dict[str, Any]:
        found = json.loads(
            docker("docker", "exec", worker, "python", "-c", AGAIN_SCRIPT, run, name)
        )
        for each, answer in found.items():
            say(f"{name} {each}: {answer}")
        return dict(found)

    try:
        opened = step("open")
        first = lab.gitea.get(f"{repo}/pulls/{base}/{head}").raise_for_status().json()
        lab.gitea.patch(f"{repo}/pulls/{first['number']}", json={"state": "closed"})
        # Another user's pull request into the base, its body ending in the
        # marker of a call that never ran: `poster` leaves it out of the list.
        content = base64.b64encode(b"admin\n").decode()
        lab.gitea.post(f"{repo}/contents", json={
            "branch": base, "new_branch": other, "message": "m",
            "files": [{"operation": "upload", "path": "admin.txt", "content": content}],
        }).raise_for_status()  # fmt: skip
        theirs = lab.gitea.post(f"{repo}/pulls", json={
            "head": other, "base": base, "title": "theirs",
            "body": f"b\n\nagent-runtime operation-id: lab-{run}:never",
        }).raise_for_status().json()  # fmt: skip
        again = step("again")
        oldest = lab.gitea.get(f"{repo}/pulls/{base}/{head}").raise_for_status().json()
        pulls = listed_whole(
            lab, f"{repo}/pulls", {"state": "all", "base_branch": base, "poster": BOT}, 1
        )
        commits = listed_whole(lab, f"{repo}/commits", {"sha": head, "stat": "false"}, 5)

        assert [opened["base"][1], opened["head"][1]] == [False, False], "a push failed"
        assert opened["first"] == [f"opened pull request {first['number']}: Pull first", False]
        second = again["second"]
        assert second[1] is False, "the second pull request was not opened"
        # A third beside the open second is refused, as the fake refuses it.
        refused = f"not opened: a pull request from {head!r} into {base!r} is open already (409)"
        assert again["third"] == [refused, True]
        # Gitea answers the oldest of the pair, closed: why the check lists on.
        assert (oldest["number"], oldest["state"]) == (first["number"], "closed")
        # The list holds both, newest first, by the bot, into the base; the
        # admin's is left out, and a login in another case lists the same.
        assert [(each["head"]["ref"], each["state"]) for each in pulls] == [
            (head, "open"),
            (head, "closed"),
        ]
        upper = {"state": "all", "base_branch": base, "poster": BOT.upper()}
        assert [each["number"] for each in listed_whole(lab, f"{repo}/pulls", upper, 50)] == [
            each["number"] for each in pulls
        ]
        everyone = listed_whole(lab, f"{repo}/pulls", {"state": "all", "base_branch": base}, 50)
        assert theirs["number"] in [each["number"] for each in everyone]
        assert second[0] == f"opened pull request {pulls[0]['number']}: Pull second"
        # Each check finds its call; a call that never ran is not done, the
        # admin's pull request with its marker notwithstanding.
        assert again["second_check"] == second
        assert again["first_check"] == opened["first"]
        assert again["never"] == "not_done"
        # The commit list pages as the check reads it, at a page below 50: the
        # head's commit first, the entries adding up to the count.
        assert commits[0]["commit"]["message"].rstrip().endswith(f"lab-{run}:push-head")
        assert len({each["sha"] for each in commits}) == len(commits)

        # Gitea opens the closed first again beside the open second, as the fake does.
        reopened = lab.gitea.patch(f"{repo}/pulls/{first['number']}", json={"state": "open"})
        assert (reopened.status_code, reopened.json()["state"]) == (201, "open")
        lab.gitea.patch(f"{repo}/pulls/{first['number']}", json={"state": "closed"})

        # The head branch deleted: Gitea names the head `refs/pull/<n>/head`,
        # and each check still finds its call.
        lab.gitea.delete(f"{repo}/branches/{head}").raise_for_status()
        # Gitea closes the open pull request from it, a moment after the delete.
        for _ in range(60):
            states = [each["state"] for each in lab.pulls_of(head)]
            if states == ["closed", "closed"]:
                break
            time.sleep(0.5)
        assert states == ["closed", "closed"]
        gone = step("gone")
        renamed = listed_whole(
            lab, f"{repo}/pulls", {"state": "all", "base_branch": base, "poster": BOT}, 50
        )
        assert [(each["head"]["ref"], each["head"]["label"]) for each in renamed] == [
            (f"refs/pull/{each['number']}/head", head) for each in renamed
        ]
        assert gone == {
            "second_check": second, "first_check": opened["first"], "never": "not_done",
        }  # fmt: skip

        # The largest pull request the route lets the tool open: Gitea's entry
        # is at most its input and ENTRY_FIELDS, the bound a page is sized by.
        largest = step("large")
        assert largest["branch"][1] is False, "the push failed"
        number = largest["number"]
        title = "\u00e9" * 200
        assert largest["pull"] == [f"opened pull request {number}: {title}", False]
        assert largest["body_kept"] is True
        assert MAX_INPUT - 18 < largest["input_bytes"] <= MAX_INPUT
        assert largest["entry_bytes"] <= largest["input_bytes"] + ENTRY_FIELDS
    finally:
        pulls_left = lab.pulls_of(head) + lab.pulls_of(other) + lab.pulls_of(f"lab/{run}-large")
        for number in [each["number"] for each in pulls_left]:
            lab.gitea.patch(f"{repo}/pulls/{number}", json={"state": "closed"})
        for branch in (head, other, f"lab/{run}-large", base):
            lab.gitea.delete(f"{repo}/branches/{branch}")
