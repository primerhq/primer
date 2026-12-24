"""A URL field served without the password of its userinfo: :data:`MaskedUserinfoUrl` (``HttpUrl``) and
:data:`MaskedUserinfoStr` (plain ``str``).

Only a JSON-mode dump masks; the object, a python-mode dump and ``dump_for_storage`` keep the real URL, and
``preserve_masked_secrets`` restores it on a PUT for the same scheme, host, port and user.
Fingerprint or compare the storage form, never the served one. Here, not in ``providers._shared``, so
``primer.model.workspace`` need not import every provider.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import HttpUrl, PlainSerializer, SerializationInfo

from primer.common.url_userinfo import mask_userinfo, strip_userinfo
from primer.model.common import SERVING_NON_ADMIN, STORAGE_DUMP_CONTEXT


def _for_storage(info: SerializationInfo) -> bool:
    context = info.context
    return isinstance(context, dict) and all(context.get(key) == flag for key, flag in STORAGE_DUMP_CONTEXT.items())


def _serialize_url(value, info: SerializationInfo):
    """Mask the userinfo password in a JSON-mode dump; python mode and the storage context get the real URL.

    No return annotation or ``return_type``: pydantic 2.13 would then warn, URL and all, on every python-mode dump, past
    the log filter.
    """
    if not info.mode_is_json():
        return value
    if _for_storage(info):
        return str(value)
    if SERVING_NON_ADMIN.get():
        return strip_userinfo(str(value))  # a non-admin's read of a global setting: no userinfo at all
    return mask_userinfo(str(value))


def _serialize_url_stripped_for_non_admin(value, info: SerializationInfo):
    """A URL served as typed (to an admin, and stored), except that a non-admin's read of a global setting gets it with no userinfo."""
    if info.mode_is_json() and not _for_storage(info) and SERVING_NON_ADMIN.get():
        return strip_userinfo(value)
    return value


# Never dump a holder with ``serialize_as_any=True`` or ``SerializeAsAny``: pydantic 2.13 then skips field serializers
# and serves the password and ``api_key`` in clear.
MaskedUserinfoUrl = Annotated[
    HttpUrl,
    PlainSerializer(_serialize_url, when_used="always"),
]

# The same rule for a field stored as a plain ``str`` (a URL is compared and keyed as typed), so it is not an :class:`~pydantic.HttpUrl`.
MaskedUserinfoStr = Annotated[
    str,
    PlainSerializer(_serialize_url, when_used="always"),
]

#: A plain ``str`` URL an admin is served as typed (the S3 ``endpoint_url``); only a non-admin's read strips its userinfo.
NonAdminStrippedUrlStr = Annotated[
    str,
    PlainSerializer(_serialize_url_stripped_for_non_admin, when_used="always"),
]

__all__ = ["MaskedUserinfoStr", "MaskedUserinfoUrl", "NonAdminStrippedUrlStr"]
