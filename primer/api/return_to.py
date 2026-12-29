"""Coming back to a page after signing in."""

from __future__ import annotations

from urllib.parse import quote, urlsplit

from fastapi import Request

DEFAULT_RETURN_TO = "/console/"


def safe_return_to(value: str | None) -> str:
    """``value`` if it is a same-origin in-app path, else the console: absolute, ``//host`` and ``/\\host`` forms are an
    open redirect.

    A backslash or any character below a space (tab, line break) gives the console: browsers read a backslash as a
    slash and drop tabs and line breaks, so those values could point elsewhere.
    """
    if not value or not value.startswith("/") or value.startswith("//") or any(c == "\\" or c < " " for c in value):
        return DEFAULT_RETURN_TO
    parsed = urlsplit(value)
    return DEFAULT_RETURN_TO if parsed.scheme or parsed.netloc else value


def sign_in_url(request: Request) -> str:
    """The console's sign-in, which comes back to the page this request asked for."""
    raw_path = request.scope.get("raw_path")
    if raw_path is not None:
        path = raw_path.decode("ascii").split("?", 1)[0]
    else:
        path = quote(request.url.path)
    # Not request.url.query: that reads the decoded path again, where a "#" in a file name starts a fragment.
    query = request.scope.get("query_string", b"").decode("latin-1")
    asked = f"{path}?{query}" if query else path
    return f"/console/?return_to={quote(asked, safe='')}"


__all__ = ["DEFAULT_RETURN_TO", "safe_return_to", "sign_in_url"]
