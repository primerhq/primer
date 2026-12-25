"""Where the OAuth calls of an MCP toolset's sign-in may connect: the MCP server names most of these
endpoints, so they are guarded.

Direct: the MCP server's own host and port, and a configured token endpoint's. Anything else (another port of that host
too) passes the private-destination policy at connect time and is dialled at the address that passed;
``PRIMER_WORKSPACE_ALLOW_PRIVATE_URL_SOURCES`` lets private and loopback through, never link-local or cloud metadata.
Each route keeps its own pool, so a direct connection is never reused for another toolset.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

import httpcore
import httpx

from primer.common import ssrf
from primer.common.netguard import guarded_transport, transport_over

__all__ = ["OAuthEgressTransport", "calls_for", "direct_endpoints", "oauth_http_client"]

Endpoint = tuple[str, int]

_DEFAULT_PORTS = {"http": 80, "https": 443}
_DIRECT: ContextVar[frozenset[Endpoint]] = ContextVar("primer_mcp_oauth_direct_endpoints", default=frozenset())


def _endpoint_of(url: httpx.URL) -> Endpoint | None:
    """``(host, port)`` of ``url``, the port the scheme defaults to when it names none; ``None`` without a host or a known port."""
    port = url.port if url.port is not None else _DEFAULT_PORTS.get(url.scheme)
    return (url.host, port) if url.host and port is not None else None


def _endpoint(url: str | None) -> Endpoint | None:
    if not url:
        return None
    try:
        return _endpoint_of(httpx.URL(url))
    except (httpx.InvalidURL, TypeError, ValueError):
        return None


@contextmanager
def calls_for(server_url: str, *configured_urls: str | None) -> Iterator[None]:
    """Requests inside this block to the host and port of ``server_url`` or a configured URL go out directly; every
    other endpoint is vetted.

    Per task (a context variable): other toolsets' calls keep their own set, and a task started inside inherits it.
    """
    endpoints = frozenset(endpoint for endpoint in (_endpoint(url) for url in (server_url, *configured_urls)) if endpoint)
    token = _DIRECT.set(endpoints)
    try:
        yield
    finally:
        _DIRECT.reset(token)


def direct_endpoints() -> frozenset[Endpoint]:
    """The ``(host, port)`` pairs the current call may reach without the guard."""
    return _DIRECT.get()


async def _vet(host: str, port: int) -> list[str]:
    """:func:`primer.common.ssrf.public_addresses`, with a name that does not resolve reported as httpx reports a failed connect."""
    try:
        return await ssrf.public_addresses(host, port)
    except OSError as exc:
        raise httpcore.ConnectError(f"cannot resolve {host}: {exc}") from exc


class OAuthEgressTransport(httpx.AsyncBaseTransport):
    """Sends a request to one of :func:`direct_endpoints` directly and every other request through the private-destination guard."""

    def __init__(self, network_backend: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._direct = httpx.AsyncHTTPTransport() if network_backend is None else transport_over(network_backend)
        self._vetted = guarded_transport(network_backend=network_backend, vet=_vet)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        transport = self._direct if _endpoint_of(request.url) in direct_endpoints() else self._vetted
        return await transport.handle_async_request(request)

    async def aclose(self) -> None:
        await self._direct.aclose()
        await self._vetted.aclose()


def oauth_http_client(*, timeout: float, network_backend: httpcore.AsyncNetworkBackend | None = None) -> httpx.AsyncClient:
    """The OAuth client of :class:`~primer.toolset.oauth.service.ToolsetOAuthService`: redirects are never followed,
    every request is routed by :class:`OAuthEgressTransport` and ``HTTP(S)_PROXY`` does not apply.
    ``network_backend`` is for tests.
    """
    return httpx.AsyncClient(timeout=timeout, follow_redirects=False, transport=OAuthEgressTransport(network_backend))
