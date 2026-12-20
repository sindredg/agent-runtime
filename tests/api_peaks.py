"""Measure two HTTP 422s on Linux. Each has a fresh API process and its own parser."""

import asyncio
import os
import runpy
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import httpx2
    from fastapi import FastAPI

STATUS = Path("/proc/self/status")
BLOCK_BYTES = 64 * 1024
KEY_BLOCKS = 70 * 1024 * 1024 // BLOCK_BYTES


def peak_kib() -> int:
    # ru_maxrss can include the launcher's memory before exec. VmHWM
    # covers this image only, including allocations outside Python.
    line = next(row for row in STATUS.read_text().splitlines() if row.startswith("VmHWM:"))
    _, amount, unit = line.split()
    assert unit == "kB"
    return int(amount)


async def post(app: FastAPI, case: str) -> httpx2.Response:
    import httpx2

    assert case in {"files", "unknown"}
    # Match lengths and key offsets with whitespace outside the JSON tokens.
    field = b'"files": {'
    opening = field if case == "files" else b" " * len(field)
    closing = b"}" if case == "files" else b" "
    prefix = b'{"prompt": "go", ' + opening + b'"'
    suffix = b'": 1' + closing + b"}"
    block = b"k" * BLOCK_BYTES

    async def content() -> AsyncIterator[bytes]:
        # The sender shares the API process. Never build a second full request here.
        yield prefix
        for _ in range(KEY_BLOCKS):
            yield block
        yield suffix

    size = len(prefix) + KEY_BLOCKS * len(block) + len(suffix)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://127.0.0.1:8000"
    ) as client:
        return await client.post(
            "/jobs",
            content=content(),
            headers={"content-type": "application/json", "content-length": str(size)},
        )


def request(app: FastAPI, case: str) -> None:
    from unittest.mock import patch

    spawn = asyncio.create_subprocess_exec

    async def measured(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        # Keep stdin and stdout for the real exchange. Report only the parser peak on stderr.
        python, isolated, no_bytecode, mode, module, model = args
        assert (mode, module) == ("-m", "runtime.api.parse_body")
        kwargs["stderr"] = None
        return await spawn(python, isolated, no_bytecode, __file__, module, model, **kwargs)

    with patch.object(asyncio, "create_subprocess_exec", measured):
        response = asyncio.run(post(app, case))
    assert response.status_code == 422, response.status_code
    (error,) = response.json()["detail"]
    assert error["loc"] == (["body", "files"] if case == "files" else ["body"])
    assert error["type"] == ("string_type" if case == "files" else "extra_forbidden")


def measure_pair() -> None:
    from runtime.api.app import create_app
    from runtime.config import ApiConfig

    config = ApiConfig(
        database_url="postgresql+asyncpg://unused/unused",
        default_token_budget=1000,
        default_timeout_seconds=60,
        host="127.0.0.1",
        port=8000,
        allowed_hosts=("127.0.0.1",),
    )
    app = create_app(config)
    # Fork from the same single-threaded app before starting either client.
    # Neither API inherits a previous request or its peak.
    for case in ("files", "unknown"):
        pid = os.fork()
        if pid == 0:
            request(app, case)
            print(peak_kib())
            sys.exit(0)
        _, status = os.waitpid(pid, 0)
        assert os.waitstatus_to_exitcode(status) == 0, case


if __name__ == "__main__":
    if sys.argv[1:]:
        assert sys.argv[1] == "runtime.api.parse_body"
        runpy.run_module(sys.argv.pop(1), run_name="__main__")
        print(peak_kib(), file=sys.stderr)
    else:
        measure_pair()
