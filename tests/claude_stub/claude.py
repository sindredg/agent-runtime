#!/usr/local/bin/python3
"""A stand-in for the coding agent's command line, for tests of `claude_code` jobs.

It does what the real one was seen to do, without a model: the flags the
worker passes, a `system/init` line and a final `result` line on stdout, the
session file under HOME, and the two refusals of a session id. It reads the
prompt from stdin and fails when there is none. It also fails when the
worker's permission mode, tool list, MCP flag or environment is not as
REQUIRED says: a test of the worker then sees the change.

Each start appends one line to `stub-starts.jsonl` in the working directory:
its flags and the prompt it read. What it does besides is read from
`stub.json` there, which a test seeds through the job's files:

- `before_session`: seconds to wait before the session file is written.
- `child_after`, `child_file`: a child process writes that file after that
  many seconds; the stub waits for it.
- `fill_mib`: MiB to write to `fill.bin` before the sleep.
- `fill_files`: empty files to make in `fill/` before the sleep.
- `sleep`: seconds to wait before the result.
- `allocate_mib`: memory to fill before the result.
- `exit`: the exit status. The result line still says `is_error` false.
- `stderr`: a line to write to stderr before the result.
- `is_error`: the result line says `is_error` true, with a text that says so.
- `no_result`: no result line.
- `result_size`: bytes of result text. Else the text is this start's line
  of `stub-starts.jsonl`, so that a test can read it from the step log.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

STARTS = Path("stub-starts.jsonl")
SWITCHES = Path("stub.json")
# What the worker passes on every start, flags and environment.
REQUIRED = {
    "--permission-mode": "bypassPermissions",
    "--tools": "Bash,Edit,Read,Write,Glob,Grep,Skill",
    "--strict-mcp-config": "",
}
REQUIRED_ENV = {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1"}


def flags(argv: list[str]) -> dict[str, str]:
    """The flags the worker passes. Anything else is refused, as a typo would be."""
    found: dict[str, str] = {}
    args = iter(argv)
    for arg in args:
        if arg in ("-p", "--verbose", "--strict-mcp-config"):
            found[arg] = ""
        elif arg in (
            "--output-format",
            "--model",
            "--session-id",
            "--resume",
            "--permission-mode",
            "--tools",
        ):
            found[arg] = next(args)
        else:
            sys.exit(f"error: unknown option '{arg}'")
    return found


def say(event: dict[str, Any]) -> None:
    print(json.dumps(event), flush=True)


def main() -> int:
    given = flags(sys.argv[1:])
    if given.get("--output-format") != "stream-json" or "-p" not in given:
        sys.exit("error: the stub speaks only -p with --output-format stream-json")
    for flag, value in REQUIRED.items():
        if given.get(flag) != value:
            sys.exit(f"error: the stub needs {flag} {value!r}, got {given.get(flag)!r}")
    for name, value in REQUIRED_ENV.items():
        if os.environ.get(name) != value:
            sys.exit(f"error: the stub needs {name}={value}, got {os.environ.get(name)!r}")
    prompt = sys.stdin.read()
    if not prompt:
        sys.exit("Error: Input must be provided either through stdin or as a prompt argument")
    switches: dict[str, Any] = json.loads(SWITCHES.read_text()) if SWITCHES.exists() else {}
    start = json.dumps({"flags": given, "prompt": prompt})
    with STARTS.open("a") as log:
        log.write(start + "\n")

    resume = "--resume" in given
    session = given["--resume"] if resume else given["--session-id"]
    # The working directory as the real CLI names its folder: `/` becomes `-`.
    folder = Path.home() / ".claude" / "projects" / os.getcwd().replace("/", "-")
    session_file = folder / f"{session}.jsonl"
    if resume and not session_file.exists():
        print(f"No conversation found with session ID: {session}", file=sys.stderr)
        say(
            {
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": True,
                "session_id": session,
            }
        )
        return 1
    if not resume and session_file.exists():
        print(f"Error: Session ID {session} is already in use.", file=sys.stderr)
        return 1

    say(
        {
            "type": "system",
            "subtype": "init",
            "cwd": os.getcwd(),
            "session_id": session,
            "model": given.get("--model"),
        }
    )
    time.sleep(float(switches.get("before_session", 0)))
    folder.mkdir(parents=True, exist_ok=True)
    with session_file.open("a") as kept:
        kept.write(json.dumps({"type": "user", "prompt": prompt}) + "\n")

    if "child_after" in switches:
        child = subprocess.Popen(  # noqa: S603 - fixed program, values from the test
            [
                sys.executable,
                "-c",
                "import sys, time; time.sleep(float(sys.argv[1]));"
                " open(sys.argv[2], 'w').write('written')",
                str(switches["child_after"]),
                switches["child_file"],
            ]
        )
        child.wait()
    if "fill_mib" in switches:
        # Not zeros written by a seek: every block is taken on disk.
        Path("fill.bin").write_bytes(b"\x01" * (int(switches["fill_mib"]) * 1024 * 1024))
    if "fill_files" in switches:
        Path("fill").mkdir(exist_ok=True)
        for number in range(int(switches["fill_files"])):
            (Path("fill") / str(number)).touch()
    time.sleep(float(switches.get("sleep", 0)))
    if "allocate_mib" in switches:
        filled = b"\x01" * (int(switches["allocate_mib"]) * 1024 * 1024)
        print(len(filled), file=sys.stderr)

    if "stderr" in switches:
        print(switches["stderr"], file=sys.stderr)

    if not switches.get("no_result"):
        if "result_size" in switches:
            text = "r" * int(switches["result_size"])
        elif switches.get("is_error"):
            text = "the stub reports an error"
        else:
            text = start
        say(
            {
                "type": "result",
                "subtype": "success",
                "is_error": bool(switches.get("is_error")),
                "result": text,
                "session_id": session,
            }
        )
    return int(switches.get("exit", 0))


if __name__ == "__main__":
    sys.exit(main())
