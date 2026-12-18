"""What a JSON column accepts.

Postgres `jsonb` cannot hold some values that Python's JSON encoder lets
through: the NUL character and unpaired surrogates in a string, and the float
values NaN and infinity. Left unchecked they fail inside the INSERT, which
aborts the caller's transaction. Checking first turns them into an error the
caller can handle.

Object keys must be strings. The JSON encoder would turn other keys into
strings, and the value read back would not equal the value written.

One more `jsonb` behaviour, not an error: numbers have no int or float type.
A float that the JSON encoder writes without a fraction, such as 1e22
(written `1e+22`), is read back as an int. 2.0 is written `2.0` and stays a
float.

Two values fail later, in the driver, with an error that reads like a
database fault: an integer of more than 4300 digits, which Python refuses to
write as text, and nesting deep enough to hit Python's recursion limit. Both
are refused here, the nesting at a fixed depth far below that limit. So is a
value of any type but None, bool, int, float, str, list, tuple and dict,
which the driver cannot write either. It is named by its type, never quoted.
"""

import math
import re
from typing import Any

# NUL, or a surrogate code point. A str can hold a surrogate on its own;
# valid text never does.
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


# The most digits an integer may have: Python's default limit for writing one
# as text. A process started with a lower PYTHONINTMAXSTRDIGITS is not covered.
MAX_INT_DIGITS = 4300
_INT_LIMIT = 10**MAX_INT_DIGITS
_INT_FLOOR = -_INT_LIMIT
# The most levels of lists and objects, the outermost counted as one.
MAX_DEPTH = 100


class InvalidPayload(ValueError):
    """The value cannot be stored in a `jsonb` column and read back unchanged."""


def check_json(value: Any, *, _depth: int = 0) -> None:
    """Raise InvalidPayload if `value` holds something `jsonb` rejects.

    Also for a value the driver cannot write: see the module's text.
    """
    if isinstance(value, str):
        if _UNSTORABLE.search(value):
            raise InvalidPayload("a string contains NUL or an unpaired surrogate")
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise InvalidPayload(f"{value} is not a JSON number")
    elif isinstance(value, int):
        # Compared, not counted: counting the digits is the conversion that fails.
        if not _INT_FLOOR < value < _INT_LIMIT:
            raise InvalidPayload(f"an integer has more than {MAX_INT_DIGITS} digits")
    elif isinstance(value, dict | list | tuple):
        if _depth >= MAX_DEPTH:
            raise InvalidPayload(f"lists and objects are nested more than {MAX_DEPTH} deep")
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str):
                    raise InvalidPayload(
                        f"an object key of type {type(key).__name__} is not a string"
                    )
                check_json(key)
                check_json(item, _depth=_depth + 1)
        else:
            for item in value:
                check_json(item, _depth=_depth + 1)
    elif value is not None:
        # A bool is an int, and passed above.
        raise InvalidPayload(f"a value of type {type(value).__name__} is not a JSON value")
