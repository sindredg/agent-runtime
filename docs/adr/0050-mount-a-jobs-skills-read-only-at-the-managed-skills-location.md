# 0050: Mount a job's skills read-only at the managed skills location

Status: accepted, 2026-12-08. Applies rule 2 of
[0046](0046-an-execution-layer-for-skill-based-agents-not-an-agent-framework.md)
to `claude_code` jobs. Changes the line of
[0040](0040-run-claude-code-as-a-durable-job-kind.md) that copies skills into
the workspace; 0040 and 0046 keep their text.

![The operator loads skills/ into a skills volume. The worker checks and hashes each named skill at every start and records the hashes. Docker mounts each named folder read-only at the managed skills directory, beside the workspace.](../diagrams/skills.svg)

## Context

A job names skill folders and gives an input (0046). The coding agent loads
skills from a managed directory, `$HOME`, the project, `--add-dir` folders and
plugins. A skill the job could change, or shadow with its own copy, is not
the skill the job named. The record of a job should say which folder it ran.

## Options

| Option | For | Against |
|---|---|---|
| Copy into the workspace (0040) | No mount | The job can change it |
| Mount read-only inside the workspace | One volume | Root-owned folders in the workspace. A mount point the job can swap for a link. |
| Mount read-only, offered with `--add-dir` | Outside the workspace | Offered as `skills:<name>`, scoped to `skills/`, and second to a same-named skill the job writes |
| Mount read-only at the managed location | Outside the workspace, plain name, first | Its precedence is the coding agent's, pinned only by a test |

## Decision

- The spec names 1 to 16 skills. Each is a folder of one skills volume, which
  the operator fills (`make skills-load`). The runtime only reads it.
- At every start the worker checks each named folder without following a link
  and hashes it, and writes the hashes in `container_started`. A failed check
  fails the job before its container.
- Each folder is a read-only `Subpath` mount at
  `/etc/claude-code/.claude/skills/<name>`. `Skill` is in `--tools` only
  for a job that names a skill: a job without one runs as before.
- No image or OCI artifact carries the skills. Docker's volume and one `cp`
  are the existing part (rule 5 of 0046). An artifact store would add a
  registry and a pull to every start for one folder of text.

## Consequences

- `/etc/claude-code` is on the read-only root and Docker makes its mount
  points as root: the job cannot add a managed skill or setting there.
- The hash is taken before Docker mounts: a load in between is not caught. A
  load while a job runs changes what it sees. Both are stated limits.
- `Skill` adds the coding agent's skill list to every request, about 8,700
  tokens per call on the fake.
- The coding agent's precedence and its bundled skills are its own. An
  end-to-end test on the fake pins the plain name for the image's version.
- Details and limits: [Skills](../claude-code/skills.md).
