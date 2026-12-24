"""The origin (scheme, host, port) a secret was stored for: a masked secret is restored only while it is unchanged.

Scheme and host are case-insensitive and a default port equals none. Text that is not ``scheme://host``, an authority
with a backslash, whitespace or control character, or a value with a tab, CR or LF (parsers disagree on those) is
compared as text: unchanged keeps the secret, any change is a move.
"""

from __future__ import annotations

from urllib.parse import urlsplit

_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}

Origin = tuple[str, ...]


def _ambiguous_authority(text: str) -> bool:
    """True when the authority of ``scheme://authority/...`` holds a character that parsers disagree about: a backslash, whitespace or a control character."""
    _, sep, rest = text.partition("://")
    if not sep:
        return False
    for end, ch in enumerate(rest):
        if ch in "/?#":
            rest = rest[:end]
            break
    return any(ch == "\\" or ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in rest)


def _ambiguous_chars(text: str) -> bool:
    return any(ch == "\\" or ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text)


def origin_of(url: str) -> Origin:
    """``("url", scheme, host, port)`` for a URL with a host, else ``("text", url)``; two values with the same origin compare equal."""
    text = url.strip()
    if _ambiguous_authority(text) or any(ch in text for ch in "\t\r\n"):
        return ("text", text)
    try:
        parts = urlsplit(text)
        host = parts.hostname
        port = parts.port
        netloc = parts.netloc
    except ValueError:
        return ("text", text)
    if _ambiguous_chars(netloc):
        return ("text", text)          # the authority urlsplit itself read: a scan for the first :// may have looked at another
    if not parts.scheme or "://" not in text or not host:
        return ("text", text)
    scheme = parts.scheme.lower()
    return ("url", scheme, host.lower(), str(port if port is not None else _DEFAULT_PORTS.get(scheme, "")))


__all__ = ["Origin", "origin_of"]
