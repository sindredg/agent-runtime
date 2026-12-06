# The model proxy

A worker of `claude_code` jobs serves its containers' model calls at
`MODEL_PROXY_PORT` on its models address. It checks each call, keeps the
job's token budget, records each call as fenced steps, and calls the
provider with the real key ([ADR 0048](adr/0048-serve-a-claude-code-jobs-model-calls-from-its-worker.md)).
The code is `worker/model_proxy.py`.

![The coding agent posts a call. The proxy checks the token, the body and the budget, writes model_request, and calls the provider. On a 200 the agent gets the status and pings. The proxy reads the whole answer, writes model_response, then sends the events.](diagrams/model-proxy-call.svg)

## The container's settings

| Variable | Value |
|---|---|
| `ANTHROPIC_BASE_URL` | `http://<worker's models address>:<MODEL_PROXY_PORT>` |
| `ANTHROPIC_API_KEY` | The claim's token: 32 random bytes, never logged |
| `ANTHROPIC_DEFAULT_HAIKU_MODEL`, `ANTHROPIC_SMALL_FAST_MODEL` | The job's model, so side calls pass the model check |
| `CLAUDE_STREAM_IDLE_TIMEOUT_MS` | 1800000, the CLI's highest |

The proxy knows the token from just before the container is made until the
claim's calls have ended. The real key is in no part of the container's create body.

## One call, in order

1. Only `POST /v1/messages`. Anything else gets 404.
2. The token from `x-api-key` or `Authorization: Bearer`, before the body is read.
3. At most 2 calls in flight per claim. The body is read up to 32 MiB, within 30 s.
4. In a thread: parse, check, bound, and build the bytes sent upstream.
5. Reserve the call's tokens, or wait for a call in flight, or refuse.
6. In a task the claim owns: the `model_request` step, then the provider.
7. A 200 event stream: 200 to the agent at once, a ping every 10 s, the whole
   answer read (up to 64 MiB), the `model_response` step, then the events.

A body is refused (400) for:

- a duplicate key, NaN or Infinity, nesting past Python's limit, or over a
  million commas (checked before the parse);
- `stream` not `true`, a `model` that is not the job's, `max_tokens` not a whole number of at least 1;
- `mcp_servers`, `container`, or a tool with a `type` other than `custom`;
- a content block other than `text`, `tool_use`, `tool_result`, `thinking`,
  `redacted_thinking`, or `image` with a `base64` source.

Headers go upstream as sent, except the key, hop-by-hop and encoding
headers. `anthropic-beta` passes unchanged, and of the query only `beta=true`.

## The budget

The reservation is the bound of [ADR 0010](adr/0010-one-halt-path-and-a-budget-bound.md):

```text
bound    = bytes of the body without max_tokens and image data
           + max(image bytes, IMAGE_BOUND) per image + 1024
used     = the job's tokens_used + tokens this claim added
           + unanswered (earlier claims) + unrecorded (this claim)
reserved = bound + max_tokens of each call in flight
```

- `IMAGE_BOUND` is 4784, the most tokens one image costs on the current models.
- A call's tokens are `input + cache_creation + cache_read + output`.
- `max_tokens` is lowered to what fits. A call that fits only once a call in
  flight settles waits for it. With nothing in flight it is refused.
- A `thinking.budget_tokens` not below the lowered `max_tokens` is refused.
- Unanswered: a `model_request` with no `model_response` naming it, counted
  at its bound and `max_tokens`. The agent may send that call again itself.
- Unrecorded: a call of this claim whose `model_response` was not written.

The budget refusal ends the call, not the claim. The claim ending on it is
not built: [issue 410](https://github.com/sindredg/agent-runtime/issues/410).

## Refusals

| Status | When | Counted |
|---|---|---|
| 401 | Unknown token, a lost or expired lease, or a refused `model_request` write | No |
| 400 | A body check, the budget, the deadline, a cancel | Yes |
| 413, 408 | Body over 32 MiB, or not read within 30 s | Yes |
| 429 | More than 2 calls in flight, with `retry-after: 1` | Yes |
| 503 | The worker stops, or the claim's container has ended | No |
| 502 | The provider unreachable, or its 200 not an event stream | No |
| Upstream's | Any status but 200, passed through with its body | 4xx but 429 |

The 100th counted refusal of a claim fails the job: "the coding agent's
model calls were refused 100 times". Refusals cost no tokens, so the budget
alone would not end a loop of them.

None of the texts names `max_tokens` or the context length: the CLI would
retry such a call with changed values.

## The steps

| Step | Fields |
|---|---|
| `model_request` | `request`, `model`, `max_tokens_asked`, `max_tokens`, `input_bound`, `tokens_used`, `reserved`, `body_bytes`, `body_sha256`, `session_id`. Not the body. |
| `model_response` | `request` (its request's seq), `status`, `tokens`, `cut`. A 200 adds `id`, `model`, `stop_reason`, `usage`, `unparsed`, `content`. |

- An error answer is recorded with `error_type` and 0 tokens.
- Content that cannot be stored is replaced by `content_dropped: true`.
- An answer cut short or with unknown usage counts its reservation, with `cut: true`.
- A write that fails releases nothing: the stream ends with an `error` event.

## The claim's end

- When the container has ended, the claim's calls get 10 s, then are cut.
  A cut call is recorded at its reservation while the lease holds.
- A call that fails the job or drops it ends the claim: the container is
  removed and `container_ended` says `proxy`. A lost lease writes nothing.
- A worker stop cuts the calls. The server then gets 5 s for open
  connections; [the stop grace](claude-code-jobs.md#a-worker-that-runs-them) counts it.

## Limits

- Connections that never finish their headers fill the server's 16 places.
  A hostile container can do that; then only its own job's calls get 503.
- The provider's 429 and 5xx pass through uncounted, and the CLI retries
  them. A long busy window holds the job until its deadline.
- The byte bound is a few times the real input: a budget is spent early.
- No PDFs, and no image or file the provider would fetch.
- A stream held past the CLI's 30 min idle cap fails. Not tried.
- Whether the real CLI sends the job's model name unchanged is not verified.
- The proxy is a listening surface in the worker, reached only through the
  [guard](claude-code-jobs.md#the-network).
