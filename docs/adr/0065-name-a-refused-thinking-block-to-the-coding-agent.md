# 0065: Name a refused thinking block to the coding agent

Status: accepted, 2026-12-22. Extends [0048](0048-serve-a-claude-code-jobs-model-calls-from-its-worker.md).

![The coding agent sends a call with a thinking block and the provider refuses the block with a 400. The proxy records it at 0 tokens and answers 400 with its own text. The coding agent sends the call again without its earlier thinking and gets an answer.](../diagrams/proxy-refused-thinking.svg)

[Full-size diagram](../diagrams/proxy-refused-thinking.svg)

## Context

A newer model ties each thinking block to the conversation before it. The provider can refuse a call that sends one
back after [a change there](https://platform.claude.com/docs/en/build-with-claude/preserved-thinking/prefix-checks).

The coding agent's CLI knows that refusal by its text and leaves the older thinking out. The proxy replaced the text,
as a provider's text may name the account. In probes on the fake provider the CLI then moved its system message, which
made every older block invalid, and the job failed after four 400s.

## Options

| Choice | Trade-off |
|---|---|
| Keep the one fixed text | No change. One refused block ends the job. |
| Pass the provider's text | The CLI knows it. The text can go on to say what changed, in words that are not fixed. |
| Take the thinking out in the proxy | No refused call reaches the CLI. The proxy then rewrites conversations, and the CLI sends the block again each time. |
| Answer with the CLI's token for it | Nothing of the provider's message passes. The proxy has to know the refusal by its text. |

## Decision

The [proxy](../../src/runtime/worker/model_proxy.py) answers such a 400 with `capability_rejected: thinking_signature`.
The CLI's documentation gives [this token](https://code.claude.com/docs/en/llm-gateway-protocol#automatic-retry-and-error-forwarding)
to a gateway that rewrites error texts.

The refusal has no error code. The proxy looks for five texts in the message of a 400, in any case:

- `bound to a different conversation`, the only part the provider says to match
- ``Invalid `signature` in `thinking` block``, for a signature that was cut or changed
- `.thinking.signature: Field required`, for one that is missing
- `blocks in the latest assistant message cannot be modified`, for a block that was changed, moved or left out
- ``Invalid `data` in `redacted_thinking` block``

They come from the provider's [list of errors](https://platform.claude.com/docs/en/build-with-claude/thinking-troubleshooting#errors)
and the CLI's [own](https://code.claude.com/docs/en/errors#invalid-data-in-redacted-thinking-block). All are about thinking that is
sent back. The CLI sees the token alone: in the tests its next call held no thinking. The page that gives the token names only
the first text.

The rest stays: the status, the passed headers, a counted refusal, and a step with the error type and 0 tokens.

## Consequences

- The coding agent loses its earlier thinking for the rest of the session. Thinking after that is kept.
- If the provider words such a refusal differently, the job fails as before. So it does for a 400 of another kind, such as
  one for a thinking block in a user message.
- The words around a text can change, so it counts anywhere in the message. A 400 of another kind that quotes one gets the token
  too: a CLI with earlier thinking then drops it and sends that call once more.
- The fake provider's refusal holds the first two texts and is tested on the real CLI. The other three are tested at the proxy alone:
  that the CLI's next call is then accepted was not seen for them.
- No text of the provider's is added to those of [0058](0058-name-the-model-proxys-refusals-among-the-runtimes-text-in-a-conversation.md).
- The fake provider now signs thinking blocks and refuses one after a change. This refusal was not seen on the Claude API through the proxy.
- The retry is the CLI's own behavior. Check it again when its version moves.
