"""The one rule for an error ``code``: providers send anything, and it reaches records, events and git trailers.

:func:`safe_code` turns an unsafe code into :data:`UNSAFE_CODE`, not None: callers treat "no code" as classify by
exception class, so a bad code would change how its failure is judged.
"""

from __future__ import annotations

import re


_SAFE_CODE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")

UNSAFE_CODE = "provider_error"
"""What a code that is not an identifier becomes. Not in any set of resting or transient codes, so it keeps today's "set but unclassified" rule."""


def safe_code(value: object) -> str | None:
    """``value`` if it is an identifier-shaped string (an int read as text), None for no code, else UNSAFE_CODE."""
    if value is None or value == "":
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if isinstance(value, str) and _SAFE_CODE.fullmatch(value):
        return value
    return UNSAFE_CODE


__all__ = ["UNSAFE_CODE", "safe_code"]
