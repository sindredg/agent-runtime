"""Dispatch large typed JSON bodies through one parser per API process."""

import asyncio
import json
import sys
from collections.abc import Callable, Coroutine
from contextlib import suppress
from typing import Any, cast

from fastapi import HTTPException, Request, Response
from fastapi.routing import APIRoute

from runtime.api.body import BODY_READ_SECONDS, MAX_BODY_BYTES
from runtime.api.models import Answer, JobSubmission, ValidationAnswer
from runtime.api.parse_body import MODELS

LARGE_BODY = 256 * 1024
CHUNK = 64 * 1024
type BodyModel = type[JobSubmission | Answer]


async def _exchange(raw: bytes, model: BodyModel) -> bytearray:
    proc = None
    try:
        async with asyncio.timeout(BODY_READ_SECONDS):
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                "-B",
                "-m",
                "runtime.api.parse_body",
                model.__name__,
                env={},
                close_fds=True,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            assert proc.stdin is not None and proc.stdout is not None  # noqa: S101 (PIPE above)
            view = memoryview(raw)
            for start in range(0, len(raw), CHUNK):
                proc.stdin.write(view[start : start + CHUNK])
                await proc.stdin.drain()
            proc.stdin.close()
            await proc.stdin.wait_closed()
            wire = bytearray()
            while chunk := await proc.stdout.read(CHUNK):
                if len(wire) + len(chunk) > MAX_BODY_BYTES:
                    raise ValueError("parser output exceeds the body limit")
                wire.extend(chunk)
            if await proc.wait():
                raise ValueError("parser exited unsuccessfully")
            return wire
    finally:
        if proc is not None:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
            # Releasing the stdout transport may require draining a paused reader.
            try:
                if proc.stdout:
                    while await proc.stdout.read(CHUNK):
                        pass
            finally:
                await proc.wait()


async def _parse(raw: bytes, model: BodyModel) -> Any:
    def unpack(wire: bytearray) -> Any:
        match json.loads(wire):
            case ["model", dict() as value]:
                return model.model_validate(value)
            case ["refusal", dict() as refusal]:
                return ValidationAnswer.model_validate(refusal, strict=True)
            case ["syntax", str() as message, int() as pos]:
                return json.JSONDecodeError(message, "", pos)
            case ["decode"]:
                return ValueError("invalid JSON encoding or depth")
            case ["null"]:
                return None
            case _:
                raise ValueError("unexpected parser reply")

    try:
        result = await asyncio.to_thread(unpack, await _exchange(raw, model))
    except Exception:
        raise HTTPException(503, detail="the request body parser is unavailable") from None
    if isinstance(result, ValueError):
        raise result
    return result


class ParseRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()
        model = self.body_field.field_info.annotation if self.body_field else None
        if model not in MODELS.values():
            return handler

        body_model = cast(BodyModel, model)

        class TypedRequest(Request):
            async def json(self) -> Any:
                raw = await self.body()
                if len(raw) < LARGE_BODY:
                    return await super().json()
                async with self.app.state.parse_slot:
                    operation = asyncio.create_task(_parse(raw, body_model))
                    try:
                        return await asyncio.shield(operation)
                    except asyncio.CancelledError:
                        # Spawn, pipes, reap and reconstruction keep their owner.
                        while not operation.done():
                            with suppress(asyncio.CancelledError, Exception):
                                await asyncio.shield(operation)
                        if not operation.cancelled():
                            operation.exception()
                        raise

        async def parse_request(request: Request) -> Response:
            return await handler(TypedRequest(request.scope, request.receive, request._send))

        return parse_request
