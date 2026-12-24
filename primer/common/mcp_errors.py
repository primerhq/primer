"""Maps mcp SDK and httpx / httpx2 exceptions to primer's, for adapters that talk to an MCP server."""

from __future__ import annotations

import httpx
import httpx2
from mcp.shared.exceptions import MCPError

from primer.model.except_ import (
    AuthenticationError,
    BadRequestError,
    PrimerError,
    NetworkError,
    ProviderError,
    RateLimitError,
    ServerError,
)

# mcp 2.x transports use httpx2, whose exceptions share no ancestry with httpx's; primer itself uses httpx: match both.
_CONNECT_ERRORS = (httpx.ConnectError, httpx2.ConnectError)
_STATUS_ERRORS = (httpx.HTTPStatusError, httpx2.HTTPStatusError)
_NETWORK_ERRORS = (
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx2.TimeoutException,
    httpx2.NetworkError,
)


def classify_mcp_exception(exc: Exception) -> PrimerError:
    """401/403 -> Authentication, 429 -> RateLimit, 400 -> BadRequest, 5xx -> Server, other status -> Provider, timeouts
    and network errors -> Network; an MCPError keeps its JSON-RPC code in a ProviderError. A PrimerError passes through,
    and anyio ExceptionGroups are unwrapped to their most informative leaf.
    """
    # Idempotent: re-classifying at an outer layer is a no-op.
    if isinstance(exc, PrimerError):
        return exc
    # Unwrap anyio task groups to the real failure: a PrimerError leaf first, else the first Exception leaf.
    if isinstance(exc, BaseExceptionGroup):
        leaves: list[BaseException] = []
        pending: list[BaseException] = [exc]
        while pending:
            cur = pending.pop()
            if isinstance(cur, BaseExceptionGroup):
                pending.extend(cur.exceptions)
            else:
                leaves.append(cur)
        for leaf in leaves:
            if isinstance(leaf, PrimerError):
                return leaf
        for leaf in leaves:
            if isinstance(leaf, Exception):
                return classify_mcp_exception(leaf)
        return ProviderError(str(exc), cause=exc)
    if isinstance(exc, _CONNECT_ERRORS):
        return NetworkError(
            f"could not connect to the MCP server: {exc}",
            code="network_error",
            cause=exc,
        )
    if isinstance(exc, _STATUS_ERRORS):
        status = exc.response.status_code
        if status in (401, 403):
            return AuthenticationError(
                f"MCP server rejected credentials ({status})",
                code="auth_error",
                status_code=status,
                cause=exc,
            )
        if status == 429:
            return RateLimitError(
                "MCP server rate limit exceeded",
                code="rate_limit",
                status_code=status,
                cause=exc,
            )
        if status == 400:
            return BadRequestError(
                "MCP server rejected the request",
                status_code=status,
                cause=exc,
            )
        if status >= 500:
            return ServerError(
                f"MCP server error ({status})",
                code="server_error",
                status_code=status,
                cause=exc,
            )
        return ProviderError(
            f"MCP server returned status {status}",
            status_code=status,
            cause=exc,
        )
    if isinstance(exc, _NETWORK_ERRORS):
        return NetworkError(
            f"MCP network failure: {type(exc).__name__}",
            code="network_error",
            cause=exc,
        )
    if isinstance(exc, MCPError):
        data = exc.error
        return ProviderError(
            data.message,
            code=str(data.code) if data.code is not None else None,
            cause=exc,
        )
    return ProviderError(str(exc), cause=exc)
