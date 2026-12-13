# 0053: Cap the API's request bodies and open event streams

Status: accepted, 2026-12-12.

![A request passes the host check (400), then its body is read whole: over 72 MiB it gets 413, not in within 30 s 408. An event stream past the limit gets 429. A database error in a route gets a 500 with fixed text.](../diagrams/api-request-limits.svg)

## Context

The API read any body whole and parsed it, and served any number of event
streams. Each stream polls the database on the pool the other routes use, so
enough streams could leave approve and cancel without a connection. Only
fields were limited ([0032](0032-seed-files-up-to-8-mib.md) bounds `files`).

## Options

| Option | For | Against |
|---|---|---|
| Limits in a proxy in front of the API | No code | The stack has no proxy; a direct caller passes |
| A body cap per route | Small bodies stay small | A table to keep in step with the routes |
| One cap from the largest valid job, on every route; a stream limit under the pool | One number each, set from what the API must take | A small route also takes up to 72 MiB |

## Decision

- A body over 72 MiB is refused with 413 before any route runs: on
  `Content-Length` before a byte is read, else as it is counted. The
  largest valid job body, every character at its longest escape, is about
  71.4 MiB. A body not in within 30 s gets 408.
- At most `API_MAX_EVENT_STREAMS` streams (default 10) are open per process;
  the next gets 429. The API sets its pool to 15 connections and refuses a
  limit over 10 at start, so 5 stay for the other routes.

## Consequences

- 0032's line that the body of `POST /jobs` is not capped no longer holds.
- Whitespace, numbers or ports padded with zeros, or repeated keys can take a valid body past the cap.
- One client can hold every stream place. Parsing a body under the cap still
  costs many times its size in memory.
- Details: [API](../api.md#refusals), [the event stream](../api.md#the-event-stream).
