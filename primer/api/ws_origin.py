"""Whether a WebSocket was opened by one of primer's own pages.

A browser sends the cookie along with a WebSocket that any page opens, so the cookie alone does not say who asked.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from fastapi import WebSocket

from primer.artifacts.content import own_hosts


def same_origin(websocket: WebSocket) -> bool:
    """True without an ``Origin`` header (no page can leave it out), else its host and port must be one of ours.

    Ours are ``Host``, what a proxy says it was asked as, and the configured public address.
    """
    origin = websocket.headers.get("origin")
    if origin is None:
        return True
    public_url = websocket.app.state.config.public_url
    asked = [websocket.headers.get("host"), *websocket.headers.get("x-forwarded-host", "").split(",")]
    ours = {name.lower() for host in asked for name in own_hosts((host or "").strip(), None)}
    ours.update(name.lower() for name in own_hosts(None, public_url))
    return urlsplit(origin).netloc.lower() in ours


__all__ = ["same_origin"]
