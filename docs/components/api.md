# API

The [API](../../src/runtime/api/app.py) queues jobs and streams saved events.

![A client submits a job to the API. A worker claims it from Postgres and records steps. The API streams those steps to the client.](../diagrams/component-api.svg)

[All components](../../README.md#how-it-works) · [Full-size diagram](../diagrams/component-api.svg)

## Request checks

Keep the API on `127.0.0.1`. It checks `Host` but has no authentication.

![A request without exactly one Host whose name is in API_ALLOWED_HOSTS gets 400. A write with an Origin that is not the API's own gets 403. Every other request passes both checks.](../diagrams/request-checks.svg)

[Full-size diagram](../diagrams/request-checks.svg)

- A DNS rebinding page sends its own name in `Host`. The API refuses it.
- Cross-site forms send the other site's `Origin`. A write requires an exact
  match with the request scheme and host, including port, when `Origin` is present.
  Reads rely on the browser. The API sends no CORS header.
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

- Jobs sort by database-generated UUIDv7. Transaction duration can make
  this order differ from `created_at`.
- `before=<id>` returns the jobs older than that id. The last id of a page
  asks for the next one. A page shorter than `limit` is the last.
- The list omits the spec and lease. See `GET /jobs/{id}` for both.
- For `needs_approval`, the list includes the question number, tool and reason.
  The reason may quote input.
- An insert committed after its page was read can be missed on later pages.
- Anyone with [API access](../limits.md#api) can list all jobs.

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
| 503 | The request would exceed the shared 72 MiB budget or the parser failed. A capacity refusal closes the connection. |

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

For JSON submissions and approval answers of 256 KiB or more, one
[parser process](../adr/0061-isolate-large-json-requests.md) runs at a time.
A health check can finish during parsing. Storing a large job can still delay requests.

One Linux sample at `a8f78f3` ([PR 622](https://github.com/sindredg/agent-runtime/pull/622)) added 52 bytes of resident memory per input byte
for a 3 MiB array of empty objects and 23 for a 4 MiB file, including parser startup.
Shape matters. An [earlier measurement](https://github.com/sindredg/agent-runtime/issues/465)
suggests about 2 GiB for a 72 MiB array. That estimate depends on the input and can be exceeded.

## The event stream

![The API reads the job's status and newer steps, and sends each step. After a full page it reads on at once. Otherwise, if the job is final, an end event closes the stream. If not, the API announces a new stop for approval, sends a keep-alive if no step came and a 15-second timer ran out, and waits half a second.](../diagrams/event-stream.svg)

[Full-size diagram](../diagrams/event-stream.svg)

- One statement reads status and steps. A final status covers all steps.
- The API sends one status event for a new stop in `needs_approval`, and the stream
  stays open. It looks for one after a page that is not full. A stop answered before
  that look shows only in its steps. `notification_sent` sends only a step event.
- `Last-Event-ID` or `?after=` continues a broken stream, also one a
  database error ended without `end`. `Last-Event-ID` wins when both are given ([not tested](https://github.com/sindredg/agent-runtime/issues/506)).
- At most `API_MAX_EVENT_STREAMS` (default 10) streams are open at once; the
  next gets 429. Each poll takes one of the API's 15 database connections (5
  kept, 10 on demand). The limit can be at most 10, so 5 stay for the other routes.
