# 0041: Let the fake pick a turn by its last call

Status: accepted, 2026-12-03.

![A resumed request holds a system message, two calls the fake issued, a result whose outcome is unknown, an assistant message the client adds itself, and the prompt again. The count gives turn 3 and skips the Write turn. The last issued call gives turn 2.](../diagrams/resume-turn.svg)

## Context

The fake picks a turn by the number of assistant messages in the request
([ADR 0003](0003-official-sdk-and-a-wire-compatible-fake.md)). Claude Code,
resumed after a kill during a tool call, answers that call with "outcome
unknown" and then adds an assistant message of its own. The count moves one
turn on, and a scripted turn is never served.

## Options

| Option | For | Against |
|---|---|---|
| Count assistant messages, as now | Every scenario uses it. | An assistant message the client adds skips a turn. |
| Skip a known text, such as "No response requested." | A small change. | Rests on one client's wording, which can change in any release. |
| The turn after the last call the fake issued | Reads only ids the fake wrote. A resent request gets the same turn. | A turn without a call leaves no id, so only the last turn may be text. |
| A marker in the prompt | Works for text turns too. | The client writes the prompt once per session. It cannot name each turn. |

## Decision

- A scenario field `turn_from` picks the rule. `assistant_count` stays the
  default. `last_call` picks one more than the highest turn in a
  `toolu_fake_<scenario>_<turn>_<block>` id of the request's assistant
  messages, or 0 when there is none.
- Only the scenario's own ids count, matched whole. Other assistant
  content and ids of another scenario move nothing.
- A `last_call` scenario fails to load when a turn but the last has no
  tool call, or when it has a summary.
- Messages with the role `system` are left out of both rules and of the
  order and pairing checks. They hold text only.

## Consequences

- Opt-in: every existing scenario answers as before.
- In a `last_call` scenario only the last turn may be text.
- Summaries and `last_call` do not combine. The summary markers count from
  the assistant count.
