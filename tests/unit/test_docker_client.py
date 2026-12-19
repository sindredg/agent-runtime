"""The Docker client: which calls it makes, and what it does with Docker's answers."""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable

import httpx2
import pytest

from runtime.sandbox.docker import Docker, DockerError, SandboxError

type Handler = Callable[[httpx2.Request], httpx2.Response]


def with_docker[T](handler: Handler, body: Callable[[Docker], Awaitable[T]]) -> T:
    async def go() -> T:
        docker = Docker("/unused", transport=httpx2.MockTransport(handler))
        try:
            return await body(docker)
        finally:
            await docker.aclose()

    return asyncio.run(go())


def test_create_sends_the_name_and_config_to_the_pinned_api_version() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(201, json={"Id": "abc", "Warnings": []})

    with_docker(handler, lambda docker: docker.create("sandbox-1", {"Image": "x"}))
    assert seen[0].method == "POST"
    assert seen[0].url.path == "/v1.45/containers/create"
    assert dict(seen[0].url.params) == {"name": "sandbox-1"}
    assert json.loads(seen[0].content) == {"Image": "x"}


def test_an_error_status_carries_dockers_message() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"message": "No such image: x"})

    with pytest.raises(DockerError, match="404: No such image: x") as raised:
        with_docker(handler, lambda docker: docker.create("sandbox-1", {"Image": "x"}))
    assert raised.value.status == 404


def test_a_daemon_that_cannot_be_reached_is_a_sandbox_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("no socket", request=request)

    with pytest.raises(SandboxError, match="could not be reached"):
        with_docker(handler, lambda docker: docker.start("abc"))


def test_remove_forces_and_accepts_a_container_that_is_gone() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(404, json={"message": "No such container"})

    with_docker(handler, lambda docker: docker.remove("abc"))
    assert seen[0].method == "DELETE"
    assert seen[0].url.path == "/v1.45/containers/abc"
    assert seen[0].url.params["force"] == "1"


IN_PROGRESS = {"message": "removal of container abc is already in progress"}


def test_a_removal_already_under_way_elsewhere_is_waited_out() -> None:
    """A sweep and a claim can remove one container at once: the second gets a 409."""
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.method)
        if request.method == "DELETE":
            return httpx2.Response(409, json=IN_PROGRESS)
        assert request.url.path == "/v1.45/containers/abc/json"
        # There for two looks, then gone.
        if seen.count("GET") < 3:
            return httpx2.Response(200, json={"Id": "abc"})
        return httpx2.Response(404, json={"message": "No such container: abc"})

    with_docker(handler, lambda docker: docker.remove("abc"))
    assert seen == ["DELETE", "GET", "GET", "GET"]


def test_a_removal_under_way_elsewhere_that_never_ends_is_a_sandbox_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "DELETE":
            return httpx2.Response(409, json=IN_PROGRESS)
        return httpx2.Response(200, json={"Id": "abc"})

    with pytest.raises(SandboxError, match=r"not removed within 0\.3 s"):
        with_docker(handler, lambda docker: docker.remove("abc", within=0.3))


def test_any_other_conflict_on_removal_is_a_docker_error() -> None:
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.method)
        if request.method == "DELETE":
            return httpx2.Response(409, json={"message": "container is paused"})
        return httpx2.Response(200, json={"Id": "abc"})

    with pytest.raises(DockerError, match="409: container is paused") as raised:
        with_docker(handler, lambda docker: docker.remove("abc", within=0.3))
    assert raised.value.status == 409
    # Not waited for as a removal under way.
    assert seen == ["DELETE"]


def test_wait_returns_the_exit_status() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"StatusCode": 3})

    assert with_docker(handler, lambda docker: docker.wait("abc")) == 3


@pytest.mark.parametrize("body", [[], {}, {"StatusCode": "3"}, "x"])
def test_wait_without_an_exit_status_is_a_sandbox_error(body: object) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=body)

    with pytest.raises(SandboxError, match="no exit status"):
        with_docker(handler, lambda docker: docker.wait("abc"))


def test_inspect_returns_what_docker_knows_of_the_container() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={"Id": "abc", "State": {"OOMKilled": True}})

    found = with_docker(handler, lambda docker: docker.inspect("job-1"))

    assert found == {"Id": "abc", "State": {"OOMKilled": True}}
    assert seen[0].method == "GET"
    assert seen[0].url.path == "/v1.45/containers/job-1/json"


@pytest.mark.parametrize("body", [b"not json", b"[]", b'"abc"'])
def test_an_inspect_answer_that_is_not_an_object_is_a_sandbox_error(body: bytes) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=body)

    with pytest.raises(SandboxError, match="answer about a container"):
        with_docker(handler, lambda docker: docker.inspect("abc"))


def test_inspect_of_a_container_that_is_gone_is_a_docker_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"message": "No such container: abc"})

    with pytest.raises(DockerError, match="404: No such container") as raised:
        with_docker(handler, lambda docker: docker.inspect("abc"))
    assert raised.value.status == 404


def test_info_returns_what_docker_says_of_itself() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={"NCPU": 8, "ServerVersion": "29.1.3"})

    found = with_docker(handler, lambda docker: docker.info())

    assert found == {"NCPU": 8, "ServerVersion": "29.1.3"}
    assert seen[0].method == "GET"
    assert seen[0].url.path == "/v1.45/info"


@pytest.mark.parametrize(
    ("body", "refusal"),
    [
        (b"not json", "is not JSON"),
        (b"[]", "has an unexpected shape"),
        (b'"abc"', "has an unexpected shape"),
    ],
)
def test_an_info_answer_that_is_not_an_object_is_a_sandbox_error(body: bytes, refusal: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=body)

    with pytest.raises(SandboxError, match=f"Docker's answer about itself {refusal}"):
        with_docker(handler, lambda docker: docker.info())


def test_an_info_refused_is_a_docker_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(403, json={"message": "blocked"})

    with pytest.raises(DockerError, match="403: blocked"):
        with_docker(handler, lambda docker: docker.info())


async def frames() -> AsyncIterator[bytes]:
    # A stream in two chunks, as a socket may deliver it.
    yield b"\x01\x00\x00\x00"
    yield b"\x00\x00\x00\x01x"


def test_attach_yields_the_raw_stream() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1.45/containers/abc/attach"
        assert dict(request.url.params) == {"stream": "1", "stdout": "1", "stderr": "1"}
        return httpx2.Response(200, content=frames())

    async def body(docker: Docker) -> bytes:
        async with docker.attach("abc") as stream:
            return b"".join([chunk async for chunk in stream])

    assert with_docker(handler, body) == b"\x01\x00\x00\x00\x00\x00\x00\x01x"


def test_attach_refused_is_a_docker_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(409, json={"message": "container is stopped"})

    async def body(docker: Docker) -> None:
        async with docker.attach("abc"):
            pass

    with pytest.raises(DockerError, match="409: container is stopped"):
        with_docker(handler, body)


def test_containers_lists_every_container_with_the_labels() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=[{"Id": "abc", "Labels": {"a": "1"}}])

    found = with_docker(handler, lambda docker: docker.containers({"a": "1", "b": "two"}))

    assert found == [{"Id": "abc", "Labels": {"a": "1"}}]
    assert seen[0].method == "GET"
    assert seen[0].url.path == "/v1.45/containers/json"
    # Stopped ones too: a container that ended is still to be removed.
    assert seen[0].url.params["all"] == "1"
    assert json.loads(seen[0].url.params["filters"]) == {"label": ["a=1", "b=two"]}


@pytest.mark.parametrize("body", [{"Id": "abc"}, [{"Labels": {}}], [{"Id": 5}], ["abc"]])
def test_a_list_of_containers_of_another_shape_is_a_sandbox_error(body: object) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=body)

    with pytest.raises(SandboxError, match="list of containers"):
        with_docker(handler, lambda docker: docker.containers({"a": "1"}))


def test_kill_sends_the_signal() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(204)

    with_docker(handler, lambda docker: docker.kill("guard-1", "TERM"))

    assert seen[0].method == "POST"
    assert seen[0].url.path == "/v1.45/containers/guard-1/kill"
    assert dict(seen[0].url.params) == {"signal": "TERM"}


def test_network_subnets_are_read_from_the_ipam_config() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1.45/networks/stack-net"
        config = [{"Subnet": "172.21.0.0/16", "Gateway": "172.21.0.1"}, {"Subnet": "fd00::/64"}]
        return httpx2.Response(200, json={"Name": "stack-net", "IPAM": {"Config": config}})

    subnets = with_docker(handler, lambda docker: docker.network_subnets("stack-net"))

    assert subnets == ["172.21.0.0/16", "fd00::/64"]


def test_networks_are_listed_by_their_labels() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=[{"Name": "a-models", "Id": "1"}, {"Name": "b-models"}])

    names = with_docker(handler, lambda docker: docker.networks({"agent-runtime.models": "true"}))

    assert names == ["a-models", "b-models"]
    assert seen[0].method == "GET"
    assert seen[0].url.path == "/v1.45/networks"
    assert json.loads(seen[0].url.params["filters"]) == {"label": ["agent-runtime.models=true"]}


@pytest.mark.parametrize("body", [{}, [{"Id": "1"}], [{"Name": 3}]])
def test_a_list_of_networks_of_another_shape_is_a_sandbox_error(body: object) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=body)

    with pytest.raises(SandboxError, match="list of networks"):
        with_docker(handler, lambda docker: docker.networks({"a": "b"}))


def test_a_network_is_inspected_by_name() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1.45/networks/models"
        return httpx2.Response(200, json={"Name": "models", "Internal": True})

    assert with_docker(handler, lambda docker: docker.network("models"))["Internal"] is True


@pytest.mark.parametrize("body", [{"IPAM": {"Config": []}}, {"IPAM": {"Config": None}}, {}, []])
def test_a_network_without_subnets_is_a_sandbox_error(body: object) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=body)

    with pytest.raises(SandboxError, match="no subnets"):
        with_docker(handler, lambda docker: docker.network_subnets("n"))
