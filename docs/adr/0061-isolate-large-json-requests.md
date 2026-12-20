# 0061: Isolate large JSON requests

Status: accepted, 2026-12-20. Extends [0059](0059-bound-api-connections-and-body-reservations.md).

![The API answers a health check while a child parses a large submission. The job lacks a prompt and gets a 422.](../diagrams/api-parser.svg)

[Full-size diagram](../diagrams/api-parser.svg)

## Context

A small JSON object can occupy many times its wire size in memory.
Decoding a long array of them delayed even a health check on another connection.

## Options

A thread shares the interpreter lock. A process pool can retain memory
between requests. A fresh process costs a startup on each large request.

## Decision

For job submissions and approval answers, parse JSON from 256 KiB in a
fresh interpreter. Each API instance runs one parser at a time. Other large requests wait,
holding their [body reservations](0059-bound-api-connections-and-body-reservations.md).

The child returns a validated body or short diagnostics. The API allows
30 s for the exchange and 72 MiB for the reply. A parser failure returns 503.
The API waits for the child to exit before releasing its slot, even on cancellation.

## Consequences

A health check needs no parser. Large bodies can still use substantial memory.
Restoring a validated job and writing it to Postgres also take time.
See [API limits](../components/api.md#refusals).
