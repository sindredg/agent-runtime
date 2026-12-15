"""The run counts and the seed, from the environment, with the pass lines' counts as defaults.

CLAUDE_CODE_KILLS_RUNS: builds killed at a random time (20).
CLAUDE_CODE_KILLS_POINT_RUNS: builds stopped at each failpoint (2).
CLAUDE_CODE_KILLS_STALE_RUNS: runs with a paused worker (3).
CLAUDE_CODE_KILLS_SEED: the kill times; unset, a new one.
"""

import os
import random


def _count(name: str, default: int) -> int:
    value = int(os.environ.get(name) or default)
    if value < 0:
        raise ValueError(f"{name} must be 0 or more, got {value}")
    return value


RUNS = _count("CLAUDE_CODE_KILLS_RUNS", 20)
POINT_RUNS = _count("CLAUDE_CODE_KILLS_POINT_RUNS", 2)
STALE_RUNS = _count("CLAUDE_CODE_KILLS_STALE_RUNS", 3)
SEED = int(os.environ.get("CLAUDE_CODE_KILLS_SEED") or random.SystemRandom().randrange(2**32))
