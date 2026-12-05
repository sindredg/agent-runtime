# 0046: An execution layer for skill-based agents, not an agent framework

Status: accepted, 2026-12-05. A direction. Built: the core and its own agent
loop. Planned: the skill as a job's unit, the model proxy, and outside-action
tools in a package of their own. Changes one line of
[0040](0040-run-claude-code-as-a-durable-job-kind.md): a job names a skill,
and the folder is read-only.

![A job names a skill folder. A general agent plans and acts on it. Under both sits the runtime core. Tools for one outside system are registered into the core and kept in a package of their own.](../diagrams/execution-layer.svg)

## Context

The runtime has two job kinds. Kind `agent` is a loop written here, with its
own tools. Kind `claude_code` runs a general coding agent in a container
([0040](0040-run-claude-code-as-a-durable-job-kind.md)).

A skill is a folder with a `SKILL.md`, documents and scripts. A general agent
with the right skill does work that used to need an agent built for it. So a
workload does not need a better agent from this project. It needs the layer
under one: a queue, takeover, a record of each step, a sandbox, limits.

Three things in the code point the other way. `create_issue` and its tracker
clients are in the runtime's package. The `agent` loop writes its own
summaries ([0033](0033-summarise-a-long-conversation-as-a-step.md)). A job is
a prompt, with no skill in it.

## Options

| Option | For | Against |
|---|---|---|
| Grow kind `agent`: skills, planning, more tools | One loop, and every step in the log. | An agent framework. It competes with general agents. |
| An execution layer under a general agent and its skills | The runtime keeps to what no agent gives: takeover, limits, a record. | A skill needs a general agent kind. |
| A runtime for security agents only | A narrow claim ([0007](0007-security-agents-and-owasp-apts-as-the-yardstick.md)). | 0040 already widened it. Domain code stays in the core. |

## Decision

The runtime is an execution layer. Five rules follow.

1. The core has no domain logic. It keeps the mechanism for outside actions:
   operation id, intent, check, result, approval. A tool for one system, such
   as a tracker or a forge, lives in a package outside the core.
2. A workload is a skill folder. A job says which skill to run and with what
   input. The runtime puts the folder into the sandbox read-only.
3. The model plans. The runtime records, recovers and bounds a job. It does
   not tell the model how to do the task.
4. Anything that plans or keeps state for the model is optional and lives
   outside the core. It leaves the step log's schema alone, and every
   guarantee is tested without it.
5. A new part uses an existing open source component where one fits.

Two parts stay written here: the durable core, which is the product
([0001](0001-build-durability-on-postgres.md),
[0002](0002-postgres-as-the-job-queue.md)), and the Docker client
([0008](0008-run-each-tool-call-in-its-own-container.md)).

Kind `agent` stays as the loop the guarantees were tested on. It gets fixes.
It gets no skill loader, no planner and no further handling of the
conversation.

## Consequences

- A skill needs a general agent kind, `claude_code` today. A job on the plain
  Messages API gets none.
- `create_issue` and the tracker clients move out of the runtime's package
  ([issue 393](https://github.com/sindredg/agent-runtime/issues/393)). Until
  then rule 1 does not hold for them.
- Besides a tool call's result, with its fixed texts for a denied or failed
  call, the runtime writes into a conversation in two places. One is the
  summary of kind `agent`, off by default: its request and the line that
  opens the next window. The other is the line that resumes a `claude_code`
  session. No more are added.
- The summary step
  ([0033](0033-summarise-a-long-conversation-as-a-step.md)) is an exception
  to rule 4 that stays: it keeps state for the model, in the core, as a step
  kind.
- Each mechanism gets its own record before its code: the skill in the job,
  the tool package, the runtime tools over MCP.
- The front page keeps its tracker example until a skill run exists to show.
