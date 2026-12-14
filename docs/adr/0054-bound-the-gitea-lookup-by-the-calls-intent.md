# 0054: Bound the Gitea lookup by the call's intent

Status: accepted, 2026-12-14.

![The check lists the token user's issues updated since the call's intent less 15 minutes, at most 1,000. Older issues are not listed. A Gitea clock more than 5 minutes behind the database's gives "cannot tell".](../diagrams/gitea-lookup-window.svg)

## Context

The `create_issue` check on Gitea lists every issue of the token's user, 20
pages of 50 ([0019](0019-find-a-gitea-issue-by-a-marker-line-not-by-search.md)).
Runtime tools ([0051](0051-offer-runtime-tools-on-the-model-port-keyed-by-content.md))
let a job open up to 100 issues, so a few jobs reach 1,000.

Past that, an issue that exists is still found: it is the newest, on
page 1. One never opened gives "unknown" instead of "not done", so the call
does not run again on its own: an agent job asks a person, a `claude_code`
call gets an error.

## Options

| Option | For | Against |
|---|---|---|
| Keep the full list, raise the page cap | Nothing new to trust | Cost grows with the user's history, and a cap remains |
| List the issues updated since the intent, less a margin | The cap counts the window only | Rests on two clocks; edits in the window count |
| A label per operation id | Filtered by Gitea | Rejected in 0019: a label per call, a wider token |

## Decision

- A tool call carries `intent_at`, the `created_at` of its `tool_intent`
  step: the database's `now()` at the start of the writing transaction, so
  at or before the request. Each check gets it, and a run's own lookup.
- The check sends Gitea `since` = `intent_at` less 15 minutes, in UTC and
  whole seconds. The rest of 0019's scan stays, the 20-page cap included.
- First, the `Date` of Gitea's answer to `/user` is compared with the
  database's time now. More than 5 minutes behind, or no readable `Date`,
  gives "unknown". The call carries one reading of the database clock for it.

## Consequences

- "Not done" now means: no issue of this call among the user's issues
  updated in the window, not in the user's whole history.
- More than 1,000 issues in the window give "unknown". An older issue edited
  or commented on during the read enters the window and changes the count:
  "unknown" too. A busy tracker user gets more of both.
- A Gitea clock more than 15 minutes behind when it stamps the issue, and
  back within 5 minutes by the check, is not seen: the call runs again.
- An earlier run's issue stored over 15 minutes before the latest intent is
  not seen ([issue 103](https://github.com/sindredg/agent-runtime/issues/103)).
  A rerun follows "not done" at once; one a person approved asks again.
- Accepted gap: Gitea's `since` filter and its `Date` on `/user` were measured
  once, by a probe of 28.4.0. No test runs against them: an upgrade is unguarded.
- The guard takes the `Date` of the `/user` answer as the clock that stamps
  issues. A proxy that writes its own `Date`, or Gitea instances with
  different clocks behind one address, defeat it.
- The worker's monotonic clock does not count a suspend of its host. A worker
  suspended between the database reading and the check sees Gitea less far
  behind than it is.
