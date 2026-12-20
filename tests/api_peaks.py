"""Measure one HTTP 422 in a new API process and its real JSON parser on Linux."""

import asyncio
import runpy
import sys
from pathlib import Path
from typing import Any

STATUS = Path("/proc/self/status")


def peak_kib() -> int:
    # ru_maxrss can include the launcher's memory before exec. VmHWM
    # covers this image only, including allocations outside Python.
    line = next(row for row in STATUS.read_text().splitlines() if row.startswith("VmHWM:"))
    _, amount, unit = line.split()
    assert unit == "kB"
    return int(amount)


def request(case: str) -> None:
    from unittest.mock import patch

    from fastapi.testclient import TestClient

    from runtime.api.app import create_app
    from runtime.config import ApiConfig

    spawn = asyncio.create_subprocess_exec

    async def measured(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        # Keep stdin and stdout for the real exchange. Report only the parser peak on stderr.
        python, isolated, no_bytecode, mode, module, model = args
        assert (mode, module) == ("-m", "runtime.api.parse_body")
        kwargs["stderr"] = None
        return await spawn(python, isolated, no_bytecode, __file__, module, model, **kwargs)

    assert case in {"files", "unknown"}
    prefix = b'{"prompt": "go", "files": {"' if case == "files" else b'{"prompt": "go", "'
    body = prefix + b"k" * (70 * 1024 * 1024) + (b'": 1}}' if case == "files" else b'": 1}')
    config = ApiConfig(
        database_url="postgresql+asyncpg://unused/unused",
        default_token_budget=1000,
        default_timeout_seconds=60,
        host="127.0.0.1",
        port=8000,
        allowed_hosts=("127.0.0.1",),
    )
    client = TestClient(create_app(config), base_url="http://127.0.0.1:8000")
    with patch.object(asyncio, "create_subprocess_exec", measured):
        response = client.post("/jobs", content=body, headers={"content-type": "application/json"})
    assert response.status_code == 422, response.status_code
    (error,) = response.json()["detail"]
    assert error["loc"] == (["body", "files"] if case == "files" else ["body"])
    assert error["type"] == ("string_type" if case == "files" else "extra_forbidden")


if __name__ == "__main__":
    if sys.argv[1] == "runtime.api.parse_body":
        runpy.run_module(sys.argv.pop(1), run_name="__main__")
        print(peak_kib(), file=sys.stderr)
    else:
        request(sys.argv[1])
        print(peak_kib())
