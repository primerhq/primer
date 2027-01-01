"""The ``system`` tools that read and set the egress allowlist, twins of ``GET`` / ``PUT /v1/egress_policy``.

A get returns the stored list only (``AppConfig.egress_allow`` is a separate read-only half). A set runs the PUT route's
own check and write (refused: nothing stored) and is admin only, by the role floor. It does not apply the list to its
own process's guard at once (a tool may run in another one): each process picks it up within the lifespan refresh task's
5 seconds. Storages are resolved in the handlers.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, ValidationError

from primer.model.chat import Tool, ToolCallResult
from primer.model.except_ import PrimerError
from primer.toolset._describe import make_tool
from primer.toolset._helpers import ok as _ok
from primer.toolset._system_common import SYSTEM_TOOLSET_ID, _err_from_primer, _err_from_validation
from primer.common import egress_policy

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider
    from primer.toolset.internal import ToolHandler


class _GetEgressPolicyArgs(BaseModel):
    """No arguments."""


class _SetEgressPolicyArgs(BaseModel):
    allow: list[str] = Field(
        ...,
        description=(
            "The internal targets the agent web tools and the Python tools may reach, beside the env "
            "baseline: each entry a CIDR ('10.20.0.0/16'), a single IP ('192.168.1.5') or an exact host name ("
            "'registry.internal'). The metadata floor refuses an entry covering 169.254.0.0/16 or "
            "fe80::/10 (their IPv4-mapped forms included) or the metadata host names; loopback is not "
            "under the floor."
        ),
    )


def _get_handler(storage_provider: StorageProvider) -> ToolHandler:
    async def handler(arguments: dict[str, Any]) -> ToolCallResult:
        try:
            row = await egress_policy.read_policy(storage_provider)
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")
        return _ok({"allow": row.allow})

    return handler


def _set_handler(storage_provider: StorageProvider) -> ToolHandler:
    async def handler(arguments: dict[str, Any]) -> ToolCallResult:
        try:
            args = _SetEgressPolicyArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        try:
            row = await egress_policy.write_policy(storage_provider, args.allow)
        except ValidationError as exc:
            return _err_from_validation(exc)
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")
        return _ok({"allow": row.allow})

    return handler


def egress_policy_tools(*, storage_provider: StorageProvider) -> dict[str, tuple[Tool, ToolHandler]]:
    """The two tools, keyed by id, for ``build_system_toolset`` to add to the ``system`` registry."""
    return {
        "get_egress_policy": (
            make_tool(
                id="get_egress_policy",
                toolset_id=SYSTEM_TOOLSET_ID,
                args_schema=_GetEgressPolicyArgs.model_json_schema(),
                required_role="admin",
            ),
            _get_handler(storage_provider),
        ),
        "set_egress_policy": (
            make_tool(
                id="set_egress_policy",
                toolset_id=SYSTEM_TOOLSET_ID,
                args_schema=_SetEgressPolicyArgs.model_json_schema(),
                required_role="admin",
                preview_args=("allow",),
            ),
            _set_handler(storage_provider),
        ),
    }


__all__ = ["egress_policy_tools"]
