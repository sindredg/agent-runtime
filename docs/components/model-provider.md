# Model provider

**The worker sends model requests.** The [runtime API](api.md) accepts
`POST /jobs` and stores the job in Postgres. A worker claims it and sends
`POST /v1/messages` to the configured provider. One job may need many
model requests.

![For agent jobs the worker uses the Anthropic Python SDK. For claude_code jobs the container calls the worker proxy with a claim token. The worker uses the real key for the Claude API.](../diagrams/component-provider.svg)

[All components](../../README.md#how-it-works) · [Full-size diagram](../diagrams/component-provider.svg)

## Two ways to reach the same provider

| Job kind | Who builds the request? | Who contacts the provider? |
|---|---|---|
| `agent` | The [Python loop](agent-loop.md) in the worker builds the conversation and tool list. | The worker's [Anthropic SDK client](../../src/runtime/provider/messages.py) sends the request and reads the response stream. |
| `claude_code` | Claude Code sends its request to the worker using a token for this claim. | The [worker's proxy](../claude-code/model-proxy.md) checks the request and budget, then sends it upstream with the provider key. |

On a successful Claude Code call, the proxy can send keep-alive pings
while it reads the response. It saves the model response in Postgres
before forwarding the answer events to Claude Code.

## Which endpoint receives the request?

| Stack | Worker sends requests to | Credentials |
|---|---|---|
| [`make up`](../../docker-compose.yml) | `http://fake-provider:8000/v1/messages` | Local test key. The provider returns scripted responses. |
| [`make up-claude`](../../compose/docker-compose.claude.yml) | `https://api.anthropic.com/v1/messages` | The worker uses `CLAUDE_API_KEY`. Calls incur charges. |

These commands configure the worker's provider. Claude Code also requires a
[worker configured for that job kind](../claude-code/claude-code-jobs.md#a-worker-that-runs-them).
Inside its container, `ANTHROPIC_BASE_URL` points at the worker's proxy
and `ANTHROPIC_API_KEY` contains the claim token.

See [Claude API setup](../guides/claude-api.md), [the proxy implementation](../../src/runtime/worker/model_proxy.py)
and [how the fake provider is checked](../testing/contract-test.md).
