"""High-level service: ``list_exposed_tools`` + ``invoke_exposed``.

Both re-run the allowlist + :func:`is_exposable` check on every list / call so a configuration change between two
requests reflects immediately; there is no per-process cache. The ``tools/list`` cursor and the ``tools/call`` arrive as
independent requests, so an operator may flip ``enabled`` or shrink ``allowed_tools`` between them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from primer.agent.tool_manager import invoke_one

# The RBAC role-floor predicate now lives in :mod:`primer.authz` so the
# agent tool-execution path can share the very same rules. Re-imported
# here (``_ROLE_RANK`` for backwards-compatible attribute access,
# ``_role_allows`` used by :func:`invoke_exposed` below) so anything that
# references ``primer.mcp.dispatch._role_allows`` keeps working unchanged.
from primer.authz import _ROLE_RANK, _role_allows  # noqa: F401
from primer.common.toolset_ids import canonical_toolset_id
from primer.mcp.exposure import (
    ExposureDeps,
    _iter_catalogue,
    build_routing_map,
    get_exposure,
)
from primer.mcp.safety import is_exposable, tool_scoped_id
from primer.model.api_token import SCOPE_MCP
from primer.model.chat import Tool, ToolCallResult

if TYPE_CHECKING:
    from primer.agent.approval import ApprovalVerdict
    from primer.model.principal import Principal


class NotExposed(Exception):
    """The requested scoped id is not exposed. ``reason`` says why, for the log: it never reaches the caller."""

    def __init__(self, scoped_id: str, *, reason: str | None = None) -> None:
        super().__init__(f"tool {scoped_id!r} not exposed: {reason}")
        self.scoped_id = scoped_id
        self.reason = reason


async def list_exposed_tools(
    deps: ExposureDeps,
) -> list[tuple[Tool, object]]:
    """Return ``(Tool, provider)`` for every currently-exposed tool.

    * Endpoint disabled -> empty list.
    * Allowlist member that fails :func:`is_exposable` -> silently dropped (the floor wins over the operator's
      allowlist).
    * Catalogue tools NOT in the allowlist -> silently dropped.
    """
    exposure = await get_exposure(deps)
    if not exposure.enabled:
        return []
    allowed = set(exposure.allowed_tools)
    out: list[tuple[Tool, object]] = []
    # Built-ins only: a user toolset's tools are never exposable, and walking one can hang (W10).
    async for tool, provider in _iter_catalogue(deps, reserved_only=True):
        scoped = tool_scoped_id(tool)
        if scoped not in allowed:
            continue
        ok, _reason = is_exposable(tool, provider=provider)
        if not ok:
            continue
        out.append((tool, provider))
    return out


async def _approval_gate_verdict(
    *,
    toolset_id: str,
    bare_name: str,
    arguments: dict,
    deps: "ExposureDeps",
    actor: "Principal | None" = None,
) -> "ApprovalVerdict | None":
    """The approval gate's verdict for one tool: ``None`` when no resolver is wired or no enabled policy applies.
    Discovery does NOT call this -- a verdict may cost a model call.
    """
    from datetime import datetime, timezone

    from primer.access.person import direct_actor, gate_identity
    from primer.agent.approval import (
        ApprovalContext,
        evaluate_approval_gate,
    )

    resolver = getattr(deps, "approval_resolver", None)
    if resolver is None:
        return None
    # The fallback first-``__`` split in the dispatch path can hand the
    # gate the retired alias spelling of a live toolset (``_misc`` for
    # ``misc``); the registry resolves that alias and the call IS
    # dispatched, so the gate must see the canonical id the policies
    # are written against, or a Rego or LLM gate reading
    # ``input.toolset_id`` would never match it.
    toolset_id = canonical_toolset_id(toolset_id)
    policy = await resolver.find(toolset_id=toolset_id, tool_name=bare_name)
    if policy is None or not policy.enabled:
        return None
    ctx = ApprovalContext(
        tool_name=bare_name,
        toolset_id=toolset_id,
        arguments=arguments or {},
        agent_id=None,
        session_id=None,
        chat_id=None,
        requested_at=datetime.now(timezone.utc),
        # The caller acting directly: the person (a token's owner) and actor ``user`` (``system`` with auth disabled).
        identity=await gate_identity(actor, direct_actor(actor), getattr(deps.provider_registry, "storage_provider", None)),
    )
    return await evaluate_approval_gate(
        policy=policy,
        context=ctx,
        provider_registry=deps.provider_registry,
    )


async def _enforce_approval_gate(
    *,
    scoped_id: str,
    toolset_id: str,
    bare_name: str,
    arguments: dict,
    principal: str | None,
    deps: ExposureDeps,
    actor: "Principal | None" = None,
) -> None:
    """Refuse the call if the tool's effective approval policy is required. Raises :class:`NotExposed` with
    ``reason="approval_required"``. The resolver is normally wired by the lifespan; when absent (narrow non-dispatch
    test setups) we skip, mirroring the agent path.
    """
    del principal  # the identity travels on ``actor``; the gate needs no bare principal
    verdict = await _approval_gate_verdict(
        toolset_id=toolset_id, bare_name=bare_name,
        arguments=arguments, deps=deps, actor=actor,
    )
    if verdict is not None and verdict.required:
        raise NotExposed(scoped_id, reason="approval_required")


async def invoke_exposed(
    *,
    scoped_id: str,
    arguments: dict,
    principal: str | None,
    deps: ExposureDeps,
    actor: "Principal | None" = None,
    api_token_scopes: list[str] | None = None,
) -> ToolCallResult:
    """Dispatch a ``tools/call`` to the owning provider.

    Re-checks the live ``McpExposure`` allowlist and the safety predicate on every call. Resolves ``scoped_id`` to
    ``(toolset_id, bare_name)`` via the routing map built by
    :func:`primer.mcp.exposure.build_routing_map` (exact even when a toolset id contains ``__``; a naive ``__`` split
    mis-resolves that) and forwards to
    :func:`primer.agent.tool_manager.invoke_one`.

    A tool whose effective :class:`ToolApprovalPolicy` resolves to ``required`` is REFUSED here
    (``reason="approval_required"``): MCP v1 has no park/resume surface to collect a decision. The
    :class:`primer.agent.approval.ApprovalResolver` the agent path uses runs here and fails closed; the check re-runs on
    every call so a policy edit takes effect immediately.

    Raises
    ------ NotExposed
        Endpoint disabled, scoped id not in allowlist or malformed, provider missing, target tool
        missing, :func:`is_exposable` rejected the tool, or the approval policy is ``required``.
        The ``reason`` attribute differentiates the cause.

    A caller whose role does not meet the tool's ``required_role`` is NOT a NotExposed: an ``is_error``
    :class:`ToolCallResult` is returned in-band and the handler is never invoked. The ``mcp`` scope is required on
    bearer-token callers, checked here so any authenticated principal may connect; the scopes are those the auth gate
    captured for the connecting credential (edited mid-session they keep the connect-time set until reconnect).
    ``api_token_scopes`` is ``None`` for a cookie session and bypasses the check.
    """
    exposure = await get_exposure(deps)
    if not exposure.enabled or (
        exposure.mode == "allowlist"
        and scoped_id not in set(exposure.allowed_tools)
    ):
        raise NotExposed(scoped_id, reason="not_in_allowlist")
    if "__" not in scoped_id:
        raise NotExposed(scoped_id, reason="malformed_id")
    # Built-ins only (W10). A user toolset's scoped id misses and takes the split below; it is refused either way.
    routing = await build_routing_map(deps, reserved_only=True)
    entry = routing.get(scoped_id)
    if entry is not None:
        toolset_id, bare_name = entry
    else:
        # Not in the live catalogue. Either a retired-alias spelling of a live toolset (the registry resolves the alias,
        # so the call IS dispatched) or the toolset/tool is genuinely gone and the lookup below fails by design. The
        # first-``__`` split preserves that distinction.
        toolset_id, bare_name = scoped_id.split("__", 1)
    provider = await deps.provider_registry.get_toolset(toolset_id)
    if provider is None:
        raise NotExposed(scoped_id, reason="provider_missing")
    tool: Tool | None = None
    async for candidate in provider.list_tools(principal=principal):
        if candidate.id == bare_name:
            tool = candidate
            break
    if tool is None:
        raise NotExposed(scoped_id, reason="tool_missing")
    ok, reason = is_exposable(tool, provider=provider)
    if not ok:
        raise NotExposed(scoped_id, reason=reason)
    # Scope floor: a bearer-token caller must carry the ``mcp`` scope to invoke ANY tool; a cookie session
    # (``api_token_scopes`` is None, full user authority) passes. Checked here and not at connect time, so any signed-in
    # caller may connect and a refused call is answered in-band, before the handler.
    if api_token_scopes is not None and SCOPE_MCP not in api_token_scopes:
        return ToolCallResult(
            output="access denied: the 'mcp' scope is required for this call",
            is_error=True,
        )
    # RBAC floor: every exposed tool declares (or fails closed to ``admin`` for) a required_role via the owning
    # provider. The caller's Principal must meet or exceed it. Denial is returned IN-BAND as an ``is_error``
    # ToolCallResult rather than raised; the handler is never reached.
    need = provider.required_role(bare_name)
    if not _role_allows(actor, need):
        return ToolCallResult(
            output=(
                f"access denied: tool {bare_name!r} requires the "
                f"{need!r} role"
            ),
            is_error=True,
        )
    await _enforce_approval_gate(
        scoped_id=scoped_id,
        toolset_id=toolset_id,
        bare_name=bare_name,
        arguments=arguments,
        principal=principal,
        deps=deps,
        actor=actor,
    )
    return await invoke_one(
        provider=provider,
        tool_name=bare_name,
        arguments=arguments,
        principal=principal,
    )


__all__ = ["NotExposed", "list_exposed_tools", "invoke_exposed"]
