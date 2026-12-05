"""The seccomp profile of a tool call's container: Docker's default, vendored, with changes."""

import copy
import hashlib
import json
from typing import Any

import pytest

from runtime.sandbox.seccomp import PROFILE, SECURITY_OPT, UPSTREAM, derive

# sha256 of `seccomp/default.json` in moby/profiles at tag `seccomp/v0.3.0`,
# commit 4b8214fc4971e06172938a1f1554ccff6647ee80.
UPSTREAM_SHA256 = "6416b47770785a41ac59073cdc77d9fe98517df2799dc83ef207e622de3053f6"
# sha256 of `LICENSE` in moby/profiles at the same commit.
LICENSE_SHA256 = "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"
# The calls taken out of upstream's rules and allowed again with conditions.
MOVED = {
    "sched_setaffinity",
    "sched_setscheduler",
    "sched_setattr",
    "sched_setparam",
    "setpriority",
    "ioprio_set",
    "prctl",
}
PR_SCHED_CORE = 62
EQUAL_TO_ZERO = {"value": 0, "valueTwo": 0, "op": "SCMP_CMP_EQ"}
ADDED = [
    {
        "names": ["sched_setaffinity", "sched_setscheduler", "sched_setattr", "sched_setparam"],
        "action": "SCMP_ACT_ALLOW",
        "args": [{"index": 0, **EQUAL_TO_ZERO}],
    },
    {
        "names": ["setpriority"],
        "action": "SCMP_ACT_ALLOW",
        "args": [{"index": 0, **EQUAL_TO_ZERO}, {"index": 1, **EQUAL_TO_ZERO}],
    },
    # ioprio_set(IOPRIO_WHO_PROCESS, 0, ...): which is 1, who is 0.
    {
        "names": ["ioprio_set"],
        "action": "SCMP_ACT_ALLOW",
        "args": [
            {"index": 0, "value": 1, "valueTwo": 0, "op": "SCMP_CMP_EQ"},
            {"index": 1, **EQUAL_TO_ZERO},
        ],
    },
    # prctl: one rule per low bit of the option, each allowing it when that
    # bit differs from PR_SCHED_CORE's. Mask in `value`, result in `valueTwo`.
    *(
        {
            "names": ["prctl"],
            "action": "SCMP_ACT_ALLOW",
            "args": [
                {
                    "index": 0,
                    "value": 1 << bit,
                    "valueTwo": 0 if (PR_SCHED_CORE >> bit) & 1 else 1 << bit,
                    "op": "SCMP_CMP_MASKED_EQ",
                }
            ],
        }
        for bit in range(32)
    ),
]


def upstream() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(UPSTREAM.read_bytes())
    return loaded


def prctl_allowed(option: int) -> bool:
    """Whether a rule of the profile allows prctl with this option (arg 0)."""
    return any(
        all((option & arg["value"]) == arg["valueTwo"] for arg in rule["args"])
        for rule in PROFILE["syscalls"]
        if "prctl" in rule["names"]
    )


def test_the_vendored_profile_is_the_pinned_upstream_file() -> None:
    assert hashlib.sha256(UPSTREAM.read_bytes()).hexdigest() == UPSTREAM_SHA256
    licence = UPSTREAM.with_name("LICENSE").read_bytes()
    assert hashlib.sha256(licence).hexdigest() == LICENSE_SHA256


def test_upstream_allows_the_moved_calls_in_its_first_rule_only_and_without_conditions() -> None:
    rules = upstream()["syscalls"]
    first = rules[0]

    assert set(first["names"]) >= MOVED
    assert first["action"] == "SCMP_ACT_ALLOW"
    assert set(first) == {"names", "action"}
    assert not any(MOVED & set(rule["names"]) for rule in rules[1:])


def test_the_profile_is_upstream_with_the_moved_calls_allowed_only_with_conditions() -> None:
    expected = copy.deepcopy(upstream())
    first = expected["syscalls"][0]
    first["names"] = [name for name in first["names"] if name not in MOVED]
    expected["syscalls"] += ADDED

    # The moved names are in no rule but the added ones.
    assert not any(MOVED & set(rule["names"]) for rule in PROFILE["syscalls"][: -len(ADDED)])
    assert PROFILE["syscalls"][-len(ADDED) :] == ADDED
    # Everything else, compared as data, is upstream's.
    assert expected == PROFILE


@pytest.mark.parametrize(
    ("option", "allowed"),
    [
        (PR_SCHED_CORE, False),
        # The kernel reads the low 32 bits: 62 with a high bit set is still 62.
        (PR_SCHED_CORE + 2**32, False),
        (PR_SCHED_CORE | 1 << 31, True),
        (15, True),  # PR_SET_NAME
        (16, True),  # PR_GET_NAME
        (PR_SCHED_CORE + 1, True),
        (0, True),
    ],
)
def test_prctl_is_allowed_for_every_option_but_core_scheduling(option: int, allowed: bool) -> None:
    assert prctl_allowed(option) is allowed


def test_the_option_is_the_profile_as_compact_json() -> None:
    assert SECURITY_OPT.startswith("seccomp={")
    assert json.loads(SECURITY_OPT.removeprefix("seccomp=")) == PROFILE
    assert ", " not in SECURITY_OPT and ": " not in SECURITY_OPT
    assert "\n" not in SECURITY_OPT


def test_the_derivation_drops_an_emptied_rule_and_leaves_its_argument_unchanged() -> None:
    given = {
        "defaultAction": "SCMP_ACT_ERRNO",
        "syscalls": [
            {"names": ["read", "setpriority"], "action": "SCMP_ACT_ALLOW"},
            {"names": ["sched_setattr"], "action": "SCMP_ACT_ALLOW", "comment": "only this"},
        ],
    }
    before = copy.deepcopy(given)

    derived = derive(given)

    assert given == before
    assert derived["syscalls"] == [{"names": ["read"], "action": "SCMP_ACT_ALLOW"}, *ADDED]
