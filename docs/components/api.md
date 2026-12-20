# API

The [API](../../src/runtime/api/app.py) queues jobs and streams saved events.

![A client submits a job to the API. A worker claims it from Postgres and records steps. The API streams those steps to the client.](../diagrams/component-api.svg)

[All components](../../README.md#how-it-works) · [Full-size diagram](../diagrams/component-api.svg)

## Request checks

Keep the API on `127.0.0.1`. It checks `Host` but has no authentication.

```mermaid
flowchart LR
    R[request] --> H{Host in<br/>API_ALLOWED_HOSTS?}
    H -->|no| X[400]
    H -->|yes| C{a change, with an Origin<br/>that is not the API's own?}
    C -->|yes| Y[403]
    C -->|no| OK[the route]
```

- A page that points its own name at 127.0.0.1 (DNS rebinding) sends that
  name in `Host`, and is refused.
- A form sent from another site's page, also one on another port of
  localhost, carries that site in `Origin`. Reads are left to the browser:
  the API sends no CORS header.
- The API's own origin is the scheme the request came in on and its `Host`.
  An `Origin` is compared whole: another scheme, a path, or a value that is
  not an origin is refused.
- Behind a proxy that ends TLS, the request comes in as http, and every
  change a browser sends gets 403. Add `FORWARDED_ALLOW_IPS` (uvicorn) to
  the `api` service's environment, set to the address the API sees the
  proxy at: in the stack not 127.0.0.1, even for a proxy on the same host.
- IPv6 addresses are not accepted as names, so `[::1]` is refused.

The check is the package `packages/allowed_hosts/`. The four fakes (`services/`)
run it too, with fixed names: their service name, `localhost` and
`127.0.0.1`. They serve no schema, Swagger UI or ReDoc page.

## Routes

| Route | Returns |
|---|---|
| `POST /jobs` | 201 and the job. The body is a [job file](../guides/usage.md#job-files). |
| `GET /?status=&limit=&before=` | The [status page](#status-page): the same list as HTML |
| `GET /jobs?status=&limit=&before=` | Jobs newest first, at most `limit` (1 to 200, default 50). [Listing jobs](#listing-jobs) |
| `GET /jobs/{id}` | The job |
| `GET /jobs/{id}/steps?after=&limit=` | Steps with `seq` above `after`, in order, at most 1000 |
| `GET /jobs/{id}/events` | The steps as server-sent events |
| `POST /jobs/{id}/approve` | The job, now `queued`, after an `approval_given` step |
| `POST /jobs/{id}/deny` | The job, now `queued`, after an `approval_denied` step |
| `POST /jobs/{id}/cancel` | 200 or 202 and the job |
| `GET /healthz` | 200 while the process serves. It does not check Postgres. |

`GET /openapi.json` is the API's schema. The status page is the API's only
HTML. FastAPI's `/docs` and `/redoc` pages are off: they load a script from a
CDN, and a script at the API's origin passes the Origin check.

## Listing jobs

- The order is by id. Ids are UUIDv7, made by the database, so newer jobs
  have larger ids. `created_at` can differ from that order by the length of
  a transaction.
- `before=<id>` returns the jobs older than that id. The last id of a page
  asks for the next one. A page shorter than `limit` is the last.
- An item has no spec and no lease; `GET /jobs/{id}` has them. A job in
  `needs_approval` has `question`: its number, tool and reason. The call's
  `input` field is left out; a reason can still quote it.
- A job inserted while a client pages can be missed: its id is made when the
  insert runs, and it is visible only once its transaction commits.
- Anyone who reaches the API can list every job. See
  [Limits](../limits.md#api).

## Status page

`GET /` shows one page of the list as HTML, with a link to each job's
steps. It takes the list's parameters and loads again every 5 s.

- It changes nothing: no form, no script. Answer and cancel with the CLI.
- A script at the API's origin would pass the Origin check. So every value
  is escaped and the Content-Security-Policy allows only the page's own
  style. The code is `src/runtime/api/page.py`.

## Refusals

| Status | When |
|---|---|
| 400 | A `Host` that is not one of the allowed names |
| 403 | A change sent with an `Origin` that is not the API's own: scheme, name and port |
| 404 | The job does not exist |
| 408 | A request body not in whole within 30 s |
| 409 | An answer the job does not wait on, or a cancel refused by the job state or a permanent database constraint |
| 413 | A request body over 72 MiB, before it is parsed ([ADR 0053](../adr/0053-cap-api-request-bodies-and-open-event-streams.md)) |
| 422 | A job id not a UUID, a parameter out of range, an unknown status or kind, an unknown field, a field the job's kind does not take, a missing question number |
| 429 | An event stream past the limit of open streams |
| 500 | A database, driver or pool error: fixed text, logged by type and SQLSTATE. Any other error, an unreachable database too: the plain 500, no server text. |
| 503 | The request would exceed the shared 72 MiB body budget. The connection closes. |

- `kind` is `agent` (the default) or `claude_code`. A `claude_code` job takes
  no `system`, `needs_approval` or `scope`, no `model` that starts with `-`,
  and no `files` path `.home` or `.runtime` or under them. See
  [claude_code jobs](../claude-code/claude-code-jobs.md). Only it takes `skills`: [Skills](../claude-code/skills.md#the-field).
- The body of approve and deny is `{"question": <seq>}`. See
  [Approval](../guides/approval.md#an-answer-names-its-question).
- The API checks each pooled connection before reuse, replacing stale connections after a database restart. It does not replay a transaction.
- What the cancel route answers: [Cancel, deadline and budget](halt.md#what-the-cancel-route-answers).
- `prompt` and `system` are limited to 1,000,000 characters each, `files` to
  8 MiB of paths and contents, 10,000 entries and 32 levels
  ([ADR 0032](../adr/0032-seed-files-up-to-8-mib.md)).
- A 422 with a list in `detail` lists at most 20 errors, with their total in
  `errors`. A list or map stops at its first bad element, unknown keys are one
  error, and a text over 1000 characters keeps its start and end.
- A client that sends a large body without `Expect: 100-continue` may see the
  connection closed instead of the 413.

The API closes connections past `MAX_CONNECTIONS` (128). Its event loop closes unfinished
headers after `HEADER_SECONDS` (10 s) from accept or, on reuse, from the first byte
once the prior request finishes. Body capacity stays held through handler exit. See [ADR 0059](../adr/0059-bound-api-connections-and-body-reservations.md).

## The event stream

```mermaid
sequenceDiagram
    participant C as client
    participant A as api
    participant D as postgres
    C->>A: GET /jobs/{id}/events
    loop until the job is final
        A->>D: status and the steps above the last seq, in one statement
        A-->>C: event step, id = seq, once per step
        opt the job stopped in needs_approval
            A-->>C: event status
        end
        opt 15 s without a step
            A-->>C: keep-alive comment
        end
    end
    A-->>C: event end, with the final status
```

- Status and steps are read in one statement. When the status is final,
  every step has been seen.
- A job that stops in `needs_approval` is not over. The stream says so once
  each time the job stops there, and stays open. A `notification_sent` step
  is sent as a step and is not a new stop.
- `Last-Event-ID` or `?after=` continues a broken stream, also one a
  database error ended without `end`. `Last-Event-ID` wins when both are given.
- At most `API_MAX_EVENT_STREAMS` (default 10) streams are open at once; the
  next gets 429. Each poll takes one of the API's 15 database connections (5
  kept, 10 on demand). The limit can be at most 10, so 5 stay for the other routes.
