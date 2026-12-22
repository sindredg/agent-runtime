# The model proxy

The proxy runs inside the [worker](../components/durability.md). For `claude_code` jobs it checks each
request, reserves tokens and uses the worker's key to call the [model provider](../components/model-provider.md).
The container gets a temporary claim token. See [model_proxy.py](../../src/runtime/worker/model_proxy.py)
and [ADR 0048](../adr/0048-serve-a-claude-code-jobs-model-calls-from-its-worker.md).

![The coding agent posts a call. The proxy checks the token, the body and the budget, writes model_request, and calls the provider. On a 200 the agent gets the status and pings. The proxy reads the whole answer, writes model_response, then sends the events.](../diagrams/model-proxy-call.svg)

[All components](../../README.md#how-it-works) · [Full-size diagram](../diagrams/model-proxy-call.svg) · [Results on the real CLI](../results/claude-code-limits.md)

## The container's settings

`agent_env` sets the proxy's address, the job's model for side calls and the CLI's highest stream idle limit.
The CLI repeats a call to a busy provider (429, 529) until the deadline, unless told not to. A call that fails in another way it retries at most 10 times, or not at all.

The key is the claim's token: 32 random bytes, never logged, known from just before the container is made
until the claim's calls end.

## One call, in order

1. Only `POST /v1/messages` and the [runtime tools](runtime-tools.md) (else 404). The token from `x-api-key` or `Authorization: Bearer`, before the body.
2. At most 2 calls in flight per claim. The body is read up to 32 MiB, within 30 s.
3. In one of the worker's 4 check processes, new for each check: parse, check, bound, and
   build the bytes sent upstream. The slot is held until the check ends, client and claim gone or not.
   The 4 hold up to 3.5 GiB of data at once, filled by a claim's 2 model and 2 tool calls.
4. Reserve the call's tokens, or wait for a call in flight, or refuse.
5. In a task the claim owns: the `model_request` step, then the provider. [When a claim ends](claim-end.md) tells how far a call still gets.
6. A 200 event stream: 200 to the agent at once, a ping every 10 s, the whole
   answer read (up to 64 MiB), the `model_response` step, then the events of a [whole answer](#a-broken-answer).

A body is refused (400) for:

- a duplicate key, NaN or Infinity, a number literal over 100 characters or out of
  range, nesting over 32 deep, text with no UTF-8 form, or over a million commas;
- a key not in `BODY_KEYS` (the code's allowlist), context management other
  than edits whose type starts with `clear_`, or a tool not of type `custom`;
- `stream` not `true`, a `model` that is not the job's, `max_tokens` not a whole number of at least 1;
- a content block other than `text`, `tool_use`, `tool_result`, `thinking`,
  `redacted_thinking`, or `image` with a `base64` source;
- any other error in the check, logged with its type and not the body. A check fails (a counted 400)
  once its process holds over 896 MiB of data (heap and private mappings, 100 MiB idle;
  not the stack), as millions of small nested values need. The widest valid body needs 698 MiB.

A header value outside printable ASCII or tab is a counted 400. The proxy forwards `accept`, `user-agent`,
`anthropic-version`, `x-app`, `x-claude-code-session-id` and `x-stainless-*`. It sets `x-api-key`,
`content-type` and `accept-encoding`. Only `beta=true` passes from the query.

For `anthropic-beta`, only known names of the last such field pass, in order. An empty result omits the header.
A call sent on without a name it had there is logged, once per claim and never with the name. CI compares the
list with a session's first calls from the pinned CLI, under three model names. See [ADR 0062](../adr/0062-filter-model-beta-features.md).

## A broken answer

![The provider's stream breaks. The proxy records the call, releases nothing and closes the connection. The coding agent sends the same call again and gets a whole answer.](../diagrams/proxy-broken-answer.svg)

A 200 with an event stream is whole when the official SDKs read its `message_stop` and do not raise, and it passes the few
stricter rules of [ADR 0063](../adr/0063-hold-back-a-broken-model-answer.md). Another is recorded with `withheld: true`
and logged once. The connection closes with no event sent, and the CLI repeats the call. Missing usage alone breaks nothing.

Ten minutes without a byte cut the call: before a status a CLI that still waits gets 502, else what arrived decides.
An answer over 64 MiB, a step that cannot be written, or a claim that [has ended](claim-end.md) by the time a broken answer is
recorded ends the stream with an `error` event instead.

## The server

It holds 8 connections from one address and 32 in all, and closes a new one at once. Request headers have 10 s, an idle connection 75 s.
It reads at most 16 KiB of a connection at a time, so a body in tiny chunks delays other jobs less. An answer sent before the whole body arrived closes the connection.

## The budget

The reservation is the bound of [ADR 0010](../adr/0010-one-halt-path-and-a-budget-bound.md):

```text
bound    = length of the compact JSON sent upstream, without max_tokens,
           with text outside ASCII escaped + 1 per `,` and `:` in it
           + (IMAGE_BOUND - image bytes) per smaller image + 1024
used     = the job's tokens_used + tokens this claim added
           + unanswered (earlier claims) + unrecorded (this claim)
reserved = bound + max_tokens of each call in flight
```

- `IMAGE_BOUND` is 4784, the most tokens one image costs on the current models.
- The bound assumes the provider's rendering adds at most one token per separator. Not verified against
  the provider. It is a few times the real input, so a budget is spent early.
- A call's tokens are `input + cache_creation + cache_read + output`, or the
  sum over its `usage.iterations` when that is larger.
- `max_tokens` is lowered to what fits, above a `thinking.budget_tokens`. A call that fits only once
  a call in flight settles waits for it. With nothing in flight it is refused.
- Unanswered: a `model_request` with no `model_response` naming it, counted at its bound and `max_tokens`. The agent may send that call again.
- Unrecorded: a call of this claim that was sent and whose `model_response` was not written.

A budget refusal ends the claim: every later call is refused, the container goes,
`container_ended` says `budget`, and the job fails with the budget reason. Whatever
else ends the claim at that moment, the budget decides, unless the lease or store is lost.

## Refusals

| Status | When | Counted |
|---|---|---|
| 401 | Unknown token, a lost or expired lease, or a refused `model_request` write | No |
| 400 | A body check, the budget, the deadline, a cancel | Yes |
| 413, 408 | Body over 32 MiB, or not read within 30 s | Yes |
| 429 | More than 2 calls in flight, with `retry-after: 1` | Yes |
| 503 | The worker stops, another call failed the claim, or the container ended. Or the body reached no check process, or the call's step was not written. | No |
| 502 | A transport error, or the provider's 200 not an event stream | No |
| Upstream's | Any status but 200: its error type, a fixed text, `retry-after`, `request-id`, `x-should-retry` (`false` for a spend cap) | 4xx but 429 |

The 100th counted refusal fails the job. Model and [tool](runtime-tools.md#refusals) refusal logs share 100 lines per claim,
then one suppression notice. `model call refused` gives job, status and error type.
A budget refusal and up to five retries also get budget diagnostics. Later unread retries go unlogged.

The texts are fixed but for an unknown body key, quoted if printable and at most 256 characters ([ADR 0058](../adr/0058-name-the-model-proxys-refusals-among-the-runtimes-text-in-a-conversation.md)).
None names `max_tokens` or the context length: the CLI would retry such a call with changed values.

The CLI acts on two refusals of upstream's. A 400 or 413 whose text starts `prompt is too long` keeps that text. A 400 for a
refused thinking block says `capability_rejected: thinking_signature` ([ADR 0065](../adr/0065-name-a-refused-thinking-block-to-the-coding-agent.md)).

## The steps

| Step | Fields |
|---|---|
| `model_request` | `request`, `model`, `max_tokens_asked`, `max_tokens`, `input_bound`, `tokens_used`, `reserved`, `body_bytes`, `body_sha256`, `session_id`. Not the body. |
| `model_response` | `request` (its request's seq), `status`, `tokens`. A 200 adds `id`, `model`, `stop_reason`, `usage`, `unparsed`, `content`, `cut`, and `withheld` if broken. |

- `session_id` is the container's own `x-claude-code-session-id` header, kept if printable and at most 256 characters.
- A status other than 200, or a call that never reached the provider, is recorded with `error_type` and 0 tokens.
- Any other call that ends before a status, a 200 not an event stream, or unknown usage (no final output count) counts the reservation, `cut: true`.
- Content that cannot be stored at its depth in the step is replaced by `content_dropped: true`. Its usage still counts.
- An answer over 64 MiB, or a write that fails, releases nothing: the stream ends with an `error` event, and the reservation counts as unrecorded.

## The claim's end

- [When a claim ends](claim-end.md) says what becomes of each call.
- A call that fails the job or drops it ends the claim: the container is removed and `container_ended` says `proxy`.
- After a worker stop the server gets 5 s for open connections. [The stop grace](claude-code-jobs.md#a-worker-that-runs-them) counts it.

## Limits

- Four addresses can hold the server's 32 connections. A new one, from a later claim's container too, is closed.
- A container whose removal failed reaches the port, and can hold 8 connections, until the next
  claim or the sweep removes it. The worker goes on claiming. Its token is gone: 401 before any body.
- No request rate per claim: its budget, the refusal cap and two calls in flight bound it.
- All claims share the 4 check processes. One claim's checks can delay another's, and a process that dies
  refuses every check that was waiting ([issue 413](https://github.com/sindredg/agent-runtime/issues/413)).
- The provider's 429 and 5xx pass through uncounted. One that stays away, or fails otherwise than with 429
  or 529, for longer than the CLI's retries fails the job: about 3 minutes in one probe.
- CI runs whole sessions of the real CLI under the fake's model names only. Under three real names it sees the first calls.
- One check passed on the Claude API ([run 48140097443](https://github.com/sindredg/agent-runtime/actions/runs/48140097443), `3019b1e`). The proxy has changed since.
- The proxy is a listening surface in the worker, reached only through the [guard](claude-code-jobs.md#the-network).
