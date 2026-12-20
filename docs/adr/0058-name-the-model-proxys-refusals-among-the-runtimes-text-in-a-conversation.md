# 0058: Name the model proxy's refusals among the runtime's text in a conversation

Status: accepted, 2026-12-19. Adds to one line of
[0046](0046-an-execution-layer-for-skill-based-agents-not-an-agent-framework.md#consequences).

![The coding agent posts calls. The proxy answers a refused call with a 400 that names the budget, the deadline or a cancel, and some calls with a 503, such as one during the claim's end. Once a 200 was sent, a call it cannot finish ends with an error event.](../diagrams/model-proxy-refusals.svg)

## Context

0046 lists where the runtime writes into a conversation: a tool call's
result, with its fixed texts for a denied or failed call, the summary of
kind `agent`, and the line that resumes a `claude_code` session. It says no
more are added.

The [model proxy](../claude-code/model-proxy.md), built after it, answers a call it
refuses with a fixed text the coding agent reads. The texts name the token
budget, the deadline, a cancel or the claim's end. They are the kind of text
a failed tool call gets, and no record names them.

## Options

| Option | For | Against |
|---|---|---|
| A. Name the proxy's fixed texts in the list | The list matches the code. The agent learns why a call failed. | The list grows by one place. |
| B. Answer with a status and no text | Nothing of the runtime's in the conversation | A 400 is the answer for a body check, the budget, the deadline and a cancel: the agent cannot tell them apart. |
| C. Leave the list until a later review | No change now | The record is wrong until then. |

## Decision

Option A. The proxy's answers to a call it refuses or cannot finish are a
fourth place: its status and error texts, and the stream's `error` event.
Each is a fixed text in `model_proxy.py`, names a limit, or quotes a key
the call's own body set, if printable and at most 256 characters.

## Consequences

- A new refusal text of the proxy stays fixed, or quotes only the call's own
  body, cut short. No message of the provider's but one that starts `prompt is too long`
  ([model proxy](../claude-code/model-proxy.md#refusals)).
- 0046's "no more are added" holds for every other place.
