# 0053: Cap the API's request bodies and open event streams

Status: accepted, 2026-12-12.

![A request passes the Host and Origin check (400 or 403), then its body is read whole before any route: over 72 MiB it gets 413, not in within 30 s 408. In the route, an event stream past API_MAX_EVENT_STREAMS gets 429, and a database error gets a 500 with fixed text.](../diagrams/api-request-limits.svg)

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
  limit over 10 at start, so 5 stay for the other routes. It runs as one
  process: `WEB_CONCURRENCY` above 1 stops it at start.

## Consequences

- 0032's line that the body of `POST /jobs` is not capped no longer holds.
- Whitespace, numbers or ports padded with zeros, or repeated keys can take a valid body past the cap.
- The 30 s is for the whole body: one at its limits needs about 20 Mbit/s, and a
  slower client gets 408.
- One client can hold every stream place. Parsing a body under the cap still
  costs many times its size in memory.
- Details: [API](../components/api.md#refusals), [the event stream](../components/api.md#the-event-stream).
