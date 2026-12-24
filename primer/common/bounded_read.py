"""Read a streamed HTTP body only up to a byte cap.

The cap counts DECODED bytes and bounds every decode step: httpx inflates a raw chunk whole, so this inflates with
zlib's ``max_length`` (gzip, deflate, identity; other encodings are refused, and tools send :data:`ACCEPT_ENCODING`).
Raw bytes are capped too; data after, or a body ending before, the end of its stream raises. Time is the caller's.
"""

from __future__ import annotations

import zlib
from contextlib import aclosing

import httpx

__all__ = ["ACCEPT_ENCODING", "UnsupportedContentEncoding", "read_capped"]

# The codings :func:`read_capped` can decode with a bound on each step; what the tools ask for unless the caller chose its own.
ACCEPT_ENCODING = "gzip, deflate"

_AFTER_END = "data after the end of the compressed body"
_BEFORE_END = "the compressed body ends before its end-of-stream marker"
_OVER_CEILING = "the compressed body is larger than the cap allows"


def _raw_ceiling(cap: int) -> int:
    """Most RAW bytes read for a decoded ``cap``: the cap, an eighth more, and 64 KiB (framing and incompressible data cost far less than that)."""
    return cap + (cap >> 3) + (64 << 10)


class UnsupportedContentEncoding(Exception):
    """The response is encoded with something this module cannot decode within a bound."""

    def __init__(self, encoding: str) -> None:
        super().__init__(f"unsupported content-encoding {encoding!r}; the tools read gzip, deflate or none")
        self.encoding = encoding


class _Identity:
    def step(self, data: bytes, limit: int) -> tuple[bytes, bytes]:
        return data[:limit], data[limit:]

    def finish(self) -> None:
        return None


class _Inflate:
    """A ``zlib`` decoder whose every step yields at most ``limit`` bytes; ``raw_fallback`` retries a deflate body that is not zlib-wrapped."""

    def __init__(self, wbits: int, *, raw_fallback: bool = False) -> None:
        self._decoder = zlib.decompressobj(wbits)
        self._raw_fallback = raw_fallback
        self._started = False
        self._fed = False

    def step(self, data: bytes, limit: int) -> tuple[bytes, bytes]:
        if self._decoder.eof:
            # A finished decoder files everything it is given in ``unused_data`` (copied again on every call) and returns nothing.
            raise httpx.DecodingError(_AFTER_END)
        self._fed = True
        try:
            out = self._decoder.decompress(data, limit)
        except zlib.error as exc:
            if self._raw_fallback and not self._started:
                self._raw_fallback = False
                self._decoder = zlib.decompressobj(-zlib.MAX_WBITS)
                return self.step(data, limit)
            raise httpx.DecodingError(f"could not decode the response body: {exc}") from exc
        if self._decoder.eof and self._decoder.unused_data:
            raise httpx.DecodingError(_AFTER_END)
        self._started = True
        return out, self._decoder.unconsumed_tail

    def finish(self) -> None:
        """The body ended: it must have ended at the end of the stream (``flush()`` is not called: it has no ``max_length``)."""
        if self._fed and not self._decoder.eof:
            raise httpx.DecodingError(_BEFORE_END)


def _decoder_for(content_encoding: str) -> _Identity | _Inflate:
    coding = content_encoding.strip().lower()
    if coding in ("", "identity"):
        return _Identity()
    if coding in ("gzip", "x-gzip"):
        return _Inflate(16 + zlib.MAX_WBITS)
    if coding == "deflate":
        return _Inflate(zlib.MAX_WBITS, raw_fallback=True)
    raise UnsupportedContentEncoding(content_encoding)


async def read_capped(response: httpx.Response, cap: int) -> tuple[bytearray, bool]:
    """At most ``cap`` decoded bytes of the open response, and whether more followed.

    Raises :class:`UnsupportedContentEncoding` or ``httpx.DecodingError``. An already consumed stream is a test double.
    """
    if response.is_stream_consumed:
        # Already read AND decoded, whole and unbounded, by whoever built the response (a test double built with ``content=``, a transport that
        # buffers): there is no stream left to bound, and the bytes are in memory. Apply the cap to them.
        body = response.content
        return bytearray(body[:cap]), len(body) > cap
    decoder: _Identity | _Inflate | None = None
    ceiling = _raw_ceiling(cap)
    raw_total = 0
    data = bytearray()
    # ``aclosing``: leaving the loop at the cap closes the chunk iterator now, not when the garbage collector gets to it.
    async with aclosing(response.aiter_raw()) as chunks:
        async for raw in chunks:
            if not raw:
                continue
            if decoder is None:
                # Built at the first byte of a body, not before: a HEAD reply, a 204 or a 304 names the entity's coding and sends no body.
                decoder = _decoder_for(response.headers.get("content-encoding", ""))
            raw_total += len(raw)
            if raw_total > ceiling:
                raise httpx.DecodingError(_OVER_CEILING)
            room = cap - len(data)
            out, _unconsumed = decoder.step(raw, room + 1)
            if len(out) > room:
                data += out[:room]
                return data, True
            data += out
    if decoder is not None:
        decoder.finish()
    return data, False
