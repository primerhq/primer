"""Resolve every ``FileSource`` variant into ``ResolvedFile`` entries in the platform process; the backends only write.

``inline`` is used as is; ``url`` is fetched (a private, loopback, link-local or metadata destination is refused on
every hop, :mod:`primer.common.ssrf`); ``document`` and ``secret`` go to the resolvers, which get the whole
:class:`FileMount`.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING
from collections.abc import Awaitable, Callable

import aiohttp
from yarl import URL

from primer.common.log import REDACTED
from primer.common.ssrf import BlockedDestinationError, PublicOnlyResolver, refuse_private_literal
from primer.common.url_userinfo import mask_userinfo
from primer.model.except_ import ValidationError as SemanticValidationError

if TYPE_CHECKING:
    from primer.model.workspace import FileMount

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ResolvedFile:
    """A fully-resolved file ready to push into a workspace."""

    path: str
    """Workspace-relative destination path (verbatim from ``FileMount.path``)."""

    content: bytes
    """File body."""

    mode: str | None
    """Octal mode string (e.g. ``"0755"``) or ``None`` for the backend default."""


def _http_session() -> aiohttp.ClientSession:
    """A test hook. The connector refuses a blocked address at connect time, and ``trust_env`` stays off (no env
    proxy).
    """
    return aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PublicOnlyResolver()))


def _shown(url: str) -> str:
    """``url`` with its password masked, for an error text (read by others) and the log."""
    return mask_userinfo(url, REDACTED)


class UrlSourceRefusedError(SemanticValidationError, RuntimeError):
    """A url source the guard refuses: a 422 (the caller's input), still a ``RuntimeError``."""


_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
# Bounds the whole fetch (every hop and the body), so a slow source cannot hold materialisation open.
_FETCH_TIMEOUT_S = 60.0


async def _fetch_url(url: str) -> bytes:
    """GET ``url`` within :data:`_FETCH_TIMEOUT_S` seconds in total; a timeout fails materialisation."""
    try:
        async with asyncio.timeout(_FETCH_TIMEOUT_S):
            return await _fetch_url_unbounded(url)
    except TimeoutError as exc:
        raise RuntimeError(f"FileSource url={_shown(url)!r} timed out after {_FETCH_TIMEOUT_S:g}s") from exc


async def _fetch_url_unbounded(url: str) -> bytes:
    """GET ``url``, following redirects by hand so every hop's IP literal is checked (aiohttp skips the resolver for one)."""
    try:
        refuse_private_literal(url)
        async with _http_session() as session:
            for _ in range(_MAX_REDIRECTS + 1):
                async with session.get(url, allow_redirects=False) as resp:
                    if resp.status in _REDIRECT_STATUSES:
                        location = resp.headers.get("Location")
                        if not location:
                            raise RuntimeError(f"FileSource url={_shown(url)!r} returned {resp.status} without a Location")
                        url = str(URL(url).join(URL(location)))
                        refuse_private_literal(url)
                        continue
                    if resp.status >= 300:
                        raise RuntimeError(f"FileSource url={_shown(url)!r} returned {resp.status}")
                    return await resp.read()
    except BlockedDestinationError as exc:
        raise UrlSourceRefusedError(f"FileSource url={_shown(url)!r} refused: {exc}") from exc
    raise RuntimeError(f"FileSource url={_shown(url)!r}: more than {_MAX_REDIRECTS} redirects")


_DocumentResolver = Callable[["FileMount"], Awaitable[bytes]]
_SecretResolver = Callable[["FileMount"], Awaitable[bytes]]


@dataclass(frozen=True)
class FileResolvers:
    """The optional resolvers a ``create`` passes on; ``None`` means that source kind raises."""

    document_resolver: _DocumentResolver | None = None
    secret_resolver: _SecretResolver | None = None


async def resolve_file_sources(
    mounts: list["FileMount"],
    *,
    document_resolver: _DocumentResolver | None = None,
    secret_resolver: _SecretResolver | None = None,
) -> list[ResolvedFile]:
    """One ``ResolvedFile`` per mount, in order; an unknown ``kind`` is logged and dropped."""
    out: list[ResolvedFile] = []
    for fm in mounts:
        src = fm.source
        kind = getattr(src, "kind", None)

        if kind == "inline":
            content = src.content.encode("utf-8")
        elif kind == "url":
            url = str(src.url)
            content = await _fetch_url(url)
            if src.sha256 is not None:
                expected = src.sha256.lower()
                actual = hashlib.sha256(content).hexdigest()
                if actual != expected:
                    raise RuntimeError(
                        f"FileSource url={_shown(url)!r} sha256 mismatch: "
                        f"expected {expected}, got {actual}"
                    )
        elif kind == "document":
            if document_resolver is None:
                raise RuntimeError(
                    f"FileSource path={fm.path!r} kind=document requires document_resolver"
                )
            content = await document_resolver(fm)
        elif kind == "secret":
            if secret_resolver is None:
                raise RuntimeError(
                    f"FileSource path={fm.path!r} kind=secret requires secret_resolver"
                )
            content = await secret_resolver(fm)
        else:
            logger.warning(
                "Unknown FileSource kind %r for path %s; skipping",
                kind,
                fm.path,
            )
            continue

        out.append(ResolvedFile(path=fm.path, content=content, mode=fm.mode))
    return out
