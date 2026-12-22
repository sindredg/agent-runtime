# Settings

Every service reads its settings from environment variables
(`src/runtime/config.py`). `docker-compose.yml` sets them for the stack and
takes only those drawn below from `.env`. The files in `compose/` read more
from it. Copy `.env.example` to start.

## From `.env` to a service

![docker-compose.yml uses these variables from .env: six settings of the worker and DOCKER_GID, its extra group, unless make sets it; six host ports; POSTGRES_PASSWORD for Postgres and migrate; APP_DATABASE_PASSWORD for migrate, the API and the worker.](../diagrams/env-settings.svg)

[Full-size diagram](../diagrams/env-settings.svg)

- `API_PORT` in `.env` is the API's host port. Inside the container the API listens on `0.0.0.0:8000`.
- The stack publishes the API on 8000, Postgres on 5432, and the fakes on 8001 to 8004, all on `127.0.0.1` only.
- The stack against the Claude API, and its settings: [The Claude API](claude-api.md).

## Worker: job and provider

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | required | `postgresql://` URL without `sslmode`, also read by `api` and `migrate`. Names the [app role](../components/database-roles.md) for `api` and `worker`. |
| `ANTHROPIC_BASE_URL` | the Claude API | Which provider to call: http or https, no login, query or fragment. The stack sets the fake provider. |
| `ANTHROPIC_API_KEY` | required | The provider key, never in a `claude_code` container. The fake accepts any value. |
| `MODEL` | required | Model for jobs that name none. With the fake provider, a scenario name. |
| `MAX_TOKENS` | 16000 | The most `max_tokens` a model call asks for |
| `LEASE_SECONDS` | 30 | How long a claim or a renewal holds a job |
| `HEARTBEAT_SECONDS` | 10 | Time between two renewals. Keep it under half the lease, or one failed renewal costs the job its lease ([issue 553](https://github.com/sindredg/agent-runtime/issues/553)). |
| `POLL_INTERVAL_SECONDS` | 1 | Wait between two looks for a job when none was found |
| `STOP_GRACE_SECONDS` | 75 | Time the worker gets after SIGTERM. Also the stack's `stop_grace_period`. |
| `WORKER_ID` | host name and process id | Stored as `lease_owner` |
| `WORKER_KINDS` | `agent` | Comma-separated job kinds this worker claims: `agent`, `claude_code`. An unknown name stops the worker at start. |
| `WORKER_ALIVE_FILE` | `/tmp/worker.alive` | Touched every 5 seconds. The compose health check reads its age. |
| `SUMMARY_TRIGGER` | unset | Input plus output tokens of a response at which the job's conversation is summarised. Unset, a job this worker starts never is. |

- A job's first model call pins its trigger. After a summary a request holds `system` and the summary, not the prompt,
  so instructions a job must keep belong in `system` ([ADR 0033](../adr/0033-summarise-a-long-conversation-as-a-step.md)).
- Once a job holds a `summary` step, no worker or API older than that step can read it.
  A worker burns a takeover on each claim; an API fails to read the job's steps.
  A worker with the trigger set does not start on a database below migration 0012.

## Worker: the issue tracker and notifications

| Variable | Default | Meaning |
|---|---|---|
| `NOTIFY_URL` | unset; the stack sets the fake receiver | Where a parked job's question is posted, exactly as given, never logged ([ADR 0029](../adr/0029-notify-from-a-row-the-park-writes.md)). Unset, none is posted. |
| `TRACKER_URL` | unset | The tracker `create_issue` talks to, for `agent` jobs and as a runtime tool for `claude_code` jobs. Unset, the tool is not offered. |
| `TRACKER_KIND` | `fake` | `fake` for the fake tracker, `gitea` for Gitea |
| `TRACKER_REPO` | unset | Gitea only: the repository, as `owner/name` |
| `TRACKER_TOKEN` | unset | Gitea only: a token with `write:issue` and `read:user`. The check counts only its user's issues. |

The [lab demo](lab-demo.md) sets these for Gitea, with one token as `TRACKER_TOKEN` and `FORGE_TOKEN`:
there the issue path holds `write:repository` too. `tests/lab` reads `LAB_GITEA_PORT` (3000) and
`LAB_GITEA_PASSWORD` (Gitea's admin; unset, a new random one each run) from the shell. Compose reads the port from `.env` too.

## Worker: workspace and sandbox

| Variable | Default | Meaning |
|---|---|---|
| `WORKSPACE_ROOT` | `/tmp/workspaces` | Parent of the job workspaces. The stack sets the shared volume at `/workspaces`. |
| `SWEEP_INTERVAL_SECONDS` | 300 | Time between two sweeps of `WORKSPACE_ROOT`, and of `claude_code` containers on workers of the kind |
| `SANDBOX_IMAGE` | unset | The image of the tool containers, with `/bin/sh` and GNU `timeout` at `/usr/bin/timeout`. Unset, `run_shell` and `list_dir` are not offered. |
| `SANDBOX_VOLUME` | required with `SANDBOX_IMAGE` | The named volume mounted at `WORKSPACE_ROOT` |
| `SANDBOX_TIMEOUT_SECONDS` | 30 | Time a sandboxed command may run. See [Sandbox](../tools/sandbox.md#time-bounds). |
| `SANDBOX_WORKSPACE_LIMIT_MIB` | 1024 | Soft size limit of a job's workspace. See [Sandbox](../tools/sandbox.md#workspace-size). |
| `SANDBOX_WORKSPACE_FILE_LIMIT` | 100000 | Files and directories a job's workspace may hold. Bounds each measurement. |
| `SANDBOX_WORKSPACE_POLL_SECONDS` | 1 | Seconds between two measurements of the workspace while a command runs |
| `GUARD_IMAGE` | unset | The image of a guard, with nftables. Read only with `SANDBOX_IMAGE`. |
| `SANDBOX_NETWORK` | set with `GUARD_IMAGE` | The Docker network the guards join. Its subnet is in the deny list. |
| `SANDBOX_DENY_NETWORKS` | required with `GUARD_IMAGE` | Comma-separated Docker network names whose subnets no scope can reach |
| `DOCKER_SOCKET` | `/var/run/docker.sock` | The Docker Engine API socket. The stack mounts the host's socket there; the long stack does not. |

- A workspace root belongs to one database: a worker removes the workspaces
  of jobs its database does not know.
- Without `GUARD_IMAGE`, a job with a scope gets an error result for each `run_shell` call.
- The stack builds `agent-runtime-sandbox:dev` and `agent-runtime-guard:dev`
  and sets both images.
- `DOCKER_GID` is the group of the host's Docker socket, added to the worker (not in the long stack).
  `make` sets it. Every compose command needs it.

## Worker: `claude_code` jobs

`WORKER_KINDS` with `claude_code` needs `CLAUDE_CODE_IMAGE`, the sandbox,
`GUARD_IMAGE` and `MODEL_PROXY_NETWORK`, or the worker does not start: [claude_code jobs](../claude-code/claude-code-jobs.md).

| Variable | Default | Meaning |
|---|---|---|
| `CLAUDE_CODE_IMAGE` | unset | The image a `claude_code` job's container runs. It must hold `/bin/sh`, `/usr/bin/tini` and GNU coreutils' `timeout` at `/usr/bin/timeout`. |
| `CLAUDE_CODE_MEMORY_MIB` | 1024 | Memory limit of the container. From 6 to 2^43 - 1: Docker takes it in bytes, as a signed 64-bit number. |
| `CLAUDE_CODE_PIDS` | 256 | Processes the container may hold. At most 4194304, the kernel's most. |
| `CLAUDE_CODE_CPUS` | 2 | CPUs the container may use. At least 0.01, at most the Docker host's, which the worker reads at its start. |
| `CLAUDE_CODE_WORKSPACE_LIMIT_MIB` | 2048 | Soft size limit of the job's workspace |
| `CLAUDE_CODE_WORKSPACE_FILE_LIMIT` | 500000 | Files and directories the job's workspace may hold |
| `CLAUDE_CODE_WORKSPACE_MEASURE_SECONDS` | 10 | Time one measurement of the workspace, or one check of the job's [skills](../claude-code/skills.md#the-check), may take. At most a day. |
| `CLAUDE_CODE_WORKSPACE_POLL_SECONDS` | 10 | Time between two measurements while the container runs. At most a day. |
| `MODEL_PROXY_NETWORK` | unset | The container's [one path](../claude-code/claude-code-jobs.md#the-network): internal, labelled `agent-runtime.models=true`, in `SANDBOX_DENY_NETWORKS`. The worker needs an IPv4 address on it. |
| `MODEL_PROXY_PORT` | 8081 | The worker's one TCP port on that network, where its [model proxy](../claude-code/model-proxy.md) listens |
| `FORGE_URL`, `FORGE_REPO`, `FORGE_TOKEN` | unset | The [forge tools'](../claude-code/forge-tools.md#what-the-operator-sets) Gitea repository and a bot's token (`write:repository`, `read:user`). All or none: a worker that claims `claude_code` stops on one or two. |
| `SKILLS_VOLUME`, `SKILLS_ROOT` | unset | The volume of [skill folders](../claude-code/skills.md) and its mount in the worker, used only with `CLAUDE_CODE_IMAGE`. One alone stops the worker, image or not. |

- The deadline rests on GNU coreutils' `timeout`, the only one tested. The
  worker checks neither `/usr/bin/timeout` nor `/usr/bin/tini` in the image.
- On a one-CPU Docker host the default `CLAUDE_CODE_CPUS` stops the worker: set 1 there.
- Measured needs: [the limits](../claude-code/claude-code-image.md#the-limits). The workspace limits are the sandbox's, raised: [its size](../claude-code/claude-code-workspace.md#its-size).
- The worker finds its own container by its hostname: give it no hostname that names another container.
- A worker whose kinds include `claude_code` does not start on a database below migration 0014.
  Neither it nor the API starts below 0013 ([the start check](../components/database-roles.md#the-start-check)).

## API, CLI and the fakes

| Variable | Read by | Default | Meaning |
|---|---|---|---|
| `DEFAULT_TOKEN_BUDGET` | api | 1000000 | For a submission without `token_budget`. At most 2^63 - 1, as a submission's. |
| `DEFAULT_TIMEOUT_SECONDS` | api | 3600 | For a submission without `timeout_seconds`. At most a week, as a submission's. |
| `API_HOST`, `API_PORT` | api | `127.0.0.1`, `8000` | Where the API listens |
| `API_ALLOWED_HOSTS` | api | `localhost,127.0.0.1` | The names a request may use in `Host`. No ports, no wildcards, no IPv6. |
| `API_MAX_EVENT_STREAMS` | api | 10 | [Event streams](../components/api.md#the-event-stream) open at once, at most 10. The next gets 429; a larger value, or `WEB_CONCURRENCY` above 1, stops the API. |
| `APP_DATABASE_PASSWORD` | migrate | required; the stack sets `runtime-app-dev` | Sets the login of `runtime_app`, the role of the API and the worker. In the stack's URLs too, so URL-safe characters only. |
| `RUNTIME_API_URL` | CLI | `http://127.0.0.1:8000` | Where the CLI finds the API |
| `RUNTIME_DATABASE_URL` | `runtime verify` | the stack's `runtime_app` on `127.0.0.1:5432` | The database whose step log it checks. The app role is enough. |
| `FAKE_SCENARIO_DIR` | fake-provider | scenarios in the package | Directory of scenario files. The long stack mounts the host's `LONG_SCENARIO_DIR` there, by default the packaged one. |
| `FAKE_TRACKER_FIRST_ISSUE` | fake-tracker | unset (numbers from 1) | The first issue number. Set, the tracker starts only if the 100,000th has its width, and gives none past it. |

## The kill runs

| Variable | Default | Meaning |
|---|---|---|
| `KILLS_PROVIDER` | `fake` | `fake` or `claude`. The make targets set it. |
| `KILLS_MODEL` | none | The model id, `claude-` then lower-case letters, digits, dots and hyphens. Required on the Claude API, refused on the fake provider. |
| `KILLS_RUNS` | 20 | Jobs with a kill at a random time |
| `KILLS_FAILPOINT_RUNS` | 5 | Jobs per failpoint |
| `KILLS_SEED` | `20261119` | Fixes each kill time as a fraction of the window |
| `KILLS_WINDOW` | measured | The window in seconds, to repeat a recorded run |
| `KILLS_TESTS` | all | A `pytest -k` selection, for a must-fail run |
| `KILLS_JOB_LIMIT` | 40 on the Claude API, none on the fake provider | Jobs one invocation may submit. On the Claude API at most 40. |
| `SWITCHED_OFF` | none | The entry of `scripts/switched_off.py` that `make switched-off` runs |
| `SWITCHED_OFF_PROVIDER` | `fake` | `claude` lets an entry of the Claude API start. Every job then costs money. |
| `SWITCHED_OFF_MODEL` | the entry's | The model of a run on the Claude API. One the entry names, or the run does not start. |

Read by the [kill runs](../testing/kill-runs.md) and the [switched-off runs](../testing/README.md#must-fail-runs),
not by a service. The switches for failure tests are on [their own page](../testing/failure-switches.md).

- A switched-off run on the kills stack sets the `KILLS_*` ones from its entry; on the Claude API it also passes on the key, and the seed to the long-job entry.
  Of the rest it passes on only `PASSED_ON` of `scripts/switched_off.py` and `UV_*`; compose reads `.env` for others.
- So a port or password moved in `.env` reaches the stack, not the tests: they get no `DATABASE_URL`, `APP_DATABASE_URL`,
  `RUNTIME_API_URL`, `RUNTIME_DATABASE_URL`, `FAKE_*_URL` or `LAB_GITEA_PORT`. It needs the default ports and passwords.
