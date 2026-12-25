"""Docs for the ``sso_settings`` toolset: the SSO just-in-time provisioning settings.

Written from the handlers in ``primer/api/routers/sso_settings.py``: the
PUT body's sso_default_access is a closed Literal, so pydantic rejects
"admin" (or anything but restricted, user, null) with a 422 before the
handler runs.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc

DOCS: dict[str, ToolDoc] = {
    "get_sso_settings": ToolDoc(
        purpose=(
            "Read the single sign-on just-in-time provisioning settings: "
            "whether a first SSO login creates a local account, and which "
            "role that account starts with."
        ),
        when=(
            "Use when an admin needs the current SSO provisioning behaviour. "
            "Admins only. Changing the settings is sso_settings__put_sso_settings."
        ),
        returns=(
            "`{sso_jit_enabled, sso_default_access}`: sso_default_access is "
            "restricted, user, or null, and null behaves like restricted "
            "(the new account starts at the lowest role)."
        ),
        examples=(
            ToolExample(
                args={},
                returns='{"sso_jit_enabled":true,"sso_default_access":"user"}',
            ),
        ),
    ),
    "put_sso_settings": ToolDoc(
        purpose=(
            "Set the single sign-on just-in-time provisioning settings; both "
            "values are written and the stored state is returned."
        ),
        when=(
            "Use when an admin changes which role a brand-new SSO login gets, "
            "or switches just-in-time provisioning on or off. Admins only. "
            "Reading the current settings is sso_settings__get_sso_settings."
        ),
        returns=(
            "`{sso_jit_enabled, sso_default_access}`: the stored settings "
            "after the write."
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "sso_jit_enabled": True,
                        "sso_default_access": "restricted",
                    }
                },
                returns='{"sso_jit_enabled":true,"sso_default_access":"restricted"}',
            ),
        ),
    ),
}
