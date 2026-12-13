# The model proxy

A worker of `claude_code` jobs serves its containers' model calls at
`MODEL_PROXY_PORT` on its models address, in `worker/model_proxy.py`. It
checks each call, keeps the job's budget, records fenced steps, and calls
the provider with the real key ([ADR 0048](adr/0048-serve-a-claude-code-jobs-model-calls-from-its-worker.md)).

![The coding agent posts a call. The proxy checks the token, the body and the budget, writes model_request, and calls the provider. On a 200 the agent gets the status and pings. The proxy reads the whole answer, writes model_response, then sends the events.](diagrams/model-proxy-call.svg)

## The container's settings

`agent_env` sets the proxy's address, the claim's token as the key (32
random bytes, never logged), the job's model for side calls, and the CLI's
highest stream idle limit. The token is known from just before the container
is made until the claim's calls end. The real key is in no part of its body.

## One call, in order

1. Only `POST /v1/messages` and the [runtime tools](runtime-tools.md) (else 404). The token from `x-api-key` or `Authorization: Bearer`, before the body.
2. At most 2 calls in flight per claim. The body is read up to 32 MiB, within 30 s.
3. In one of the worker's 4 check processes: parse, check, bound, and build the bytes sent
   upstream. Each process runs one check, then a new one takes its place. The slot is held until the check ends, client gone or not.
4. Reserve the call's tokens, or wait for a call in flight, or refuse.
5. In a task the claim owns: the `model_request` step, then the provider.
6. A 200 event stream: 200 to the agent at once, a ping every 10 s, the whole
   answer read (up to 64 MiB), the `model_response` step, then the events.

A body is refused (400) for:

- a duplicate key, NaN or Infinity, a number literal over 100 characters or out of
  range, nesting over 32 deep, text with no UTF-8 form, or over a million commas;
- a key not in `BODY_KEYS` (the code's allowlist), context management other
  than edits whose type starts with `clear_`, or a tool not of type `custom`;
- `stream` not `true`, a `model` that is not the job's, `max_tokens` not a whole number of at least 1;
- a content block other than `text`, `tool_use`, `tool_result`, `thinking`,
  `redacted_thinking`, or `image` with a `base64` source;
- any other error in the check, logged with its type and not the body. A check fails this way once its process would hold over 896 MiB of data (heap and private mappings, about 100 MiB idle; not the stack), as a body of millions of small nested values does. The widest valid body needed 698 MiB in the worker image.

A header value outside printable ASCII is a counted 400. Upstream go only
`accept`, `user-agent`, `anthropic-version`, `anthropic-beta`, `x-app`,
`x-claude-code-session-id` and `x-stainless-*`, unchanged, and the proxy's own
`x-api-key`, `content-type` and `accept-encoding`. Of the query only `beta=true`.

## The server

| Limit | Value |
|---|---|
| Open connections | 8 from one address, 32 in all. A new one is closed at once. |
| Request headers complete | 10 s from the connection's start, or from a later request's first byte |
| An idle connection between requests | 75 s |
| An answer sent before the body was read | Closes the connection |

## The budget

The reservation is the bound of [ADR 0010](adr/0010-one-halt-path-and-a-budget-bound.md):

```text
bound    = length of the compact JSON sent upstream, without max_tokens,
           with text outside ASCII escaped + 1 per `,` and `:` in it
           + (IMAGE_BOUND - image bytes) per smaller image + 1024
used     = the job's tokens_used + tokens this claim added
           + unanswered (earlier claims) + unrecorded (this claim)
reserved = bound + max_tokens of each call in flight
```

- `IMAGE_BOUND` is 4784, the most tokens one image costs on the current models.
- The bound assumes the provider's rendering adds at most one token per
  separator. Not verified against the provider.
- A call's tokens are `input + cache_creation + cache_read + output`, or the
  sum over its `usage.iterations` when that is larger.
- `max_tokens` is lowered to what fits. A call that fits only once a call in
  flight settles waits for it. With nothing in flight it is refused.
- When `max_tokens` was lowered, a `thinking.budget_tokens` not below it waits the same way.
- Unanswered: a `model_request` with no `model_response` naming it, counted
  at its bound and `max_tokens`. The agent may send that call again itself.
- Unrecorded: a call of this claim whose `model_response` was not written.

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
| 503 | The worker stops, the claim's container ended, or the worker could not record the call or start its check. The agent may retry. | No |
| 502 | A transport error, or the provider's 200 not an event stream | No |
| Upstream's | Any status but 200: its error type, a fixed text, `retry-after`, `x-should-retry`, `request-id` | 4xx but 429 |

The 100th counted refusal of a claim fails the job: "the coding agent's
calls were refused 100 times". [Runtime tools'](runtime-tools.md#refusals) count too. Refusals
cost no tokens, so the budget alone would not end a loop of them. Each
refusal of a model call logs `model call refused`, with the job, status and error type.

None of the texts names `max_tokens` or the context length: the CLI would
retry such a call with changed values. Only an upstream 400 or 413 whose
text starts `prompt is too long` keeps that text, which the CLI acts on.

## The steps

| Step | Fields |
|---|---|
| `model_request` | `request`, `model`, `max_tokens_asked`, `max_tokens`, `input_bound`, `tokens_used`, `reserved`, `body_bytes`, `body_sha256`, `session_id`. Not the body. |
| `model_response` | `request` (its request's seq), `status`, `tokens`. A 200 adds `id`, `model`, `stop_reason`, `usage`, `unparsed`, `content`, `cut`. |

- `session_id` is the container's own header, as sent.
- An error answer, or a call that never reached the provider, is recorded
  with `error_type` and 0 tokens.
- Any other transport error, a 200 not an event stream, a cut answer or
  unknown usage (no final output count) counts the reservation, `cut: true`.
- Content that cannot be stored is replaced by `content_dropped: true`.
- An answer over 64 MiB, or a write that fails, releases nothing: the stream
  ends with an `error` event, and the reservation counts as unrecorded.

## The claim's end

- When the container has ended, the claim's calls get 10 s, then are cut.
  A cut call is recorded at its reservation while the lease holds.
- A call that fails the job or drops it ends the claim: the container is
  removed and `container_ended` says `proxy`. A lost lease writes nothing.
- A worker stop cuts the calls. The server then gets 5 s for open
  connections; [the stop grace](claude-code-jobs.md#a-worker-that-runs-them) counts it.

## End to end

`tests/integration/test_claude_code_limits.py` runs the real image on the fake provider through workers of its own: four lines 5 times each on one worker, the held answer as 5 jobs at once on 5. At `e12d881` all passed on x86-64 in [CI run 47928272853](https://github.com/sindredg/agent-runtime/actions/runs/47928272853).

- Over the budget: the fake's tokens within it and equal to `tokens_used`; no refused call sent again with a changed `max_tokens`; the job failed.
- The deadline and a cancel: every container gone within 5 s, by a poller on the database clock.
- A worker killed mid-call: the next claim counts the call it never answered.
- An answer held 330 s, past the CLI's watchdog: one request, `is_error: false`.

## Limits

- Four addresses can hold the server's 32 connections. A new one, from a later claim's container too, is closed.
- A container whose removal failed reaches the port, and can hold 8 connections, until the next
  claim or the sweep removes it. The worker goes on claiming. Its token is gone: 401 before any body.
- A claim's checks can delay another claim's by their run time.
- No request rate per claim: its budget, the refusal cap and two calls in flight bound it.
- The coding agent may send a call refused for the budget again, unchanged. The proxy refuses it at once; it costs nothing.
- The provider's 429 and 5xx pass through uncounted, and the CLI retries them, up to the deadline.
- The bound is a few times the real input: a budget is spent early.
- No PDFs, and no image or file the provider would fetch.
- A stream held past the CLI's 30 min idle cap fails. Not tried.
- The real CLI ran only on the fake's model names: a real name sent unchanged is not verified.
- The proxy is a listening surface in the worker, reached only through the [guard](claude-code-jobs.md#the-network).
