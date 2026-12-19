"""One refusal for any number of unknown keys in an object a model takes.

`extra="forbid"` alone gives one error per unknown key, and a request body
can hold millions of keys. A model calls `refuse_unknown_keys` before its
fields are checked, so the object is refused with one error whatever it holds.
"""

from itertools import islice
from typing import Any

from pydantic import BaseModel
from pydantic_core import PydanticCustomError

# Unknown keys the error names, and the characters it shows of each.
NAMED_KEYS = 3
SHOWN_KEY = 100


def shown(key: object) -> str:
    """`key` quoted, cut to SHOWN_KEY characters."""
    text = str(key)
    if len(text) <= SHOWN_KEY:
        return repr(text)
    return f"{text[:SHOWN_KEY]!r} [cut]"


def refuse_unknown_keys(model: type[BaseModel], data: Any) -> Any:
    """`data` as it is, or one `extra_forbidden` error if it has keys `model` has no field for.

    The error names the first NAMED_KEYS of them and counts the rest.
    """
    if not isinstance(data, dict):
        return data
    fields = model.model_fields
    unknown = (key for key in data if key not in fields)
    named = list(islice(unknown, NAMED_KEYS))
    if not named:
        return data
    more = sum(1 for _ in unknown)
    names = ", ".join(shown(key) for key in named)
    rest = f" and {more:,} more" if more else ""
    # No context: the text is not a template, so a key that holds `{...}` stays as it is.
    raise PydanticCustomError("extra_forbidden", f"Extra inputs are not permitted: {names}{rest}")
