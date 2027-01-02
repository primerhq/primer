"""The sealed frame of a live block in an answer and of an MDX or HTML file's preview: one page of ``web/dist/live`` that loads nothing.

**The response headers are the lock**, since the frame runs code nobody checked. The CSP gives it an opaque origin and no
load by address; the console page's ``frame-src 'self'`` keeps it from navigating elsewhere. ``Connection-Allowlist``
covers what no policy rule does, and a browser that does not know that header still leaves a low-level way out.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response

logger = logging.getLogger(__name__)

live_answer_router = APIRouter(include_in_schema=False)

CACHE_IMMUTABLE = "public, max-age=31536000, immutable"
CACHE_NONE = "no-store"

#: ``allow-forms`` so that a form in a block gets its submit event; ``form-action 'none'`` still sends nothing.
LIVE_CSP = (
    "sandbox allow-scripts allow-forms; default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval'; "
    "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; form-action 'none'; "
    "base-uri 'none'; object-src 'none'; frame-ancestors 'self'"
)

#: No connection at all, WebRTC and name look-ups included, in a browser that knows the header.
LIVE_ALLOWLIST = "()"

#: The files of the frame, under ``<console dist>/live/``.
LIVE_ASSETS: tuple[str, ...] = ("frame.js", "frame.css")

_FONT_URL = re.compile(r"""url\((["']?)/console/fonts/([\w.-]+\.woff2)\1\)""")


@dataclass(frozen=True)
class FrameShell:
    """The page the frame route serves: its bytes and its version (the first 16 hex characters of their sha256)."""

    body: bytes
    version: str


_cache: dict[Path, tuple[tuple[tuple[str, int, int], ...], FrameShell]] = {}


def _stamp(directory: Path, names: tuple[str, ...]) -> tuple[tuple[str, int, int], ...]:
    """What a page is built from, as (file, mtime, size): a changed file builds the page again."""
    stamps = []
    for name in names:
        path = directory / name
        if path.is_file():
            stat = path.stat()
            stamps.append((name, stat.st_mtime_ns, stat.st_size))
    return tuple(stamps)


def js_string(source: str) -> str:
    """``source`` as a JavaScript string literal safe inside a ``<script>`` element: JSON (every non-ASCII character
    escaped, U+2028 and U+2029 included) with each ``<`` written ``\\u003c``, so the literal can never close its
    element.
    """
    return json.dumps(source, ensure_ascii=True).replace("<", "\\u003c")


def cached_shell(directory: Path, names: tuple[str, ...], build: Callable[[], str], policy: str) -> FrameShell:
    """The page ``build`` makes of the files ``names`` of ``directory``, built once per set of files.

    ``policy`` is in the version: a browser keeps the page with its headers for a year.
    """
    key = directory.resolve()
    stamp = _stamp(directory, names)
    cached = _cache.get(key)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    body = build().encode("utf-8")
    shell = FrameShell(body=body, version=hashlib.sha256(body + policy.encode("ascii")).hexdigest()[:16])
    _cache[key] = (stamp, shell)
    return shell


def build_live_shell(dist_dir: Path) -> FrameShell:
    """The page of the console build in ``dist_dir``. Raises ``OSError`` without the files, ``ValueError`` for a
    stylesheet that would end its element.
    """
    live = dist_dir / "live"

    def font(found: re.Match[str]) -> str:
        data = (dist_dir / "fonts" / found.group(2)).read_bytes()
        return f"url(data:font/woff2;base64,{base64.b64encode(data).decode('ascii')})"

    def page() -> str:
        css = _FONT_URL.sub(font, (live / "frame.css").read_text(encoding="utf-8"))
        if "</style" in css.lower():
            raise ValueError("web/dist/live/frame.css would end its own element")
        # The script is a string the page evaluates, so no text in it can end the element.
        script = js_string((live / "frame.js").read_text(encoding="utf-8"))
        return (
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1"><style>{css}</style></head>'
            f'<body><div id="root"></div><script>(0, eval)({script})</script></body></html>'
        )

    return cached_shell(live, LIVE_ASSETS, page, LIVE_CSP + LIVE_ALLOWLIST)


def live_shell(dist_dir: Path) -> FrameShell | None:
    """:func:`build_live_shell`, or ``None`` for an install without the frame: a live block then stays code."""
    if not (dist_dir / "live").is_dir():
        return None
    try:
        return build_live_shell(dist_dir)
    except (OSError, ValueError):
        logger.warning("the live answer frame could not be built from %s", dist_dir, exc_info=True)
        return None


def live_frame_url(dist_dir: Path) -> str | None:
    """Where the console mounts the frame: the current version, so a deploy is never served from a stale cache."""
    shell = live_shell(dist_dir)
    return None if shell is None else f"/live-answer/frame?v={shell.version}"


def sealed_headers(*, version_ok: bool) -> dict[str, str]:
    """The frame's headers: its policy, framed only by the console's origin, no referrer, no sniffing, cached for a year
    only when the request named the current version.
    """
    return {
        "Content-Security-Policy": LIVE_CSP,
        "Connection-Allowlist": LIVE_ALLOWLIST,
        "X-Frame-Options": "SAMEORIGIN",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": CACHE_IMMUTABLE if version_ok else CACHE_NONE,
    }


@live_answer_router.get("/live-answer/frame")
async def live_answer_frame(v: str | None = Query(default=None, max_length=64)) -> Response:
    """The sealed frame, without sign-in: it has no origin of its own, so it sends no cookie. 404 without a console build."""
    from primer.api import _app_middleware

    shell = live_shell(_app_middleware._resolve_console_dist_dir())
    if shell is None:
        raise HTTPException(status_code=404, detail="This install has no live answer frame.")
    return Response(
        content=shell.body,
        media_type="text/html; charset=utf-8",
        headers=sealed_headers(version_ok=v == shell.version),
    )


__all__ = ["LIVE_ALLOWLIST", "LIVE_ASSETS", "LIVE_CSP", "build_live_shell", "live_answer_router", "live_frame_url", "live_shell"]
