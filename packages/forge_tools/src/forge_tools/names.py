"""The branch names the tools send: a bounded subset of what git and Gitea take.

Letters, digits, `.`, `_`, `/` and `-`; 1 to 100 characters. No `..` or
`//`, no part that starts with `.` or ends with `.lock`, nothing that starts
with `-` or `/` or ends with `/` or `.`, and not `HEAD`. A name inside these
rules is one path part of a URL as it is: no character needs quoting, and no
part is `.` or `..`.
"""

import re

MAX_BRANCH = 100
_BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,100}")


def branch_problem(name: object) -> str | None:
    """Why `name` is not a branch the tools send, or None when it is one."""
    if not isinstance(name, str) or not _BRANCH.fullmatch(name):
        return f"a branch name is 1 to {MAX_BRANCH} letters, digits, '.', '_', '/' and '-'"
    if name == "HEAD" or "//" in name or name.startswith(("-", "/")) or name.endswith(("/", ".")):
        return (
            "a branch name may not be HEAD, hold '//', start with '-' or '/', or end in '/' or '.'"
        )
    for part in name.split("/"):
        if part.startswith(".") or part.endswith(".lock"):
            return "no part of a branch name may start with '.' or end in '.lock'"
    if ".." in name:
        return "a branch name may not hold '..'"
    return None
