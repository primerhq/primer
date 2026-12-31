"""The canvas frame shell and its headers (docs/dev/subsystems/canvas.md).

The console never puts canvas content into its own DOM: it mounts ``<iframe src="/canvas/frame?v=<version>"
sandbox="allow-scripts allow-forms">``, a static page with the CSS, the trusted renderer and the Html bootstrap inlined,
so it loads nothing. The version is the start of the sha256 of the page and its policy: the current one is
cached for a year, any other never.

**The CSP header is the canvas's only script control**; the check of ``primer.canvas.html_check`` is an early warning.
The header gives an opaque origin, allows scripts only inline and from :data:`~primer.canvas.html_check.SCRIPT_HOSTS`,
and connects nowhere. An ``about:srcdoc`` document inherits its parent's policy, so the header binds every Html frame
too, and the media policy such a frame adds can only be stricter.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from primer.canvas.html_check import SCRIPT_HOSTS

#: Every file of the frame, under ``ui/canvas/``: the template and what it inlines. A file added there is added here, so
#: the scan of ``tests/canvas/test_frame.py`` reads it.
FRAME_ASSETS: tuple[str, ...] = ("frame.html", "frame.css", "renderer.js", "html-bootstrap.js")

#: ``placeholder in frame.html -> the file inlined there``. A placeholder the template must carry.
_REQUIRED = (("/*__CANVAS_CSS__*/", "frame.css"), ("/*__CANVAS_RENDERER__*/", "renderer.js"))
#: ``placeholder -> the file inlined there as a JavaScript string`` (the statement ``window.CV_BOOTSTRAP = "...";``), never as code.
_AS_STRING = (("/*__CANVAS_HTML_BOOTSTRAP__*/", "html-bootstrap.js", "CV_BOOTSTRAP"),)

_SCRIPT_SOURCES = " ".join(f"https://{host}" for host in SCRIPT_HOSTS)

#: A Host header that names a host: a DNS name, an IPv4 address, or a bracketed IPv6 address, with an optional port.
#: Anything else (a space, a ``;``) would write into the policy, so it adds no origin.
HOST_RE = re.compile(r"(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|\[[0-9A-Fa-f:.]{2,45}\])(?::[0-9]{1,5})?")

CACHE_IMMUTABLE = "public, max-age=31536000, immutable"
CACHE_NONE = "no-store"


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


def build_frame_shell(ui_dir: Path) -> FrameShell:
    """The frame shell of ``ui_dir`` (the console's ``ui/``), built once per set of files and cached per path.

    Raises ``ValueError`` when ``ui/canvas/frame.html`` lacks a placeholder, and ``OSError`` when a file is missing.
    """
    canvas_dir = Path(ui_dir) / "canvas"
    return cached_shell(canvas_dir, FRAME_ASSETS, lambda: _page(canvas_dir), frame_csp(own_origin=None))


def _page(canvas_dir: Path) -> str:
    template = (canvas_dir / "frame.html").read_text(encoding="utf-8")
    inlined: dict[str, str] = {}
    for placeholder, name in _REQUIRED:
        if placeholder not in template:
            raise ValueError(f"ui/canvas/frame.html has no {placeholder} placeholder for {name}")
        inlined[placeholder] = (canvas_dir / name).read_text(encoding="utf-8")
    for placeholder, name, variable in _AS_STRING:
        if placeholder not in template:
            raise ValueError(f"ui/canvas/frame.html has no {placeholder} placeholder for {name}")
        inlined[placeholder] = f"window.{variable} = {js_string((canvas_dir / name).read_text(encoding='utf-8'))};"
    # One pass over the template only: what a file inlines is never read for another placeholder.
    return re.sub("|".join(re.escape(p) for p in inlined), lambda m: inlined[m.group(0)], template)


def frame_url(ui_dir: Path) -> str:
    """The URL the console mounts the frame at: the shell's current version, so a deploy is never served from a stale cache."""
    return f"/canvas/frame?v={build_frame_shell(ui_dir).version}"


def frame_csp(*, own_origin: str | None) -> str:
    """The frame's policy, exactly the design's; ``own_origin`` (a plain-http request's own origin, Decision 11) joins ``img-src`` and
    ``media-src`` so a workspace file's capability URL loads on an http install."""
    extra = f" {own_origin}" if own_origin else ""
    return (
        "sandbox allow-scripts allow-forms; default-src 'none'; "
        f"script-src 'unsafe-inline' {_SCRIPT_SOURCES}; style-src 'unsafe-inline'; "
        f"img-src https: data: blob:{extra}; media-src https: data: blob:{extra}; font-src data: https:; connect-src 'none'; "
        "form-action 'none'; base-uri 'none'; object-src 'none'; frame-ancestors 'self'"
    )


def frame_headers(*, version_ok: bool, own_origin: str | None) -> dict[str, str]:
    """The canvas frame response's headers."""
    return sealed_headers(frame_csp(own_origin=own_origin), version_ok=version_ok)


def sealed_headers(csp: str, *, version_ok: bool) -> dict[str, str]:
    """A sealed frame's response headers: its policy, framed only by the console's origin, no referrer, no sniffing,
    cached for a year only when the request named the current version.
    """
    return {
        "Content-Security-Policy": csp,
        "X-Frame-Options": "SAMEORIGIN",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": CACHE_IMMUTABLE if version_ok else CACHE_NONE,
    }


def own_origin_of(scheme: str, host: str | None) -> str | None:
    """The request's own origin for :func:`frame_csp`: ``http://<host>`` on plain http when ``host`` is a host name, else ``None``."""
    if scheme != "http" or not host or HOST_RE.fullmatch(host) is None:
        return None
    return f"http://{host}"


__all__ = [
    "CACHE_IMMUTABLE",
    "CACHE_NONE",
    "FRAME_ASSETS",
    "FrameShell",
    "HOST_RE",
    "build_frame_shell",
    "cached_shell",
    "frame_csp",
    "frame_headers",
    "frame_url",
    "js_string",
    "own_origin_of",
    "sealed_headers",
]
