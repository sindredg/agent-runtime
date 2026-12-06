# 0048: Serve a claude_code job's model calls from its worker

Status: accepted, 2026-12-06. Applies the budget bound of
[0010](0010-one-halt-path-and-a-budget-bound.md) to `claude_code` jobs.

![The coding agent sends its calls with the claim's token to the model proxy in its worker. The proxy checks them, writes fenced steps, and calls the provider with the real key.](../diagrams/model-proxy-place.svg)

## Context

The coding agent calls the model itself. With the provider key it could
spend past the budget and the deadline, and leave no record. Its one path
leads to a port on its worker ([0049](0049-give-a-claude-code-container-one-tcp-port-on-its-worker.md)).
The CLI takes a gateway by URL and key ([gateway protocol](https://code.claude.com/docs/en/llm-gateway-protocol)).

## Options

| Option | For | Against |
|---|---|---|
| A proxy in the worker | Holds the claim's lease, halt and step writer | A listening surface in the worker |
| A gateway product, such as LiteLLM | Built | The fenced write needs a plugin in a foreign process |
| The key in the container | Nothing to build | No budget, no record, the key exposed |

## Decision

- The worker serves `POST /v1/messages` on its models address. Each claim
  gets a random token in the container's `ANTHROPIC_API_KEY`.
- The token is checked before the body. The body is parsed and checked in
  a pool of processes: an allowlist of keys, the job's model, streaming, custom
  tools only, context edits that clear only, and an allowlist of content
  blocks. A `url` or `file` source and a `document` are refused.
- The server caps open connections per address and in all, and closes a
  connection whose request headers are late.
- Before a call its tokens are reserved: as its input bound, the length of
  the JSON sent upstream plus one per `,` and `:`, images at `IMAGE_BOUND`
  tokens each; plus `max_tokens`. Spent tokens count cache tokens, calls in
  flight, and calls with no recorded answer.
- A fenced `model_request` step comes before the call, and a fenced
  `model_response` after the whole answer. Only then are its events sent;
  the agent gets pings meanwhile.

## Consequences

- The bound is a few times the real input: a budget is spent early, never
  passed. An answer the agent never got still counts.
- The bound assumes the provider's rendering adds at most one token per
  separator. Not verified against the provider.
- No PDFs and no media the provider would fetch.
- A stream held past the CLI's 30 min idle cap fails. Not tried.
- The model name the CLI sends is checked as the job's model. Whether the
  real CLI sends it unchanged is not verified.
