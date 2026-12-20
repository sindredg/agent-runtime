"""The keyed check's settings: its provider and its model, from the environment.

CLAUDE_CODE_CHECK_PROVIDER is `fake` or `claude`. CLAUDE_CODE_CHECK_MODEL is
the job's model. On the fake it is a scenario's name, and unset it is the
check's own scenario. On the Claude API it must be set, and be one of the two
models the check's cost is stated for. A refusal is a fixed sentence that
quotes no value.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass

PROVIDERS = ("fake", "claude")
# The models whose worst case the docs state (docs/guides/claude-api.md).
MODELS = ("claude-haiku-5-5", "claude-sonnet-5-5")
# The fake provider's scenario of the check.
FAKE_MODEL = "claude-code-hello"
# A scenario's name, as the fake provider reads it.
SCENARIO = re.compile(r"[a-z0-9][a-z0-9-]*")

BAD_PROVIDER = "CLAUDE_CODE_CHECK_PROVIDER is not fake or claude."
BAD_MODEL = "CLAUDE_CODE_CHECK_MODEL is not claude-haiku-5-5 or claude-sonnet-5-5."
BAD_SCENARIO = "CLAUDE_CODE_CHECK_MODEL is not a scenario name of the fake provider."


@dataclass(frozen=True)
class Settings:
    provider: str
    model: str


def settings(environ: Mapping[str, str]) -> Settings:
    """The check's provider and model. Raises ValueError with a fixed sentence."""
    provider = environ.get("CLAUDE_CODE_CHECK_PROVIDER", "")
    model = environ.get("CLAUDE_CODE_CHECK_MODEL", "")
    if provider not in PROVIDERS:
        raise ValueError(BAD_PROVIDER)
    if provider == "claude":
        if model not in MODELS:
            raise ValueError(BAD_MODEL)
        return Settings(provider, model)
    if not model:
        return Settings(provider, FAKE_MODEL)
    if not SCENARIO.fullmatch(model):
        raise ValueError(BAD_SCENARIO)
    return Settings(provider, model)
