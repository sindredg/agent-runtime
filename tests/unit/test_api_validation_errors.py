"""A refused request body is answered small, however many errors it holds.

Each collection of a request model stops at its first bad element, and
unknown keys are one error, so the errors are bounded by the fields. The 422
lists at most MAX_ERRORS of them with their total, and cuts each text.
"""

import types
from typing import Annotated, Any, Union, get_args, get_origin

import pytest
from fastapi import Body, FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import BaseModel, ValidationError
from pydantic.types import FailFast

from runtime.api.app import CUT, MAX_ERROR_TEXT, MAX_ERRORS, create_app
from runtime.api.models import Answer, JobSubmission
from runtime.config import ApiConfig
from runtime.scope import Target
from runtime.unknown_keys import NAMED_KEYS, SHOWN_KEY

CONFIG = ApiConfig(
    database_url="postgresql+asyncpg://unused/unused",
    default_token_budget=1000,
    default_timeout_seconds=60,
    host="127.0.0.1",
    port=8000,
    allowed_hosts=("localhost", "127.0.0.1"),
)
MANY = 100_000
# The most bytes a refusal of the bodies here may take.
SMALL = 8 * 1024
JOB = "/jobs/01a1d655-88bd-7468-afc4-5ca3a1947906"


def app() -> FastAPI:
    return create_app(CONFIG)


def post(path: str, body: Any, served: FastAPI | None = None) -> tuple[dict[str, Any], int]:
    """The 422 answer to `body` and its size in bytes. No database: validation runs first."""
    # The lifespan, which connects to the database, does not run.
    client = TestClient(served or app(), base_url="http://127.0.0.1:8000")
    response = client.post(path, json=body)
    assert response.status_code == 422
    answer: dict[str, Any] = response.json()
    return answer, len(response.content)


# Each collection with MANY bad elements, and the errors it gives. A field
# with `min_length` adds a `too_short` for itself: no item is left valid.
COLLECTIONS: dict[str, tuple[dict[str, Any], int]] = {
    "files": ({"files": {f"f{i}": 1 for i in range(MANY)}}, 1),
    "needs_approval": ({"needs_approval": [1] * MANY}, 1),
    "skills": ({"skills": [1] * MANY}, 2),
    "scope": ({"scope": [1] * MANY}, 2),
    "ports": ({"scope": [{"host": "lab.example", "ports": ["x"] * MANY}]}, 3),
}


@pytest.mark.parametrize("field", COLLECTIONS)
def test_a_collection_stops_at_its_first_bad_element(field: str) -> None:
    fields, errors = COLLECTIONS[field]
    with pytest.raises(ValidationError) as refused:
        JobSubmission.model_validate({"prompt": "go", **fields})
    assert refused.value.error_count() == errors


@pytest.mark.parametrize("field", COLLECTIONS)
def test_a_collection_with_many_bad_elements_is_answered_small(field: str) -> None:
    fields, errors = COLLECTIONS[field]

    answer, size = post("/jobs", {"prompt": "go", **fields})

    assert answer["errors"] == len(answer["detail"]) == errors
    assert size < SMALL


def unknown(count: int) -> dict[str, int]:
    return {f"k{i}": 1 for i in range(count)}


@pytest.mark.parametrize(
    ("path", "body", "loc", "errors"),
    [
        ("/jobs", {"prompt": "go", **unknown(MANY)}, ["body"], 1),
        # The scope adds its `too_short`: no target is left valid.
        (
            "/jobs",
            {"prompt": "go", "scope": [{"host": "lab.example", **unknown(MANY)}]},
            ["body", "scope", 0],
            2,
        ),
        (f"{JOB}/approve", {"question": 1, **unknown(MANY)}, ["body"], 1),
    ],
    ids=["submission", "target", "answer"],
)
def test_many_unknown_keys_are_one_error(path: str, body: Any, loc: list[Any], errors: int) -> None:
    answer, size = post(path, body)

    error = answer["detail"][0]
    assert answer["errors"] == len(answer["detail"]) == errors
    assert error["loc"] == loc
    assert error["type"] == "extra_forbidden"
    named = ", ".join(repr(f"k{i}") for i in range(NAMED_KEYS))
    assert error["msg"] == f"Extra inputs are not permitted: {named} and {MANY - NAMED_KEYS:,} more"
    assert size < SMALL


def test_one_unknown_key_is_named_alone() -> None:
    answer, _ = post("/jobs", {"prompt": "go", "colour": "red"})
    assert answer["detail"] == [
        {
            "loc": ["body"],
            "msg": "Extra inputs are not permitted: 'colour'",
            "type": "extra_forbidden",
        }
    ]


@pytest.mark.parametrize("key", ["{input}", "{0}", "%s", "\x1b[31m", "\u202e"])
def test_an_unknown_key_is_named_quoted_as_sent(key: str) -> None:
    """The message is not a template, and control characters in a key come back escaped."""
    answer, _ = post("/jobs", {"prompt": "go", key: 1})

    [error] = answer["detail"]
    assert error["msg"] == f"Extra inputs are not permitted: {key!r}"


def test_an_unknown_key_of_a_megabyte_is_named_cut() -> None:
    key = "k" * 2**20

    answer, size = post("/jobs", {"prompt": "go", key: 1})

    [error] = answer["detail"]
    assert error["msg"] == f"Extra inputs are not permitted: {'k' * SHOWN_KEY!r} [cut]"
    assert size < SMALL


def test_a_files_key_of_a_megabyte_is_cut_in_the_location() -> None:
    key = "k" * 2**20

    answer, size = post("/jobs", {"prompt": "go", "files": {key: 1}})

    [error] = answer["detail"]
    shown = error["loc"][2]
    assert error["loc"][:2] == ["body", "files"]
    assert len(shown) == MAX_ERROR_TEXT
    assert shown.replace(CUT, "") == "k" * (MAX_ERROR_TEXT - len(CUT))
    assert size < SMALL


def test_a_message_that_quotes_a_long_path_keeps_its_reason() -> None:
    """The path is quoted first and the reason given last: the cut is in the middle."""
    path = "/" + "a" * 1000

    answer, _ = post("/jobs", {"prompt": "go", "files": {path: "x"}})

    [error] = answer["detail"]
    assert len(error["msg"]) == MAX_ERROR_TEXT
    assert error["msg"].startswith("Value error, '/aaa")
    assert CUT in error["msg"]
    assert error["msg"].endswith("' is absolute; paths are relative to the workspace")


def test_the_longest_message_the_models_write_is_shown_whole() -> None:
    """Each field a `claude_code` job refuses, both reserved paths, a model read as a flag."""
    body = {
        "prompt": "go",
        "kind": "claude_code",
        "system": "s",
        "needs_approval": ["run_shell"],
        "scope": [{"host": "lab.example"}],
        "files": {".home": "x", ".runtime": "y"},
        "model": "-p",
    }
    with pytest.raises(ValidationError) as refused:
        JobSubmission.model_validate(body)

    answer, _ = post("/jobs", body)

    [error] = answer["detail"]
    assert error["msg"] == refused.value.errors()[0]["msg"]
    assert len(error["msg"]) > 600
    assert CUT not in error["msg"]


def test_the_answer_lists_at_most_twenty_errors_and_their_total() -> None:
    """A model with no bound on its errors, as a later route could add: the cap still holds."""
    served = app()

    @served.post("/many")
    async def many(numbers: Annotated[list[int], Body()]) -> None:
        raise AssertionError("not reached")

    answer, size = post("/many", ["x"] * MANY, served)

    assert len(answer["detail"]) == MAX_ERRORS == 20
    assert answer["detail"][0] == {
        "loc": ["body", 0],
        "msg": "Input should be a valid integer, unable to parse string as an integer",
        "type": "int_parsing",
    }
    assert answer["errors"] == MANY
    assert size < SMALL


COLLECTION_TYPES = (tuple, list, dict, set, frozenset)


def models_in(annotation: Any) -> set[type[BaseModel]]:
    """The models an annotation holds, and the models their fields hold."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        found = {annotation}
        for field in annotation.model_fields.values():
            found |= models_in(field.annotation)
        return found
    return set().union(*(models_in(arg) for arg in get_args(annotation)))


def is_collection(annotation: Any) -> bool:
    if get_origin(annotation) in (Union, types.UnionType):
        return any(is_collection(arg) for arg in get_args(annotation))
    return (get_origin(annotation) or annotation) in COLLECTION_TYPES


def test_every_body_model_bounds_its_errors() -> None:
    """A later body model or collection field without the bounds fails here."""
    bodies = [r.body_field for r in app().routes if isinstance(r, APIRoute)]
    models = set().union(*(models_in(b.field_info.annotation) for b in bodies if b is not None))

    assert models >= {JobSubmission, Answer, Target}
    for model in models:
        if model.model_config.get("extra") == "forbid":
            validators = model.__pydantic_decorators__.model_validators
            assert "_unknown_keys_as_one_error" in validators, model
        for name, field in model.model_fields.items():
            if is_collection(field.annotation):
                fail_fast = [m for m in field.metadata if isinstance(m, FailFast)]
                assert fail_fast and fail_fast[0].fail_fast, f"{model.__name__}.{name}"
