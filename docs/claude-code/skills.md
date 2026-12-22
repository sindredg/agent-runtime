# Skills

A `claude_code` job can name skill folders: a skill is the unit of work, and
`prompt` is its input ([ADR 0050](../adr/0050-mount-a-jobs-skills-read-only-at-the-managed-skills-location.md)).
The worker checks and hashes each named folder at every start, and the
container gets each one read-only. A job that names no skill runs as before.

![The operator loads skills/ into a skills volume. At every start the worker checks and hashes each named skill and records the hashes in container_started. Docker mounts each named folder read-only into the job's container at the managed skills directory, beside the workspace.](../diagrams/skills.svg)

## The field

```json
{"kind": "claude_code", "skills": ["hello"], "prompt": "Say hello to the team."}
```

- 1 to 16 names, none twice. A name is the
  [Agent Skills](https://agentskills.io/specification) form: 1 to 64
  characters, lowercase letters, digits and single hyphens, no hyphen first or last.
- The API refuses anything else with 422, and `skills` on kind `agent`: a skill
  needs a general agent kind. The worker checks a stored spec again.

## Loading the volume

The skills live on a Docker volume the operator fills. The runtime only reads it.

```sh
make skills-load SKILLS_VOLUME=agent-runtime_skills SKILLS_DIR=skills
```

- First the target refuses a volume name out of `[A-Za-z0-9][A-Za-z0-9_.-]*`,
  a comma, a quote, `$` or a backtick in either setting, and a `SKILLS_DIR`
  that holds a `.skills-load` of its own.
- A first container only looks, as `nobody` with the volume read-only. The load
  goes on when the volume is empty, holds the `.skills-load` marker of an earlier
  load, or holds only folders with a `SKILL.md`. Anything else, such as another
  service's volume or one it cannot list, is refused by name and left as it is.
- A volume filled before loads wrote a marker, or by a load that failed after the emptying, has
  none. It passes only if all it holds is folders with a `SKILL.md`: empty it by hand otherwise.
- A mistyped name makes Docker create a new, empty volume, which the load then fills.
- Then one container of the app image empties the volume, copies `SKILLS_DIR`
  with `cp -a`, makes every folder root-owned and not writable by others,
  clears setuid and setgid, and last writes the marker.
- That one runs as root with only `CHOWN`, `DAC_OVERRIDE` and `FOWNER`, no network and a
  read-only root. A link is copied as a link, and the worker refuses it.
- The repository holds three skills: `skills/hello`, the smallest that works,
  `skills/runtime-tools`, the CLI of the [runtime tools](runtime-tools.md), and
  `skills/app-builder`: build, test, [push](forge-tools.md) and open a pull request.
  A job that builds an app names both: `"skills": ["app-builder", "runtime-tools"]`.

## The worker's settings

`SKILLS_VOLUME` names the volume and `SKILLS_ROOT` is where the worker mounts
it, read-only: both or neither ([Settings](../guides/settings.md#worker-claude_code-jobs)).
That they name one volume is the operator's to keep. The stack's own worker
runs no `claude_code` jobs and has neither.

The worker does not start when `SKILLS_VOLUME` is `SANDBOX_VOLUME`, or `SKILLS_ROOT`
is, holds or lies inside `WORKSPACE_ROOT`: a job id would name a workspace.

## The check

At every start, after the older containers are removed and the workspace is
measured, the worker walks each named folder under `SKILLS_ROOT`
(`src/runtime/worker/skills.py`, the walk in `src/runtime/walk.py`). It opens
each entry relative to its parent, never through a link, and looks before it opens.

| Refused | Reason in the job's error |
|---|---|
| No folder of that name | `the skill 'x' is missing`, `is not a directory` |
| A link at the name, or anywhere inside | `is a link`, `holds a link at 'p'` |
| A FIFO, a device or a socket | `holds 'p', not a regular file or directory` |
| An entry the worker cannot read | `holds 'p', which the worker cannot read` |
| A file with setuid or setgid | `holds 'p', not a plain file: setuid or setgid` |
| No regular `SKILL.md` at the top | `has no SKILL.md` |
| More than 10,000 entries or 64 MiB, over all the job's skills | `passes the job's limit of ...` |
| Deeper than 32 levels | `is nested deeper than 32 levels at 'p'` |

- A refused skill fails the job, before its guard and container are made.
- A worker without `SKILLS_VOLUME` fails a job that names a skill.
- A volume that cannot be read, changes during the walk, or takes longer than
  `CLAUDE_CODE_WORKSPACE_MEASURE_SECONDS` drops the claim: the next one tries again.

## The hash

`container_started` holds `"skills": {"<name>": "sha256:<hex>"}` on every
start, `{}` with none. The hash is SHA-256 over the folder's entries, in the
byte order of their relative paths. The folder itself is not an entry.

| Part of an entry | Bytes |
|---|---|
| Type | `d` or `f` |
| Path | Its length as 8 bytes big-endian, then the path's bytes as the file system holds them |
| A file's exec bit | 1 byte: 1 when any of `0o111` is set, else 0 |
| A file's content | Its size as 8 bytes big-endian, then the bytes |

Each length goes before its field, so no two trees give one byte stream. A
takeover that finds a changed folder records the new hash and goes on: the
steps show the change.

## What the job sees

Each named skill is a read-only mount of its folder (`Subpath`) at
`/etc/claude-code/.claude/skills/<name>`, the coding agent's managed skills
directory. It is outside the workspace, on the read-only root, and its mount
points are root-owned: the job cannot add a skill or setting there.

- `--tools` holds `Skill` when the job names a skill ([the command](claude-code-jobs.md#the-command)).
- The coding agent offers a managed skill before a skill or command of the
  same name the job writes: in the project tested, in `$HOME` measured.
- A job's skill in another folder whose `SKILL.md` says `name: hello` is
  offered by its folder's name only (tested; in `$HOME` measured).
- It sees only the folders the job names, not the rest of the volume (tested).

## The tests

- `tests/unit/test_skills.py`: each refusal above, the FIFO without a wait,
  each bound, an entry changed after the listing, and `make skills-load`'s checks.
- The same file: the hash against one computed apart, changed by a byte, a
  file, a rename, the exec bit, and a path that trades bytes with its content.
- `tests/unit/test_claude_code_runner.py`: the mounts, `--tools`, the hashes on
  a first and a resumed start, a refused skill after the older containers
  went, and a skill changed during its check dropping the claim.
- `tests/integration/test_claude_code_skills.py`, the real image on the fake
  provider: the mounted description offered, two seeded skills and a command
  named `hello` not, and the managed directory holding only `hello`.
- The same file: writes into the skill, beside it and to the managed settings
  refused as a "Read-only file system", the hash, a skill gone at a takeover,
  and a link the load copied.

## Limits

- The worker hashes, then Docker mounts: a load in between is not caught.
- The load looks, then empties, in two containers: a change in between is not seen.
- A load while jobs run changes what they see. One in the middle of its copy
  can fail a start for good, as `missing`. Load with no `claude_code` job running.
- On a mixed fleet, a worker without the volume fails a job another worker could run.
- The coding agent offers a skill by its folder's name, with a `name` in its
  `SKILL.md` that differs shown beside it. The runtime does not compare them.
- Any API caller can name any skill the volume holds. A refused skill's
  error names what the check found in it, its path cut to 200 characters,
  never its content.
- A read that hangs on the volume leaves the check's thread blocked after
  the claim is dropped.
- The managed location's precedence is the coding agent's. The end-to-end
  test pins it for the CLI version in the image. Not measured: whether a settings
  file the job writes can move that location ([issue 439](https://github.com/sindredg/agent-runtime/issues/439)).
- Naming a skill adds the coding agent's skill list, its own bundled skills included, to every
  request: about 8,700 tokens of the proxy's [input bound](model-proxy.md#the-budget) per call on the fake.
