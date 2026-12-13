---
name: runtime-tools
description: Call the runtime's tools from the shell, such as create_issue to open an issue, push to push the workspace to a new branch, and open_pull_request. Use when the task asks for a change outside the workspace that a runtime tool makes.
---

# Runtime tools

The runtime's tools make changes outside the workspace, such as opening an
issue or pushing the workspace. The runtime records each call. A call that
succeeded is not made again: the same input returns its result.

List the tools, with each one's input schema:

```sh
perl /etc/claude-code/.claude/skills/runtime-tools/runtime-tool.pl list
```

Call one, with its input as one JSON object on stdin:

```sh
perl /etc/claude-code/.claude/skills/runtime-tools/runtime-tool.pl create_issue <<'EOF'
{"title": "Build fails on main", "body": "make exits 2"}
EOF
```

It prints the result. Exit status 0 is a result, 1 an error result, 2 a
failure of the call itself, with the reason on stderr.

## Push and pull request

`push` commits the whole workspace as it is now, as one commit on a new
branch from `base` (default `main`). `.home` and `.runtime` are not sent.
It never updates a branch: a new push needs a new branch name.

```sh
perl /etc/claude-code/.claude/skills/runtime-tools/runtime-tool.pl push <<'EOF'
{"branch": "app/todo", "message": "Add the todo app"}
EOF
```

Then open the pull request from that branch:

```sh
perl /etc/claude-code/.claude/skills/runtime-tools/runtime-tool.pl open_pull_request <<'EOF'
{"head": "app/todo", "base": "main", "title": "Add the todo app", "body": "What was built, how it was tested."}
EOF
```

- Push once per branch. Open the pull request after the push succeeded.
- A push sends nothing for a link, a FIFO or a socket, `.git`,
  `.gitattributes`, `.gitmodules`, a top-level `.github`, `.gitea` or
  `.forgejo`, or over 10,000 entries, 32 MiB, or 4,096 bytes in one path.
  Fix it, push to a new branch.

## Rules

- One call per action. After a success, the same input again returns that
  result and changes nothing, up to a limit for the whole run, counted over
  all calls; past it, an error says so.
- A call that was interrupted, or whose result was an error, can be sent
  again with the same input. The runtime first checks whether it happened,
  where the tool can tell; the call may then run again. After an error,
  changing the input is quicker: the same input waits up to a minute first.
- To make a second, separate change, change the input.
- A result that says the check could not tell means nothing was sent. Try
  the same input again later.
