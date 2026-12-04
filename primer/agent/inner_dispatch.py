"""The inner dispatch: one tool running another tool of any toolset for the same run.

``system__call_tool`` runs a tool by ``(toolset_id, tool_name)``, and the approval re-runs of such a call run it again. The tool manager's
RBAC floor (``ToolExecutionManager._dispatch_toolset``) only ever sees the OUTER tool, so whatever runs a tool for another must check the
INNER tool's ``required_role`` itself, or a user-role run reaches every admin tool through a role-user door. This module is that check and
that dispatch, in one place:

* :func:`run_principal` is the principal the run is ranked as: the context's ``initiated_by``, else
  :meth:`PrincipalRef.unattributed` (an ordinary ``user``). A call with no context (a bare tool manager, ``invoke_agent`` over MCP) or a
  context that names no initiator is an unknown caller, and an unknown caller never clears an admin floor (security review A-20).
* :func:`inner_role_refusal` is the ``forbidden`` refusal when that principal does not rank at or above the inner tool's role, under the
  floor's own predicate (:func:`primer.authz._role_allows`).
* :func:`dispatch_inner_tool` refuses, or calls the inner provider with the caller's OWN :class:`ToolContext`, unchanged, and the principal
  string that context carries (:attr:`ToolContext.principal`, set by the dispatch layer), never one a model chose.

It imports nothing from ``primer.toolset`` (which imports this package), so it builds the error envelope itself: the
``{"type", "message"}`` shape of ``primer.toolset._helpers.err``.
"""

from __future__ import annotations

import json
from contextlib import nullcontext
from typing import Any

from primer.access.acting import acting_as
from primer.access.person import person_for_tool
from primer.access.tools import toolset_use
from primer.authz import _role_allows
from primer.int.secret_provider import SecretProvider
from primer.int.toolset import ToolsetProvider
from primer.model.chat import ToolCallResult
from primer.model.principal import PrincipalRef
from primer.model.yield_ import ToolContext
from primer.secret.placeholders import (
    SecretNotAvailableError,
    redact_exception_message,
    redact_result,
    resolve_arguments,
    secret_redaction,
)
from primer.secret.registry import all_pairs


#: The error ``type`` of a role refusal.
FORBIDDEN_ERROR_TYPE = "forbidden"


def run_principal(ctx: ToolContext | None) -> PrincipalRef:
    """The principal the run is ranked as: ``ctx.initiated_by`` when set, else :meth:`PrincipalRef.unattributed` (an ordinary user)."""
    if ctx is not None and ctx.initiated_by is not None:
        return ctx.initiated_by
    return PrincipalRef.unattributed()


def inner_role_refusal(
    provider: ToolsetProvider, *, toolset_id: str, tool_name: str, ctx: ToolContext | None,
) -> ToolCallResult | None:
    """``None`` when the run's principal may run ``tool_name`` of ``provider``, else the ``forbidden`` refusal to return instead of running it."""
    principal = run_principal(ctx)
    need = provider.required_role(tool_name)
    if _role_allows(principal, need):
        return None
    have = principal.role or principal.type
    return ToolCallResult(
        output=json.dumps({
            "type": FORBIDDEN_ERROR_TYPE,
            "message": (
                f"tool {tool_name!r} in toolset {toolset_id!r} requires the {need!r} role; "
                f"this run's principal has the {have!r} role"
            ),
        }),
        is_error=True,
    )


async def inner_access_refusal(
    storage_provider: Any, *, toolset_id: str, tool_name: str, ctx: ToolContext | None,
) -> ToolCallResult | None:
    """``None`` when the run's person may use ``tool_name`` of the toolset, else the ``not-found`` refusal (access-control P4 Task 2).

    The person is :func:`primer.access.person.person_for_tool` (the run's initiator, or the MCP request's actor with no context). A toolset row
    the person holds no level on answers exactly as a missing toolset does, except for the tools the row marks public: those, and only those, run.
    """
    allowed = (await toolset_use(storage_provider, person_for_tool(ctx), [toolset_id]))[toolset_id]
    if allowed is None or tool_name in allowed:
        return None
    return ToolCallResult(
        output=json.dumps({"type": "not-found", "message": f"no tool {tool_name!r} in toolset {toolset_id!r}"}),
        is_error=True,
    )


async def dispatch_inner_tool(
    *,
    provider: ToolsetProvider,
    toolset_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    ctx: ToolContext | None,
    storage_provider: Any | None = None,
    secret_provider: SecretProvider | None = None,
) -> ToolCallResult:
    """Run ``tool_name`` of ``provider`` for the run that ``ctx`` belongs to: the role refusal when there is one, else the inner result.

    With a ``storage_provider`` the run's person must also be allowed the tool (:func:`inner_access_refusal`), so an approved re-run after a
    revoke is refused too. A caller without one (tests) skips the check.

    With a ``secret_provider`` the listed argument fields resolve for the run's person, the same hook the direct dispatch path runs
    (spec 2.4): a name the run may not use is the same ``forbidden`` as the role refusal, naming the secret, and the value is written
    back out of the inner result before it answers. A caller without one leaves placeholders as written.

    The inner provider gets ``ctx`` itself (so a pausing tool parks under the caller's call id, and an owner-dependent tool sees the run's
    identity) and ``ctx.principal`` as its principal, and runs as the run's person (an approved re-run included: access-control P5 Task 1). A :class:`primer.model.yield_.YieldToWorker` (the inner tool paused) and a
    :class:`primer.model.except_.PrimerError` propagate to the caller, which decides how to report them.
    """
    refusal = inner_role_refusal(provider, toolset_id=toolset_id, tool_name=tool_name, ctx=ctx)
    if refusal is not None:
        return refusal
    if storage_provider is not None:
        refusal = await inner_access_refusal(storage_provider, toolset_id=toolset_id, tool_name=tool_name, ctx=ctx)
        if refusal is not None:
            return refusal
    used: list[tuple[str, str]] = []
    if secret_provider is not None:
        try:
            arguments, used = await resolve_arguments(
                arguments, identity=person_for_tool(ctx), provider=secret_provider,
            )
        except SecretNotAvailableError as exc:
            return ToolCallResult(
                output=json.dumps({
                    "type": FORBIDDEN_ERROR_TYPE,
                    "message": f"secret {exc.name} is not available to this run",
                }),
                is_error=True,
            )
    with acting_as(person_for_tool(ctx)) if ctx is not None else nullcontext():
        # While the inner call is in flight the value is masked in log records
        # (the log filter reads the in-flight set), and it is written back out
        # of the result before it answers.
        with secret_redaction([value for _name, value in used]) if used else nullcontext():
            try:
                result = await provider.call(
                    tool_name=tool_name,
                    arguments=arguments,
                    principal=ctx.principal if ctx is not None else None,
                    ctx=ctx,
                )
            except Exception as exc:
                # A tool that raised after its arguments were resolved can carry a
                # resolved value in its message: scrub it in place (this call's
                # pairs plus the process-wide registry, so a value resolved at
                # config time is scrubbed too), so the exception keeps its type
                # and its propagation and every envelope, log record or event the
                # caller builds from it carries the placeholder (spec 2.4).
                redact_exception_message(exc, used)
                raise
            # A tool that echoes an argument into the result's extras leaks the
            # same way as output (fix round 3): the placeholder is written back
            # into the whole result, not only the output.
            if (result.output or result.extended) and (used or all_pairs()):
                result = redact_result(result, used)
            return result


__all__ = ["FORBIDDEN_ERROR_TYPE", "dispatch_inner_tool", "inner_access_refusal", "inner_role_refusal", "run_principal"]
