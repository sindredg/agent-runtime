"""Check each Perl file given on the command line with `perl -c -w`.

`perl -c` compiles the file without running its main code, and `-w` turns
on warnings. It does run `BEGIN` blocks and the `use` lines: only the
repository's own files are given to it.
A warning leaves the exit status at 0, so any output beside perl's own
"syntax OK" line fails the check too.
"""

import subprocess
import sys


def check(name: str) -> str | None:
    """Return what perl said about the file, or None if it compiles without a warning."""
    ran = subprocess.run(  # noqa: S603 - a fixed program and a file name
        ["perl", "-c", "-w", name],  # noqa: S607 - perl from PATH
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    said = (ran.stdout + ran.stderr).strip()
    if ran.returncode == 0 and said == f"{name} syntax OK":
        return None
    return said or f"perl exited {ran.returncode}"


def main(arguments: list[str]) -> int:
    failed = False
    for name in arguments:
        try:
            problem = check(name)
        except FileNotFoundError:
            print("perl was not found on PATH", file=sys.stderr)
            return 1
        if problem is not None:
            print(f"{name}: {problem}", file=sys.stderr)
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
