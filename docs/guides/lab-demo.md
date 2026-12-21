# Lab demo

`make lab` stops a worker in the middle of a call that opens an issue in
Gitea, a real issue tracker in a container. Another worker takes the job
over. Afterwards Gitea holds the issue exactly once.

![Worker 1 records its intent, opens the issue in Gitea and stops before storing the result. After its 6 s lease, worker 2 takes the job over, finds the issue by its operation id, and stores it as a recovered result.](../diagrams/lab-takeover.svg)

## Run it

```bash
make lab
```

The first run pulls Gitea 28.4.0 with Docker. The tests take about two minutes.
Teardown stops Gitea and restores the default stack. After failed setup it
stops Gitea and restores the stack only if it finds a running lab worker.
`make clean` deletes Gitea's data.

To read the issues, start Gitea again, and stop it when done:

```bash
docker compose -f docker-compose.yml -f compose/docker-compose.lab.yml up --detach --wait gitea
```

```bash
docker compose -f docker-compose.yml -f compose/docker-compose.lab.yml stop gitea
```

The repository is public: `http://127.0.0.1:3000/lab-admin/shop/issues`
needs no login.

Gitea data made before commit `12547f4` (2026-11-21) keeps the fixed admin
password of that time, which the history shows. Before starting it by hand,
run `make lab` once, which sets a new password, or `make clean`.

## The cases

| Failpoint | Where the worker stops | The check of the next worker | Then |
|---|---|---|---|
| `after_tool_ran` | Gitea has the issue. The result is not stored. | Done | The result comes from the check, marked recovered. The tool does not run. |
| `after_tool_intent` | The intent is stored. The request was never sent. | Not done | The call runs again under a new intent. |

A case passes when all of these hold:

- The failpoint fired once, and the job has a takeover.
- The job ends `succeeded`.
- Gitea's own list, read with the admin login, has exactly one new issue,
  and it names the call's operation id.
- `runtime verify` finds the job's step log intact.

A third case runs the [forge tools](../claude-code/forge-tools.md) in a lab worker, from its
`FORGE_*` settings, on a temporary workspace: one push and one pull request,
each sent twice, then each check. It passes when all of these hold:

- Gitea holds the run's branch with the pushed files, an empty one among
  them, and nothing of `.home`. The bot opens one pull request into a fresh
  base made from `main`, so older runs never count toward the lookup limit.
- The second push gets the tool's text for Gitea's 422 and the second pull
  request the one for its 409. The branch's head and `main` do not move.
- Each check answers its call's result; for a call that never ran, not done.

A fourth case opens a pull request, closes it, and opens a second one of the
same head and base. Gitea answers the closed one for the pair, and each check
still finds its own call. Gitea's lists, read a page of 1 or 5 at a time, add
up to their `X-Total-Count`.

Beside them, another user's pull request carries the marker of a call that
never ran: the list by `poster` leaves it out, in either case of the login,
and that call is not done. A third of the pair gets the tool's text for the
409. Once the head branch is deleted, Gitea closes its pull requests, and
each check still finds its call.

Last, the tool opens a pull request at the route's 64 KiB of input, in each
form Gitea may write longer. Its entry in Gitea's list is at most that input
and 8 KiB, the size a page of the check's list is set by.

The cases then close their pull requests and delete their branches.

## The setup

| Part | What it is |
|---|---|
| Gitea | The rootless image, pinned by digest. SQLite, sign-up off, published on `127.0.0.1` only. |
| Users | `lab-admin` owns the public repository `shop` and its `main`; `lab-bot` writes to it. Passwords are random, the admin's unless `LAB_GITEA_PASSWORD` is set. |
| Token | A new one for `lab-bot` on each run. It can write issues and the repository, and read its own user. |
| Workers | Two, on the fake provider. Lease 6 s, restarted when they stop themselves. |

- `tests/lab` makes the users, the repository and the token. A second run
  finds the users and the repository and keeps them, and gives an older
  repository a `main` with a first commit.
- Gitea is on its own network, which only the workers join, so it cannot
  look up Postgres, the API or the fakes by name. On Docker Desktop 4.55.0 it
  still connected to the API and Postgres by address: the engine did not
  block traffic between the two networks.
- The lab workers' deny list names both networks, so no scope of a sandboxed
  command can reach Gitea.

```mermaid
flowchart LR
    subgraph stack[agent-runtime_default]
        PG[(postgres)]
        API[api]
        FK[fake-provider,<br/>fake-tracker,<br/>fake-receiver,<br/>fake-forge]
    end
    subgraph labnet[agent-runtime_lab]
        G[Gitea]
    end
    W[workers] --- stack
    W --- labnet
    H[127.0.0.1:3000] --> G
    G -.->|by address, on<br/>Docker Desktop| stack
```

- While Gitea is up, nothing in front of it checks `Host`. A local program,
  or a page that reaches loopback, meets Gitea's own login and the public
  repository. A `LAB_GITEA_PASSWORD`, when set, must not be a public value.
- While `make lab` sets up, local users can see both passwords in the process list
  ([issue 514](https://github.com/sindredg/agent-runtime/issues/514)).
- The worker reads the token from `TRACKER_TOKEN`
  ([Settings](settings.md#worker-the-issue-tracker-and-notifications)).

## How the check finds the issue

Gitea has no field for an operation id and no idempotency key. The tool
appends the operation id as the body's last line.

The check lists the token user's issues updated since 15 minutes before the intent, and
matches that line exactly. It answers "not done" only after a whole, steady list
([ADR 0019](../adr/0019-find-a-gitea-issue-by-a-marker-line-not-by-search.md), [0054](../adr/0054-bound-the-gitea-lookup-by-the-calls-intent.md)).

## What it does not show

- One job per case, on one machine. It is a demonstration, not a rate.
- A check that runs while the request is still on its way to Gitea.
- An issue whose marker line a person edited, or wrote below. A rerun then
  opens a second issue. See [the limits of tool calls](../tools/tool-execution.md#tool-calls).
