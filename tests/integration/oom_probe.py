"""How late Docker sets a container's OOMKilled flag after its exit. Temporary.

Runs the shape of a claude_code container (init, timeout, sh, python
filling 512 MiB under 64 MiB) RUNS times: attach, start, read to the end,
wait, then inspect every 10 ms until the flag is set or 5 s pass.
"""

import asyncio
import sys
import time
from typing import Any

from runtime.sandbox.docker import Docker

IMAGE = "agent-runtime-claude-stub:test"
MIB = 1024 * 1024
POLL = 0.01
GIVE_UP = 5.0


def body() -> dict[str, Any]:
    return {
        "Image": IMAGE,
        "Cmd": [
            "/usr/bin/timeout",
            "--signal=KILL",
            "--",
            "60",
            "/bin/sh",
            "-c",
            'exec "$@"',
            "sh",
            "python3",
            "-c",
            "x = b'\\x01' * (512 * 1024 * 1024)",
        ],
        "User": "10001:10001",
        "AttachStdout": True,
        "AttachStderr": True,
        "HostConfig": {
            "Init": True,
            "Memory": 64 * MIB,
            "MemorySwap": 64 * MIB,
            "NetworkMode": "none",
        },
    }


async def one(docker: Docker, i: int) -> tuple[int, int, float | None]:
    """Exit status, inspects made, seconds from `wait` to the flag (None: not within GIVE_UP)."""
    name = f"oom-probe-{i}"
    await docker.create(name, body())
    try:
        async with docker.attach(name) as stream:
            await docker.start(name)
            async for _ in stream:
                pass
            code = await docker.wait(name)
        waited = time.monotonic()
        tries = 0
        while True:
            state = (await docker.inspect(name))["State"]
            tries += 1
            if state["OOMKilled"] is True:
                return code, tries, time.monotonic() - waited
            if time.monotonic() - waited > GIVE_UP:
                return code, tries, None
            await asyncio.sleep(POLL)
    finally:
        await docker.remove(name)


async def main(runs: int) -> None:
    docker = Docker("/var/run/docker.sock")
    first = 0
    late: list[float] = []
    never = 0
    codes: dict[int, int] = {}
    try:
        for i in range(runs):
            code, tries, delay = await one(docker, i)
            codes[code] = codes.get(code, 0) + 1
            if delay is None:
                never += 1
            elif tries == 1:
                first += 1
            else:
                late.append(delay)
    finally:
        await docker.aclose()
    print(f"runs {runs}; exit codes {codes}")
    print(f"flag at the first inspect: {first}")
    print(f"flag later: {len(late)}; delays (s): {sorted(round(d, 3) for d in late)}")
    print(f"flag not within {GIVE_UP:g} s: {never}")


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1])))
