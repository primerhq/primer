"""The sealed frame of a live block in an answer (a ``jsx live`` fence): one page of ``web/dist/live`` that loads nothing.

**The response headers are the lock**, since the frame runs code nobody checked. The CSP gives it an opaque origin and no
load by address; the console page's ``frame-src 'self'`` keeps it from navigating elsewhere. ``Connection-Allowlist``
covers what no policy rule does, and a browser that does not know that header still leaves a low-level way out.
"""

from __future__ import annotations

import base64
import logging
import re
from pathlib import Path

from primer.canvas.frame import FrameShell, cached_shell, js_string

logger = logging.getLogger(__name__)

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


__all__ = ["LIVE_ALLOWLIST", "LIVE_ASSETS", "LIVE_CSP", "build_live_shell", "live_frame_url", "live_shell"]
