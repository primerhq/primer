"""The ``system`` tools that read and set the egress allowlist setting.

Two tools, the twins of ``GET`` / ``PUT /v1/egress_policy`` (``primer/api/routers/egress.py``):

* ``get_egress_policy`` returns the stored ``allow`` list (empty until a set stores one; the env
  baseline ``AppConfig.egress_allow`` is the separate read-only half and is not in the row);
* ``set_egress_policy`` replaces the stored ``allow`` list. It runs the PUT route's own check and
  write (``primer/common/egress_policy.py``), so a set refuses what the route refuses, in the
  route's words (a 422 that names the bad entry), and stores nothing then.

``required_role="admin"``, as the routes (``primer/api/_app_routes.py`` mounts the router behind the
admin dependency). A user-role run is refused by the role floor and nothing is written.

Unlike the route, a set does not apply the new list to its own process's guard at once: the guard's
state is process-wide and a tool may run in another process (a worker in the k3s split), so every
process picks the change up when its copy is refreshed, within the lifespan refresh task's 5
seconds. The set description says so.

Storages are resolved inside the handlers, not when the toolset is built: tests and the docs checks
build the toolset over fakes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, ValidationError

from primer.model.chat import Tool, ToolCallResult, ToolExample
from primer.model.except_ import PrimerError
from primer.toolset._describe import make_tool
from primer.toolset._helpers import err as _err, ok as _ok
from primer.toolset._system_common import SYSTEM_TOOLSET_ID, _err_from_primer, _err_from_validation
from primer.toolset.tool_docs import inline_unless_documented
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
            "The internal targets the agent web tools may reach, beside the env baseline: each entry a "
            "CIDR ('10.20.0.0/16'), a single IP ('192.168.1.5') or an exact host name ("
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
                **inline_unless_documented(
                    SYSTEM_TOOLSET_ID,
                    "get_egress_policy",
                    purpose="Read the egress allowlist setting: the stored list of internal targets the agent web tools may reach.",
                    when=(
                        "Use when you need the stored half of the egress allowlist, and before ``set_egress_policy``: it "
                        "returns the stored ``allow`` list (empty until a set stores one). The env baseline "
                        "(``AppConfig.egress_allow``) is the separate read-only half and is not in the row. Admin role."
                    ),
                    examples=[ToolExample(args={}, returns='{"allow":["100.64.0.0/10","registry.internal"]}')]
                ),
                args_schema=_GetEgressPolicyArgs.model_json_schema(),
                required_role="admin",
            ),
            _get_handler(storage_provider),
        ),
        "set_egress_policy": (
            make_tool(
                id="set_egress_policy",
                toolset_id=SYSTEM_TOOLSET_ID,
                **inline_unless_documented(
                    SYSTEM_TOOLSET_ID,
                    "set_egress_policy",
                    purpose="Replace the egress allowlist setting: the stored list of internal targets the agent web tools may reach.",
                    when=(
                        "Use when you are asked to allow (or disallow) internal addresses for the agent web tools "
                        "(``http_request``, ``web_fetch``'s local adapter, ``download``) without a restart. Send ``allow`` "
                        "as the whole new list (each entry a CIDR, a single IP or an exact host name). A floor entry "
                        "(one covering 169.254.0.0/16 or fe80::/10, its IPv4-mapped forms included, or a metadata "
                        "host name) or an unparseable entry returns ``type=validation-error`` naming it and stores "
                        "nothing. Admin role. Returns the stored ``allow`` list. It takes effect in every server "
                        "process within 5 seconds: each process refreshes the setting every 5 seconds and this tool "
                        "does not apply it in its own process."
                    ),
                    examples=[
                        ToolExample(
                            args={"allow": ["100.64.0.0/10", "registry.internal"]},
                            returns='{"allow":["100.64.0.0/10","registry.internal"]}',
                        )
                    ],
                ),
                args_schema=_SetEgressPolicyArgs.model_json_schema(),
                required_role="admin",
                preview_args=("allow",),
            ),
            _set_handler(storage_provider),
        ),
    }


__all__ = ["egress_policy_tools"]
