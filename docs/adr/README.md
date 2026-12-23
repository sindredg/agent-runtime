# Decision records

One record per real decision: context, options, decision, consequences. An
accepted record keeps its text. A change is a new record.

## How a worker takes over a job

![Recovery decisions in reading order: claim the job (0002), fence the old worker’s writes (0004), and handle a tool call with no result (0005).](../diagrams/recovery-decisions.svg)

Read [the queue](0002-postgres-as-the-job-queue.md),
[the write fence](0004-fence-writes-with-the-lease-epoch-and-a-row-lock.md) and
[interrupted tool calls](0005-rerun-an-interrupted-tool-call-only-when-it-is-safe.md) in that order.

## All records

| Record | Decision | Built |
|---|---|---|
| [0001](0001-build-durability-on-postgres.md) | Build job durability on Postgres instead of adopting a workflow engine | Yes |
| [0002](0002-postgres-as-the-job-queue.md) | Use Postgres as the job queue | Yes |
| [0003](0003-official-sdk-and-a-wire-compatible-fake.md) | Call the model through the official SDK, and test against a fake that speaks the same wire format | Yes. Extended by [0041](0041-let-the-fake-pick-a-turn-by-its-last-call.md). |
| [0004](0004-fence-writes-with-the-lease-epoch-and-a-row-lock.md) | Fence a worker's writes with the lease epoch and a row lock, and accept one gap | Yes |
| [0005](0005-rerun-an-interrupted-tool-call-only-when-it-is-safe.md) | Rerun an interrupted tool call only when that is known to be safe. Otherwise ask a person. | Yes |
| [0006](0006-count-takeovers-apart-from-claims.md) | Count takeovers apart from claims, and release the job when a worker is told to stop | Yes |
| [0007](0007-security-agents-and-owasp-apts-as-the-yardstick.md) | Build for security agents, and measure the controls against OWASP APTS | [The APTS table](../security/apts.md). Narrowed by [0035](0035-prove-the-runtime-on-defensive-jobs-over-synthetic-data-first.md), widened by [0040](0040-run-claude-code-as-a-durable-job-kind.md). |
| [0008](0008-run-each-tool-call-in-its-own-container.md) | Run each tool call in its own container, started by the worker | For `run_shell` and `list_dir`, extended by [0045](0045-let-a-sandboxed-process-change-only-its-own-scheduling.md) and [0047](0047-give-timeout-no-write-that-can-block-its-deadline.md). Not for `claude_code` jobs: [0042](0042-run-a-claude-code-job-in-one-container-per-claim.md). |
| [0009](0009-enforce-the-target-scope-in-the-network-namespace.md) | Enforce a job's target scope in the network namespace of its tools | For `run_shell`. One exception for `claude_code`: [0049](0049-give-a-claude-code-container-one-tcp-port-on-its-worker.md). |
| [0010](0010-one-halt-path-and-a-budget-bound.md) | Halt a job through one path, and bound a model call's tokens before it is sent | Yes |
| [0011](0011-ask-a-person-before-a-risky-tool-call.md) | Ask a person before a risky tool call runs | Yes |
| [0012](0012-an-answer-names-its-question.md) | An answer names the question it answers | Yes |
| [0013](0013-chain-the-step-log-and-split-the-database-roles.md) | Chain the step log with a hash, and write it as a role that cannot switch the chain off | [The two roles](../components/database-roles.md), [the chain](../components/step-log-chain.md) and `runtime verify` |
| [0014](0014-limit-a-jobs-workspace-with-a-watcher.md) | Limit a job's workspace with a watcher, and accept an overshoot | [Yes](../tools/sandbox.md#workspace-size) |
| [0015](0015-keep-the-chains-trigger-to-the-owner-and-the-steps-table.md) | Keep the chain's trigger to the owner and the steps table | Yes |
| [0016](0016-verify-reads-the-database-not-the-api.md) | `runtime verify` reads the database, not the API | Yes |
| [0017](0017-bound-the-workspace-walk-and-state-what-it-cannot-see.md) | Bound the workspace walk, and state what it cannot see | Yes |
| [0018](0018-wait-out-a-busy-provider-in-the-waiting-status.md) | Wait out a busy provider in the `waiting` status | [Yes](../components/backoff.md), for one worker and with no shared limiter. One point changed by [0030](0030-wait-out-a-provider-error-up-to-a-cap.md). |
| [0019](0019-find-a-gitea-issue-by-a-marker-line-not-by-search.md) | Find a Gitea issue by a marker line, not by search | [Yes](../guides/lab-demo.md), in the lab demo. The list is bounded by the call's intent since [0054](0054-bound-the-gitea-lookup-by-the-calls-intent.md). |
| [0020](0020-run-recorded-kill-and-api-runs-in-a-manual-workflow.md) | Run recorded kill runs and API runs in a manual workflow | [Yes](../results/kill-runs.md#runs), run on the fake provider and three models |
| [0021](0021-run-switched-off-runs-from-a-reviewed-list.md) | Run switched-off runs from a reviewed list in the Manual runs workflow | Yes, [the entries and their runs](../results/switched-off.md) |
| [0022](0022-run-switched-off-entries-on-the-claude-api-from-the-list.md) | Run switched-off entries on the Claude API from the reviewed list | Yes, [run once](../results/kill-runs.md#with-the-stored-signature-changed) on `claude-fable-5-2` |
| [0023](0023-a-running-job-has-a-lease.md) | A `running` job has a lease, and the database refuses one without | Yes, migration 0009 |
| [0025](0025-a-tool-in-the-worker-names-how-long-its-request-can-arrive.md) | A tool in the worker names how long its request can still arrive, and a takeover waits that long | [Yes](../tools/interrupted-calls.md#before-the-decision-a-tool-in-the-worker), for `create_issue` |
| [0026](0026-python-on-asyncio-with-the-sql-written-out.md) | Write the runtime in Python on asyncio, with the SQL written out | Yes |
| [0027](0027-an-api-without-authentication-on-localhost.md) | The API has no authentication and answers on localhost only | Yes |
| [0028](0028-send-the-whole-conversation-and-fail-past-the-context-window.md) | Send the whole conversation every time, and fail a job that outgrows the context window | Yes. Amended by [0033](0033-summarise-a-long-conversation-as-a-step.md). |
| [0029](0029-notify-from-a-row-the-park-writes.md) | A parked job notifies from a row its park writes, at least once | Yes |
| [0030](0030-wait-out-a-provider-error-up-to-a-cap.md) | Wait out a provider error that may pass, up to a cap. Extends 0018. | [Yes](../components/backoff.md#the-caps) |
| [0031](0031-stop-a-job-that-repeats-one-call-with-the-same-result.md) | Stop a job that repeats one call with the same result five times in a row | [Yes](../components/halt.md#a-job-that-repeats-itself) |
| [0032](0032-seed-files-up-to-8-mib.md) | Seed a job's workspace with up to 8 MiB of files, the same limit for every job | Yes |
| [0033](0033-summarise-a-long-conversation-as-a-step.md) | Summarise a long conversation as a step and start the next context window from it. Amends 0028. | Yes, migration 0012, off unless `SUMMARY_TRIGGER` is set. Extended by [0037](0037-ask-for-one-tool-call-per-response-in-a-job-that-summarises.md). |
| [0034](0034-judge-a-keyed-long-job-entry-by-a-control-and-an-edited-job.md) | Judge a keyed long-job entry by a control job and an edited job. Extends 0022. | Yes, amended by [0036](0036-judge-a-leak-first-and-require-the-edited-job-to-finish.md). The token bound is set since, and [the entry ran](../results/long-job-real-model.md). |
| [0035](0035-prove-the-runtime-on-defensive-jobs-over-synthetic-data-first.md) | Prove the runtime on defensive jobs over synthetic data first. Narrows 0007. | The access review: [generator](../testing/access-review.md) and [grader](../testing/long-job-grader.md). The log investigation is planned. |
| [0036](0036-judge-a-leak-first-and-require-the-edited-job-to-finish.md) | Judge a leak of the job's answers first, and require the edited job to run to its end. Amends 0034. | Yes. |
| [0037](0037-ask-for-one-tool-call-per-response-in-a-job-that-summarises.md) | Ask for one tool call per response in a job with a summary trigger, and fail a response with more. Extends 0033. | Yes. Its bound for the summary request is corrected by [0038](0038-size-the-long-job-trigger-so-no-request-passes-100k-tokens.md). |
| [0038](0038-size-the-long-job-trigger-so-no-request-passes-100k-tokens.md) | Size the keyed long job's trigger at 32,000 so no request passes 100,000 tokens. Corrects 0037's bound. | Yes, in the long-job suite's numbers. |
| [0039](0039-judge-the-intent-write-entry-of-the-kill-runs-by-its-duplicates.md) | Judge the intent-write entry of the kill runs by its duplicates, at 3 of 5. Extends 0022. | Yes, two entries, both [run from `main`](../results/kill-runs.md#with-the-intent-write-switched-off). |
| [0040](0040-run-claude-code-as-a-durable-job-kind.md) | Run Claude Code as a durable job kind, and build apps with it first. Widens 0007; its line on skills is changed by [0046](0046-an-execution-layer-for-skill-based-agents-not-an-agent-framework.md). | Yes, [run by tests only](../limits.md#not-built): the container per claim, [0042](0042-run-a-claude-code-job-in-one-container-per-claim.md), the model proxy, [0048](0048-serve-a-claude-code-jobs-model-calls-from-its-worker.md), skills, [0050](0050-mount-a-jobs-skills-read-only-at-the-managed-skills-location.md), runtime tools, [0051](0051-offer-runtime-tools-on-the-model-port-keyed-by-content.md), pushes and pull requests, [0052](0052-push-a-workspace-as-one-commit-through-the-forges-files-api.md). |
| [0041](0041-let-the-fake-pick-a-turn-by-its-last-call.md) | Let a scenario pick its turn after the last tool call the fake issued. Extends 0003. | Yes, opt-in per scenario (`turn_from`). |
| [0042](0042-run-a-claude-code-job-in-one-container-per-claim.md) | Run a `claude_code` job in one container per claim, removed by its worker. Replaces 0008, and the stop of 0006 and 0010, for this kind. | [Yes](../claude-code/claude-code-jobs.md), tested with a stand-in and with [the real image](../results/claude-code-kills.md). The sweep and the watcher: [0043](0043-sweep-a-claude-code-jobs-containers-by-the-database-and-watch-its-workspace.md); the processes: [0044](0044-run-timeout-as-pid-1-with-tini-below-it-in-a-claude-code-container.md). |
| [0043](0043-sweep-a-claude-code-jobs-containers-by-the-database-and-watch-its-workspace.md) | Sweep a `claude_code` job's containers by the database's status and epoch, and watch its workspace. Extends 0042 and 0014. | [Yes](../claude-code/claude-code-jobs.md#cleanup), with a stand-in for the coding agent. |
| [0044](0044-run-timeout-as-pid-1-with-tini-below-it-in-a-claude-code-container.md) | Run `timeout` as PID 1 of a `claude_code` container, with `tini -s` below it, and set the agent's flags. Changes one line each of 0042, 0045 and 0047. | [Yes](../claude-code/claude-code-image.md), tested with the real command line. |
| [0045](0045-let-a-sandboxed-process-change-only-its-own-scheduling.md) | Let a sandboxed process change only its own scheduling: Docker's seccomp profile with scheduling calls on the caller only, no core scheduling. Extends 0008. | [Yes](../tools/sandbox.md#why-the-command-cannot-stop-its-own-timeout), for tool calls. A `claude_code` body carries it too; changed for `claude_code` by [0044](0044-run-timeout-as-pid-1-with-tini-below-it-in-a-claude-code-container.md). |
| [0046](0046-an-execution-layer-for-skill-based-agents-not-an-agent-framework.md) | The runtime is an execution layer for skill-based agents, not an agent framework. Changes how 0040 handles skills. | In part: the core, the model proxy, the skill in the job, [0050](0050-mount-a-jobs-skills-read-only-at-the-managed-skills-location.md), runtime tools, [0051](0051-offer-runtime-tools-on-the-model-port-keyed-by-content.md), and a tool package, [0052](0052-push-a-workspace-as-one-commit-through-the-forges-files-api.md). |
| [0047](0047-give-timeout-no-write-that-can-block-its-deadline.md) | Give `timeout` no write that can block its deadline: its own stderr on `/dev/null`. Extends 0008 and 0042. | [Yes](../tools/sandbox.md#why-the-command-cannot-stop-its-own-timeout), for tool calls. A `claude_code` command uses the same helper, pinned by a unit test; changed for `claude_code` by [0044](0044-run-timeout-as-pid-1-with-tini-below-it-in-a-claude-code-container.md). |
| [0048](0048-serve-a-claude-code-jobs-model-calls-from-its-worker.md) | Serve a `claude_code` job's model calls from its worker: checked, reserved against the budget, recorded as fenced steps. Applies 0010. | [Yes](../claude-code/model-proxy.md). Extended by [0062](0062-filter-model-beta-features.md). |
| [0049](0049-give-a-claude-code-container-one-tcp-port-on-its-worker.md) | Give a `claude_code` container one TCP port on its worker, through a guard on one internal network. An exception to 0009. | [Yes](../claude-code/claude-code-jobs.md#the-network), tested with the real image. The [model proxy](../claude-code/model-proxy.md) listens there. |
| [0050](0050-mount-a-jobs-skills-read-only-at-the-managed-skills-location.md) | Mount a `claude_code` job's skills read-only at the managed skills location, checked and hashed at every start. Applies 0046; changes 0040's copy. | [Yes](../claude-code/skills.md), tested with the real image on the fake provider. |
| [0051](0051-offer-runtime-tools-on-the-model-port-keyed-by-content.md) | Offer runtime tools to a `claude_code` job on its worker's model port, keyed by content. Replaces "over MCP" in 0040 and 0046; narrows 0005. | [Yes](../claude-code/runtime-tools.md), for `create_issue`, tested with the real image on the fake provider. |
| [0052](0052-push-a-workspace-as-one-commit-through-the-forges-files-api.md) | Push a `claude_code` job's workspace as one commit on a new branch through the forge's files API, and open a pull request. Adds two tools under 0051. | [Yes](../claude-code/forge-tools.md), tested with the real image on the fake forge, and without a job on Gitea in the lab. |
| [0053](0053-cap-api-request-bodies-and-open-event-streams.md) | Cap the API's request bodies at 72 MiB and 30 s, and its open event streams at 10 under a pool of 15. Ends 0032's uncapped body. | [Yes](../components/api.md#refusals): the 413, the stream limit and the routes beside it on uvicorn. The 408, the single body copy and the pool's numbers by unit tests only. |
| [0054](0054-bound-the-gitea-lookup-by-the-calls-intent.md) | List only the token user's Gitea issues updated since 15 minutes before the call's intent, after a check of Gitea's clock | The code, by unit tests. Gitea's `since` and `Date`: measured once on 28.4.0, an accepted gap. |
| [0055](0055-read-a-refused-write-by-its-sqlstate.md) | Read a refused write by its SQLSTATE: fail a job once on a write refused for good, and pass over a job whose end step is refused | [Yes](../components/durability.md#a-write-the-database-refuses), on Postgres with triggers that refuse steps |
| [0056](0056-back-up-postgres-as-a-logical-dump-and-restore-only-into-an-empty-database.md) | Back up Postgres as a logical dump through its container, and restore it only into an empty database with no other session | [Yes](../guides/backup.md), tested on the stack's Postgres and on a server without the app role |
| [0057](0057-end-work-in-flight-at-the-lease-deadline.md) | End a job's model call or command at the lease's deadline on the worker's clock, not only when the database refuses a renewal | [Yes](../results/database-cut.md): the worker ended work in flight 26 to 54 s after a cut. 16 of 18 runs passed, then 3 of 3 of the case that failed and 6 of 6 after a fix. |
| [0058](0058-name-the-model-proxys-refusals-among-the-runtimes-text-in-a-conversation.md) | Name the model proxy's fixed refusal texts as a fourth place the runtime writes into a conversation. Adds to one line of 0046. | [Yes](../claude-code/model-proxy.md#refusals). Unit tests do not assert every text ([issue 588](https://github.com/sindredg/agent-runtime/issues/588)). |
| [0059](0059-bound-api-connections-and-body-reservations.md) | Bound admitted API connections, header time and body reservations. Extends 0053. | See [API refusals](../components/api.md#refusals). |
| [0060](0060-explain-a-refused-cancel.md) | Roll back an immediate cancel whose step the database permanently refuses. | [409 with SQLSTATE](../components/halt.md#what-the-cancel-route-answers) |
| [0061](0061-isolate-large-json-requests.md) | Parse large JSON bodies in a separate process. | [Memory and request limits](../components/api.md#refusals) |
| [0062](0062-filter-model-beta-features.md) | Forward only known beta features. | [Model proxy](../claude-code/model-proxy.md#one-call-in-order) |
| [0063](0063-hold-back-a-broken-model-answer.md) | Hold back a broken model answer. | [Model proxy](../claude-code/model-proxy.md#a-broken-answer) |
| [0064](0064-judge-one-delivery-by-its-effects.md) | Judge one delivered app by its effects. Extends 0020. | [The delivery run](../testing/claude-code-delivery.md) |
| [0065](0065-name-a-refused-thinking-block-to-the-coding-agent.md) | Name a refused thinking block to the coding agent. | [Model proxy](../claude-code/model-proxy.md#refusals) |
| [0066](0066-lose-several-workers-in-one-delivery-run.md) | Lose several workers in one delivery run. Extends 0064, changes one line of 0020. | [The delivery run](../testing/claude-code-delivery.md) |

There is no record 0024: it was withdrawn before anything was built.

An accepted record keeps its text. Seven sentences in them are corrected here:

- [0020](0020-run-recorded-kill-and-api-runs-in-a-manual-workflow.md): the Results step no longer
  prints the "raw contract responses". It prints the [API-only list](../testing/contract-test.md#both-directions).
  A failed assert in the contract test prints no value from the API's answer.
- [0022](0022-run-switched-off-entries-on-the-claude-api-from-the-list.md): the must-fail run with the
  intent write removed has two entries now, judged by [0039](0039-judge-the-intent-write-entry-of-the-kill-runs-by-its-duplicates.md).
- [0032](0032-seed-files-up-to-8-mib.md): a seed takes "at most a tenth" of the walk's limits in
  bytes and entries. In depth it takes an eighth: 32 of 256 levels.
- [0033](0033-summarise-a-long-conversation-as-a-step.md): that the API accepts the summary request
  no longer rests on its documentation alone. [One job on a real model](../results/long-job-real-model.md) made 20 summaries.
- [0038](0038-size-the-long-job-trigger-so-no-request-passes-100k-tokens.md): of the 10 short jobs
  it cites, 8 stopped at the budget and 2 ended on `max_tokens`, not each at the budget.
- [0048](0048-serve-a-claude-code-jobs-model-calls-from-its-worker.md): the real CLI sent one real model
  name unchanged, `claude-haiku-5-5`, in one job of two calls on the Claude API at `3019b1e`, before
  0062's filter ([run 48140097443](https://github.com/sindredg/agent-runtime/actions/runs/48140097443)).
- [0050](0050-mount-a-jobs-skills-read-only-at-the-managed-skills-location.md): the "about 8,700 tokens per call"
  is the rise of the proxy's [input bound](../claude-code/model-proxy.md#the-budget), not a count of tokens.

Each record states what was built at the time it was written. What is built
now is described in [Architecture](../architecture.md).
