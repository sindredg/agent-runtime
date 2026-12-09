# Forge tools

`push` and `open_pull_request` take a `claude_code` job's work to Gitea: the
workspace as one commit on a new branch, then a pull request. They are
[runtime tools](runtime-tools.md), from the package `packages/forge_tools`
([ADR 0052](adr/0052-push-a-workspace-as-one-commit-through-the-forges-files-api.md)).

![push writes tool_intent, reads each file without following links, and sends one commit on a new branch. After a takeover the same push waits out 32 s, finds the commit by its marker and the token's user, and answers with the first result.](diagrams/forge-tools-push.svg)

## Using them

The worker offers both when `FORGE_URL`, `FORGE_REPO` and `FORGE_TOKEN`
are set ([Settings](settings.md#worker-claude_code-jobs)). A job that builds
an app names two skills: `app-builder` says what to do, `runtime-tools`
holds the CLI ([Skills](skills.md)).

```json
{"kind": "claude_code", "skills": ["app-builder", "runtime-tools"], "prompt": "A todo list CLI in Python."}
```

| Tool | Input | Result |
|---|---|---|
| `push` | `branch`, `message` (1 to 4,000 characters), `base` (default `main`) | `pushed 4 files to app/todo as 1d6608e05a` |
| `open_pull_request` | `head`, `base`, `title` (1 to 200), `body` (up to 32 KiB) | `opened pull request 3: <title>` |

A branch name is 1 to 100 of `A-Z a-z 0-9 . _ / -`, with no `..` or `//`,
no part that starts with `.` or ends in `.lock`, not `HEAD`, and no `-` or
`/` first or `/` or `.` last. A pull request's base has no `/`.

## The snapshot

`push` reads the job's workspace as it is at the call, with the skill
check's walk (`src/runtime/walk.py`): each entry opened relative to its
parent, `lstat` before `open`, never through a link. `.home` and `.runtime`
at the top are not sent, nor empty directories.

| Refused, nothing sent | Why |
|---|---|
| A link, a FIFO, a device or a socket, anywhere | The walk follows no link and opens no special file |
| An entry the worker cannot read | Named in the error |
| A name not UTF-8, or with `\` or a control character | The forge may rewrite it |
| A part named `.git`, in any case | git refuses it |
| `.github`, `.gitea`, `.forgejo` at the top | Workflows in a pushed branch could run on the forge's runners |
| Over 10,000 entries, 32 MiB of files, 32 levels | The bounds |
| No file at all | Nothing to push |
| A walk past 5 s, or a file changed while it was read | The error says so |
| `branch` equal to `base` | Gitea would commit onto the base |

Each refusal is an error result that names the path, cut to 200 characters.

## The commit and the pull request

- One `POST /repos/{repo}/contents` with `new_branch`: every file an
  `upload`, base64. The branch is the base with the workspace laid over it.
- The commit message is the call's message, a line `agent-runtime files: <n>`,
  and the marker line `agent-runtime operation-id: <id>`.
- `POST /repos/{repo}/pulls`, the body ending with the same marker form.
- Only the tool's own text is answered: never Gitea's body, a URL or the token.

| Gitea answers | `push` | `open_pull_request` |
|---|---|---|
| 201 with a valid commit id or number | The result | The result |
| 422 / 409 | Error: the branch may exist | Error: one is open |
| 404 | Error: no base or repository | Error: no branch or repository |
| Another 4xx | Error with the status | Error with the status |
| 5xx, a timeout, no answer, a malformed 201 | The check is asked first | The check is asked first |

## The checks

Each check asks Gitea for its call's change, within 15 s over all its
requests. Past that, or on an unclear answer, it cannot tell.

| Tool | Asks | Done | Not done |
|---|---|---|---|
| `push` | `GET branches/<branch>`, then its latest 50 commits | A commit by the token's user ending in the marker | No branch, or none of those commits |
| `open_pull_request` | `GET pulls/<base>/<head>` | By the token's user, its body ending in the marker | 404, or another pull request |

The commit's author is the token's user: measured on Gitea 28.4.0 for a
commit made without an author. Done answers with the run's result: the file
count comes from the commit message.

## Times

| Tool | Sends within | `ends_within` | Check |
|---|---|---|---|
| `push` | 30 s, walk included, from before the intent | 32 s | 15 s |
| `open_pull_request` | 10 s | 12 s | 15 s |

A repeat waits out `ends_within`, then the check, then a rerun with its own
check: at most 92 s for `push`, under the CLI's 110 s.

## The fake forge

`services/fake_forge` speaks the part of Gitea's API the tools use, in
Gitea's shapes. It refuses as Gitea does: 422 for a branch that exists,
404 for a missing base, 409 for a second open pull request.

It records every create request with its operation id, refused ones too
(`GET /_fake/requests`). The `claude_code` test workers point at it.

## The tests

- `tests/unit/test_forge_snapshot.py`: each refusal above, nothing sent.
- `tests/unit/test_forge_tools.py`: input, answers, each check, deadlines,
  and that no forge text reaches a result.
- `tests/integration/test_forge_tools.py`, the real image on the fake: a job
  pushes and opens a pull request through the CLI, and a worker stopped at
  each failpoint of each tool leaves one create request per call ([results](results/forge-tools.md)).
- `tests/lab/test_forge_tools.py`: both tools and their checks on Gitea 28.4.0.

## Limits

- A new branch only. No file is deleted from the base, every file is
  100644 (the API takes no mode), and links are refused, not sent.
- A rerun after "not done", or after a local refusal, sends the workspace as
  it is then. A refusal waits out `ends_within` before the same input runs again.
- Gitea refuses a second branch or open pull request: the guard under the
  runtime's. A request still arriving when the check says "not done" meets it.
- `GET pulls/<base>/<head>` answers the oldest pull request of the pair. With
  a closed one before the call's, the check says not done; Gitea refuses the
  rerun while the call's is open, as an error, not a duplicate.
- A commit's author is matched by Gitea's user for its email. A user whose
  commits Gitea cannot match gets "not done", then Gitea's refusal.
- The pull request body's 32 KiB is in characters; the route takes 64 KiB as
  sent, escapes included.
- A job may make 100 pushes of up to 32 MiB each: the forge holds them.
