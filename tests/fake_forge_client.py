"""The fake forge's app behind an HTTP client transport, for unit tests of the forge tools.

The tools' clients reach the app as they reach the stack's fake forge, by
its name. The pytest setting `pythonpath` puts `tests/` on the path.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, cast

import httpx2
from fastapi.testclient import TestClient

from fake_forge.app import create_app
from forge_tools.forge import Forge
from runtime.tools.trackers import Network

URL = "http://fake-forge:8000"
REPO = "acme/app"
TOKEN = "notarealtoken"  # noqa: S105 - made up
FORGE = Forge(URL, REPO, TOKEN)
# A hook may answer a request itself, at once or later; None passes it on to the app.
type Hook = Callable[[httpx2.Request], httpx2.Response | Awaitable[httpx2.Response] | None]


class FakeForge:
    """The app, a transport to it, and what the test reads back."""

    def __init__(self) -> None:
        self.client = TestClient(create_app(), base_url=URL)
        self.hook: Hook | None = None
        # Seconds each request of this method waits, without blocking the
        # tool's event loop, before it is answered.
        self.delay: tuple[str, float] | None = None
        self.seen: list[httpx2.Request] = []
        self.transport: Network = httpx2.MockTransport(cast(Any, self._handle))

    def _handle(self, request: httpx2.Request) -> httpx2.Response | Awaitable[httpx2.Response]:
        if self.delay is not None and request.method == self.delay[0]:
            seconds = self.delay[1]

            async def later() -> httpx2.Response:
                await asyncio.sleep(seconds)
                answer = self._answer(request)
                return answer if isinstance(answer, httpx2.Response) else await answer

            return later()
        return self._answer(request)

    def _answer(self, request: httpx2.Request) -> httpx2.Response | Awaitable[httpx2.Response]:
        self.seen.append(request)
        if self.hook is not None and (answer := self.hook(request)) is not None:
            return answer
        answer = self.client.request(
            request.method, str(request.url), content=request.content, headers=request.headers
        )
        return httpx2.Response(answer.status_code, headers=answer.headers, content=answer.content)

    def requests(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = self.client.get("/_fake/requests").json()
        return found

    def branches(self) -> dict[str, Any]:
        found: dict[str, Any] = self.client.get("/_fake/branches").json()
        return found

    def pulls(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = self.client.get("/_fake/pulls").json()
        return found

    def store(self, request: httpx2.Request) -> int:
        """Send `request` to the app as it is, for a hook that answers otherwise. Its status."""
        stored = self.client.request(
            request.method, str(request.url), content=request.content, headers=request.headers
        )
        return stored.status_code

    def delete_branch(self, branch: str) -> None:
        """Delete `branch`, as its owner would in Gitea."""
        gone = self.client.delete(
            f"/api/v1/repos/{REPO}/branches/{branch}", headers={"Authorization": f"token {TOKEN}"}
        )
        gone.raise_for_status()

    def close(self, number: int) -> None:
        """Close pull request `number`, as its owner would in Gitea."""
        closed = self.client.patch(
            f"/api/v1/repos/{REPO}/pulls/{number}",
            json={"state": "closed"},
            headers={"Authorization": f"token {TOKEN}"},
        )
        closed.raise_for_status()

    def seed(self, **fields: Any) -> None:
        self.client.post("/_fake/seed", json=fields).raise_for_status()
