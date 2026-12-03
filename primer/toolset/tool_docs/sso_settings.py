"""Docs for the ``sso_settings`` toolset: the SSO just-in-time provisioning settings.

Written from the handlers in ``primer/api/routers/sso_settings.py``: the
PUT body's sso_default_access is a closed Literal, so pydantic rejects
"admin" (or anything but restricted, user, null) with a 422 before the
handler runs.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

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
        errors=(
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an admin",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the system state; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns='{"sso_jit_enabled":true,"sso_default_access":"user"}',
            ),
            ToolExample(
                args={},
                returns="error backend-error: internal error",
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
        errors=(
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an admin",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="sso_default_access is not one of restricted, user or null",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while writing the system state; retry",
            ),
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
            ToolExample(
                args={"body": {"sso_jit_enabled": True, "sso_default_access": "admin"}},
                returns=(
                    "error validation-error: body.sso_default_access: Input should "
                    "be 'restricted', 'user' or None"
                ),
            ),
        ),
    ),
}
