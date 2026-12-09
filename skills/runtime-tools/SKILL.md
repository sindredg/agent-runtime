---
name: runtime-tools
description: Call the runtime's tools from the shell, such as create_issue to open an issue in the issue tracker. Use when the task asks for a change outside the workspace that a runtime tool makes.
---

# Runtime tools

The runtime's tools make changes outside the workspace, such as opening an
issue. The runtime records each call and never makes the same call twice.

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

## Rules

- One call per action. The same input again returns the first call's
  result and changes nothing.
- A call that was interrupted, or whose result was an error, is safe to send
  again with the same input. The runtime first checks whether it happened.
- To make a second, separate change, change the input.
- A result that says the check could not tell means nothing was sent. Try
  the same input again later.
