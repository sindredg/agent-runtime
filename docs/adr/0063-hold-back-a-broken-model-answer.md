# 0063: Hold back a broken model answer

Status: accepted, 2026-12-22. Extends [0048](0048-serve-a-claude-code-jobs-model-calls-from-its-worker.md).

![The provider's stream breaks. The proxy records the call, releases nothing and closes the connection. The coding agent sends the same call again and gets a whole answer.](../diagrams/proxy-broken-answer.svg)

[Full-size diagram](../diagrams/proxy-broken-answer.svg)

## Context

The proxy reads a whole answer and records it before it releases it. An answer that broke off was
released as it came. The coding agent's CLI then asks again without streaming, the proxy refuses such a
call, and the job fails for good. One `error` event in an answer was enough.

A provider that stays busy ends a job too: the CLI gives up after its default retries, in about three minutes.

## Options

| Choice | Trade-off |
|---|---|
| Release it as it came | No change. A cut thinking block also stays in the conversation, where the provider can refuse it later. |
| Accept calls without streaming | The CLI's own way out works. It needs a second answer format, and the cut block still stays. |
| Hold back every answer whose usage is unknown | One rule for both. A provider that leaves out the usage then makes a job repeat every call until it fails. |
| Hold back only an answer that is not whole | The CLI sends the same call again. A try without readable usage counts its reservation. |

## Decision

An answer is a 200 with an event stream. It is whole when the provider's official SDKs read its `message_stop` and
do not raise. They raise on:

- an `error` event
- data that is not JSON
- bytes that are not UTF-8 (the SDK for Python)

The [proxy](../../src/runtime/worker/model_proxy.py) is a little stricter: for example, data has to be an object
and an error counts under any name. It records any other answer with `withheld: true`, sends no event of it and closes the
connection. To the CLI that is a lost connection, which it answers with the same call.

Three cases end with the proxy's own `error` event, as before, and may end the job: an answer over 64 MiB, a record
that cannot be written, and a call that the claim's end cuts. So does a broken answer whose claim ended before the
record was written: record and charge stay, and the connection is not closed early.

A provider that sends no byte for 600 s, the official SDK's limit, is cut off. After the 200 the answer is judged by
what had arrived. Before it, a client that still waits gets 502. A provider's `ping` counts as a byte.

| `CLAUDE_CODE_` setting | Why |
|---|---|
| `RETRY_WATCHDOG=1` | The CLI retries [429 and 529](https://code.claude.com/docs/en/env-vars) until the job's deadline, unless the answer says not to. |
| `MAX_RETRIES=10` | The watchdog raises the limit for [other errors it retries to 300](https://code.claude.com/docs/en/errors#tune-retry-behavior). Ten is the CLI's own default. |
| `DISABLE_NONSTREAMING_FALLBACK=1` | The proxy refuses a call without streaming, and that refusal would hide the real error. |

A 429 for a spend cap gets `x-should-retry: false` from the proxy. Waiting does not lift the cap, and the CLI does
not see the code that tells it from other 429s.

## Consequences

- A held-back answer counts its usage only when its `message_stop` came and the counts can be read. Otherwise its
  reservation counts, `max_tokens` included. If every answer to one call breaks, the CLI gives up after at most 11 tries,
  earlier at the job's budget or deadline.
- Data that is not JSON, such as `NaN` or a byte order mark in it, is left out of the usage. The reservation counts when no
  usable final output count is left. Events with lone CR line ends are now read.
- An event that the SDKs skip, such as a `ping` or one cut before its end, still counts for the usage, a `message_stop` too.
  The provider is not known to send usage in any of these ways.
- A job on a busy provider holds its place in the worker until the provider answers or refuses a retry, or until its deadline.
- The retry is the CLI's own behavior. Check these rules again when its version moves.
