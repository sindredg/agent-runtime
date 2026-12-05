"""The seccomp profile of every tool call's container (ADR 0045).

`default.json` is Docker's default profile as moby/profiles publishes it,
byte for byte: tag `seccomp/v0.3.0`, commit
4b8214fc4971e06172938a1f1554ccff6647ee80, under the Apache-2.0 licence in
`LICENSE` beside it.

The profile sent is that file with two changes. The calls below that set
scheduling, priority or I/O priority work on the caller only, and core
scheduling (`prctl(PR_SCHED_CORE, ...)`) is refused. `timeout` is PID 1 and
runs as the command's uid, so with Docker's default the command could slow
it down and run past its time bound.
"""

import copy
import json
from pathlib import Path
from typing import Any

UPSTREAM = Path(__file__).with_name("default.json")
# Allowed only when arg 0, the pid, is 0: the calling thread.
SELF_ONLY = ("sched_setaffinity", "sched_setscheduler", "sched_setattr", "sched_setparam")
# Allowed only as setpriority(PRIO_PROCESS, 0, ...): arg 0, which, is
# PRIO_PROCESS (0), and arg 1, who, is 0, the caller. A process group or a
# user as the target would reach PID 1 too.
PRIORITY = "setpriority"
# Allowed only as ioprio_set(IOPRIO_WHO_PROCESS, 0, ...): arg 0, which, is
# IOPRIO_WHO_PROCESS (1), and arg 1, who, is 0, the caller.
IO_PRIORITY = "ioprio_set"
IOPRIO_WHO_PROCESS = 1
# Allowed for every option but PR_SCHED_CORE, which sets or shares the
# core-scheduling cookie of another process.
PRCTL = "prctl"
PR_SCHED_CORE = 62


def _equal_to(index: int, value: int) -> dict[str, Any]:
    return {"index": index, "value": value, "valueTwo": 0, "op": "SCMP_CMP_EQ"}


def _equal_to_zero(index: int) -> dict[str, Any]:
    return _equal_to(index, 0)


def _option_bit_differs(bit: int) -> dict[str, Any]:
    """Allows `prctl` when this bit of its option differs from PR_SCHED_CORE's.

    The kernel reads the option as 32 bits and the filter compares 64, so
    one rule per low bit: together they allow any option whose low 32 bits
    are not PR_SCHED_CORE. In a masked compare `value` is the mask and
    `valueTwo` the result, as in upstream's `clone` rule.
    """
    mask = 1 << bit
    wanted = 0 if PR_SCHED_CORE & mask else mask
    return {
        "names": [PRCTL],
        "action": "SCMP_ACT_ALLOW",
        "args": [{"index": 0, "value": mask, "valueTwo": wanted, "op": "SCMP_CMP_MASKED_EQ"}],
    }


def derive(upstream: dict[str, Any]) -> dict[str, Any]:
    """`upstream` with the calls above taken out of every rule and allowed again with conditions.

    The new rules are added at the end. A rule left with no names goes. The
    argument is not changed.
    """
    moved = {*SELF_ONLY, PRIORITY, IO_PRIORITY, PRCTL}
    profile = copy.deepcopy(upstream)
    rules = []
    for rule in profile["syscalls"]:
        names = [name for name in rule["names"] if name not in moved]
        if names:
            rules.append({**rule, "names": names})
    rules.append(
        {"names": list(SELF_ONLY), "action": "SCMP_ACT_ALLOW", "args": [_equal_to_zero(0)]}
    )
    rules.append(
        {
            "names": [PRIORITY],
            "action": "SCMP_ACT_ALLOW",
            "args": [_equal_to_zero(0), _equal_to_zero(1)],
        }
    )
    rules.append(
        {
            "names": [IO_PRIORITY],
            "action": "SCMP_ACT_ALLOW",
            "args": [_equal_to(0, IOPRIO_WHO_PROCESS), _equal_to_zero(1)],
        }
    )
    rules += [_option_bit_differs(bit) for bit in range(32)]
    profile["syscalls"] = rules
    return profile


PROFILE = derive(json.loads(UPSTREAM.read_bytes()))
# The security option a container body carries: compact JSON, as the Docker
# CLI sends a profile it read from a file.
SECURITY_OPT = "seccomp=" + json.dumps(PROFILE, separators=(",", ":"))
