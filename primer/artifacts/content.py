"""A page's files as its frame gets them.

The frame has no origin of its own, so its requests carry no cookie: the address is the credential, and its token
says which page, which version and who is looking. The token alone opens nothing: access is asked again for every
file. The policy lets a page talk only to its own files, to :data:`SCRIPT_HOSTS`, and to the sites an admin added.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import quote, urlsplit

from itsdangerous import BadData

from primer.common.signing import timed_serializer
from primer.model.except_ import ConflictError
from primer.model.page_artifact import ARTIFACT_SITES_ID, ArtifactSites

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider

CONTENT_PATH = "/a/_content/"
CLIENT_PATH = "/a/_client/primer.js"
CONTENT_TOKEN_TTL_S = 86_400
#: Where every page may load scripts and styles from.
SCRIPT_HOSTS: tuple[str, ...] = ("cdnjs.cloudflare.com", "cdn.jsdelivr.net", "unpkg.com", "esm.sh")
#: A Host header that names a host: a DNS name, an IPv4 address, or a bracketed IPv6 address, with an optional port.
#: Anything else (a space, a ``;``) would write into the policy, so it adds no origin.
_HOST_RE = re.compile(
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|\[[0-9A-Fa-f:.]{2,45}\])(?::[0-9]{1,5})?"
)
_SALT = "primer-artifact-content"
_MAX_TOKEN_CHARS = 2048
_SANDBOX = "allow-scripts allow-forms allow-modals allow-downloads"


@dataclass(frozen=True)
class ContentToken:
    """What the token in an address says. No version: the draft. No viewer: nobody is signed in, or sign-in is switched off."""

    page_id: str
    version: int | None
    viewer: str | None
    #: The viewer's session epoch, so signing out everywhere ends the address too.
    epoch: int


def mint_content_token(secret: str, *, page_id: str, version: int | None, viewer: str | None, epoch: int = 0) -> str:
    """The token an address of page ``page_id`` carries; ``None`` for ``version`` is the draft."""
    return timed_serializer(secret, _SALT).dumps({"p": page_id, "n": version, "u": viewer, "e": epoch})


def read_content_token(secret: str, token: str) -> ContentToken | None:
    """What a token this install signed less than a day ago says, else ``None``."""
    if not token or len(token) > _MAX_TOKEN_CHARS:
        return None
    try:
        payload = timed_serializer(secret, _SALT).loads(token, max_age=CONTENT_TOKEN_TTL_S)
    except (BadData, ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or set(payload) != {"p", "n", "u", "e"}:     # from an older release
        return None
    return ContentToken(page_id=payload["p"], version=payload["n"], viewer=payload["u"], epoch=payload["e"])


def content_url(token: str, path: str) -> str:
    """The address of one file of one page. ``quote`` keeps the slashes, so the path stays the path."""
    return f"{CONTENT_PATH}{token}/{quote(path)}"


def own_hosts(host: str | None, public_url: str | None) -> list[str]:
    """The names this server is reached by: the request's, and the configured one for a proxy that sends another name on.

    A policy source without a scheme takes the page's own, so one rule fits HTTPS behind a proxy and plain HTTP.
    """
    names: list[str] = []
    for candidate in (host, urlsplit(public_url).netloc if public_url else None):
        if candidate and _HOST_RE.fullmatch(candidate) and candidate not in names:
            names.append(candidate)
    return names


def content_policy(hosts: Sequence[str], token: str, sites: ArtifactSites) -> str:
    """The frame's policy for one page: its own files, :data:`SCRIPT_HOSTS`, and the sites an admin added."""
    base = [f"{host}{CONTENT_PATH}{token}/" for host in hosts]
    client = [f"{host}{CLIENT_PATH}" for host in hosts]
    script_hosts = [f"https://{host}" for host in SCRIPT_HOSTS]
    parts: list[tuple[str, list[str]]] = [
        ("sandbox", [_SANDBOX]),
        ("default-src", ["'none'"]),
        ("script-src", ["'unsafe-inline'", "'unsafe-eval'", "blob:", *base, *client, *script_hosts, *sites.scripts]),
        ("style-src", ["'unsafe-inline'", *base, *script_hosts, *sites.styles]),
        ("img-src", ["data:", "blob:", *base, *sites.images]),
        ("media-src", ["data:", "blob:", *base, *sites.images]),
        ("font-src", ["data:", *base, *sites.fonts]),
        ("connect-src", [*base, *sites.data] or ["'none'"]),
        ("worker-src", ["blob:"]),
        ("form-action", ["'none'"]),
        ("base-uri", ["'none'"]),
        ("object-src", ["'none'"]),
        ("frame-src", ["'none'"]),
        ("frame-ancestors", ["'self'"]),
    ]
    return "; ".join(f"{name} {' '.join(sources)}" for name, sources in parts)


def connection_allowlist(hosts: Sequence[str], token: str, sites: ArtifactSites) -> str:
    """The same limits once more, for browsers that know the header. It also covers what the policy has no rule for: looking up a name,
    connecting ahead of a request, and WebRTC, which stays off. The policy checks where a redirect leads, so those are left to it.
    """
    paths = (f"{CONTENT_PATH}{token}/*", CLIENT_PATH)
    own = [f"{scheme}://{host}{path}" for host in hosts for scheme in ("https", "http") for path in paths]
    others = [f"https://{host}" for host in SCRIPT_HOSTS]
    added = [*sites.scripts, *sites.styles, *sites.images, *sites.fonts, *sites.data]
    addresses = dict.fromkeys([*own, *(f"{site}/*" for site in [*others, *added])])
    return f"({' '.join(f'"{address}"' for address in addresses)}); redirects=allow"


def content_headers(hosts: Sequence[str], token: str, sites: ArtifactSites) -> dict[str, str]:
    """What goes with every answer for a page's files."""
    return {
        "Content-Security-Policy": content_policy(hosts, token, sites),
        "Connection-Allowlist": connection_allowlist(hosts, token, sites),
        "X-Frame-Options": "SAMEORIGIN",
        # The frame has no origin, so its own files are another site's to it; the token in the address is what protects them.
        "Access-Control-Allow-Origin": "*",
        "Cross-Origin-Resource-Policy": "cross-origin",
        # The address is a credential.
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-cache",
    }


#: What goes with a refusal. The frame may show it and the page may read it, and it can do nothing.
REFUSED_HEADERS = {
    "Content-Security-Policy": "sandbox; default-src 'none'; frame-ancestors 'self'",
    "X-Frame-Options": "SAMEORIGIN",
    "Access-Control-Allow-Origin": "*",
    "Cross-Origin-Resource-Policy": "cross-origin",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def content_type(mime_type: str) -> str:
    """The served type, with a charset added to a ``text/*`` that names none, so a browser reads the bytes the same way."""
    if mime_type.startswith("text/") and "charset" not in mime_type:
        return f"{mime_type}; charset=utf-8"
    return mime_type


async def read_artifact_sites(sp: StorageProvider) -> ArtifactSites:
    """The sites an admin added, or none: a read must never store the defaults."""
    row = await sp.get_storage(ArtifactSites).get(ARTIFACT_SITES_ID)
    return row if row is not None else ArtifactSites(id=ARTIFACT_SITES_ID)


async def write_artifact_sites(sp: StorageProvider, sites: ArtifactSites) -> ArtifactSites:
    """Store ``sites`` in place of what is there. Two first ones at once both end in a stored row."""
    rows = sp.get_storage(ArtifactSites)
    with contextlib.suppress(ConflictError):
        return await rows.create(sites)
    return await rows.update(sites)


__all__ = [
    "CLIENT_PATH",
    "CONTENT_PATH",
    "CONTENT_TOKEN_TTL_S",
    "ContentToken",
    "REFUSED_HEADERS",
    "connection_allowlist",
    "content_headers",
    "content_policy",
    "content_type",
    "content_url",
    "mint_content_token",
    "own_hosts",
    "read_artifact_sites",
    "read_content_token",
    "write_artifact_sites",
]
