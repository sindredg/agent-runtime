---
name: app-builder
description: Build the app the task describes in the workspace, test it, push it to a new branch and open a pull request. Use when the task is the spec of an app to build. Needs the runtime-tools skill.
---

# App builder

The task is the app's spec. The job names this skill and `runtime-tools`:
the push and the pull request go through that skill's CLI.

1. Build the app in the workspace, as the spec says. Keep it small.
2. Write its tests and run them. Fix what fails until they pass.
3. Push the workspace to a new branch `app/<short name>-<suffix>`, with
   `push` from the `runtime-tools` skill. The suffix is 6 random letters
   and digits, such as `app/todo-k3x9qa`: other jobs push to the same
   repository. The message says what the app is.
4. Open a pull request from that branch into `main` with
   `open_pull_request`. The body says what was built and how it was tested:
   the test command and its result.
5. End with the pull request's number.

Never write a link, `.git`, `.gitattributes`, `.gitmodules`, or a top-level
`.github`, `.gitea` or `.forgejo`: the push refuses them. Everything else in
the workspace is published: put no secret there. If a push is refused, fix
the cause and push again to a new branch name.
