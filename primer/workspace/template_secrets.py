"""Putting a template's stored secrets back after a full-replace PUT of its served (masked) body.

A url file source's password and ``env`` values are served masked. URL sources are matched by PATH; a non-admin gets a
password back only when the WHOLE URL is unchanged, an admin for the same scheme, host, port and user. A stored literal
mask, or a mask nothing restores, is a ``ValidationError`` naming no secret. The caller runs this AFTER the privilege
checks, so a caller who may not write never learns what a mask restores to.
"""

from __future__ import annotations

from pydantic import ValidationError as PydanticValidationError

from primer.common.url_userinfo import MaskCannotBeRestored, carries_mask, mask_userinfo, restore_userinfo
from primer.model.common import preserve_masked_secrets
from primer.model.except_ import ValidationError
from primer.model.workspace import FileMount, WorkspaceTemplate, _UrlSource

_WHOLE_URL = "re-enter the password: the stored one is kept for a non-admin only when the whole URL is unchanged"
_SAME_ORIGIN = "re-enter the password: the stored one is kept only for the same origin (scheme, host and port) and user"
_STORED_MASK = "re-enter the password: the stored url is the mask itself (a legacy row); re-type the real password"


def _stored_url_sources(stored: WorkspaceTemplate | None) -> dict[str, _UrlSource]:
    """The stored template's url file sources by path (the first one when a path repeats)."""
    found: dict[str, _UrlSource] = {}
    for mount in stored.files if stored is not None else []:
        if isinstance(mount.source, _UrlSource):
            found.setdefault(mount.path, mount.source)
    return found


def _restore_file(mount: FileMount, kept: dict[str, _UrlSource], admin: bool) -> None:
    source = mount.source
    if not isinstance(source, _UrlSource) or not carries_mask(str(source.url)):
        return
    label = f"files[{mount.path!r}].source.url"
    stored = kept.get(mount.path)
    if stored is None:
        raise ValidationError(f"{label}: {_SAME_ORIGIN} (the stored template holds no url source at this path)")
    incoming_url, stored_url = str(source.url), str(stored.url)
    # A stored password that IS the mask (a legacy row) is refused: the real one must be typed again.
    if carries_mask(stored_url):
        raise ValidationError(f"{label}: {_STORED_MASK}")
    if admin:
        try:
            restored = restore_userinfo(incoming_url, stored_url)
        except MaskCannotBeRestored as exc:
            raise ValidationError(f"{label}: {_SAME_ORIGIN} ({exc})") from None
    else:
        if incoming_url != mask_userinfo(stored_url):
            raise ValidationError(f"{label}: {_WHOLE_URL}")
        restored = stored_url
    if restored is not None:
        try:
            source.url = type(source.url)(restored)
        except PydanticValidationError:
            raise ValidationError(f"{label}: the URL with the stored password put back is too long; re-enter the password") from None


def restore_template_secrets(incoming: WorkspaceTemplate, stored: WorkspaceTemplate | None, *, admin: bool) -> None:
    """Put stored secrets into ``incoming`` (in place) where it carries a mask; ``admin`` picks the url rule (module
    text).
    """
    kept = _stored_url_sources(stored)
    for mount in incoming.files:
        _restore_file(mount, kept, admin)
    # Every url mask is restored or refused by now; what is left for the generic helper is ``env`` (by key). It also pairs ``files`` by position, harmlessly: none of them carries a mask any more.
    preserve_masked_secrets(incoming, stored)


__all__ = ["restore_template_secrets"]
