"""The isolated JSON parser and its wire format (ADR 0061)."""

import json
import sys
from collections.abc import Sequence
from typing import Any

from pydantic import ValidationError

from runtime.api.body import MAX_BODY_BYTES
from runtime.api.models import Answer, JobSubmission

MODELS = {model.__name__: model for model in (JobSubmission, Answer)}
MAX_ERRORS = 20
MAX_ERROR_TEXT = 1000
CUT = " [cut] "


def _cut(text: str) -> str:
    if len(text) <= MAX_ERROR_TEXT:
        return text
    head = (MAX_ERROR_TEXT - len(CUT)) // 2
    tail = MAX_ERROR_TEXT - len(CUT) - head
    return text[:head] + CUT + text[-tail:]


def clipped(errors: Sequence[Any], *, body: bool = False) -> list[dict[str, Any]]:
    return [
        {
            "loc": (["body"] if body else [])
            + [_cut(part) if isinstance(part, str) else part for part in item["loc"]],
            "msg": _cut(item["msg"]),
            "type": item["type"],
        }
        for item in errors[:MAX_ERRORS]
    ]


def parse(raw: bytes, model: type[JobSubmission | Answer]) -> list[Any]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as error:
        return ["syntax", error.msg, error.pos]
    except ValueError, RecursionError:
        return ["decode"]
    if value is None:
        return ["null"]
    try:
        parsed = model.model_validate(value, from_attributes=True)
    except ValidationError as error:
        errors = error.errors(include_input=False, include_context=False, include_url=False)
        return ["refusal", {"detail": clipped(errors, body=True), "errors": error.error_count()}]
    return ["model", parsed.model_dump()]


def encode(result: list[Any]) -> bytes:
    wire = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8", "surrogatepass"
    )
    if len(wire) > MAX_BODY_BYTES:
        raise ValueError("parser output exceeds the body limit")
    return wire


if __name__ == "__main__":
    sys.stdout.buffer.write(encode(parse(sys.stdin.buffer.read(), MODELS[sys.argv[1]])))
