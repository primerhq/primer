"""Build the lowlevel MCP :class:`Server` with primer's handlers wired up. Exposes
:func:`build_mcp_server`. Handler bodies are thin: argument validation lives inside the SDK, authorisation in
:mod:`primer.mcp.dispatch`, observability in
:func:`primer.agent.tool_manager.invoke_one`. Per-request identity threads through the ``current_*`` ContextVars set by
the auth gate before the SDK invokes these handlers; they default to ``None`` for tests/dev loops without an
authenticated request.
"""

from __future__ import annotations

import logging
import time
from contextvars import ContextVar
from datetime import UTC, datetime
from secrets import token_hex
from typing import TYPE_CHECKING, Any
from collections.abc import Callable

import jsonschema
from mcp.server.lowlevel import Server
from mcp.shared.exceptions import MCPError
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    METHOD_NOT_FOUND,
    PaginatedRequestParams,
    TextContent,
    Tool as McpTool,
)

from primer.common.bounded_jsonschema import validate_bounded_off_loop
from primer.common.tool_errors import COMMON_TOOL_ERRORS
from primer.mcp.audit import log_invoke
from primer.mcp.exposure import ExposureDeps
from primer.mcp.meta_tools import (
    META_TOOL_DESCRIPTIONS,
    META_TOOL_SCHEMAS,
    call_tool_rejection,
    invoke_meta_tool,
    result_text,
)

if TYPE_CHECKING:
    from primer.model.principal import Principal


logger = logging.getLogger(__name__)


# ---- Per-request context --------------------------------------------------- The auth gate sets these before the SDK's
# session manager dispatches into the handlers; the handlers read them back so the audit + provider-call chain knows who
# the caller is. The defaults are ``None`` so unit tests can call the handlers directly.
current_principal: ContextVar[str | None] = ContextVar(
    "primer_mcp_principal", default=None,
)
current_api_token_id: ContextVar[str | None] = ContextVar(
    "primer_mcp_api_token_id", default=None,
)
# The auth gate also stashes the typed ``Principal`` (carrying ``.role``) here so the dispatch layer can enforce role
# gates without re-resolving identity. ``current_principal`` stays the bare-username string consumed by the
# provider-call + audit chain.
current_actor: ContextVar["Principal | None"] = ContextVar(
    "primer_mcp_actor", default=None,
)
current_mcp_invocation: ContextVar[tuple[str, datetime, str] | None] = ContextVar(
    "primer_mcp_invocation", default=None,
)
# The auth gate also stashes the bearer token's scopes here so the dispatch layer can enforce the ``mcp`` scope at call
# time; captured for the credential that opened the session. ``None`` is the sentinel for a cookie session -- full user
# authority, no scope check; a concrete (possibly empty) list means a bearer token.
current_api_token_scopes: ContextVar["list[str] | None"] = ContextVar(
    "primer_mcp_api_token_scopes", default=None,
)


async def _input_validation_error(
    deps: ExposureDeps, name: str, arguments: dict,
) -> str | None:
    """Check ``arguments`` against the exposed tool's ``inputSchema`` and return a fixed marker string when validation
    fails, or ``None`` when the arguments are valid, the tool declares no schema, or the tool is not found here at all
    -- an unresolvable name is ``_call``'s job to reject as not-exposed. The marker is fixed on purpose: a jsonschema
    message would echo caller-supplied values back to the client.
    """
    schema = META_TOOL_SCHEMAS.get(name)
    if schema is None:
        return None
    try:
        # Bounded and off the loop: the instance is the caller's, so a pathological payload must not stall the event
        # loop. The size bound is the app's request-body cap.
        await validate_bounded_off_loop(
            arguments, schema, max_instance_bytes=deps.max_body_bytes,
        )
    except jsonschema.exceptions.ValidationError:
        return "arguments"
    except jsonschema.exceptions.SchemaError:
        return None
    return None


def build_mcp_server(deps_factory: Callable[[], ExposureDeps]) -> Server:
    """Construct a :class:`Server` instance with primer's handlers attached. The ``deps_factory`` callable is invoked
    per-request so the handler body always sees a fresh :class:`ExposureDeps`.
    """

    async def _list(ctx: Any, params: PaginatedRequestParams | None) -> ListToolsResult:
        """Build the ``tools/list`` payload from the currently-exposed tools."""
        del ctx, params
        deps = deps_factory()
        out = [
            McpTool(
                name=name,
                description=META_TOOL_DESCRIPTIONS[name],
                inputSchema=META_TOOL_SCHEMAS[name],
            )
            for name in ("list_tools", "find_tools", "call_tool")
        ]
        return ListToolsResult(tools=out)

    async def _call(ctx: Any, params: CallToolRequestParams) -> CallToolResult:
        """Dispatch a single ``tools/call`` for one of the three fixed meta-tools.

        Error mapping (M2 wire contract):

        * A name that is not ``list_tools`` / ``find_tools`` / ``call_tool`` -> JSON-RPC ``method-not-found`` with the
          fixed message ``Tool is unavailable.`` -- the requested name is never echoed back.
        * Arguments that fail the meta schema -> ``isError=True`` with the fixed marker ``Input validation error:
          arguments`` before dispatch; a jsonschema message would echo caller-supplied values.
        * ``call_tool`` answers target refusals in-band through the meta envelope; the denial reason is audit-only and
          never reaches the wire.
        * Any other exception from the meta-tool dispatch -> ``isError=True`` carrying the fixed text ``Tool dispatch
          failed.``; the exception detail is logged server-side.
        """
        name = params.name
        arguments = params.arguments or {}
        # call_tool's audit/event identity is the inner requested
        # scoped_id, not the meta name, so audit and events keep the
        # per-target resolution the raw wire used to have.
        _inner_id = arguments.get("scoped_id")
        audit_target = (
            _inner_id
            if name == "call_tool" and isinstance(_inner_id, str)
            else None
        )
        audit_id = audit_target or name
        deps = deps_factory()
        principal = current_principal.get()
        api_token_id = current_api_token_id.get()
        actor = current_actor.get()
        api_token_scopes = current_api_token_scopes.get()
        t0 = time.monotonic()
        error_code: str | None = None
        ok = False
        request_id = getattr(ctx, "request_id", None)
        request = getattr(ctx, "request", None)
        session_id = None
        if request is not None:
            session_id = request.headers.get("mcp-session-id")
        invocation_token = current_mcp_invocation.set(
            (
                f"{session_id}\0{type(request_id).__name__}\0{request_id}",
                datetime.now(UTC),
                token_hex(16),
            )
            if session_id and request_id is not None
            else None
        )
        try:
            try:
                if name not in META_TOOL_SCHEMAS:
                    error_code = "not_exposed"
                    # Fixed on purpose: echoing the requested name would
                    # put unbounded client input back on the wire.
                    raise MCPError(
                        code=METHOD_NOT_FOUND,
                        message="Tool is unavailable.",
                    )
                bad_input = await _input_validation_error(deps, name, arguments)
                if bad_input is not None:
                    error_code = "invalid_arguments"
                    return CallToolResult(
                        isError=True,
                        content=[TextContent(
                            type="text",
                            text=(f"Input validation error: {bad_input}")[:1000],
                        )],
                    )
                payload = await invoke_meta_tool(name, arguments, deps)
            except MCPError:
                # Already protocol-shaped; let the SDK propagate. Keep a
                # more specific code assigned at the raise site (the
                # unknown-name refusal is not_exposed, not mcp_error).
                if error_code is None:
                    error_code = "mcp_error"
                raise
            except Exception:  # noqa: BLE001 -- surface as isError
                error_code = "dispatch_failed"
                # Fixed text on the wire; the exception detail stays
                # server-side where the operator can read it.
                logger.exception("mcp: dispatch raised")
                return CallToolResult(
                    isError=True,
                    content=[TextContent(
                        type="text",
                        text="Tool dispatch failed.",
                    )],
                )
            ok = bool(payload.get("ok", True))
            if not ok:
                error_code = str(payload.get("error", {}).get("code") or "tool_failed")
            return CallToolResult(
                isError=not ok,
                content=[
                    TextContent(type="text", text=result_text(payload)),
                ],
            )
        finally:
            current_mcp_invocation.reset(invocation_token)
            # The denial reason is audit-only: the wire keeps its fixed
            # indistinguishable error text, the operators get the cause.
            reason = call_tool_rejection.get() if audit_target else None
            log_invoke(
                principal=principal,
                api_token_id=api_token_id,
                scoped_id=audit_id,
                ok=ok,
                duration_ms=(time.monotonic() - t0) * 1000.0,
                error_code=error_code,
                reason=reason,
            )
            from primer.events.recorder import actor_of, recorder_for

            await recorder_for(deps.storage_provider).emit(
                "mcp.tool_called",
                actor=actor_of(actor),
                payload={
                    "tool": name,
                    "target": audit_target,
                    "ok": ok,
                    "error_code": error_code,
                    "reason": reason,
                },
            )

    return Server("primer", instructions=COMMON_TOOL_ERRORS, on_list_tools=_list, on_call_tool=_call)


__all__ = [
    "build_mcp_server",
    "current_principal",
    "current_api_token_id",
    "current_actor",
    "current_mcp_invocation",
    "current_api_token_scopes",
]
