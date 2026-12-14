# 0054: Bound the Gitea lookup by the call's intent

Status: accepted, 2026-12-14.

![The check lists the token user's issues updated since the call's intent less 15 minutes. Older issues are not listed. Issues opened, edited or commented on in the window are, at most 1,000.](../diagrams/gitea-lookup-window.svg)

## Context

The `create_issue` check on Gitea lists every issue of the token's user, 20
pages of 50, and answers "unknown" past that ([0019](0019-find-a-gitea-issue-by-a-marker-line-not-by-search.md)).
Runtime tools ([0051](0051-offer-runtime-tools-on-the-model-port-keyed-by-content.md))
let a job open up to 100 issues, so a few jobs reach 1,000. From then on no
interrupted call is recovered.

## Options

| Option | For | Against |
|---|---|---|
| Keep the full list, raise the page cap | Nothing new to trust | Cost grows with the user's history, and a cap remains |
| List the issues updated since the intent, less a margin | The cap counts the window only | Rests on two clocks; edits in the window count |
| A label per operation id | Filtered by Gitea | Rejected in 0019: a label per call, a wider token |

## Decision

- A tool call carries `intent_at`: the `created_at` of its `tool_intent`
  step. That is the database's `now()`, the start of the writing
  transaction, so at or before the write and the request.
- Every check gets it: after a takeover (the interrupted intent), on the
  runtime tools' route (the operation's latest intent), and in a run's own
  lookup (the intent it wrote). A call without it lists everything.
- The check sends Gitea `since` = `intent_at` less 15 minutes, in UTC and
  whole seconds. Measured on Gitea 28.4.0: it filters by update time,
  includes its own second, and `X-Total-Count` counts the filtered list.
- The rest of 0019's scan stays, the 20-page cap included.

## Consequences

- "Not done" now means: no issue of this call among the user's issues
  updated in the window, not in the user's whole history.
- More than 1,000 issues updated in the window give "unknown". The window
  also reads 15 minutes of the user's other issues.
- An edit or a comment on any of the user's issues in the window, during
  the scan, changes the count: "unknown". A busy tracker user gets more.
- A Gitea clock more than 15 minutes behind the database's misses the
  issue. The check answers "not done", and the call runs again: a second issue.
- An earlier run's issue stored over 15 minutes before the latest intent is
  not seen. A rerun follows "not done" at once, so this takes a request
  still on its way that long ([issue 103](https://github.com/sindredg/agent-runtime/issues/103)),
  or a rerun a person approved later, whose next check asks a person again.
