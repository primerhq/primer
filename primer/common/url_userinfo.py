"""Masks the password of a URL's userinfo, and puts it back on a full-replace PUT (a leaf module).

The userinfo runs to the LAST ``@`` of the authority, the password follows the FIRST ``:``. A lone userinfo is masked
whole; with a password the username stays visible (known limit: a token kept as the username shows).
"""

from __future__ import annotations

import re
from urllib.parse import quote

from primer.common.log import REDACTED

MASK = "**********"
# A password nobody means: the served mask, or the word a text shows (a URL type percent-encodes its brackets).
_MASKS = frozenset({MASK, REDACTED, quote(REDACTED, safe="")})

# scheme://authority + the rest. The authority runs to the first "/", "?" or "#".
_URL = re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*)://(?P<authority>[^/?#]*)(?P<rest>.*)", re.DOTALL)


def _split(url: str) -> tuple[str, str, str, str] | None:
    """``(scheme, userinfo, host_and_port, rest)`` of a URL that has userinfo, else ``None``."""
    found = _URL.fullmatch(url)
    if found is None:
        return None
    authority = found.group("authority")
    at = authority.rfind("@")
    if at < 0:
        return None
    return found.group("scheme"), authority[:at], authority[at + 1 :], found.group("rest")


def mask_userinfo(url: str, mask: str = MASK) -> str:
    """``url`` with the secret of its userinfo replaced by ``mask``; any other text is returned as it is. Masking twice is masking once.

    The default is what a served row shows and a save sends back; a text (an event, an error) passes ``REDACTED``.
    """
    parts = _split(url)
    if parts is None:
        return url
    scheme, userinfo, host, rest = parts
    user, colon, password = userinfo.partition(":")
    if colon and password:
        masked = f"{user}:{mask}"
    elif userinfo:
        masked = mask
    else:
        return url
    return f"{scheme}://{masked}@{host}{rest}"


def strip_userinfo(url: str) -> str:
    """``url`` with its userinfo removed entirely (what a non-admin's read of a global setting serves); any other text is returned as it is."""
    parts = _split(url)
    if parts is None:
        return url
    scheme, _userinfo, host, rest = parts
    return f"{scheme}://{host}{rest}"


class MaskCannotBeRestored(ValueError):
    """The served mask cannot be restored (origin or user changed, or nothing stored): refuse the update with a 422.

    Never store the literal mask, or give the credential to another host.
    """


def carries_mask(url: str) -> bool:
    """True when the userinfo of ``url`` is a mask :func:`mask_userinfo` wrote (``user:**********``, a lone ``**********``, or ``REDACTED`` in either place)."""
    parts = _split(url)
    if parts is None:
        return False
    user, colon, password = parts[1].partition(":")
    return (bool(colon) and password in _MASKS) or parts[1] in _MASKS


def restore_userinfo(incoming: str, stored: str) -> str | None:
    """``incoming`` with the stored credential put back when it carries the mask served for ``stored``; else None.

    Only for the same origin and user (path, query and fragment may change); otherwise :class:`MaskCannotBeRestored`.
    """
    sent = _split(incoming)
    if sent is None or not carries_mask(incoming):
        return None
    scheme, sent_userinfo, host, rest = sent
    kept = _split(stored)
    if kept is None:
        raise MaskCannotBeRestored("the stored URL holds no credential to put back")
    if (scheme.lower(), host.lower()) != (kept[0].lower(), kept[2].lower()):
        raise MaskCannotBeRestored("the scheme, host or port changed: the stored credential is kept only for the URL it belongs to")
    kept_user, kept_colon, kept_password = kept[1].partition(":")
    sent_user, sent_colon, _ = sent_userinfo.partition(":")
    if sent_colon:
        if not (kept_colon and kept_password) or kept_user != sent_user:
            raise MaskCannotBeRestored("the stored URL has no password for this user")
    elif kept_colon or not kept[1] or kept[1] in _MASKS:
        raise MaskCannotBeRestored("the stored URL has no lone credential to put back")
    return f"{scheme}://{kept[1]}@{host}{rest}"


__all__ = ["MASK", "MaskCannotBeRestored", "carries_mask", "mask_userinfo", "restore_userinfo", "strip_userinfo"]
