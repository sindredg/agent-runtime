"""check_json accepts what jsonb accepts and names what it rejects."""

import asyncio
import uuid
from collections import deque
from datetime import UTC, datetime
from decimal import Decimal
from types import MappingProxyType
from typing import Any

import pytest

from runtime.store import held
from runtime.store.jobs import create_job
from runtime.store.payload import MAX_DEPTH, MAX_INT_DIGITS, InvalidPayload, check_json
from runtime.store.steps import StepKind, append_step


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"a": [1, 2.5, "x", None, True, {"b": []}]},
        {"backslash": "\\u0000"},
        {"big": 10**40},
        {"astral": "\U0001f600"},
        {"tuple": (1, "x")},
    ],
)
def test_accepts(value: Any) -> None:
    check_json(value)


@pytest.mark.parametrize(
    "value",
    [
        "\x00",
        {"a": "x\x00"},
        {"\x00": 1},
        [[["\x00"]]],
        float("nan"),
        {"a": float("inf")},
        [float("-inf")],
        "\ud800",
        {"a": "x\udfff"},
        {"\udc00": 1},
        {"n": (float("nan"),)},
        ("\x00",),
        {1: "int key"},
        {float("nan"): 1},
        {None: 1},
    ],
)
def test_rejects(value: Any) -> None:
    with pytest.raises(InvalidPayload):
        check_json(value)


# What the driver cannot write: refused here, not as a database fault later


def nested(levels: int, kind: str = "list") -> Any:
    """`levels` lists or objects, one inside the other, around one number."""
    value: Any = 1
    for _ in range(levels):
        value = [value] if kind == "list" else {"a": value}
    return value


@pytest.mark.parametrize("sign", [1, -1])
def test_an_integer_of_the_most_digits_is_accepted(sign: int) -> None:
    longest = sign * (10**MAX_INT_DIGITS - 1)
    assert len(str(abs(longest))) == MAX_INT_DIGITS

    check_json({"n": longest})


@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize("zeros", [MAX_INT_DIGITS, 100_000])
def test_an_integer_of_more_digits_is_refused_without_being_quoted(sign: int, zeros: int) -> None:
    with pytest.raises(InvalidPayload) as refused:
        check_json({"n": [sign * 10**zeros]})

    assert str(refused.value) == f"an integer has more than {MAX_INT_DIGITS} digits"


def test_true_and_false_are_not_long_integers() -> None:
    check_json([True, False])


@pytest.mark.parametrize("kind", ["list", "object"])
def test_the_deepest_nesting_is_accepted(kind: str) -> None:
    check_json(nested(MAX_DEPTH, kind))


@pytest.mark.parametrize("kind", ["list", "object"])
@pytest.mark.parametrize("levels", [MAX_DEPTH + 1, 100_000])
def test_deeper_nesting_is_refused_and_is_no_recursion_error(kind: str, levels: int) -> None:
    with pytest.raises(InvalidPayload) as refused:
        check_json(nested(levels, kind))

    assert str(refused.value) == f"lists and objects are nested more than {MAX_DEPTH} deep"


def test_a_value_that_holds_itself_is_refused() -> None:
    inside: list[Any] = []
    inside.append({"again": inside})

    with pytest.raises(InvalidPayload):
        check_json(inside)


def test_a_tuple_counts_as_a_level() -> None:
    value: Any = 1
    for _ in range(MAX_DEPTH + 1):
        value = (value,)

    with pytest.raises(InvalidPayload):
        check_json(value)


def test_width_is_not_depth() -> None:
    check_json([nested(MAX_DEPTH - 1) for _ in range(50)])


# A value of a type JSON does not have: named by its type, never quoted

MARKER = "payload-value-marker"


class Holder:
    def __repr__(self) -> str:
        return MARKER


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        (MARKER.encode(), "bytes"),
        ({MARKER}, "set"),
        (frozenset({MARKER}), "frozenset"),
        (Decimal("1.5"), "Decimal"),
        (uuid.UUID(int=7), "UUID"),
        (deque([MARKER]), "deque"),
        (MappingProxyType({"a": MARKER}), "mappingproxy"),
        (datetime(2026, 1, 1, tzinfo=UTC), "datetime"),
        (Holder(), "Holder"),
    ],
)
def test_a_value_of_another_type_is_refused_by_its_type(value: Any, kind: str) -> None:
    with pytest.raises(InvalidPayload) as refused:
        check_json({"a": [value]})

    assert str(refused.value) == f"a value of type {kind} is not a JSON value"


@pytest.mark.parametrize(("key", "kind"), [((MARKER,), "tuple"), (7, "int"), (None, "NoneType")])
def test_a_key_that_is_not_a_string_is_named_by_its_type(key: Any, kind: str) -> None:
    with pytest.raises(InvalidPayload) as refused:
        check_json({key: 1})

    assert str(refused.value) == f"an object key of type {kind} is not a string"


# The store refuses such a value before it sends anything


class NotReached:
    """Stands for the engine or the connection: any use of it fails the test."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the database was reached: {name}")


UNWRITABLE = [{"n": 10**MAX_INT_DIGITS}, {"a": nested(MAX_DEPTH)}]
IDS = ["long-integer", "deep-nesting"]


@pytest.mark.parametrize("payload", UNWRITABLE, ids=IDS)
def test_a_held_step_with_an_unwritable_payload_is_refused_before_the_database(
    payload: dict[str, Any],
) -> None:
    call = held.append_step(
        NotReached(),  # type: ignore[arg-type]
        job_id=uuid.uuid4(),
        lease_epoch=1,
        seq=1,
        kind=StepKind.TOOL_RESULT,
        payload=payload,
    )

    with pytest.raises(InvalidPayload):
        asyncio.run(call)


@pytest.mark.parametrize("payload", UNWRITABLE, ids=IDS)
def test_a_step_with_an_unwritable_payload_is_refused_before_the_database(
    payload: dict[str, Any],
) -> None:
    call = append_step(
        NotReached(),  # type: ignore[arg-type]
        job_id=uuid.uuid4(),
        seq=1,
        kind=StepKind.TOOL_RESULT,
        payload=payload,
        lease_epoch=1,
    )

    with pytest.raises(InvalidPayload):
        asyncio.run(call)


@pytest.mark.parametrize("spec", UNWRITABLE, ids=IDS)
def test_a_job_with_an_unwritable_spec_is_refused_before_the_database(
    spec: dict[str, Any],
) -> None:
    call = create_job(NotReached(), spec=spec, token_budget=1, deadline=None)  # type: ignore[arg-type]

    with pytest.raises(InvalidPayload):
        asyncio.run(call)
