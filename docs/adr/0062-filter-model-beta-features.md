# 0062: Forward only known beta features

Status: accepted, 2026-12-20. Extends [0048](0048-serve-a-claude-code-jobs-model-calls-from-its-worker.md).

![A request names effort-2025-11-24 and an unknown feature. Only effort-2025-11-24 reaches the provider.](../diagrams/proxy-beta.svg)

[Full-size diagram](../diagrams/proxy-beta.svg)

## Context

A pinned model can accept additional features through `anthropic-beta`.
Forwarding the whole header lets a job opt into features the runtime has
never checked. A token budget alone cannot bound their price.

## Options

| Choice | Trade-off |
|---|---|
| Forward every name | A new client needs no proxy change. Jobs can request untested features. |
| Reject the request on an unknown name | Makes a mismatch visible. A new optional feature can block every call. |
| Forward known names | Keeps calls with optional features working. A client may miss a feature it requested. |

## Decision

The [proxy](../../src/runtime/worker/model_proxy.py) splits the header on commas,
trims ASCII spaces and keeps exact, case-sensitive matches in order. It omits
the header if none match. The list starts with seven names observed from CLI
2.1.332 on the fake provider. Review the list when changing the client.

## Consequences

A provider may refuse a request that needs a dropped feature. The proxy
cannot guarantee a price or verify support at the provider.
