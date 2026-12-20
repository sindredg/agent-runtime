# 0059: Bound API connections and body reservations

Status: accepted, 2026-12-20. Extends [0053](0053-cap-api-request-bodies-and-open-event-streams.md).

![Connection admission, header completion and body reservation through handler return](../diagrams/api-admission.svg)

[Full-size diagram](../diagrams/api-admission.svg)

## Context

ADR 0053 bounds one request. Concurrent requests share the same process memory.
A socket also consumes a file descriptor before the application sees headers.

## Options

Uvicorn checks its concurrency setting after headers arrive. A single body
reader would serialize small requests even when capacity was available.

## Decision

Cap admitted HTTP connections at 128 per process. Allow 10 seconds for first
headers from accept, or subsequent headers from their first byte once the
previous request finishes. Retain uvicorn's keep-alive timeout between requests.

Reserve declared body bytes before reading and other bytes before buffering
each chunk. Hold up to 72 MiB in total through handler return. Refuse requests
over the remaining capacity with 503 and close the connection.

## Consequences

Empty requests use no body capacity. The budget counts logical payload bytes.
Transport buffers, temporary copies and parsed objects also consume memory.
