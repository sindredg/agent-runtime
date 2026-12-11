"""The push and open_pull_request tools against Gitea 28.4.0, run directly.

A lab worker builds the two tools from its own FORGE_URL, FORGE_REPO and
FORGE_TOKEN, as a worker of `claude_code` jobs would, and runs them on a
temporary workspace in its container: one push and one pull request, then
each again under a new call, which Gitea refuses. Then it asks each call's
check as after an interruption, and for a call that never ran. The token
never leaves the worker. What Gitea holds is read with
the admin login, which closes the pull request and deletes the branch at the
end, so a kept volume does not grow.

The end-to-end path through the coding agent's CLI runs on the fake forge
(`tests/integration/test_forge_tools.py`).
"""

import base64
import json
import secrets

from stack_helpers import docker

from .conftest import ADMIN, COMPOSE, REPO, Lab, say

# Runs in the worker's container, by the worker image's Python. Prints one
# JSON object: each answer's text, or the check's outcome.
SCRIPT = """
import json, os, sys, tempfile
from pathlib import Path
from forge_tools import runtime_tools
from runtime.tools.base import ToolCall, ToolResult

push, pull = runtime_tools(os.environ)
run = sys.argv[1]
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
    pulling = ToolCall(workspace, {"head": branch, "base": "main", "title": "Add the hello app",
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
    worker = docker(*COMPOSE, "ps", "--quiet", "worker").split()[0]
    repo = f"/repos/{ADMIN}/{REPO}"
    main_before = lab.main_head()
    out = docker("docker", "exec", worker, "python", "-c", SCRIPT, run)
    answers = json.loads(out)
    for name, answer in answers.items():
        say(f"{name}: {answer}")

    try:
        # Gitea refuses a second push to a branch name, and a second open pull
        # request of a head and base. The texts are the tools' own.
        refused_push = (
            f"not pushed: the forge refused the push (422). The branch {branch!r} may"
            " exist already, or a path may be a file in the base and a directory in the"
            " workspace, or the reverse. A new push needs a new branch."
        )
        assert answers["push_again"] == [refused_push, True], "a second push was not refused"
        refused_pull = (
            f"not opened: a pull request from {branch!r} into 'main' is open already (409)"
        )
        assert answers["pull_again"] == [refused_pull, True], "a second pull was not refused"
        found = lab.gitea.get(f"{repo}/branches/{branch}")
        never = lab.gitea.get(f"{repo}/branches/{branch}-never")
        head = found.raise_for_status().json()["commit"]["id"]
        tree = lab.gitea.get(f"{repo}/git/trees/{head}", params={"recursive": "true"}).json()
        sizes = {entry["path"]: entry["size"] for entry in tree["tree"] if entry["type"] == "blob"}
        hello = lab.gitea.get(f"{repo}/contents/app/hello.py", params={"ref": branch}).json()
        pull = lab.gitea.get(f"{repo}/pulls/main/{branch}").raise_for_status().json()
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
        # A call that never ran: not done, also with the pull request of its head and base there.
        assert answers["never_pushed"] == "not_done"
        assert answers["never_opened"] == "not_done"
        assert never.status_code == 404
        assert "logo.bin" in sizes
        # An empty file is sent with empty content, and Gitea keeps it.
        assert sizes["app/__init__.py"] == 0
        assert not [path for path in sizes if path.startswith(".home")]
        assert base64.b64decode(hello["content"]) == f"print('hello {run}')\n".encode()
        assert pull["body"].rstrip().endswith(f"lab-{run}:pull")
    finally:
        opened = lab.gitea.get(f"{repo}/pulls/main/{branch}")
        if opened.status_code == 200:
            number = opened.json()["number"]
            lab.gitea.patch(f"{repo}/pulls/{number}", json={"state": "closed"})
        lab.gitea.delete(f"{repo}/branches/{branch}")
