"""Admin GET / PUT of the SSO JIT settings (``/v1/admin/sso-settings``): ``sso_jit_enabled`` and ``sso_default_access``.

``sso_default_access`` is the role of a new SSO-provisioned account, so PUT accepts only ``restricted``, ``user`` or
``null``. ``sso.py`` clamps too; neither check may be the only one.
"""

from __future__ import annotations

from primer.api.route_tools import route_tool

from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from primer.api.deps import get_storage_provider


sso_settings_router = APIRouter(prefix="/admin/sso-settings", tags=["sso-settings"])


class SsoSettingsOut(BaseModel):
    """Response shape for both GET and PUT."""

    sso_jit_enabled: bool
    sso_default_access: str | None = None


class SsoSettingsPutBody(BaseModel):
    """Wire body for PUT.

    ``sso_default_access`` is deliberately typed as a closed
    ``Literal`` (never a bare ``str | None``) so pydantic itself
    rejects ``"admin"`` -- or any value other than the two JIT-eligible
    roles -- with a 422 before the handler runs.
    """

    sso_jit_enabled: bool
    sso_default_access: Literal["restricted", "user"] | None = None


@sso_settings_router.get(
    "",
    response_model=SsoSettingsOut,
    summary="Read the SSO JIT-provisioning settings",
)
@route_tool(scoped_id="sso_settings__get_sso_settings")
async def get_sso_settings(
    storage_provider=Depends(get_storage_provider),
) -> SsoSettingsOut:
    state = await storage_provider.get_system_state()
    return SsoSettingsOut(
        sso_jit_enabled=state.sso_jit_enabled,
        sso_default_access=state.sso_default_access,
    )


@sso_settings_router.put(
    "",
    response_model=SsoSettingsOut,
    summary="Update the SSO JIT-provisioning settings",
)
@route_tool(scoped_id="sso_settings__put_sso_settings")
async def put_sso_settings(
    body: SsoSettingsPutBody,
    storage_provider=Depends(get_storage_provider),
) -> SsoSettingsOut:
    await storage_provider.set_sso_jit_enabled(body.sso_jit_enabled)
    await storage_provider.set_sso_default_access(body.sso_default_access)
    state = await storage_provider.get_system_state()
    return SsoSettingsOut(
        sso_jit_enabled=state.sso_jit_enabled,
        sso_default_access=state.sso_default_access,
    )


__all__ = ["sso_settings_router", "SsoSettingsOut", "SsoSettingsPutBody"]
