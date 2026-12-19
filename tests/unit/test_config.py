"""Settings from environment variables."""

from pathlib import Path

import pytest

from runtime.api.bounds import MAX_TIMEOUT_SECONDS, MAX_TOKEN_BUDGET
from runtime.config import (
    ApiConfig,
    ClaudeCodeConfig,
    ConfigError,
    ProviderConfig,
    TrackerConfig,
    WorkerConfig,
)
from runtime.sandbox.runner import MIB, SandboxSettings
from runtime.store.kinds import JobKind

ENV = {"ANTHROPIC_API_KEY": "k", "MODEL": "some-model"}


def test_defaults() -> None:
    config = ProviderConfig.from_env(ENV)
    assert config == ProviderConfig(
        api_key="k", base_url=None, model="some-model", max_tokens=16_000
    )


def test_base_url_and_max_tokens_are_read() -> None:
    config = ProviderConfig.from_env(
        {**ENV, "ANTHROPIC_BASE_URL": "http://fake:8000", "MAX_TOKENS": "512"}
    )
    assert config.base_url == "http://fake:8000"
    assert config.max_tokens == 512


def test_an_empty_base_url_means_the_default() -> None:
    assert ProviderConfig.from_env({**ENV, "ANTHROPIC_BASE_URL": ""}).base_url is None


@pytest.mark.parametrize("missing", ["ANTHROPIC_API_KEY", "MODEL"])
def test_a_missing_required_setting_is_named(missing: str) -> None:
    env = {name: value for name, value in ENV.items() if name != missing}
    with pytest.raises(ConfigError, match=missing):
        ProviderConfig.from_env(env)


@pytest.mark.parametrize("value", ["0", "-5", "many", "1.5"])
def test_max_tokens_must_be_a_positive_integer(value: str) -> None:
    with pytest.raises(ConfigError, match="MAX_TOKENS"):
        ProviderConfig.from_env({**ENV, "MAX_TOKENS": value})


WORKER_ENV = {**ENV, "DATABASE_URL": "postgresql://u:p@h/db"}


def test_worker_defaults() -> None:
    config = WorkerConfig.from_env(WORKER_ENV)
    assert config.database_url == "postgresql://u:p@h/db"
    assert config.provider == ProviderConfig.from_env(ENV)
    assert config.worker_id
    assert config.workspace_root == Path("/tmp/workspaces")  # noqa: S108
    assert config.poll_interval == 1.0
    assert config.alive_file == Path("/tmp/worker.alive")  # noqa: S108
    assert config.lease_seconds == 30.0
    assert config.heartbeat_seconds == 10.0
    assert config.tracker is None
    assert config.sandbox is None
    assert config.sweep_interval == 300.0
    assert config.summary_trigger is None


def test_the_summary_trigger_is_read() -> None:
    config = WorkerConfig.from_env({**WORKER_ENV, "SUMMARY_TRIGGER": "80000"})
    assert config.summary_trigger == 80_000
    assert WorkerConfig.from_env({**WORKER_ENV, "SUMMARY_TRIGGER": ""}).summary_trigger is None


@pytest.mark.parametrize("value", ["0", "-1", "soon", "1.5"])
def test_the_summary_trigger_must_be_a_positive_integer(value: str) -> None:
    with pytest.raises(ConfigError, match="SUMMARY_TRIGGER"):
        WorkerConfig.from_env({**WORKER_ENV, "SUMMARY_TRIGGER": value})


def test_a_worker_claims_agent_jobs_by_default() -> None:
    assert WorkerConfig.from_env(WORKER_ENV).kinds == (JobKind.AGENT,)
    assert WorkerConfig.from_env({**WORKER_ENV, "WORKER_KINDS": ""}).kinds == (JobKind.AGENT,)


@pytest.mark.parametrize("value", ["agent", " agent ", "agent,agent"])
def test_the_worker_kinds_are_read(value: str) -> None:
    assert WorkerConfig.from_env({**WORKER_ENV, "WORKER_KINDS": value}).kinds == (JobKind.AGENT,)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("robot", "unknown kind 'robot'"),
        ("agent,Agent", "unknown kind 'Agent'"),
        ("agent,", "kind names separated by commas"),
        (",", "kind names separated by commas"),
    ],
)
def test_a_kind_the_worker_cannot_run_is_refused_at_start(value: str, message: str) -> None:
    with pytest.raises(ConfigError, match=f"WORKER_KINDS .*{message}"):
        WorkerConfig.from_env({**WORKER_ENV, "WORKER_KINDS": value})


def test_worker_settings_are_read() -> None:
    config = WorkerConfig.from_env(
        {
            **WORKER_ENV,
            "WORKER_ID": "w7",
            "WORKSPACE_ROOT": "/data/ws",
            "POLL_INTERVAL_SECONDS": "0.25",
            "WORKER_ALIVE_FILE": "/run/alive",
            "LEASE_SECONDS": "2.5",
            "HEARTBEAT_SECONDS": "0.5",
            "TRACKER_URL": "http://fake-tracker:8000/",
            "SWEEP_INTERVAL_SECONDS": "60",
        }
    )
    assert config.worker_id == "w7"
    assert config.workspace_root == Path("/data/ws")
    assert config.poll_interval == 0.25
    assert config.alive_file == Path("/run/alive")
    assert config.lease_seconds == 2.5
    assert config.heartbeat_seconds == 0.5
    assert config.tracker == TrackerConfig("fake", "http://fake-tracker:8000")
    assert config.sweep_interval == 60.0


def test_worker_needs_a_database_url() -> None:
    with pytest.raises(ConfigError, match="DATABASE_URL"):
        WorkerConfig.from_env(ENV)


@pytest.mark.parametrize("value", ["0", "-1", "soon", "nan", "inf"])
def test_poll_interval_must_be_a_positive_number(value: str) -> None:
    with pytest.raises(ConfigError, match="POLL_INTERVAL_SECONDS"):
        WorkerConfig.from_env({**WORKER_ENV, "POLL_INTERVAL_SECONDS": value})


@pytest.mark.parametrize("value", ["0", "-1", "often", "nan", "inf"])
def test_sweep_interval_must_be_a_positive_number(value: str) -> None:
    with pytest.raises(ConfigError, match="SWEEP_INTERVAL_SECONDS"):
        WorkerConfig.from_env({**WORKER_ENV, "SWEEP_INTERVAL_SECONDS": value})


@pytest.mark.parametrize("value", ["0", "-1", "long", "nan", "inf"])
def test_lease_seconds_must_be_a_positive_number(value: str) -> None:
    with pytest.raises(ConfigError, match="LEASE_SECONDS"):
        WorkerConfig.from_env({**WORKER_ENV, "LEASE_SECONDS": value})


@pytest.mark.parametrize("value", ["0", "-1", "often", "nan", "inf"])
def test_heartbeat_seconds_must_be_a_positive_number(value: str) -> None:
    with pytest.raises(ConfigError, match="HEARTBEAT_SECONDS"):
        WorkerConfig.from_env({**WORKER_ENV, "HEARTBEAT_SECONDS": value})


@pytest.mark.parametrize(
    "env",
    [
        # The default heartbeat of 10 s does not fit a 5 s lease.
        {"LEASE_SECONDS": "5"},
        {"LEASE_SECONDS": "5", "HEARTBEAT_SECONDS": "5"},
        {"HEARTBEAT_SECONDS": "31"},
    ],
)
def test_the_heartbeat_must_be_shorter_than_the_lease(env: dict[str, str]) -> None:
    with pytest.raises(ConfigError, match="shorter than LEASE_SECONDS"):
        WorkerConfig.from_env({**WORKER_ENV, **env})


@pytest.mark.parametrize(
    "value",
    [
        "fake-tracker:8000",
        "ftp://tracker",
        "file:///etc/passwd",
        "http://",
        "http://gitea:3000/?x=",
        "http://gitea:3000#",
        "http://user:pw@gitea:3000",
        "http:user:pw@gitea",
        "https:/user:pw@gitea",
        "http://[::1",
    ],
)
def test_the_tracker_url_must_be_a_plain_http_or_https_url(value: str) -> None:
    with pytest.raises(ConfigError, match="TRACKER_URL") as raised:
        WorkerConfig.from_env({**WORKER_ENV, "TRACKER_URL": value})
    # A password in the URL is not repeated.
    assert "pw" not in str(raised.value)


GITEA_ENV = {
    "TRACKER_KIND": "gitea",
    "TRACKER_URL": "http://gitea:3000/",
    "TRACKER_REPO": "lab-admin/shop",
    "TRACKER_TOKEN": "secretTokenValue0123",
}


def test_a_gitea_tracker_is_read_and_its_token_is_not_printed() -> None:
    config = WorkerConfig.from_env({**WORKER_ENV, **GITEA_ENV})
    assert config.tracker == TrackerConfig(
        "gitea", "http://gitea:3000", "lab-admin/shop", "secretTokenValue0123"
    )
    assert "secretTokenValue0123" not in repr(config)


def test_the_tracker_kind_is_fake_by_default_and_needs_a_url_to_offer_the_tool() -> None:
    assert WorkerConfig.from_env({**WORKER_ENV, "TRACKER_KIND": "gitea"}).tracker is None


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"TRACKER_KIND": "jira"}, "TRACKER_KIND"),
        ({"TRACKER_REPO": ""}, "TRACKER_REPO is not set"),
        ({"TRACKER_TOKEN": ""}, "TRACKER_TOKEN is not set"),
        ({"TRACKER_REPO": "shop"}, "owner/name"),
        ({"TRACKER_REPO": "a/b/../../admin"}, "owner/name"),
        ({"TRACKER_REPO": "a/b?x=1"}, "owner/name"),
        ({"TRACKER_REPO": "../.."}, "owner/name"),
        ({"TRACKER_REPO": "lab/.."}, "owner/name"),
        ({"TRACKER_TOKEN": "abc\n"}, "letters and digits"),
        ({"TRACKER_TOKEN": "s3cr3t\u00e9"}, "letters and digits"),
        ({"TRACKER_TOKEN": "a b"}, "letters and digits"),
    ],
)
def test_a_gitea_tracker_needs_a_repo_and_a_token_of_letters_and_digits(
    change: dict[str, str], message: str
) -> None:
    with pytest.raises(ConfigError, match=message) as raised:
        WorkerConfig.from_env({**WORKER_ENV, **GITEA_ENV, **change})
    # A refused token is not repeated in the error.
    if token := change.get("TRACKER_TOKEN"):
        assert token not in str(raised.value)


def test_the_sandbox_is_on_when_an_image_is_named() -> None:
    config = WorkerConfig.from_env(
        {**WORKER_ENV, "SANDBOX_IMAGE": "sandbox:dev", "SANDBOX_VOLUME": "workspaces"}
    )
    assert config.sandbox is not None
    assert config.sandbox.docker_socket == "/var/run/docker.sock"
    assert config.sandbox.settings == SandboxSettings(
        image="sandbox:dev", volume="workspaces", workspace_limit=1024 * MIB, watch_interval=1.0
    )


def test_sandbox_settings_are_read() -> None:
    config = WorkerConfig.from_env(
        {
            **WORKER_ENV,
            "SANDBOX_IMAGE": "sandbox:dev",
            "SANDBOX_VOLUME": "workspaces",
            "DOCKER_SOCKET": "/run/docker.sock",
            "SANDBOX_TIMEOUT_SECONDS": "2.5",
            "SANDBOX_WORKSPACE_LIMIT_MIB": "16",
            "SANDBOX_WORKSPACE_POLL_SECONDS": "0.25",
            "SANDBOX_WORKSPACE_FILE_LIMIT": "500",
        }
    )
    assert config.sandbox is not None
    assert config.sandbox.docker_socket == "/run/docker.sock"
    assert config.sandbox.settings.timeout == 2.5
    assert config.sandbox.settings.workspace_limit == 16 * MIB
    assert config.sandbox.settings.watch_interval == 0.25
    assert config.sandbox.settings.workspace_entries == 500


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SANDBOX_WORKSPACE_LIMIT_MIB", "0"),
        ("SANDBOX_WORKSPACE_LIMIT_MIB", "1.5"),
        ("SANDBOX_WORKSPACE_POLL_SECONDS", "0"),
        ("SANDBOX_WORKSPACE_POLL_SECONDS", "nan"),
        ("SANDBOX_WORKSPACE_FILE_LIMIT", "0"),
    ],
)
def test_the_workspace_limits_and_the_interval_must_be_positive(name: str, value: str) -> None:
    env = {"SANDBOX_IMAGE": "i", "SANDBOX_VOLUME": "v", name: value}
    with pytest.raises(ConfigError, match=name):
        WorkerConfig.from_env({**WORKER_ENV, **env})


def test_the_sandbox_needs_the_workspace_volume() -> None:
    with pytest.raises(ConfigError, match="SANDBOX_VOLUME"):
        WorkerConfig.from_env({**WORKER_ENV, "SANDBOX_IMAGE": "sandbox:dev"})


@pytest.mark.parametrize("value", ["0", "-1", "long", "nan", "inf"])
def test_the_sandbox_timeout_must_be_a_positive_number(value: str) -> None:
    env = {"SANDBOX_IMAGE": "i", "SANDBOX_VOLUME": "v", "SANDBOX_TIMEOUT_SECONDS": value}
    with pytest.raises(ConfigError, match="SANDBOX_TIMEOUT_SECONDS"):
        WorkerConfig.from_env({**WORKER_ENV, **env})


def test_api_defaults_listen_on_localhost() -> None:
    config = ApiConfig.from_env({"DATABASE_URL": "postgresql://u:p@h/db"})
    assert config == ApiConfig(
        database_url="postgresql://u:p@h/db",
        default_token_budget=1_000_000,
        default_timeout_seconds=3600,
        host="127.0.0.1",
        port=8000,
    )


def test_api_settings_are_read() -> None:
    config = ApiConfig.from_env(
        {
            "DATABASE_URL": "postgresql://u:p@h/db",
            "DEFAULT_TOKEN_BUDGET": "500",
            "DEFAULT_TIMEOUT_SECONDS": "60",
            "API_HOST": "0.0.0.0",  # noqa: S104 - a value under test, nothing listens
            "API_PORT": "9000",
        }
    )
    assert (config.default_token_budget, config.default_timeout_seconds) == (500, 60)
    assert (config.host, config.port) == ("0.0.0.0", 9000)  # noqa: S104


def test_api_needs_a_database_url() -> None:
    with pytest.raises(ConfigError, match="DATABASE_URL"):
        ApiConfig.from_env({})


@pytest.mark.parametrize(
    ("name", "most"),
    [("DEFAULT_TOKEN_BUDGET", MAX_TOKEN_BUDGET), ("DEFAULT_TIMEOUT_SECONDS", MAX_TIMEOUT_SECONDS)],
)
def test_an_api_default_takes_the_bounds_a_submission_has(name: str, most: int) -> None:
    """Past it, a submission without its own value would fail at the insert, or with a 500."""
    env = {"DATABASE_URL": "postgresql://u:p@h/db"}
    config = ApiConfig.from_env({**env, name: str(most)})
    assert most in (config.default_token_budget, config.default_timeout_seconds)

    with pytest.raises(ConfigError, match=rf"{name} must be from 1 to {most}, got {most + 1}"):
        ApiConfig.from_env({**env, name: str(most + 1)})


def test_an_api_config_made_directly_is_bounded_too() -> None:
    with pytest.raises(ConfigError, match="DEFAULT_TIMEOUT_SECONDS must be from 1 to"):
        ApiConfig(
            database_url="postgresql://u:p@h/db",
            default_token_budget=1000,
            default_timeout_seconds=MAX_TIMEOUT_SECONDS + 1,
            host="127.0.0.1",
            port=8000,
        )


SANDBOX_ENV = {**WORKER_ENV, "SANDBOX_IMAGE": "sandbox:dev", "SANDBOX_VOLUME": "workspaces"}


def test_a_sandbox_without_a_guard_cannot_scope_a_call() -> None:
    config = WorkerConfig.from_env(SANDBOX_ENV)

    assert config.sandbox is not None
    assert config.sandbox.settings.guard_image is None
    assert config.sandbox.settings.network is None


def test_the_guard_settings_are_read() -> None:
    config = WorkerConfig.from_env(
        {
            **SANDBOX_ENV,
            "GUARD_IMAGE": "guard:dev",
            "SANDBOX_NETWORK": "sandbox-net",
            "SANDBOX_DENY_NETWORKS": "stack-net, other-net",
        }
    )

    assert config.sandbox is not None
    assert config.sandbox.settings.guard_image == "guard:dev"
    assert config.sandbox.settings.network == "sandbox-net"
    assert config.sandbox.deny_networks == ("stack-net", "other-net")


@pytest.mark.parametrize(
    "changes",
    [
        {"GUARD_IMAGE": "guard:dev"},
        {"SANDBOX_NETWORK": "sandbox-net"},
        # The runtime's own network has to be in the deny list.
        {"GUARD_IMAGE": "guard:dev", "SANDBOX_NETWORK": "sandbox-net"},
        {"GUARD_IMAGE": "guard:dev", "SANDBOX_NETWORK": "n", "SANDBOX_DENY_NETWORKS": " , "},
    ],
)
def test_guard_settings_that_do_not_fit_together_are_refused(changes: dict[str, str]) -> None:
    with pytest.raises(ConfigError, match=r"GUARD_IMAGE|SANDBOX_DENY_NETWORKS"):
        WorkerConfig.from_env({**SANDBOX_ENV, **changes})


def test_the_guards_own_network_comes_first_in_the_denied_networks() -> None:
    """So one job's command cannot reach another job's guard on that network."""
    config = WorkerConfig.from_env(
        {
            **SANDBOX_ENV,
            "GUARD_IMAGE": "guard:dev",
            "SANDBOX_NETWORK": "sandbox-net",
            "SANDBOX_DENY_NETWORKS": "stack-net",
        }
    )

    assert config.sandbox is not None
    assert config.sandbox.denied_networks == ("sandbox-net", "stack-net")


def test_a_sandbox_without_guards_denies_no_networks() -> None:
    config = WorkerConfig.from_env(SANDBOX_ENV)

    assert config.sandbox is not None
    assert config.sandbox.denied_networks == ()


def test_the_defaults_fit_a_sandboxed_call_into_the_stop_grace_period() -> None:
    # 15 + 10 + 30 + 2 + 10 = 67, and 5 for the steps around the call: 72 of 75.
    config = WorkerConfig.from_env(SANDBOX_ENV)
    assert config.stop_grace_seconds == 75
    assert config.sandbox is not None


def test_a_sandbox_timeout_whose_call_does_not_fit_the_stop_grace_period_is_refused() -> None:
    # 3 (measuring the workspace) + 15 + 10 + 40 + 2 + 10 = 80, and 5 more.
    env = {**SANDBOX_ENV, "SANDBOX_TIMEOUT_SECONDS": "40"}
    with pytest.raises(ConfigError, match=r"80 s .* 5 s more: more than STOP_GRACE_SECONDS \(75\)"):
        WorkerConfig.from_env(env)


@pytest.mark.parametrize("grace", ["80", "84"])
def test_a_stop_grace_period_that_fits_the_call_but_not_the_steps_around_it_is_refused(
    grace: str,
) -> None:
    env = {**SANDBOX_ENV, "SANDBOX_TIMEOUT_SECONDS": "40", "STOP_GRACE_SECONDS": grace}
    with pytest.raises(ConfigError, match="STOP_GRACE_SECONDS"):
        WorkerConfig.from_env(env)


def test_a_longer_stop_grace_period_lets_a_longer_timeout_in() -> None:
    env = {**SANDBOX_ENV, "SANDBOX_TIMEOUT_SECONDS": "40", "STOP_GRACE_SECONDS": "85"}
    assert WorkerConfig.from_env(env).stop_grace_seconds == 85


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "soon"])
def test_the_stop_grace_period_must_be_a_positive_number(value: str) -> None:
    with pytest.raises(ConfigError, match="STOP_GRACE_SECONDS"):
        WorkerConfig.from_env({**SANDBOX_ENV, "STOP_GRACE_SECONDS": value})


def test_a_worker_without_the_sandbox_has_no_call_to_fit() -> None:
    config = WorkerConfig.from_env({**WORKER_ENV, "STOP_GRACE_SECONDS": "1"})
    assert config.sandbox is None


# The container of a `claude_code` job

CLAUDE_CODE_SETTINGS = {
    "CLAUDE_CODE_MEMORY_MIB": "512",
    "CLAUDE_CODE_PIDS": "128",
    "CLAUDE_CODE_CPUS": "1.5",
    "CLAUDE_CODE_WORKSPACE_LIMIT_MIB": "4096",
    "CLAUDE_CODE_WORKSPACE_FILE_LIMIT": "800000",
    "CLAUDE_CODE_WORKSPACE_MEASURE_SECONDS": "12.5",
    "CLAUDE_CODE_WORKSPACE_POLL_SECONDS": "30",
    "MODEL_PROXY_NETWORK": "models",
    "MODEL_PROXY_PORT": "9000",
    "SKILLS_VOLUME": "skills",
    "SKILLS_ROOT": "/skills",
}


def test_without_an_image_a_worker_has_no_claude_code_settings() -> None:
    assert WorkerConfig.from_env(WORKER_ENV).claude_code is None
    assert WorkerConfig.from_env({**WORKER_ENV, "CLAUDE_CODE_IMAGE": ""}).claude_code is None


def test_the_claude_code_defaults() -> None:
    config = WorkerConfig.from_env({**WORKER_ENV, "CLAUDE_CODE_IMAGE": "claude-code:dev"})
    assert config.claude_code == ClaudeCodeConfig(
        image="claude-code:dev",
        memory=1024 * MIB,
        pids=256,
        cpus=2.0,
        workspace_limit=2048 * MIB,
        workspace_entries=500_000,
        measure_within=10.0,
        watch_interval=10.0,
        proxy_network=None,
        proxy_port=8081,
    )
    # Naming the image does not let the worker claim the kind.
    assert config.kinds == (JobKind.AGENT,)


def test_the_container_limits_default_to_the_measured_ones() -> None:
    """The coding agent's scripted sessions pass at a quarter of memory, processes and CPUs."""
    claude_code = ClaudeCodeConfig(image="i")
    assert (claude_code.memory, claude_code.pids, claude_code.cpus) == (1024 * MIB, 256, 2.0)


def test_the_claude_code_settings_are_read() -> None:
    env = {**WORKER_ENV, "CLAUDE_CODE_IMAGE": "claude-code:dev", **CLAUDE_CODE_SETTINGS}
    assert WorkerConfig.from_env(env).claude_code == ClaudeCodeConfig(
        image="claude-code:dev",
        memory=512 * MIB,
        pids=128,
        cpus=1.5,
        workspace_limit=4096 * MIB,
        workspace_entries=800_000,
        measure_within=12.5,
        watch_interval=30.0,
        proxy_network="models",
        proxy_port=9000,
        skills_volume="skills",
        skills_root=Path("/skills"),
    )


def test_a_worker_has_no_skills_volume_unless_it_is_set() -> None:
    config = WorkerConfig.from_env({**WORKER_ENV, "CLAUDE_CODE_IMAGE": "i"}).claude_code
    assert config is not None
    assert (config.skills_volume, config.skills_root) == (None, None)


@pytest.mark.parametrize("given", ["SKILLS_VOLUME", "SKILLS_ROOT"])
@pytest.mark.parametrize("image", ["claude-code:dev", ""])
def test_the_skills_volume_and_its_root_are_set_together(given: str, image: str) -> None:
    """A worker with one of them would check one tree and mount none, or the reverse."""
    env = {**WORKER_ENV, "CLAUDE_CODE_IMAGE": image, given: "x"}
    with pytest.raises(ConfigError, match="SKILLS_VOLUME and SKILLS_ROOT are set together"):
        WorkerConfig.from_env(env)


SKILLS_ENV = {
    **SANDBOX_ENV,
    "CLAUDE_CODE_IMAGE": "claude-code:dev",
    "WORKSPACE_ROOT": "/workspaces",
    "SKILLS_VOLUME": "skills",
    "SKILLS_ROOT": "/skills",
}


def test_a_skills_volume_and_root_apart_from_the_workspaces_are_taken() -> None:
    config = WorkerConfig.from_env(SKILLS_ENV).claude_code
    assert config is not None
    assert (config.skills_volume, config.skills_root) == ("skills", Path("/skills"))


def test_a_skills_volume_that_is_the_sandbox_volume_is_refused() -> None:
    """A job id is a skill name: the job could mount another job's workspace."""
    with pytest.raises(ConfigError, match=r"SKILLS_VOLUME \(workspaces\) is SANDBOX_VOLUME"):
        WorkerConfig.from_env({**SKILLS_ENV, "SKILLS_VOLUME": "workspaces"})


@pytest.mark.parametrize(
    "root", ["/workspaces", "/workspaces/../workspaces/", "/", "/workspaces/s"]
)
def test_a_skills_root_that_is_holds_or_lies_inside_the_workspace_root_is_refused(
    root: str,
) -> None:
    with pytest.raises(ConfigError, match=r"SKILLS_ROOT \(.*\) is, holds or lies inside WORKSPACE"):
        WorkerConfig.from_env({**SKILLS_ENV, "SKILLS_ROOT": root})


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("CLAUDE_CODE_MEMORY_MIB", "0"),
        ("CLAUDE_CODE_MEMORY_MIB", "1.5"),
        ("CLAUDE_CODE_MEMORY_MIB", "5"),
        ("CLAUDE_CODE_MEMORY_MIB", str(2**43)),
        ("CLAUDE_CODE_PIDS", "0"),
        ("CLAUDE_CODE_PIDS", "-1"),
        ("CLAUDE_CODE_PIDS", "4194305"),
        ("CLAUDE_CODE_CPUS", "0"),
        ("CLAUDE_CODE_CPUS", "0.001"),
        ("CLAUDE_CODE_CPUS", "inf"),
        ("CLAUDE_CODE_WORKSPACE_LIMIT_MIB", "0"),
        ("CLAUDE_CODE_WORKSPACE_FILE_LIMIT", "0"),
        ("CLAUDE_CODE_WORKSPACE_FILE_LIMIT", "many"),
        ("CLAUDE_CODE_WORKSPACE_MEASURE_SECONDS", "0"),
        ("CLAUDE_CODE_WORKSPACE_MEASURE_SECONDS", "nan"),
        ("CLAUDE_CODE_WORKSPACE_MEASURE_SECONDS", "86401"),
        ("CLAUDE_CODE_WORKSPACE_POLL_SECONDS", "0"),
        ("CLAUDE_CODE_WORKSPACE_POLL_SECONDS", "-1"),
        ("CLAUDE_CODE_WORKSPACE_POLL_SECONDS", "86401"),
        ("MODEL_PROXY_PORT", "0"),
        ("MODEL_PROXY_PORT", "65536"),
        ("MODEL_PROXY_PORT", "http"),
    ],
)
@pytest.mark.parametrize("image", ["claude-code:dev", ""])
def test_a_claude_code_setting_out_of_range_is_refused(name: str, value: str, image: str) -> None:
    """Also without the image: a value that is wrong never passes unseen."""
    with pytest.raises(ConfigError, match=name):
        WorkerConfig.from_env({**WORKER_ENV, "CLAUDE_CODE_IMAGE": image, name: value})


def test_the_poll_interval_is_read_up_to_a_day() -> None:
    env = {**WORKER_ENV, "CLAUDE_CODE_IMAGE": "i"}
    for value, seconds in (("0.5", 0.5), ("86400", 86_400.0)):
        config = WorkerConfig.from_env({**env, "CLAUDE_CODE_WORKSPACE_POLL_SECONDS": value})
        assert config.claude_code is not None
        assert config.claude_code.watch_interval == seconds
    with pytest.raises(ConfigError, match=r"must be at most 86400, got 86400\.5"):
        WorkerConfig.from_env({**env, "CLAUDE_CODE_WORKSPACE_POLL_SECONDS": "86400.5"})


@pytest.mark.parametrize(
    ("name", "most"),
    [
        ("CLAUDE_CODE_MEMORY_MIB", 2**43 - 1),
        ("CLAUDE_CODE_PIDS", 4_194_304),
        ("CLAUDE_CODE_WORKSPACE_MEASURE_SECONDS", 86_400),
    ],
)
def test_a_claude_code_limit_is_read_up_to_what_docker_and_the_kernel_take(
    name: str, most: int
) -> None:
    """Memory in bytes fits a signed 64-bit number; the kernel takes 4,194,304 processes."""
    env = {**WORKER_ENV, "CLAUDE_CODE_IMAGE": "i"}
    config = WorkerConfig.from_env({**env, name: str(most)}).claude_code
    assert config is not None
    assert most in (config.memory // MIB, config.pids, config.measure_within)
    with pytest.raises(ConfigError, match=rf"{name} must be at most {most}, got {most + 1}"):
        WorkerConfig.from_env({**env, name: str(most + 1)})


def test_the_smallest_memory_limit_docker_takes_is_accepted() -> None:
    env = {**WORKER_ENV, "CLAUDE_CODE_IMAGE": "i", "CLAUDE_CODE_MEMORY_MIB": "6"}
    config = WorkerConfig.from_env(env).claude_code
    assert config is not None
    assert config.memory == 6 * MIB
    with pytest.raises(ConfigError, match="CLAUDE_CODE_MEMORY_MIB must be at least 6, got 5"):
        WorkerConfig.from_env({**env, "CLAUDE_CODE_MEMORY_MIB": "5"})


# The gate of the kind: its image, the sandbox with its guard, the path to
# the worker, and a stop that fits

CLAUDE_CODE_ENV = {
    **SANDBOX_ENV,
    "CLAUDE_CODE_IMAGE": "claude-code:dev",
    "GUARD_IMAGE": "guard:dev",
    "SANDBOX_NETWORK": "guards",
    "SANDBOX_DENY_NETWORKS": "default,models",
    "MODEL_PROXY_NETWORK": "models",
}


@pytest.mark.parametrize("value", ["claude_code", "agent,claude_code", "claude_code,agent"])
def test_a_worker_with_the_image_and_the_sandbox_runs_claude_code(value: str) -> None:
    config = WorkerConfig.from_env({**CLAUDE_CODE_ENV, "WORKER_KINDS": value})
    assert JobKind.CLAUDE_CODE in config.kinds
    assert config.claude_code is not None
    assert config.sandbox is not None


@pytest.mark.parametrize(
    ("unset", "missing"),
    [
        (("CLAUDE_CODE_IMAGE",), "needs CLAUDE_CODE_IMAGE$"),
        (("SANDBOX_IMAGE",), r"needs the sandbox \(SANDBOX_IMAGE and SANDBOX_VOLUME\)$"),
        (("CLAUDE_CODE_IMAGE", "SANDBOX_IMAGE"), "needs CLAUDE_CODE_IMAGE and the sandbox"),
        (("GUARD_IMAGE", "SANDBOX_NETWORK"), "needs GUARD_IMAGE$"),
        (("MODEL_PROXY_NETWORK",), "needs MODEL_PROXY_NETWORK$"),
        (("GUARD_IMAGE", "SANDBOX_NETWORK", "MODEL_PROXY_NETWORK"), "needs GUARD_IMAGE and MODEL"),
    ],
)
def test_claude_code_is_refused_without_its_image_the_sandbox_the_guard_or_the_path(
    unset: tuple[str, ...], missing: str
) -> None:
    env = {**CLAUDE_CODE_ENV, "WORKER_KINDS": "agent,claude_code"}
    for name in unset:
        env[name] = ""
    with pytest.raises(ConfigError, match=f"WORKER_KINDS includes claude_code, which {missing}"):
        WorkerConfig.from_env(env)


def test_the_image_and_the_sandbox_alone_do_not_make_a_worker_run_claude_code() -> None:
    assert WorkerConfig.from_env(CLAUDE_CODE_ENV).kinds == (JobKind.AGENT,)


@pytest.mark.parametrize("deny", ["default", "default,models-2", ""])
def test_claude_code_is_refused_while_a_scoped_call_could_reach_its_network(deny: str) -> None:
    """The worker's port on the models network is not for a scoped tool call of the agent kind."""
    env = {**CLAUDE_CODE_ENV, "WORKER_KINDS": "claude_code", "SANDBOX_DENY_NETWORKS": deny}
    with pytest.raises(ConfigError, match=r"MODEL_PROXY_NETWORK|SANDBOX_DENY_NETWORKS"):
        WorkerConfig.from_env(env)
    with pytest.raises(ConfigError, match=r"must be in SANDBOX_DENY_NETWORKS"):
        WorkerConfig.from_env({**env, "SANDBOX_DENY_NETWORKS": deny or "default"})


def test_a_stop_grace_period_a_claude_code_container_does_not_fit_in_is_refused() -> None:
    # 10 s for a create in flight, 10 s for each of two removals, 5 s for the
    # model proxy's open connections, 5 s for the steps.
    env = {**CLAUDE_CODE_ENV, "WORKER_KINDS": "claude_code", "STOP_GRACE_SECONDS": "39"}
    with pytest.raises(
        ConfigError,
        match=r"stop of a claude_code job can take 35 s .* the model proxy, .*"
        r" more than STOP_GRACE_SECONDS \(39\)",
    ):
        WorkerConfig.from_env(env)
    # At 40 s it fits: the next check is the sandboxed call's.
    with pytest.raises(ConfigError, match=r"a sandboxed call can take"):
        WorkerConfig.from_env({**env, "STOP_GRACE_SECONDS": "40"})
