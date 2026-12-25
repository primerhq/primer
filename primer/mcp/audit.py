"""Audit logging for MCP-driven tool invocations. One log line per ``tools/call`` request, regardless of outcome. The
extra log line is the operator-visible audit trail -- who called what, was it allowed, how long did it take -- and lives
on its own logger so operators can route it independently.
"""

from __future__ import annotations

import logging


logger = logging.getLogger("primer.mcp.audit")


def log_invoke(
    *,
    principal: str | None,
    api_token_id: str | None,
    scoped_id: str,
    ok: bool,
    duration_ms: float,
    error_code: str | None = None,
    reason: str | None = None,
) -> None:
    """Emit one audit record for an MCP ``tools/call`` request.

    ``principal`` is the caller identity surfaced by the auth gate (cookie subject or bearer-token owner); ``None`` for
    unauthenticated paths (tests only; the auth gate refuses anonymous requests in production). ``api_token_id`` is the
    identifier of the ``ApiToken`` row that authorised the call, ``None`` for a cookie session. ``scoped_id`` is the
    wire-level ``toolset_id__tool_id`` the client asked for, recorded as-given so operators can audit attempts at
    unknown or denied tool ids.

    ``ok`` is ``True`` iff the provider returned a non-error ``ToolCallResult``; failures from the dispatcher
    (``NotExposed`` etc.) emit ``ok=False`` with ``error_code`` set. ``duration_ms`` is the wall-clock time the handler
    spent, measured by the caller. ``error_code`` is a stable code (``"not_exposed"`` / ``"dispatch_failed"``) when
    ``ok`` is ``False``. ``reason`` is an audit-only stable denial detail; never surfaced on the wire.
    """
    logger.info(
        "mcp.invoke",
        extra={
            "principal": principal,
            "api_token_id": api_token_id,
            "scoped_id": scoped_id,
            "ok": ok,
            "duration_ms": round(duration_ms, 2),
            "error_code": error_code,
            "reason": reason,
        },
    )


__all__ = ["log_invoke"]
