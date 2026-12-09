"""The forge the tools change: FORGE_URL, FORGE_REPO and FORGE_TOKEN.

All three unset: no tools. One or two set: the worker refuses to start
(ADR 0051). The rules are the tracker's (`runtime.config.TrackerConfig`).
"""

from collections.abc import Mapping
from dataclasses import dataclass, field

from runtime.config import GITEA_REPO, GITEA_TOKEN, ConfigError, http_url

NAMES = ("FORGE_URL", "FORGE_REPO", "FORGE_TOKEN")


@dataclass(frozen=True, slots=True)
class ForgeConfig:
    """A repository in Gitea, and a token that can write to it and read its own user.

    The token is never printed.
    """

    url: str
    # `owner/name`.
    repo: str
    token: str = field(repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> ForgeConfig | None:
        """None when none of the three is set. Raises ConfigError otherwise, unless all fit."""
        given = [name for name in NAMES if env.get(name)]
        if not given:
            return None
        if missing := [name for name in NAMES if name not in given]:
            raise ConfigError(f"{', '.join(missing)} must be set with {', '.join(given)}")
        url = http_url(env, "FORGE_URL")
        repo, token = env["FORGE_REPO"], env["FORGE_TOKEN"]
        if not GITEA_REPO.fullmatch(repo):
            raise ConfigError(f"FORGE_REPO must be owner/name, got {repo!r}")
        if not GITEA_TOKEN.fullmatch(token):
            # The value is not repeated: it is a secret.
            raise ConfigError("FORGE_TOKEN must be letters and digits only")
        assert url is not None  # noqa: S101 - set, checked above
        return cls(url, repo, token)
