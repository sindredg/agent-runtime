"""The way out of the coding agent's container in a run without the runtime.

A container of its own runs this file from the runtime's image. It holds the API key and
the forge's token, passes each model call on, and runs `push` and `open_pull_request`
once for each call. It remembers nothing: a call that is sent again is made again.

It also holds the hard cost stop, because the harness only looks at the cost now and then.
And it is the measuring device. Each event is one line of JSON on stdout, in the shape
of the runtime's steps, so that the same code counts both sides.
"""

import asyncio
import json
import math
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime
from os import environ
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import httpx2

from forge_tools import runtime_tools
from runtime.config import ProviderConfig
from runtime.tools.base import ToolCall
from runtime.worker import model_proxy as proxy
from runtime.worker.runtime_tools import ROUTE as TOOLS
from runtime.worker.runtime_tools import parse_input

# Of the answer's headers. Others name the account behind the key.
PASSED = {b"content-type", *(name.encode() for name in proxy.PASSED_HEADERS)}


class Gateway:
    def __init__(self, env: Mapping[str, str], client: httpx2.AsyncClient | None = None) -> None:
        provider = ProviderConfig(env["ANTHROPIC_API_KEY"], env["ANTHROPIC_BASE_URL"], "", 0)
        # It serves nothing here. Its client, URL and choice of headers are the runtime's.
        self.upstream = proxy.ModelProxy(provider, client=client)
        self.tools = {tool.name: tool for tool in runtime_tools(env)}
        self.workspace, self.only = Path(env["WORKSPACE"]), env["MODEL"]
        # What all twins may still cost, and dollars for a million tokens of each kind.
        self.left, self.rates = float(env["LEFT_USD"]), json.loads(env["RATES"])
        # The tool whose first success is never answered: the harness then kills the agent.
        self.hold = env["HOLD_TOOL"]
        self.seq = 0

    def log(self, kind: str, start: int, **payload: Any) -> int:
        self.seq += 1
        at = datetime.now(UTC).isoformat()
        line = {"seq": self.seq, "kind": kind, "start": start, "at": at, "payload": payload}
        print(json.dumps(line), flush=True)
        return self.seq

    async def __call__(
        self, scope: dict[str, Any], receive: proxy.Receive, send: proxy.Send
    ) -> None:
        method, path = scope["method"], scope["path"]
        if path == "/healthz":
            return await reply(send, {})
        headers = {name.decode(): value.decode("latin-1") for name, value in scope["headers"]}
        # Each start of the agent has a token of its own, `start-<number>`. It is no secret.
        start = int((proxy._token(headers) or "").removeprefix("start-"))
        try:
            if (method, path) == ("GET", TOOLS):
                return await reply(send, [tool.definition() for tool in self.tools.values()])
            raw = await proxy._read_body(receive, headers)
            if (method, path) == ("POST", proxy.ROUTE):
                url = f"{self.upstream.url}?{scope['query_string'].decode()}"
                return await self.model(start, url, headers, raw, receive, send)
            name = path.removeprefix(f"{TOOLS}/")
            if method != "POST" or name not in self.tools:
                raise proxy.Refused(404, "not_found_error", "no such tool")
            await self.tool(start, name, parse_input(raw), receive, send)
        except proxy.Refused as refused:
            await proxy._send_reply(send, proxy._refusal(refused))

    async def model(
        self,
        start: int,
        url: str,
        headers: dict[str, str],
        raw: bytes,
        receive: proxy.Receive,
        send: proxy.Send,
    ) -> None:
        # What the runtime refuses, such as another model, has a price that the cost stop
        # does not count.
        checked = proxy.check_body(raw, self.only)
        bound, limit = checked.bound, checked.max_tokens
        sizes = {"input_bound": bound, "max_tokens": limit, "max_tokens_asked": limit}
        budget = {"reserved": 0, "tokens_used": 0}
        seq = self.log("model_request", start, request=self.seq + 1, **sizes, **budget)
        dearest = {"cache_creation_input_tokens": bound, "output_tokens": limit}
        most = self.price(dearest)
        if most >= self.left:
            # Not sent, and never answered: the harness reads this line and kills the agent.
            # Nothing is sent any more, also not once a call in flight has cost less than it could.
            self.left = -math.inf
            unsent = {"status": None, "tokens": 0, "cut": False, "error_type": "not_sent"}
            self.log("model_response", start, request=seq, denied=True, **unsent)
            return await proxy._until_gone(receive)
        self.left -= most  # Before anything is awaited, so calls at once cannot pass together.
        state = cast(proxy.ClaimState, SimpleNamespace(log_dropped_beta=lambda: None))
        request = self.upstream.client.build_request(
            "POST", url, headers=self.upstream._upstream_headers(state, headers), content=raw
        )
        relay = asyncio.ensure_future(self.relay(start, seq, bound + limit, most, request, send))
        gone = asyncio.ensure_future(proxy._until_gone(receive))
        await asyncio.wait({relay, gone}, return_when=asyncio.FIRST_COMPLETED)
        gone.cancel()
        if not relay.done():
            relay.cancel()  # The agent is gone, so the provider can stop too.
        with suppress(asyncio.CancelledError):
            await relay

    def price(self, usage: Mapping[str, int]) -> float:
        """In dollars, as `verdicts.cost` of the delivery run counts it."""
        counts = {kind: usage.get(kind, 0) for kind in self.rates}
        more = max(0, usage.get("iterations", 0) - sum(counts.values()))
        priced = sum(counts[kind] * rate for kind, rate in self.rates.items())
        return float(priced + more * max(self.rates.values())) / 1e6

    async def relay(
        self,
        start: int,
        seq: int,
        tokens: int,
        most: float,
        request: httpx2.Request,
        send: proxy.Send,
    ) -> None:
        """The answer as it comes, one piece late: a whole one is logged before the agent has
        its end. A broken one is logged as cut, at the most it can have cost."""
        end: dict[str, Any] = {"status": None, "tokens": tokens, "cut": True}
        data, last, refusal = bytearray(), b"", None
        try:
            response = await self.upstream.client.send(request, stream=True)
            try:
                end["status"] = status = response.status_code
                pieces = response.aiter_raw()
                if status != 200:
                    body = await proxy._read_capped(pieces, proxy.MAX_ERROR_BODY)
                    end |= {"tokens": 0, "cut": False, "error_type": proxy._error_type(body)}
                    refusal = proxy.provider_refusal(status, response.headers, body)
                else:
                    kept = [(k, v) for k, v in response.headers.raw if k.lower() in PASSED]
                    await send({"type": "http.response.start", "status": 200, "headers": kept})
                    async for piece in pieces:
                        if last:
                            part = {"type": "http.response.body", "body": last, "more_body": True}
                            await send(part)
                        data += piece
                        last = piece
            finally:
                await response.aclose()
            if refusal is None:
                parsed = proxy.parse_stream(bytes(data))
                if parsed.tokens is not None and parsed.whole:
                    end |= {"tokens": parsed.tokens, "cut": False}
                # Only the names of the tools it calls: the log holds no text of the model.
                used = [{k: block.get(k) for k in ("type", "name")} for block in parsed.content]
                end |= {"usage": parsed.usage, "stop_reason": parsed.stop_reason, "content": used}
        except httpx2.HTTPError as error:
            if isinstance(error, proxy.UNSENT_ERRORS):
                end |= {"tokens": 0, "cut": False}
            if end["status"] == 200:
                raise  # The agent has a part of the answer, and now sees it break.
            text = "the provider could not be reached"
            raise proxy.Refused(502, "api_error", text, counted=False) from None
        except asyncio.CancelledError:
            end["gone"] = True  # The agent left. The provider did not break it off.
            raise
        finally:
            self.log("model_response", start, request=seq, **end)
            if not end["cut"]:
                self.left += most - self.price(end.get("usage", {}))
        if refusal is not None:
            return await proxy._send_reply(send, refusal)
        await send({"type": "http.response.body", "body": last})

    async def tool(
        self,
        start: int,
        name: str,
        value: dict[str, Any],
        receive: proxy.Receive,
        send: proxy.Send,
    ) -> None:
        # A new id for each call: nothing connects it with an earlier one.
        ids = {"operation_id": uuid4().hex, "name": name}
        self.log("tool_intent", start, **ids)
        call = ToolCall(self.workspace, value, ids["operation_id"], start)
        result = await asyncio.to_thread(self.tools[name].run, call)
        held = name == self.hold and not result.is_error
        self.log("tool_result", start, **ids, is_error=result.is_error, held=held)
        if held:
            self.hold = ""
            await proxy._until_gone(receive)
        else:
            await reply(send, {"content": result.content, "is_error": result.is_error})


async def reply(send: proxy.Send, content: Any) -> None:
    await proxy._send_reply(send, proxy.Reply(200, body=json.dumps(content).encode()))


def create() -> Gateway:
    return Gateway(environ)
