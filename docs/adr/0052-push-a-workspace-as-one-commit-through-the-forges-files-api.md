# 0052: Push a workspace as one commit through the forge's files API

Status: accepted, 2026-12-09. Adds two tools under
[0051](0051-offer-runtime-tools-on-the-model-port-keyed-by-content.md); changes none of its rules.

![The CLI calls push. The worker writes tool_intent, reads the workspace without following links, and sends one commit on a new branch to Gitea with the call's marker last. After a takeover the same call is answered from Gitea's branch and commit.](../diagrams/forge-tools-push.svg)

## Context

A `claude_code` job that builds an app must get it to a forge, as a branch
and a pull request, once each after a takeover. No image has git, and the
container reaches only its worker's port ([0049](0049-give-a-claude-code-container-one-tcp-port-on-its-worker.md)).

## Options

| Option | For | Against |
|---|---|---|
| git in the container, with a route to the forge | Plain git | A second route out of the container, and git in its image |
| git in the worker, on the job's repository | The job's own history | The worker runs git on a `.git` the job controls: its config and hooks |
| A bundle the worker fetches from the job | History kept | Still git in the worker, on the job's objects |
| The forge's files API, from a snapshot the worker reads | No git anywhere, no new route | One commit, no history; the API's limits |

## Decision

- `push` reads the workspace without following links, the skill check's
  walk, and sends every file as one commit on a new branch through Gitea's
  `POST /repos/{repo}/contents`. It never updates a branch.
- The commit message and the pull request's body end with the call's
  marker line, as the tracker's issues do
  ([0019](0019-find-a-gitea-issue-by-a-marker-line-not-by-search.md)).
- Each check finds its call by that marker and the token's user.

## Consequences

- No repository the job controls is ever run by git.
- Limits: a new branch only; the branch is the base with the workspace
  laid over it, so no file is deleted; every file is mode 100644; no links.
- A rerun after "not done" sends the workspace as it is then.
- The branch and the pull request carry the job's code. What may run it is the operator's to set:
  - workflows already on the base, and outside CI, with their secrets;
  - a CI that reads its pipeline from the pushed commit, under any name;
  - webhooks and push mirrors; and an unprotected base, which the tool alone keeps.
- Workflow directories at the top are refused as defence in depth, not as that boundary.
- Details and limits: [Forge tools](../claude-code/forge-tools.md).
