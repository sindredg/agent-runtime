# 0049: Give a claude_code container one TCP port on its worker

Status: accepted, 2026-12-06. An exception to
[0009](0009-enforce-the-target-scope-in-the-network-namespace.md) for one
address and port; 0009 keeps its text.

![A claude_code container in its guard's namespace reaches the worker's one TCP port on the internal models network. Another claim and everything else are dropped and counted.](../diagrams/model-path.svg)

## Context

A `claude_code` container had no network. Its coding agent needs one model
endpoint, which the worker will serve, and nothing else.

Docker keeps one bridge network from another with firewall rules it writes
on the host ([bridge networks](https://docs.docker.com/engine/network/drivers/bridge/)).
That depends on the host's firewall setup, which the runtime does not check.
So the path is never a bare network.

## Options

| Option | For | Against |
|---|---|---|
| One internal network per claim, with a guard | Neighbours are only that claim's | A create, connect and removal per claim, a leak for the sweep, about 30 bridges per daemon |
| One internal network for all claims, with a guard | Made once by compose | Claims share a subnet: only the guards' rules keep them apart |
| A Unix socket in the workspace | No network at all | Not tried |

## Decision

- One internal network, `MODEL_PROXY_NETWORK`, with the worker on it. At its
  start the worker reads its own IPv4 address there, or refuses to start.
- Each claim gets a guard on that network, built as for a scoped call. Its
  rules: the deny list, then the worker's address and `MODEL_PROXY_PORT` over
  TCP only, then drop. The deny list holds every runtime network but this one.
- The container joins the guard's namespace. The guard is made before the
  container starts and removed after it, on every path.
- The models network is internal, labelled `agent-runtime.models=true`, and in
  `SANDBOX_DENY_NETWORKS`, or a `claude_code` worker refuses to start. Every
  worker with a guard denies each network with that label to scoped tool calls.

## Consequences

- The worker's port is a trust boundary: whatever listens there must check
  every request from a container.
- Claims are kept apart by the guards' rules, not by the network: each guard
  drops what it does not let out.
- A claim makes two containers. A guard that ends early should cut the
  network, never open it: not tested yet ([issue 406](https://github.com/sindredg/agent-runtime/issues/406)).
- The worker's address and the deny list are read once, at its start.
- A dead worker's guards keep its old address open until their containers are
  removed (deadline, takeover or sweep). Docker may give that address to
  another container: the listener's check of each claim is what holds then.
