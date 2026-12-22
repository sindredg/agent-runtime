"""Thinking blocks: how the fake signs them, and the API's check on the ones sent back.

A block's signature names what the request held before the block: `system`, `tools` and
the content of the earlier messages, and apart from these the thinking block before it.
A block sent back after a change there is refused, as the API's page on prefix checks says:
https://platform.claude.com/docs/en/build-with-claude/preserved-thinking/prefix-checks
The same request gets the same signature, so the fake's answers stay repeatable.
The text inside a block never counts: the fake sends none, and the API ignores text that is
added to an empty block. A first `system` block that starts with the CLI's attribution never
counts either: the API takes it out before it reads the prompt.
https://code.claude.com/docs/en/llm-gateway-protocol#system-prompt-attribution-block

Where the fake is more lenient than the API:
- `cache_control` is left out at every depth, even as a key of a tool's input.
- Only a message's role and content count. Neighbors of one role compare as one message,
  and a message that is empty or holds thinking alone compares as none.
- A tool with `defer_loading` never counts. The API counts one that something refers to.
- At an end of the run, one of two thinking blocks side by side may be left out. The API
  checks these together.
- A thinking block in a user message, or one with `cache_control`, passes.
- In the first thinking block sent, a change to the second half of the signature passes.

Where it differs otherwise: it checks every model name, takes no `block_binding` setting,
gives a cut, missing or made-up signature this same text, and names a block's place as sent.
It checks a block that another model signed like any other. The API drops one that the new
model cannot read. The API counts a system message, or the second of two with one role, as
part of the one before. A `redacted_thinking` or `compaction` block is content like any other
here, and a file sent by URL counts by its URL.
"""

import hashlib
import json
from collections.abc import Iterator
from typing import Any

# The API's text for a request that names no beta header, after the block's place.
BOUND_TEXT = (
    "Invalid `signature` in `thinking` block. The block is bound to a different conversation."
    " Remove the block, or set `thinking.block_binding.prefix_mismatch_behavior` to"
    ' "drop_block". That setting requires the `thinking-binding-controls-2026-08-01` value in'
    " the `anthropic-beta` header."
)
# A signature is two hashes of this length: the content before the block, then the
# signature of the thinking block before it.
HASH = 32
# How the CLI's attribution begins: its version and a mark made from the conversation.
ATTRIBUTION = "x-anthropic-billing-header:"
# What a block holds until it is signed: as long as a signature, so an estimate counts it.
UNSIGNED = "0" * (2 * HASH)


def _compared(value: Any) -> bytes:
    """What counts of a value, whatever the order of its keys."""

    def without_marks(found: dict[str, Any]) -> dict[str, Any]:
        return {name: item for name, item in found.items() if name != "cache_control"}

    # Through JSON, which goes as deep as the request's own parser.
    kept = json.loads(json.dumps(value), object_hook=without_marks)
    return json.dumps(kept, sort_keys=True).encode()


def _blocks(content: Any) -> Any:
    """A plain string is one text block, and a value that is left out is no block."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [] if content is None else content


def _system(value: Any) -> Any:
    """`system` as it counts: without the CLI's attribution where it comes first.

    The fake takes a `system` or `tools` of any shape, so another one counts as it is."""
    blocks = _blocks(value)
    first = blocks[0] if isinstance(blocks, list) and blocks else None
    text = first.get("text") if isinstance(first, dict) else None
    attributed = isinstance(text, str) and text.startswith(ATTRIBUTION)
    return blocks[1:] if attributed else blocks


def _thinking(body: dict[str, Any]) -> Iterator[tuple[str, str, str]]:
    """Each thinking block of a checked request: its place, its signature, and the one that fits."""
    tools = [] if body.get("tools") is None else body["tools"]
    if isinstance(tools, list):
        tools = [t for t in tools if not (isinstance(t, dict) and t.get("defer_loading"))]
    before = hashlib.sha256(_compared([_system(body.get("system")), tools]))
    last = ""
    for i, message in enumerate(body["messages"]):
        for j, block in enumerate(_blocks(message.get("content"))):
            if block.get("type") != "thinking":
                before.update(_compared([message["role"], block]))
                continue
            run = hashlib.sha256(_compared(last)).hexdigest()
            sent = str(block.get("signature"))
            yield f"messages.{i}.content.{j}", sent, before.hexdigest()[:HASH] + run[:HASH]
            last = sent


def sign(body: dict[str, Any], content: list[dict[str, Any]]) -> set[str]:
    """Sign the thinking blocks of an answer to `body`, in place. Returns their signatures.

    The request is read again for each block, as an answer here holds one or two."""
    signed = set()
    for position, block in enumerate(content):
        if block["type"] == "thinking":
            answer = {"role": "assistant", "content": content[: position + 1]}
            *_, (_, _, fitting) = _thinking({**body, "messages": [*body["messages"], answer]})
            block["signature"] = fitting
            signed.add(fitting)
    return signed


def signatures(body: dict[str, Any]) -> set[str]:
    """The signatures of the thinking blocks a checked request holds."""
    return {
        str(block.get("signature"))
        for message in body["messages"]
        for block in _blocks(message.get("content"))
        if block.get("type") == "thinking"
    }


def refused_block(body: dict[str, Any], stale: set[str]) -> str | None:
    """The text of the 400 for the first block that is stale or fails the check, or None."""
    first = True
    for place, sent, fitting in _thinking(body):
        # The oldest blocks may be left out, so the block before the first one is not compared.
        start_fits = len(sent) == len(fitting) and sent[:HASH] == fitting[:HASH]
        fits = start_fits if first else sent == fitting
        if sent in stale or not fits:
            return f"{place}: {BOUND_TEXT}"
        first = False
    return None
