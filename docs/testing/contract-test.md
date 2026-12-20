# The contract test

The fake provider stands in for the Claude API in every other suite. The
contract test checks that stand-in against the API itself. It needs a key,
so it is never part of CI. A recorded run starts from the Manual runs
workflow and waits for a reviewer ([ADR 0020](../adr/0020-run-recorded-kill-and-api-runs-in-a-manual-workflow.md)):

```sh
gh workflow run manual-runs.yml -f suite=contract -f provider=claude -f model=claude-haiku-5-5
```

The same run on a local machine:

```sh
make up
ANTHROPIC_API_KEY=<key> CONTRACT_MODEL=<id> uv run --frozen pytest -v --tb=short tests/contract
```

It sends nine small requests to the API, one of which is refused on purpose.

```mermaid
flowchart LR
    F[fake provider] -->|same two-turn exchange| X[raw JSON of each]
    A[Claude API] -->|same two-turn exchange| X
    X --> D1[check: everything the fake returns<br/>is in the API's answer]
    X --> D2[check: everything only the API returns<br/>is declared below]
    X --> R[.contract/time/:<br/>fake.json, api.json, api-only.txt]
```

## The summary request

One entry sends the request a worker makes for a summary
([ADR 0033](../adr/0033-summarise-a-long-conversation-as-a-step.md)): one tool call answered, then
`tool_choice: none` with the tools kept and the instruction as a text block after the last
`tool_result`. It passes when the provider accepts it and the answer is a usable summary.

Status: tested twice, on `claude-sonnet-5-5` at `e2e5e97` and `cc20e88` ([Runs](#runs)).
No run on `claude-haiku-5-5` in the table includes it.

## The one-call request

One entry sends `tool_choice` `{"type": "auto", "disable_parallel_tool_use": true}`,
which every request but a summary carries in a job with a trigger
([ADR 0037](../adr/0037-ask-for-one-tool-call-per-response-in-a-job-that-summarises.md)), and asks for two files. It passes when the
answer holds at most one tool call.

Status: tested twice, in the same runs as the summary request.

## The system message

Claude Code sends messages with the role `system` inside `messages`. One
entry sends a request with one between the turns, as text blocks, and one at
the end, as a string. It passes when the provider accepts it with a message.

Status: configured, not tested. No run with a key has included it.

## Both directions

- **Fake to API.** Every message field, usage field and block field the fake
  returns must be in the API's answer. A field the worker could rely on and
  the API never sends fails the test.
- **API to fake.** Every block type, block field, message field, usage field
  and stop reason that only the API returned must be in the list below. So
  must a response with more than one `tool_use` block. A new entry fails the
  test until it is modelled in the fake or added here with a reason.

Each run writes both raw exchanges and the API-only list to
`.contract/<time>/`, which git ignores. The Results step of the Manual runs
workflow prints `api-only.txt` only. The raw exchanges stay on the runner and
are discarded with it. A failed assert names its check. Short tracebacks show the
failing line and omit frame arguments. Exception messages still print verbatim.

Workflow tests pin the scripts from the contract invocation to job end. They
check direct references to the suite across workflows. Commands hidden inside
other scripts are outside that inventory.

That each comparison finds a difference is shown on made-up responses in
`tests/unit/test_contract_comparison.py`. Unit tests also check that the
list below and `NOT_MODELLED` hold the same entries, and run the contract
test on made-up answers that fail its asserts: none of their text is printed.

### What the fake does not model

| Entry | Why it is not modelled |
|---|---|
| `block type thinking` | The worker sends every block back unchanged. The API accepted its own `thinking` block back, also after a takeover ([API runs](../results/api.md)). |
| `tool_use block field caller` | The worker does not read it and sends the block back unchanged. |
| `more than one tool_use block in a response` | `two-calls.json` (unit tests) and `ci-triage-two-calls.json` (chaos tests) have two calls in a turn. A job with a trigger fails on them ([ADR 0037](../adr/0037-ask-for-one-tool-call-per-response-in-a-job-that-summarises.md)). |
| `message field container` | The worker does not read it. It was `null` in the run of 2026-11-19. |
| `message field diagnostics` | The worker does not read it. It was `null` in that run. |
| `message field stop_details` | Read on a refusal. A run cannot provoke one, so the field is not compared. |
| `usage field cache_creation` | The worker does not read it. It splits `cache_creation_input_tokens`, which was 0. |
| `usage field inference_geo` | The worker does not read it. It was `global`. |
| `usage field output_tokens_details` | Its `thinking_tokens` is stored when reported. It was 0, and the budget counts `output_tokens`. |
| `usage field service_tier` | The worker does not read it. It was `standard`. |
| `usage field speed` | The worker does not read it. It was `standard`. |

From a response the worker reads the id, the model, the content blocks, the
stop reason, `input_tokens`, `output_tokens`, `thinking_tokens` and, on a
refusal, `stop_details` (`src/runtime/provider/messages.py`).

## Runs

| Date | Commit | Model | Result |
|---|---|---|---|
| 2026-11-14 | `8f73f6e` | `claude-haiku-5-5` | 3 of 4. The fourth expected text before the tool call, and the model wrote none. |
| 2026-11-17 | `a27b0f8` | `claude-haiku-5-5` | 4 of 4, the comparison one way only. |
| 2026-11-19 | `adc388d` | `claude-haiku-5-5` | 4 of 5, the first two-way run. The API returned eight fields that were not declared yet. |
| 2026-11-19 | `672103b` | `claude-haiku-5-5` | 5 of 5, both ways. Nine entries only the API returned, all declared. |
| 2026-11-21 | `5a5bfa6` | `claude-haiku-5-5` | 5 of 5, both ways. The same nine entries, all declared. |
| 2026-11-29 | `e2e5e97` | `claude-sonnet-5-5` | 9 of 9: three cases on the fake and the API, both comparisons, the unknown-model error. The same nine entries, all declared. |
| 2026-11-30 | `cc20e88` | `claude-sonnet-5-5` | 9 of 9. The same nine entries, all declared. |

No log of the first two runs is kept. Three later runs on GitHub Actions:

- 2026-11-19: [44603223641](https://github.com/sindredg/agent-runtime/actions/runs/44603223641) and
  [44614433826](https://github.com/sindredg/agent-runtime/actions/runs/44614433826). Between them the eight fields were
  declared and nothing else changed.
- 2026-11-21: [44901692199](https://github.com/sindredg/agent-runtime/actions/runs/44901692199), the first since the test
  passes the key differently ([#124](https://github.com/sindredg/agent-runtime/pull/124)).

Status: tested.

The nine entries of the second run are the eight fields and `tool_use block
field caller`. It did not bring out a `thinking` block or a second
`tool_use` block: those two entries are declared from earlier jobs
([API runs](../results/api.md)).

The run of 2026-11-29 is [46247342322](https://github.com/sindredg/agent-runtime/actions/runs/46247342322),
the first with the summary and the one-call request. The run of 2026-11-30
is [46525731456](https://github.com/sindredg/agent-runtime/actions/runs/46525731456).

## What a pass does not show

- The fake was not broken and then compared with the API.
- It is one exchange of two turns with one model. A field or stop reason
  that this exchange does not bring out is not compared. `refusal` is one:
  the worker handles it and the fake can script it, and no run has shown it.
- Whole jobs against the API are a separate record:
  [Runs against the Claude API](../results/api.md).
