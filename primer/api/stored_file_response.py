"""A stored file as an HTTP answer: ranges, caching, and what a browser may do with it."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from primer.model.stored_file import StoredFile

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from contextlib import AbstractAsyncContextManager

    from primer.object_store.stored_files import StoredFiles

#: Up to 18 digits, more than any file has bytes: Python refuses to read a number of thousands of digits.
_RANGE = re.compile(r"bytes=([0-9]{0,18})-([0-9]{0,18})")
_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._ -]")

#: What a browser may show itself. HTML, SVG and XML can run scripts as this site, so they are only downloaded, and so is any
#: type with a ``+``, which browsers may read as XML.
_SHOWN = re.compile(r"image/(png|jpeg|gif|webp|avif)|application/pdf|text/plain|(audio|video)/[a-z0-9.-]+")
#: Of those, what cannot be shown in a sandbox: a PDF viewer is a plugin, and a player fetches the file again, which from a
#: sandbox is another site's request without the session.
_NO_SANDBOX = re.compile(r"application/pdf|(audio|video)/.+")
_PDF = "application/pdf"
_POLICY = "default-src 'none'; img-src 'self'; media-src 'self'; object-src 'self'; style-src 'unsafe-inline'"


class RangeNotSatisfiable(Exception):
    """The range asked for names no part of the file."""


def wanted_range(header: str | None, size: int) -> tuple[int, int] | None:
    """The one byte range asked for as ``(start, end)``, ``end`` exclusive. ``None`` means the whole file: no header, or one that
    is malformed, in another unit, or asks for several ranges.
    """
    match = _RANGE.fullmatch((header or "").strip())
    if match is None or match.groups() == ("", ""):
        return None
    first, last = match.groups()
    if not first:
        start, end = max(size - int(last), 0), size
    else:
        start, end = int(first), min(int(last) + 1, size) if last else size
        if last and int(last) < start:
            return None
    if start >= size:
        raise RangeNotSatisfiable
    return start, end


class BytesResponse(StreamingResponse):
    """Bytes from the object store. The store is opened only when the answer is sent, so a client that has left leaves nothing open."""

    def __init__(
        self, opened: AbstractAsyncContextManager[AsyncIterator[bytes]], *, status_code: int, headers: dict[str, str],
    ) -> None:
        super().__init__(content=(), status_code=status_code, headers=headers)
        self._opened = opened

    async def __call__(self, scope, receive, send) -> None:
        if scope["method"] == "HEAD":  # the headers say it all: nothing is read from the store
            await super().__call__(scope, receive, send)
            return
        async with self._opened as chunks:
            self.body_iterator = chunks
            await super().__call__(scope, receive, send)


def answer_bytes(
    request: Request, read: Callable[[int, int], AbstractAsyncContextManager[AsyncIterator[bytes]]], *, size: int, etag: str,
    headers: dict[str, str], content: dict[str, str],
) -> Response:
    """All of it, the part asked for, or that the caller's copy is still good. ``headers`` go with every one of these answers, ``content``
    only with bytes."""
    headers = {**headers, "ETag": etag, "Accept-Ranges": "bytes"}
    if _fresh(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    # If-Range: a part only of the copy the caller already has some of.
    asked = request.headers.get("range") if request.headers.get("if-range") in (None, etag) else None
    try:
        part = wanted_range(asked, size)
    except RangeNotSatisfiable:
        return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{size}"})
    start, end = part or (0, size)
    return BytesResponse(read(start, end), status_code=206 if part else 200, headers={
        **headers,
        **({"Content-Range": f"bytes {start}-{end - 1}/{size}"} if part else {}),
        **content,
        "Content-Length": str(end - start),
    })


def answer_file(request: Request, files: StoredFiles, row: StoredFile, *, inline: bool) -> Response:
    """The answer for a stored file: all of it, the part asked for, or that the caller's copy is still good."""
    known = _SHOWN.fullmatch(row.mime_type) is not None
    # A form in a PDF can post as whoever has it open. The sign-in layer refuses that by a header browsers send over HTTPS and on this machine
    # only, so without the header a PDF is downloaded.
    shown = inline and known and (row.mime_type != _PDF or "sec-fetch-dest" in request.headers)
    etag = f'"{row.sha256}-{row.mime_type}"'
    return answer_bytes(
        request, lambda start, end: files.read(row, start=start, end=end), size=row.size, etag=etag,
        headers={
            "Cache-Control": "private, no-cache",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": _POLICY if shown and _NO_SANDBOX.fullmatch(row.mime_type) else f"{_POLICY}; sandbox",
        },
        content={
            # Any other type as plain bytes: a page's script tag ignores that the answer is a download, and would run a stored script.
            "Content-Type": ("text/plain; charset=utf-8" if row.mime_type == "text/plain" else row.mime_type) if known else "application/octet-stream",
            "Content-Disposition": _disposition("inline" if shown else "attachment", row.path.rsplit("/", 1)[-1]),
        },
    )


def _fresh(if_none_match: str | None, etag: str) -> bool:
    """Whether the client's copy is the one asked for."""
    if if_none_match is None:
        return False
    if if_none_match.strip() == "*":
        return True
    return any(value.strip().removeprefix("W/") == etag for value in if_none_match.split(","))


def _disposition(kind: str, name: str) -> str:
    """A ``Content-Disposition`` with the name in plain ASCII, and the real one for clients that read ``filename*``."""
    ascii_name = _UNSAFE_NAME.sub("_", name).strip(". ") or "download"
    return f'{kind}; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(name, safe="")}'


__all__ = ["BytesResponse", "RangeNotSatisfiable", "answer_bytes", "answer_file", "wanted_range"]
