"""A refused request body is answered small, however many errors it holds.

Each collection of a request model stops at its first bad element, and
unknown keys are one error, so the errors are bounded by the fields. The 422
lists at most MAX_ERRORS of them with their total, and cuts each text.
"""

import asyncio
import json
import subprocess
import sys
import types
from pathlib import Path
from typing import Annotated, Any, Union, get_args, get_origin

import pytest
from fastapi import Body, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import BaseModel, ValidationError
from pydantic.types import FailFast

import api_peaks
from runtime.api.app import create_app
from runtime.api.models import Answer, JobSubmission, ValidationAnswer
from runtime.api.parse_body import CUT, MAX_ERROR_TEXT, MAX_ERRORS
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


def test_a_files_content_that_is_not_text_names_its_path_cut() -> None:
    """The location stops at `files`: the path is in the message, cut."""
    key = "k" * 2**20

    answer, size = post("/jobs", {"prompt": "go", "files": {key: 1}})

    assert answer["detail"] == [
        {
            "loc": ["body", "files"],
            "msg": f"Input should be a valid string: the content of {'k' * SHOWN_KEY!r} [cut]",
            "type": "string_type",
        }
    ]
    assert size < SMALL


@pytest.mark.parametrize(
    ("files", "kind"), [(["a"], "list"), ("a", "str")], ids=["a list", "a string"]
)
def test_files_that_are_not_an_object_get_the_types_own_message(files: Any, kind: str) -> None:
    answer, _ = post("/jobs", {"prompt": "go", "files": files})

    assert answer["detail"] == [
        {"loc": ["body", "files"], "msg": "Input should be a valid dictionary", "type": "dict_type"}
    ]


def test_a_long_part_of_a_location_is_cut() -> None:
    """No route of the API puts client text in a location now: the error is made here.

    A later field, such as a map keyed by the client, would.
    """
    handler = app().exception_handlers[RequestValidationError]
    key = "k" * 2**20
    error = RequestValidationError(
        [{"loc": ("body", "notes", key, 0), "msg": "Input should be a valid string", "type": "t"}]
    )

    response = asyncio.run(handler(Request({"type": "http"}), error))  # type: ignore[arg-type]

    [shown] = json.loads(bytes(response.body))["detail"]
    assert shown["loc"][:2] == ["body", "notes"]
    assert shown["loc"][3] == 0
    assert len(shown["loc"][2]) == MAX_ERROR_TEXT
    assert shown["loc"][2].replace(CUT, "") == "k" * (MAX_ERROR_TEXT - len(CUT))
    assert len(response.body) < SMALL


def peak_pair_kib() -> tuple[list[int], list[int]]:
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-I", api_peaks.__file__],
        capture_output=True,
        text=True,
        check=True,
    )
    return pair_peaks(done.stdout, done.stderr)


def pair_peaks(api: str, parser: str) -> tuple[list[int], list[int]]:
    files_api, unknown_api = map(int, api.splitlines())
    files_parser, unknown_parser = map(int, parser.splitlines())
    return [files_api, files_parser], [unknown_api, unknown_parser]


def test_peak_readings_are_paired_by_request() -> None:
    assert pair_peaks("1\n2\n", "3\n4\n") == ([1, 3], [2, 4])
    with pytest.raises(ValueError):
        pair_peaks("1\n2\n", "3\n")
    with pytest.raises(ValueError):
        pair_peaks("1\n2\n5\n", "3\n4\n")


def test_peak_inputs_match_size_and_key_offset(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = FastAPI()
    uploads: list[list[bytes]] = []

    @recorder.post("/jobs")
    async def record(request: Request) -> None:
        parts = [part async for part in request.stream() if part]
        assert int(request.headers["content-length"]) == sum(map(len, parts))
        uploads.append(parts)

    assert api_peaks.KEY_BLOCKS * api_peaks.BLOCK_BYTES == 70 * 1024 * 1024
    monkeypatch.setattr(api_peaks, "KEY_BLOCKS", 2)
    for case in ("files", "unknown"):
        asyncio.run(api_peaks.post(recorder, case))

    for parts in uploads:
        assert len(parts) == 4
        assert parts[1] is parts[2]
        assert parts[1] == b"k" * (64 * 1024)

    key = b"k" * (2 * 64 * 1024)
    files, unknown = (b"".join(parts) for parts in uploads)
    assert json.loads(files) == {"prompt": "go", "files": {key.decode(): 1}}
    assert json.loads(unknown) == {"prompt": "go", key.decode(): 1}
    assert len(files) == len(unknown)
    assert files.index(key) == unknown.index(key)


def test_peak_reads_the_current_process_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    status = tmp_path / "status"
    status.write_text("VmPeak: 40000 kB\nVmHWM: 1234 kB\nVmRSS: 900 kB\n")
    monkeypatch.setattr(api_peaks, "STATUS", status)
    assert api_peaks.peak_kib() == 1234


def check_peaks(files: list[int], unknown: list[int]) -> None:
    """Compare the API and its reaped parser independently, in KiB."""
    assert len(files) == len(unknown) == 2
    for file_peak, unknown_peak in zip(files, unknown, strict=True):
        assert file_peak > 0 and unknown_peak > 0
        assert file_peak <= unknown_peak + 8 * 1024


def test_a_files_key_of_70_mib_peaks_no_higher_than_an_unknown_key() -> None:
    """Neither error holds a copy of the key. Before, the files one held one more: 70 MiB."""
    check_peaks(*peak_pair_kib())


def test_peak_comparison_accepts_the_exact_margin() -> None:
    check_peaks([8193, 8194], [1, 2])


@pytest.mark.parametrize(
    ("files", "unknown"),
    [
        ([1], [1]),
        ([1, 1, 1], [1, 1, 1]),
        ([1, 1], [1]),
        ([0, 1], [1, 1]),
        ([1, 0], [1, 1]),
        ([1, 1], [0, 1]),
        ([1, 1], [1, 0]),
        ([8194, 1], [1, 1]),
        ([1, 8194], [1, 1]),
    ],
)
def test_peak_comparison_rejects_missing_peaks_and_either_process_over_margin(
    files: list[int],
    unknown: list[int],
) -> None:
    with pytest.raises(AssertionError):
        check_peaks(files, unknown)


# A path at its longest in bytes, in names of at most 255 bytes, and a host at
# its longest. A control character is four characters once quoted.
NAMES = "/".join(["\x01" * 200] * 4)
LONG_HOST = "\x01" * 253

# Each refusal of the request models that quotes client text, the longest
# text it can quote, the reason the answer keeps, and whether it is cut. A
# host that passes as an address or a name is short, so those are not cut.
QUOTING: dict[str, tuple[dict[str, Any], str, bool]] = {
    "not plain": ({"files": {"./" + "a" * 1000: "x"}}, "is not a plain path", True),
    "file and directory": (
        {"files": {NAMES: "x", f"{NAMES}/a": "y"}},
        "is given as a file and as a directory",
        True,
    ),
    "absolute": (
        {"files": {"/" + "\x01" * 1000: "x"}},
        "is absolute; paths are relative to the workspace",
        True,
    ),
    "dot dot": ({"files": {"\x01" * 1000 + "/..": "x"}}, "contains '..'", True),
    "no file": ({"files": {"./" * 500 + ".": "x"}}, "does not name a file", True),
    "not a range": (
        {"scope": [{"host": LONG_HOST[:-3] + "/24"}]},
        "does not appear to be an IPv4 or IPv6 network",
        True,
    ),
    "not a name": (
        {"scope": [{"host": LONG_HOST}]},
        "is not an address, a range or a host name",
        True,
    ),
    "numeric": ({"scope": [{"host": "0x7f.1"}]}, "spells an IPv4 address", False),
    "IPv6": ({"scope": [{"host": "2001:db8::1"}]}, "is IPv6", False),
    "loopback": (
        {"scope": [{"host": "127.0.0.1"}]},
        "is a loopback or unspecified address",
        False,
    ),
    "deny list": ({"scope": [{"host": "169.254.169.254"}]}, "which no scope can open", False),
}


@pytest.mark.parametrize("case", QUOTING)
def test_a_message_that_quotes_client_text_keeps_its_reason(case: str) -> None:
    """The reason comes first or last: the cut is in the middle."""
    fields, reason, cut = QUOTING[case]

    answer, _ = post("/jobs", {"prompt": "go", **fields})

    # A refused scope adds its `too_short` after: no target is left valid.
    error = answer["detail"][0]
    assert reason in error["msg"]
    assert (CUT in error["msg"], len(error["msg"]) == MAX_ERROR_TEXT) == (cut, cut)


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


def test_the_schema_describes_every_422_with_its_errors_total() -> None:
    client = TestClient(app(), base_url="http://127.0.0.1:8000")
    schema = client.get("/openapi.json").json()

    assert "HTTPValidationError" not in json.dumps(schema)
    answer = {"application/json": {"schema": {"$ref": "#/components/schemas/ValidationAnswer"}}}
    described = {
        (method, path): operation["responses"].get("422", {}).get("content")
        for path, operations in schema["paths"].items()
        for method, operation in operations.items()
    }
    assert described == dict.fromkeys(described, answer)
    model = schema["components"]["schemas"]["ValidationAnswer"]
    assert model["required"] == ["detail", "errors"]
    assert model["properties"]["errors"]["type"] == "integer"


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/jobs", {"prompt": ""}),
        ("GET", "/jobs?limit=0", None),
        ("GET", "/?limit=0", None),
        ("POST", f"{JOB}/approve", {"question": 0}),
    ],
)
def test_a_422_answer_is_what_the_schema_describes(
    method: str, path: str, body: dict[str, Any] | None
) -> None:
    client = TestClient(app(), base_url="http://127.0.0.1:8000")
    response = client.request(method, path, json=body)

    assert (response.status_code, response.headers["content-type"]) == (422, "application/json")
    assert set(response.json()) == set(ValidationAnswer.model_fields)
    ValidationAnswer.model_validate_json(response.content, strict=True)
