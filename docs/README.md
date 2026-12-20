# Documentation

[Run a job](guides/usage.md) · [API](runtime/api.md) · [Results](results/README.md)

![Job components](diagrams/job-components.svg)

[Architecture](architecture.md) · [Known limits](limits.md) · [Architecture decisions](adr/README.md)

## Guides

- [Running jobs](guides/usage.md)
- [Approval](guides/approval.md)
- [Settings](guides/settings.md)
- [Backup and restore](guides/backup.md)
- [The Claude API](guides/claude-api.md)
- [Lab demo](guides/lab-demo.md)

## Runtime

- [API](runtime/api.md)
- [Job statuses](runtime/job-statuses.md)
- [Agent loop](runtime/agent-loop.md)
- [Jobs and steps](runtime/data-model.md)
- [Database roles](runtime/database-roles.md)
- [Durability](runtime/durability.md)
- [Backoff](runtime/backoff.md)
- [Cancel, deadline and budget](runtime/halt.md)
- [Model provider](runtime/model-provider.md)
- [The step log's hash chain](runtime/step-log-chain.md)
- [Job workspace](runtime/workspace.md)

## Tools

- [Tools and sandbox](tools/tool-execution.md)
- [Interrupted tool calls](tools/interrupted-calls.md)
- [Sandbox](tools/sandbox.md)
- [Scope](tools/scope.md)

## Claude Code

- [The coding agent's image](claude-code/claude-code-image.md)
- [claude_code jobs](claude-code/claude-code-jobs.md)
- [A claude_code job's workspace](claude-code/claude-code-workspace.md)
- [The model proxy](claude-code/model-proxy.md)
- [Runtime tools](claude-code/runtime-tools.md)
- [Forge tools](claude-code/forge-tools.md)
- [Skills](claude-code/skills.md)

## Testing

- [Testing](testing/testing.md)
- [The contract test](testing/contract-test.md)
- [Failure switches](testing/failure-switches.md)
- [Kill runs](testing/kill-runs.md)
- [Long job](testing/long-job.md)
- [Long-job grader](testing/long-job-grader.md)
- [Access review generator](testing/access-review.md)

## Security

- [OWASP APTS: the runtime's layer](security/apts.md)
- [Framework mapping](security/framework-mapping.md)
