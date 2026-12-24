"""Keeps an adapter's API key out of errors, logs and traces.

:func:`require_sendable_key` refuses, before the request, a key that cannot be a header value (the library's error
would quote it); :func:`transport_failure`, :func:`unexpected_status` and :func:`vendor_text` mask the key in the text
of what comes back.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from pydantic import SecretStr

from primer.llm._failure import scrubbed_event_text

__all__ = ["UNSENDABLE_KEY", "require_sendable_key", "transport_failure", "unexpected_status", "vendor_text"]

#: What a refused key is told, after the adapter's name. It names no key.
UNSENDABLE_KEY = "api_key has surrounding whitespace or a control/non-ASCII character; re-enter it"

#: Longest part of a vendor's non-2xx body an adapter's message shows (what it showed before the scrub moved in front of the cut).
_BODY_CHARS = 200


def require_sendable_key(label: str, key: SecretStr | None, error: type[Exception]) -> None:
    """Raise ``error``, naming no part of the key, for surrounding whitespace, control or non-ASCII characters.

    A missing key passes.
    """
    if key is None:
        return
    value = key.get_secret_value()
    if value != value.strip() or not value.isascii() or not value.isprintable():
        raise error(f"{label} {UNSENDABLE_KEY}")


def transport_failure(label: str, exc: BaseException, config: Any) -> str:
    """``"<label> transport: <type>: <text>"`` with the config's credentials masked; raise it ``from None``."""
    return scrubbed_event_text(f"{label} transport: {type(exc).__name__}: {exc}", SimpleNamespace(config=config))


def vendor_text(label: str, text: str, config: Any, limit: int = _BODY_CHARS) -> str:
    """A vendor's text, scrubbed FIRST and cut to ``limit`` AFTER, so a cut cannot leave the head of a key."""
    shown = scrubbed_event_text(text, SimpleNamespace(config=config))[:limit]
    return f"{label}: {shown}"


def unexpected_status(label: str, status_code: int, body: str, config: Any, limit: int = _BODY_CHARS) -> str:
    """``"<label> unexpected status <code>: <body>"``, the body through :func:`vendor_text`."""
    return vendor_text(f"{label} unexpected status {status_code}", body, config, limit)
