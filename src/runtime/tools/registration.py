"""Where the runtime tools of `claude_code` jobs come from: Python entry points (ADR 0051).

A package offers tools under the entry point group GROUP. Each entry point
names a callable that takes the worker's environment and returns the tools
it offers there: none when its settings are unset. The runtime declares one
itself, `create_issue`.

The worker reads them once, at its start, and only when it runs
`claude_code` jobs. A tool that does not fit refuses the start, with a
message that names its entry point: a tool that runs in the worker
(`Tool`), with a name the route takes, a bound for its request
(`ends_within`, ADR 0025), and no approval, since nobody can approve a call
of this kind (ADR 0011).
"""

import importlib.metadata
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from typing import Any, Protocol

from runtime.store.kinds import JobKind
from runtime.tools.base import Tool
from runtime.tools.sandboxed import SandboxTool

GROUP = "agent_runtime.tools"
# The longest bound a tool may name, in seconds. A repeat waits that long and
# holds one of the claim's two slots meanwhile: it must end before the CLI
# gives up (110 s), under the Bash tool's own limit (120 s).
MAX_BOUND = 100.0
# The CLI's word for the list of tools: no tool can have it.
LISTING = "list"
# The names the route takes: the last part of its path.
TOOL_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")


class ToolsRefused(Exception):
    """An entry point the worker does not start with."""


class EntryPoint(Protocol):
    """What the loader reads of an entry point: `importlib.metadata.EntryPoint` has it."""

    @property
    def name(self) -> str: ...

    @property
    def value(self) -> str: ...

    def load(self) -> Any: ...


def entry_points() -> tuple[EntryPoint, ...]:
    """The entry points of GROUP in the installed packages."""
    return tuple(importlib.metadata.entry_points(group=GROUP))


def load_tools(env: Mapping[str, str], points: Iterable[EntryPoint]) -> tuple[Tool, ...]:
    """The tools of `points`, each made with `env`, in the order given. Raises ToolsRefused."""
    tools: dict[str, Tool] = {}
    for point in points:
        where = f"the tool entry point {point.name!r} ({point.value})"
        try:
            made = list(point.load()(env))
        except Exception as error:
            raise ToolsRefused(f"{where} failed: {type(error).__name__}: {error}") from error
        for tool in made:
            name = getattr(tool, "name", None)
            shown = repr(name) if isinstance(name, str) else "a tool"
            if isinstance(tool, SandboxTool):
                raise ToolsRefused(f"{where} offers {shown}, which runs in a sandbox: not offered")
            if not isinstance(tool, Tool):
                raise ToolsRefused(f"{where} offers {shown}, which is not a Tool")
            if not TOOL_NAME.fullmatch(tool.name):
                raise ToolsRefused(
                    f"{where} offers {shown}: a name is a lower-case letter, then up to 63"
                    " lower-case letters, digits and underscores"
                )
            if tool.name == LISTING:
                raise ToolsRefused(f"{where} offers {shown}: the CLI takes that name for the list")
            if tool.name in tools:
                raise ToolsRefused(f"{where} offers {shown}, a name another tool has")
            if tool.ends_within is None:
                raise ToolsRefused(f"{where} offers {shown} without ends_within")
            if tool.ends_within > MAX_BOUND:
                raise ToolsRefused(
                    f"{where} offers {shown} with ends_within over {MAX_BOUND:g} s:"
                    " the CLI gives up first"
                )
            if tool.needs_approval:
                raise ToolsRefused(
                    f"{where} offers {shown}, which needs approval: nobody can approve it"
                )
            tools[tool.name] = tool
    return tuple(tools.values())


def worker_tools(
    kinds: Collection[JobKind],
    env: Mapping[str, str],
    points: Callable[[], Iterable[EntryPoint]] = entry_points,
) -> tuple[Tool, ...]:
    """The runtime tools of a worker that claims `kinds`: none without `claude_code`.

    A worker of the agent kind alone reads no entry point, so a broken one
    does not stop it. Raises ToolsRefused.
    """
    if JobKind.CLAUDE_CODE not in kinds:
        return ()
    return load_tools(env, points())
