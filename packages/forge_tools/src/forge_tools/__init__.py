"""Runtime tools for a code forge: `push` and `open_pull_request`, for Gitea (ADR 0052).

The worker loads them through the entry point `forge` in the group
`agent_runtime.tools`, for `claude_code` jobs (ADR 0051).
"""

from collections.abc import Mapping

from forge_tools.config import ForgeConfig
from forge_tools.forge import Forge
from forge_tools.pull_request import pull_request_tool
from forge_tools.push import push_tool
from runtime.tools.base import Tool


def runtime_tools(env: Mapping[str, str]) -> list[Tool]:
    """The tools for the forge of FORGE_URL, FORGE_REPO and FORGE_TOKEN. Unset: none.

    Raises ConfigError when only some are set, or one does not fit.
    """
    config = ForgeConfig.from_env(env)
    if config is None:
        return []
    forge = Forge(config.url, config.repo, config.token)
    return [push_tool(forge), pull_request_tool(forge)]
