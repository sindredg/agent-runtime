# Forge tools

`push` and `open_pull_request` take a `claude_code` job's work to Gitea: the
workspace as one commit on a new branch, then a pull request. They are
[runtime tools](runtime-tools.md), from the package `packages/forge_tools`
([ADR 0052](../adr/0052-push-a-workspace-as-one-commit-through-the-forges-files-api.md)).

![push writes tool_intent, reads each file without following links, and sends one commit on a new branch. After a takeover the same push waits out 32 s, finds the commit by its marker and the token's user, and answers with the first result.](../diagrams/forge-tools-push.svg)

## Using them

The worker offers both when `FORGE_URL`, `FORGE_REPO` and `FORGE_TOKEN`
are set ([Settings](../guides/settings.md#worker-claude_code-jobs)). A job that builds
an app names two skills: `app-builder` says what to do, `runtime-tools`
holds the CLI ([Skills](skills.md)).

```json
{"kind": "claude_code", "skills": ["app-builder", "runtime-tools"], "prompt": "A todo list CLI in Python."}
```

| Tool | Input | Result |
|---|---|---|
| `push` | `branch`, `message` (1 to 4,000 characters), `base` (default `main`) | `pushed 4 files to app/todo as 1d6608e05a` |
| `open_pull_request` | `head`, `base`, `title` (1 to 200), `body` (up to 32 KiB) | `opened pull request 3: <title>` |

Branch names are a subset of git's: 1 to 100 of `A-Z a-z 0-9 . _ / -`. A pull request's base has no `/`.

## The snapshot

`push` reads the workspace at the call with the skill check's walk
(`src/runtime/walk.py`), never through a link. Not sent: `.home`, `.runtime`,
the copies of them the worker moved aside, and empty directories.

| Refused, nothing sent | Why |
|---|---|
| A link, a FIFO, a device or a socket, anywhere | The walk follows no link and opens no special file |
| An entry the worker cannot read | Named in the error |
| A name not UTF-8, with `\`, a character of Unicode category Cc (C1 included), Cf, Zl or Zp, whitespace at either end, or a final `.` | The forge may rewrite or trim it to another name |
| A part named `.git`, in any case | git refuses it |
| `.gitattributes` or `.gitmodules`, anywhere, in any case | They change how the forge shows or resolves the tree |
| `.github`, `.gitea`, `.forgejo` at the top | Added workflows could run on the forge's runners. Not the boundary: see [the operator](#what-the-operator-sets). |
| Over 10,000 entries, 32 MiB of files, 32 levels, 4,096 bytes in one path, 1 MiB of paths in all | The bounds. The 1 MiB adds up the whole path of each file and directory: a directory's path counts again in every path below it. |
| No file at all | Nothing to push |
| A walk past 5 s, or an entry changed while it was read | The error says so |

`branch` equal to `base` in any case is refused before the walk: Gitea would
commit onto the base.

## The commit and the pull request

- One `POST /repos/{repo}/contents` with `new_branch`: every file an
  `upload`, base64. The branch is the base with the workspace laid over it.
- The commit message is the call's message, a line `agent-runtime files: <n>`,
  and the marker line `agent-runtime operation-id: <id>`.
- `POST /repos/{repo}/pulls`, the body ending with the same marker form.
- Only the tool's own text is answered: never Gitea's body, a URL or the token.
- An answer sent compressed, or over 1 MiB, is unclear. The run asks the
  check, which asks Gitea again and cannot tell only if those are unclear too.
- The commit message, title and body go to Gitea as the job wrote them. A
  mention notifies its user, `#N` cross-references another issue, `fixes #N`
  closes that issue at merge, and links and images load from any host.

| Gitea answers | `push` | `open_pull_request` |
|---|---|---|
| 201 with a valid commit id or number | The result | The result |
| 422 | Error: the branch may exist, or a path is a file on one side and a directory on the other | Error with the status |
| 409 | Error with the status | Error: one is open |
| 404 | Error: no base or repository | Error: no branch or repository |
| Another 4xx | Error with the status | Error with the status |
| 5xx, a timeout, no answer, a malformed 201 | The check is asked first | The check is asked first |

## The checks

Each check asks Gitea for its call's change, within 15 s over all its
requests. Past that, or on an unclear answer, it cannot tell.

| Tool | Asks | Done | Not done |
|---|---|---|---|
| `push` | `GET branches/<branch>`, then its latest 50 commits | A commit by the token's user ending in the marker | No branch, or all its commits read without this call's |
| `open_pull_request` | `GET pulls/<base>/<head>`, then the user's pull requests into the base, up to 100 | One by the token's user, its body ending in the marker | 404, or all the user's read without this call's |

`pulls/<base>/<head>` answers the oldest of the pair, a closed one too, and
Gitea lists no pull requests by head: hence the list, open and closed. The
marker binds head and base: the head's ref, `refs/pull/<n>/head` once its
branch is deleted, is not compared. Both ask by the base's name.

A list is whole when its entries reach `X-Total-Count`, however short a
page, and the call's entry answers on the page it is on. Past the bound, on
a changed count, an entry listed twice or a page over 1 MiB, it cannot tell.
A call the run refuses is not done, unasked.

## Times

| Tool | Sends within | `ends_within` | Check | Repeat at most |
|---|---|---|---|---|
| `push` | 30 s, walk included, from before the intent | 32 s | 15 s | 92 s |
| `open_pull_request` | 10 s | 12 s | 15 s | 52 s |

A repeat: `ends_within`, the check, a rerun and its check, under the CLI's 110 s.

## The fake forge and the tests

`services/fake_forge` speaks the part of Gitea 28.4.0's API the tools use,
as Gitea does, and records each create request (`GET /_fake/requests`).
Tests: `tests/unit/test_forge_*.py`, the real image on the fake in `tests/integration/test_forge_tools.py`,
and the tools without a job on Gitea in `tests/lab`: [results](../results/forge-tools.md).

## What the operator sets

- A pushed branch and its pull request carry the job's code. Workflows
  already on the base, and any outside CI the repository triggers, may run
  it with the secrets they hold. Use a repository whose CI runs no bot
  branch or pull request with secrets, or one without CI.
- A CI that reads its pipeline from the pushed commit runs a file the job
  wrote, under any name it looks for. The refusal of workflow directories
  is defence in depth, not that boundary.
- Protect the base and the default branch against the bot, so the forge
  refuses a push to them as well as the tool.
- No webhook or push mirror for the bot's branches that acts on their content.
- `write:repository` covers the token user's whole account in Gitea. Use a
  bot user with write access to this one repository only.
- An `http` `FORGE_URL` sends the token in clear: use `https` outside a lab.
- Every job of a worker shares the repository and the forge user. A job can
  take a branch name another job would use, open a pull request for its
  branch, and learn which branches exist. `app-builder` adds a random suffix.
- A 422 on a new branch says a path conflicts with the base. A job can map
  the directories of any branch it names as `base` that way.

## Limits

- A new branch only. No file is deleted from the base, every file is
  100644 (the API takes no mode), and links are refused, not sent.
- A rerun after "not done", or after a local refusal, sends the workspace as
  it is then. A refusal waits out `ends_within` before the same input runs again.
- Gitea refuses a second branch, or a new pull request beside an open one
  of the pair: the guard under the runtime's, met by a request still arriving
  after "not done". Gitea 28.4.0 reopens a closed one beside an open one.
- A commit's author is the token's user (measured on Gitea 28.4.0), matched by
  its email. A user Gitea cannot match gets "not done", then Gitea's refusal.
- The body's 32 KiB is in characters; the route takes 64 KiB as sent. 10 of this tool's pull
  requests, a page of the check's list, fit in 1 MiB.
- Other clients' large bodies, a writer's labels or edits, or (not measured) 50 long commit messages can
  fill a page past 1 MiB: the check [cannot tell](#the-checks) ([issue 468](https://github.com/sindredg/agent-runtime/issues/468)).
- If the direct lookup finds another request, the check searches up to 100 of the token's user into the base. With more there and no match, it cannot tell ([issue 476](https://github.com/sindredg/agent-runtime/issues/476)).
- In a SHA-256 repository (not tried) a push that succeeded answers an error ([issue 475](https://github.com/sindredg/agent-runtime/issues/475)).
- A user with write access who changes or deletes a pull request's base
  (Gitea 28.4.0 then retargets it to `main`), or renames its head, makes its check "not done".
  After a changed base a rerun may open another. After the other two it should get a 404,
  which is not tested ([issue 474](https://github.com/sindredg/agent-runtime/issues/474)).
- A push publishes what the agent put in the workspace. A job may make 100, of up to 32 MiB each: the forge holds them.
