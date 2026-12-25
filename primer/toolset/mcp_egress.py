"""The MCP HTTP connections of a toolset no admin authored go through the egress guard.

:func:`guarded_mcp_http_client` vets every connection (:class:`~primer.common.netguard.GuardedNetworkBackend`): the host
is resolved, any internal answer is refused (so a name re-bound after the save is too), and it connects to the address
that passed. ``PRIMER_EGRESS_ALLOW`` opts internal servers in. ``mcp`` runs on ``httpx2``, so its ``httpcore2`` backend
opens the connection; the pool swap mirrors ``netguard.transport_over``.
"""

from __future__ import annotations

from typing import Any

import httpcore2
import httpx2
from mcp.shared._httpx_utils import MCP_DEFAULT_SSE_READ_TIMEOUT, MCP_DEFAULT_TIMEOUT

from primer.common.netguard import GuardedNetworkBackend


def _guarded_transport(network_backend: Any = None) -> httpx2.AsyncHTTPTransport:
    transport = httpx2.AsyncHTTPTransport()
    # httpx2 exposes no network_backend knob; swap in a pool built with one. Fail loudly if an upgrade changes what the transport holds, rather
    # than silently keeping an unguarded pool.
    if not isinstance(transport._pool, httpcore2.AsyncConnectionPool):  # noqa: SLF001
        raise RuntimeError(
            f"mcp egress guard: httpx2.AsyncHTTPTransport._pool is {type(transport._pool).__name__}, not httpcore2.AsyncConnectionPool"  # noqa: SLF001
        )
    transport._pool = httpcore2.AsyncConnectionPool(  # noqa: SLF001
        ssl_context=httpx2.create_ssl_context(),
        max_connections=100,
        max_keepalive_connections=20,
        keepalive_expiry=5.0,
        network_backend=GuardedNetworkBackend(network_backend or httpcore2.AnyIOBackend()),  # type: ignore[arg-type]  # duck-typed: httpcore2's backend
    )
    return transport


def guarded_mcp_http_client(
    headers: dict[str, str] | None = None,
    timeout: httpx2.Timeout | None = None,
    auth: httpx2.Auth | None = None,
    *,
    network_backend: Any = None,
) -> httpx2.AsyncClient:
    """An ``httpx2`` client with the MCP transports' default timeouts whose connections are all vetted (``network_backend`` is for tests)."""
    if timeout is None:
        timeout = httpx2.Timeout(MCP_DEFAULT_TIMEOUT, read=MCP_DEFAULT_SSE_READ_TIMEOUT)
    kwargs: dict[str, Any] = {"timeout": timeout, "transport": _guarded_transport(network_backend)}
    if headers is not None:
        kwargs["headers"] = headers
    if auth is not None:
        kwargs["auth"] = auth
    return httpx2.AsyncClient(**kwargs)


async def author_is_trusted(storage_provider: Any, toolset_id: str, known: Any) -> bool:
    """Whether an admin authored the toolset (its server may then be internal): any owner is an enabled admin, or it
    has none (platform-seeded). ``known`` (anything with ``access``) answers when the toolset has no row.

    The row is read again, so a change of owners or of an owner's role applies on the next dispatch.
    """
    from primer.model.provider import Toolset
    from primer.model.user import User

    row = await storage_provider.get_storage(Toolset).get(toolset_id) or known
    access = getattr(row, "access", None)
    owners = list(getattr(access, "owners", None) or [])
    if not owners:
        return True
    users = storage_provider.get_storage(User)
    for owner_id in owners:
        user = await users.get(owner_id)
        if user is not None and user.role == "admin" and not user.disabled:
            return True
    return False


__all__ = ["author_is_trusted", "guarded_mcp_http_client"]
