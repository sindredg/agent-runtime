"""The container a tool call runs in: built from fixed settings, the command its only input."""

import uuid
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from runtime.sandbox.docker import REQUEST_TIMEOUT
from runtime.sandbox.runner import (
    EPOCH_LABEL,
    JOB_LABEL,
    LABEL,
    SandboxSettings,
    container_config,
    ends_within,
    under_timeout,
)
from runtime.sandbox.seccomp import SECURITY_OPT

SETTINGS = SandboxSettings(image="sandbox:test", volume="workspaces")
JOB = uuid.UUID("01a1d655-88bd-7468-afc4-5ca3a1947906")
EPOCH = 7
# The shell the container starts. It becomes `timeout`, PID 1, with its own
# stderr on /dev/null, and gives the command the real stderr back.
SCRIPT = (
    'exec 3>&2 2>/dev/null; exec /usr/bin/timeout --signal=KILL -- "$0"'
    ' /bin/sh -c \'exec 2>&3 3>&-; exec "$@"\' sh "$@"'
)
# What runs before the command: that shell, then the timeout inside the
# container, at the worker's timeout plus a margin.
PREFIX = ["/bin/sh", "-c", SCRIPT, "32"]


def test_the_container_is_locked_down() -> None:
    config = container_config(SETTINGS, JOB, EPOCH, ["ls"])
    host = config["HostConfig"]

    assert config["Image"] == "sandbox:test"
    assert config["User"] == "10001:10001"
    assert config["NetworkDisabled"] is True
    assert config["Tty"] is False
    assert config["OpenStdin"] is False
    assert host["NetworkMode"] == "none"
    assert host["ReadonlyRootfs"] is True
    assert host["CapDrop"] == ["ALL"]
    assert "CapAdd" not in host
    # The derived seccomp profile (ADR 0045).
    assert host["SecurityOpt"] == ["no-new-privileges:true", SECURITY_OPT]
    assert host["Privileged"] is False
    assert host["NanoCpus"] == 1_000_000_000
    # Swap equal to memory: no swap on top of the limit.
    assert host["Memory"] == host["MemorySwap"] == 256 * 1024 * 1024
    assert host["PidsLimit"] == 64
    # No raised priority and no real-time policy for any process in it.
    assert host["Ulimits"] == [
        {"Name": "nice", "Soft": 0, "Hard": 0},
        {"Name": "rtprio", "Soft": 0, "Hard": 0},
    ]
    # Output reaches the worker through the attach stream only. No log
    # driver keeps a copy on the host.
    assert host["LogConfig"] == {"Type": "none", "Config": {}}
    assert host["Tmpfs"] == {"/tmp": "rw,noexec,nosuid,nodev,size=16m"}  # noqa: S108
    assert "Binds" not in host
    assert "Devices" not in host
    # `timeout` is PID 1, so the command cannot stop it (see the runner).
    assert host["Init"] is False


def test_the_one_mount_is_the_jobs_own_directory_of_the_volume() -> None:
    config = container_config(SETTINGS, JOB, EPOCH, ["ls"])

    assert config["HostConfig"]["Mounts"] == [
        {
            "Type": "volume",
            "Source": "workspaces",
            "Target": "/workspace",
            "ReadOnly": False,
            "VolumeOptions": {"NoCopy": True, "Subpath": str(JOB)},
        }
    ]
    assert config["WorkingDir"] == "/workspace"


def test_the_container_names_its_job_and_lease_epoch() -> None:
    config = container_config(SETTINGS, JOB, EPOCH, ["ls"])

    assert config["Labels"] == {LABEL: "1", JOB_LABEL: str(JOB), EPOCH_LABEL: "7"}


def test_the_command_runs_under_a_timeout_inside_the_container() -> None:
    """So that it ends when the worker that started it is gone."""
    short = SandboxSettings(image="sandbox:test", volume="workspaces", timeout=2.5)

    config = container_config(short, JOB, EPOCH, ["-x", "y"])

    # The seconds and the command are arguments of the shell, never part of
    # its script. A command that starts with a dash is still the command.
    assert config["Cmd"] == ["/bin/sh", "-c", SCRIPT, "4.5", "-x", "y"]


def test_an_empty_command_is_refused() -> None:
    with pytest.raises(ValueError, match="no command"):
        under_timeout("32", [])
    with pytest.raises(ValueError, match="no command"):
        container_config(SETTINGS, JOB, EPOCH, [])


def test_a_container_ends_within_the_start_bound_plus_its_timeout() -> None:
    settings = SandboxSettings(
        image="sandbox:test", volume="workspaces", timeout=30, start_within=15
    )

    # Start no later than 15 s, the start request takes up to its own
    # timeout, then the command's timeout inside the container.
    assert ends_within(settings) == 15 + REQUEST_TIMEOUT + 30 + 2


def without_command(config: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in config.items() if key != "Cmd"}


@given(
    first=st.lists(st.text(), min_size=1, max_size=5),
    second=st.lists(st.text(), min_size=1, max_size=5),
)
def test_the_command_reaches_only_the_command(first: list[str], second: list[str]) -> None:
    one = container_config(SETTINGS, JOB, EPOCH, first)
    two = container_config(SETTINGS, JOB, EPOCH, second)

    assert one["Cmd"] == PREFIX + first
    assert two["Cmd"] == PREFIX + second
    assert without_command(one) == without_command(two)


@pytest.mark.parametrize(
    "user", ["0:0", "0:10001", "10001:0", "00:5", "root", "10001", "", "1:2:3", "-1:5"]
)
def test_a_user_that_is_root_or_not_numeric_is_refused(user: str) -> None:
    with pytest.raises(ValueError, match="user"):
        SandboxSettings(image="sandbox:test", volume="workspaces", user=user)


@pytest.mark.parametrize(
    "field",
    [
        {"timeout": 0},
        {"timeout": float("nan")},
        {"timeout": float("inf")},
        {"start_within": 0},
        {"start_within": float("nan")},
        {"start_within": float("inf")},
        {"timeout": 86_400.5},
        {"start_within": 86_401},
        {"output_limit": 0},
        {"cpus": 0},
        {"cpus": 0.001},
        {"cpus": float("nan")},
        {"memory": 0},
        {"pids": 0},
        {"tmp_size": 0},
        {"tmp_size": 1024 * 1024 - 1},
        {"image": ""},
        {"volume": ""},
    ],
)
def test_a_limit_that_is_not_positive_is_refused(field: dict[str, Any]) -> None:
    values: dict[str, Any] = {"image": "sandbox:test", "volume": "workspaces"} | field
    with pytest.raises(ValueError, match=next(iter(field))):
        SandboxSettings(**values)
