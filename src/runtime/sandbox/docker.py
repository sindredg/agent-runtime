"""The few calls of the Docker Engine API the worker needs, over the unix socket.

The API is plain HTTP, so the worker's HTTP client is enough and no Docker
library is added (ADR 0008).
"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

import httpx2

# The oldest API version with `Subpath` on a volume mount, which gives a
# container one job's directory of the workspace volume. A newer daemon
# answers older versions down to its minimum (1.44 for Docker 29).
API_VERSION = "1.45"
# Seconds for one request. Reading the output of a running command has no
# such limit: the command's own timeout bounds it.
REQUEST_TIMEOUT = 10.0
# What Docker's 409 says when another removal of the container is under way
# (`daemon/delete.go`: "removal of container <name> is already in progress").
REMOVAL_IN_PROGRESS = "is already in progress"
# Seconds between two looks at a container that another removal is taking away.
REMOVAL_POLL = 0.1


class SandboxError(Exception):
    """Docker did not do what the sandbox asked, or could not be reached."""


class DockerError(SandboxError):
    """Docker answered with an error status."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"Docker answered {status}: {message}")
        self.status = status


def _message(response: httpx2.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:500]
    message = body.get("message") if isinstance(body, dict) else None
    return message[:500] if isinstance(message, str) else response.text[:500]


@contextmanager
def _unreachable() -> Iterator[None]:
    """A transport failure becomes a SandboxError."""
    try:
        yield
    except httpx2.HTTPError as error:
        raise SandboxError(f"Docker could not be reached: {error!r}") from error


class Docker:
    """A client for one Docker daemon. Close it with `aclose`."""

    def __init__(self, socket_path: str, *, transport: httpx2.AsyncBaseTransport | None = None):
        self._http = httpx2.AsyncClient(
            transport=transport or httpx2.AsyncHTTPTransport(uds=socket_path),
            # The host name is not used on a unix socket. The path carries
            # the API version, so every call speaks the same one.
            base_url=f"http://docker/v{API_VERSION}",
            timeout=REQUEST_TIMEOUT,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _send(self, method: str, path: str, *ok: int, **kwargs: Any) -> httpx2.Response:
        with _unreachable():
            response = await self._http.request(method, path, **kwargs)
        if response.status_code not in ok:
            raise DockerError(response.status_code, _message(response))
        return response

    async def create(self, name: str, config: dict[str, Any]) -> None:
        """Create a container with this name. The image must be there: nothing is pulled.

        The other calls take the name in place of an id.
        """
        await self._send("POST", "/containers/create", 201, params={"name": name}, json=config)

    @asynccontextmanager
    async def attach(self, container_id: str) -> AsyncIterator[AsyncIterator[bytes]]:
        """The container's stdout and stderr as raw frames, from before it starts to its end.

        Attach before `start`, or the first output can be missed.
        """
        with _unreachable():
            async with self._http.stream(
                "POST",
                f"/containers/{container_id}/attach",
                params={"stream": "1", "stdout": "1", "stderr": "1"},
                timeout=httpx2.Timeout(REQUEST_TIMEOUT, read=None),
            ) as response:
                if response.status_code != 200:
                    await response.aread()
                    raise DockerError(response.status_code, _message(response))
                yield response.aiter_raw()

    async def start(self, container_id: str) -> None:
        await self._send("POST", f"/containers/{container_id}/start", 204)

    async def wait(self, container_id: str) -> int:
        """Wait until the container has stopped and return its exit status."""
        response = await self._send("POST", f"/containers/{container_id}/wait", 200)
        try:
            status = response.json()["StatusCode"]
        except ValueError, LookupError, TypeError:
            status = None
        if not isinstance(status, int):
            raise SandboxError("Docker gave no exit status")
        return status

    async def info(self) -> dict[str, Any]:
        """What Docker says of itself and its host, such as `NCPU`, its host's CPUs."""
        response = await self._send("GET", "/info", 200)
        try:
            found = response.json()
        except ValueError as error:
            raise SandboxError("Docker's answer about itself is not JSON") from error
        if not isinstance(found, dict):
            raise SandboxError("Docker's answer about itself has an unexpected shape")
        return found

    async def inspect(self, container_id: str) -> dict[str, Any]:
        """What Docker knows of the container: its config and its state, such as `OOMKilled`."""
        response = await self._send("GET", f"/containers/{container_id}/json", 200)
        try:
            found = response.json()
        except ValueError as error:
            raise SandboxError("Docker's answer about a container is not JSON") from error
        if not isinstance(found, dict):
            raise SandboxError("Docker's answer about a container has an unexpected shape")
        return found

    async def containers(self, labels: dict[str, str]) -> list[dict[str, Any]]:
        """Every container, running or not, that has all these labels with these values."""
        filters = json.dumps({"label": [f"{key}={value}" for key, value in labels.items()]})
        response = await self._send(
            "GET", "/containers/json", 200, params={"all": "1", "filters": filters}
        )
        try:
            found = response.json()
        except ValueError as error:
            raise SandboxError("Docker's list of containers is not JSON") from error
        if not isinstance(found, list) or not all(
            isinstance(item, dict) and isinstance(item.get("Id"), str) for item in found
        ):
            raise SandboxError("Docker's list of containers has an unexpected shape")
        return found

    async def kill(self, container_id: str, signal: str) -> None:
        """Send `signal` to the container's main process."""
        await self._send("POST", f"/containers/{container_id}/kill", 204, params={"signal": signal})

    async def networks(self, labels: dict[str, str]) -> list[str]:
        """The names of every network that has all these labels with these values."""
        filters = json.dumps({"label": [f"{key}={value}" for key, value in labels.items()]})
        response = await self._send("GET", "/networks", 200, params={"filters": filters})
        try:
            found = response.json()
        except ValueError as error:
            raise SandboxError("Docker's list of networks is not JSON") from error
        if not isinstance(found, list) or not all(
            isinstance(item, dict) and isinstance(item.get("Name"), str) for item in found
        ):
            raise SandboxError("Docker's list of networks has an unexpected shape")
        return [item["Name"] for item in found]

    async def network(self, name: str) -> dict[str, Any]:
        """Docker's inspection of a network."""
        response = await self._send("GET", f"/networks/{name}", 200)
        try:
            found = response.json()
        except ValueError as error:
            raise SandboxError(f"Docker's answer for network {name!r} is not JSON") from error
        if not isinstance(found, dict):
            raise SandboxError(f"Docker's answer for network {name!r} has an unexpected shape")
        return found

    async def network_subnets(self, name: str) -> list[str]:
        """The subnets of a Docker network, as its IPAM configuration gives them."""
        response = await self._send("GET", f"/networks/{name}", 200)
        try:
            configs = response.json()["IPAM"]["Config"] or []
            subnets = [config["Subnet"] for config in configs if "Subnet" in config]
        except (ValueError, LookupError, TypeError) as error:
            raise SandboxError(f"Docker's answer for network {name!r} has no subnets") from error
        if not subnets or not all(isinstance(subnet, str) for subnet in subnets):
            raise SandboxError(f"Docker's answer for network {name!r} has no subnets")
        return subnets

    async def remove(self, container_id: str, *, within: float = REQUEST_TIMEOUT) -> None:
        """Remove the container, killing it first if it still runs. Gone already is fine.

        Docker answers 409 while another removal of the same container is
        under way, such as a sweep's beside a claim's. The container is then
        looked up until it is gone. All of it takes at most `within`
        seconds; a container still there after that is a SandboxError.
        """
        try:
            async with asyncio.timeout(within):
                with _unreachable():
                    response = await self._http.request(
                        "DELETE", f"/containers/{container_id}", params={"force": "1"}
                    )
                if response.status_code in (204, 404):
                    return
                message = _message(response)
                if response.status_code != 409 or REMOVAL_IN_PROGRESS not in message:
                    raise DockerError(response.status_code, message)
                await self._gone(container_id)
        except TimeoutError as error:
            raise SandboxError(
                f"container {container_id} was not removed within {within:g} s"
            ) from error

    async def _gone(self, container_id: str) -> None:
        """Return once Docker no longer knows the container."""
        while True:
            with _unreachable():
                response = await self._http.request("GET", f"/containers/{container_id}/json")
            if response.status_code == 404:
                return
            if response.status_code != 200:
                raise DockerError(response.status_code, _message(response))
            await asyncio.sleep(REMOVAL_POLL)
