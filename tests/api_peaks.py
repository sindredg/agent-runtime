"""Measure two HTTP 422s on Linux. Each has a fresh API process and its own parser."""

import asyncio
import os
import runpy
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

STATUS = Path("/proc/self/status")


def peak_kib() -> int:
    # ru_maxrss can include the launcher's memory before exec. VmHWM
    # covers this image only, including allocations outside Python.
    line = next(row for row in STATUS.read_text().splitlines() if row.startswith("VmHWM:"))
    _, amount, unit = line.split()
    assert unit == "kB"
    return int(amount)


def request_body(case: str, key: bytes) -> bytes:
    assert case in {"files", "unknown"}
    # Match lengths and key offsets with whitespace outside the JSON tokens.
    field = b'"files": {'
    opening = field if case == "files" else b" " * len(field)
    closing = b"}" if case == "files" else b" "
    return b"".join((b'{"prompt": "go", ', opening, b'"', key, b'": 1', closing, b"}"))


def request(client: TestClient, case: str) -> None:
    from unittest.mock import patch

    spawn = asyncio.create_subprocess_exec

    async def measured(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        # Keep stdin and stdout for the real exchange. Report only the parser peak on stderr.
        python, isolated, no_bytecode, mode, module, model = args
        assert (mode, module) == ("-m", "runtime.api.parse_body")
        kwargs["stderr"] = None
        return await spawn(python, isolated, no_bytecode, __file__, module, model, **kwargs)

    body = request_body(case, b"k" * (70 * 1024 * 1024))
    with patch.object(asyncio, "create_subprocess_exec", measured):
        response = client.post("/jobs", content=body, headers={"content-type": "application/json"})
    assert response.status_code == 422, response.status_code
    (error,) = response.json()["detail"]
    assert error["loc"] == (["body", "files"] if case == "files" else ["body"])
    assert error["type"] == ("string_type" if case == "files" else "extra_forbidden")


def measure_pair() -> None:
    from fastapi.testclient import TestClient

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
    client = TestClient(create_app(config), base_url="http://127.0.0.1:8000")
    # This isolated launcher is single-threaded. Fork before starting the
    # client so both requests inherit the same imports and no previous peak.
    for case in ("files", "unknown"):
        pid = os.fork()
        if pid == 0:
            request(client, case)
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
