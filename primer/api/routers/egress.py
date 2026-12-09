"""GET / PUT /v1/egress_policy: the egress allowlist setting, admin only.

The stored half of the agent web tools' guard allowlist: ``primer/common/netguard.py``
unions it with the env baseline (``AppConfig.egress_allow``, ``PRIMER_EGRESS_ALLOW``). The
check and write (``primer/common/egress_policy.py``) are the ones the
``system__set_egress_policy`` tool runs, so a refused entry (unparseable, or under the
metadata floor) is a 422 that names it, and nothing is stored then. A PUT applies the new
list to its own process's guard at once (``netguard.install_stored_allow``); every other
process picks it up within the lifespan refresh task's 5 seconds.

Mounted behind the admin dependency (``primer/api/_app_routes.py``), so both routes are
admin-only like the tool. The answer carries the stored list beside the env baseline
(``AppConfig.egress_allow``), which the guard allows too and which the console shows
read-only: ``{allow: [...], baseline: [...]}``.
"""

from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

from primer.api.errors import common_responses
from primer.api.route_tools import route_tool
from primer.common import egress_policy, netguard
from primer.common.validation_errors import without_input
from primer.model.egress import EgressPolicy

egress_policy_router = APIRouter(tags=["egress"])


class _EgressPolicyPutBody(BaseModel):
    """Wire body for PUT: the whole stored list (the env baseline is the separate read-only half)."""

    allow: list[str] = Field(
        ...,
        description=(
            "The internal targets the agent web tools may reach, beside the env baseline: "
            "each entry a CIDR ('10.20.0.0/16'), a single IP ('192.168.1.5') or an exact "
            "host name ('registry.internal'). The metadata floor refuses an entry covering "
            "169.254.0.0/16 or fe80::/10 (their IPv4-mapped forms included) or the "
            "metadata host names; loopback is not under the floor."
        ),
    )


class _EgressPolicyView(BaseModel):
    """GET / PUT answer: the stored list beside the env baseline the guard allows too (read-only; a write only replaces ``allow``)."""

    allow: list[str]
    baseline: list[str]


def _view(row: EgressPolicy, request: Request) -> _EgressPolicyView:
    # The baseline is the deployment's env entries (AppConfig.egress_allow,
    # PRIMER_EGRESS_ALLOW): the same entry strings, shown read-only.
    return _EgressPolicyView(allow=row.allow, baseline=list(request.app.state.config.egress_allow))


@egress_policy_router.get(
    "/egress_policy",
    response_model=_EgressPolicyView,
    responses=common_responses(500),
    summary="Read the egress allowlist setting",
)
@route_tool(scoped_id="egress__get_policy")
async def get_egress_policy(request: Request) -> _EgressPolicyView:
    # The row is optional (a deployment may never have saved it): the empty
    # list is the setting until a PUT stores one.
    row = await egress_policy.read_policy(request.app.state.storage_provider)
    return _view(row, request)


@egress_policy_router.put(
    "/egress_policy",
    response_model=_EgressPolicyView,
    responses=common_responses(422, 500),
    summary="Replace the egress allowlist setting",
)
@route_tool(scoped_id="egress__put_policy", preview_args=("body.allow",))
async def put_egress_policy(request: Request, body: _EgressPolicyPutBody) -> _EgressPolicyView:
    try:
        row = await egress_policy.write_policy(request.app.state.storage_provider, body.allow)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "validation-error",
                "message": "argument validation failed: " + json.dumps(without_input(exc.errors()), default=str),
            },
        ) from exc
    # This process applies the new list at once; the others wait for their
    # own 5 second refresh.
    netguard.install_stored_allow(row.allow)
    return _view(row, request)


__all__ = ["egress_policy_router"]
