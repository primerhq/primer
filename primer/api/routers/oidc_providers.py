"""Admin CRUD over OIDC SSO providers. client_secret auto-masked by pydantic."""
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

from primer.api.routers._crud import make_crud_router
from primer.api.route_tools import CrudToolDeclaration
from primer.api.deps import check_secret_references_on_write, get_oidc_provider_storage, stamp_secret_referrer_on_write
from primer.auth import oidc
from primer.common.origin import origin_of
from primer.model.common import REENTER_KEY, restore_served_masked_url
from primer.model.except_ import ValidationError
from primer.model.oidc import OidcProvider


def _refuse(error: str, message: str) -> HTTPException:
    return HTTPException(status_code=422, detail={"error": error, "message": message})


def _check_discovery_url_shape(entity: OidcProvider) -> None:
    """A full http(s) URL, trimmed and stored trimmed, checked on every save with no network call.

    ``urlsplit`` alone lets a bracketed host, a bad port (``.port`` raises only when read) and inner spaces or control
    characters through.
    """
    entity.discovery_url = (entity.discovery_url or "").strip()
    try:
        parts = urlsplit(entity.discovery_url)
        _ = parts.port                                # reading it raises ValueError for a non-numeric or out-of-range port
        well_formed = (
            parts.scheme in ("http", "https")
            and bool(parts.netloc)
            and not any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in entity.discovery_url)
        )
    except ValueError:
        well_formed = False
    if not well_formed:
        raise _refuse(
            "discovery_url_invalid",
            "The discovery URL must be a full http(s) URL, for example "
            "https://idp.example.com/.well-known/openid-configuration.",
        )


async def _check_discoverable(discovery_url: str) -> None:
    """Fetch the document through the login flow's own code, so a provider that cannot answer is refused when
    enabled.
    """
    try:
        await oidc.discover(discovery_url)
    except oidc.OidcError as exc:
        raise _refuse("discovery_failed", str(exc)) from exc


async def _on_pre_create(entity: OidcProvider, request: Request) -> None:
    _check_discovery_url_shape(entity)
    if entity.enabled:
        await _check_discoverable(entity.discovery_url)
    # The client secret may only name a secret the writer can use (the system tools dispatch here too); the stamp
    # records the writer.
    await check_secret_references_on_write(entity, request)
    stamp_secret_referrer_on_write(entity, None, request)


async def _preserve_client_secret_if_blank(
    entity: OidcProvider, existing: OidcProvider, request: Request,
) -> None:
    """A blank ``client_secret`` (omitted, null, empty or the served ``**********`` mask) keeps the stored one, but only
    for the origin it was stored for.

    The login flow sends it to the ``token_endpoint`` that ``discovery_url`` names, so a blank secret with another
    scheme, host or port is a 422 and the row is untouched.
    """
    incoming = entity.client_secret
    is_blank = incoming is None or incoming.get_secret_value() in ("", "**********")
    # An explicit flag, never a blank, removes the secret (GU-20: a confidential client turned public); a blank still keeps it.
    if is_blank and request.query_params.get("clear_client_secret") == "true":
        entity.client_secret = None
        return
    if is_blank and existing.client_secret is not None:
        if origin_of(entity.discovery_url or "") != origin_of(existing.discovery_url):
            raise ValidationError(f"client_secret: {REENTER_KEY}")
        entity.client_secret = existing.client_secret


async def _on_pre_update(entity: OidcProvider, existing: OidcProvider, request: Request) -> None:
    # A full-replace PUT of the served body carries the masked discovery_url back: put the stored credential back (same origin and user only) before the shape / discoverable checks run on it.
    entity.discovery_url = restore_served_masked_url(entity.discovery_url, existing.discovery_url, name="discovery_url")
    await _preserve_client_secret_if_blank(entity, existing, request)
    _check_discovery_url_shape(entity)
    # Only enabling a provider, or moving an enabled one, refetches: a rename must not depend on the IdP being up.
    if entity.enabled and (not existing.enabled or entity.discovery_url != existing.discovery_url):
        await _check_discoverable(entity.discovery_url)
    # Checked and stamped on the preserved-or-new secret, the value that will be stored.
    await check_secret_references_on_write(entity, request)
    stamp_secret_referrer_on_write(entity, existing, request)


oidc_providers_router = make_crud_router(
    model_cls=OidcProvider,
    storage_dep=get_oidc_provider_storage,
    plural="admin/oidc-providers",
    tool_declaration=CrudToolDeclaration(
        resource_id="oidc_providers",
        generated_operations=frozenset({"create", "get", "update", "delete", "list", "find"}),
    ),
    tag="oidc-providers",
    on_pre_create=_on_pre_create,
    on_pre_update=_on_pre_update,
)

__all__ = ["oidc_providers_router"]
