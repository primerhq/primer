"""Pre-write checks for a ``Toolset``, shared by the REST router and the system tools so the two surfaces agree.

:func:`toolset_admin_reason` is the one rule for which writes only an admin may make. The router's http / sse
reachability probe is NOT here: a tool runs inside an agent turn and does not probe.
"""

from __future__ import annotations

import re

from typing import TYPE_CHECKING

from primer.common.entity_checks import EntityCheckError
from primer.common.netguard import url_resolves_internal, url_targets_internal_literal
from primer.common.origin import origin_of
from primer.model.common import preserve_masked_secrets
from primer.model.except_ import ValidationError as PrimerValidationError
from primer.model.provider import HttpConfig, Toolset, ToolsetProviderType, TransportType

if TYPE_CHECKING:
    from primer.access.person import Person


def check_python_toolset(entity: Toolset) -> None:
    """Reject a python toolset whose source cannot register (finding out at call time is too late); it names
    ``field`` and ``lineno``.
    """
    from primer.toolset.python_runner.registration import RegistrationError, register_module

    config = entity.config
    try:
        register_module(config.source, entity.id, config.default_timeout_seconds)
    except RegistrationError as exc:
        raise EntityCheckError(
            "validation", str(exc), code="invalid_python_toolset", field=exc.field, extra={"lineno": exc.lineno},
        ) from exc


def own_python_fields(entity: Toolset, existing: Toolset | None, person: Person | None) -> None:
    """What the server says of a python source, whatever the client sent (mutates ``entity``).

    ``source_version`` moves exactly when the source does, so a parked resume can tell which code it runs, and starts at
    1 when a toolset becomes python. ``needs_confinement`` says that the source is not an admin's.
    """
    config = entity.config
    prior = existing.config if existing is not None and runs_python(existing) else None
    if prior is not None and prior.source == config.source:
        config.source_version, config.needs_confinement = prior.source_version, prior.needs_confinement
        return
    config.needs_confinement = person is None or not person.is_admin
    if existing is not None:
        config.source_version = prior.source_version + 1 if prior is not None else 1


def launches_a_command(entity: Toolset) -> bool:
    """True for an MCP toolset on the ``stdio`` transport: the primer process spawns its ``command`` on the server host."""
    config = entity.config
    return entity.provider == ToolsetProviderType.MCP and getattr(config, "transport", None) == TransportType.STDIO


def _called_urls(entity: Toolset) -> list[str]:
    """The URLs an http / sse MCP toolset makes the server call: its own and a configured OAuth token endpoint."""
    config = entity.config
    if entity.provider != ToolsetProviderType.MCP or getattr(config, "transport", None) not in (TransportType.HTTP, TransportType.SSE):
        return []
    inner = getattr(config, "config", None)
    if not isinstance(inner, HttpConfig):
        return []
    token_endpoint = inner.oauth.token_endpoint if inner.oauth is not None else None
    return [str(inner.url), *([token_endpoint] if token_endpoint else [])]


def targets_an_internal_address(entity: Toolset) -> bool:
    """True for an http / sse MCP toolset with a URL that writes an internal address out (IP literal or ``localhost``),
    an SSRF risk on create, listing and sign-in. A name that RESOLVES internal is caught at connect time;
    ``PRIMER_EGRESS_ALLOW`` opts in.
    """
    return any(url_targets_internal_literal(url) for url in _called_urls(entity))


async def check_mcp_url_resolves_public(entity: Toolset, person) -> None:
    """Refuse a below-admin write that points an http / sse MCP toolset, or its token endpoint, at a name resolving to
    an internal address.

    :func:`targets_an_internal_address` cannot see a name, and an admin-authored toolset is trusted at connect
    time, so this resolves the host once (bounded, off the loop; a failed lookup refuses nothing; admins are
    never resolved). It is a save-time check only. ``person`` is anything with ``is_admin``. Raises
    ``EntityCheckError`` (``forbidden_role``).
    """
    if person.is_admin:
        return
    for url in _called_urls(entity):
        if await url_resolves_internal(url):
            raise EntityCheckError("forbidden", _INTERNAL_URL_REASON, code="forbidden_role")


def runs_python(entity: Toolset) -> bool:
    """True for a python toolset: its source runs on the server host, in a confined child of the API / worker process."""
    return entity.provider == ToolsetProviderType.PYTHON


def _endpoint(entity: Toolset) -> tuple[str, str | None, str | None] | None:
    """Where an http / sse MCP toolset sends its stored secrets (URL, OAuth resource and token
    endpoints), else ``None``.
    """
    config = getattr(entity.config, "config", None)
    if entity.provider != ToolsetProviderType.MCP or not isinstance(config, HttpConfig):
        return None
    oauth = config.oauth
    if oauth is None:
        return (config.url, None, None)
    return (config.url, oauth.resource_uri, oauth.token_endpoint)


def _with_stored_secrets(entity: Toolset, existing: Toolset) -> Toolset | None:
    """A copy of ``entity`` with every served mask replaced by the stored secret, or ``None`` when one cannot be.

    It differs from ``entity`` exactly when a stored secret is kept: ``SecretStr.__eq__`` compares the plaintext.
    """
    restored = entity.model_copy(deep=True)
    try:
        preserve_masked_secrets(restored, existing)
    except PrimerValidationError:
        return None
    return restored


def repoints_stored_secrets(entity: Toolset, existing: Toolset) -> bool:
    """True when an update moves a toolset's endpoint while a secret sent back masked would be
    restored from ``existing``.

    Else a caller who never saw a secret could send it elsewhere by editing only the URL. The mask is restored before
    the endpoints are compared (same origin is not a move); one that cannot be restored counts as a repoint.
    """
    restored = _with_stored_secrets(entity, existing)
    if restored is not None and _endpoint(restored) == _endpoint(existing):
        return False
    return restored != entity


def oauth_settings_changed(entity: Toolset, existing: Toolset) -> bool:
    """Whether an update changes the URL or OAuth block of an OAuth MCP toolset (headers and transport are
    not compared). A mask that cannot be restored counts as changed (fail closed); the write path still
    gives its own refusal.
    """
    existing_config = getattr(existing.config, "config", None)
    if (
        existing.provider != ToolsetProviderType.MCP
        or not isinstance(existing_config, HttpConfig)
        or existing_config.oauth is None
    ):
        return False

    restored = _with_stored_secrets(entity, existing)
    if restored is None:
        return True

    updated_config = getattr(restored.config, "config", None)
    if restored.provider != ToolsetProviderType.MCP or not isinstance(updated_config, HttpConfig):
        return True
    return updated_config.url != existing_config.url or updated_config.oauth != existing_config.oauth


_STDIO_REASON = (
    "Creating or changing an MCP toolset on the stdio transport requires the admin role: it launches a command on the server host. "
    "Use an http or sse MCP toolset, or ask an admin."
)
_PYTHON_NOBODY_REASON = (
    "Creating or changing a python toolset needs a signed-in user: this call acts for nobody. Make it as yourself, or ask an admin."
)
_PYTHON_HOST_REASON = (
    "Creating or changing a python toolset requires the admin role on this server, because it cannot confine the code of a tool: that needs "
    "a Linux kernel with Landlock (5.13 or newer) and the libseccomp library, or macOS. Ask an admin."
)
_INTERNAL_URL_REASON = (
    "Pointing an MCP toolset or its OAuth token endpoint at an internal address (a loopback, link-local, private or cloud-metadata address, or "
    "localhost) requires the admin role: the server would send requests there. Use the address of a public server, or ask an admin."
)
_REPOINT_REASON = (
    "Changing a toolset's URL or OAuth endpoints while keeping its stored secrets requires the admin role, and the stored secrets are kept only "
    "for the same origin (scheme, host and port): re-enter the secrets (headers, OAuth client secret) when changing the URL, or ask an admin."
)
_OAUTH_REASON = (
    "Changing the URL or the OAuth settings of a toolset that signs in with OAuth requires the admin role: every agent that uses it "
    "acts as whoever connected it, and an admin's change signs it out until it is connected again."
)


def _python_admin_reason(person: Person | None) -> str | None:
    """Why ``person`` may not write a python toolset, or ``None``: anybody may, as long as the server confines its code."""
    from primer.toolset.python_runner import runners  # noqa: PLC0415 - only a python toolset needs the runner

    if person is None or person.user_id is None or not person.is_full_user:
        return _PYTHON_NOBODY_REASON
    return None if runners.confines_tools() else _PYTHON_HOST_REASON


def toolset_admin_reason(entity: Toolset, existing: Toolset | None = None, person: Person | None = None) -> str | None:
    """Why writing ``entity`` over ``existing`` is reserved to an admin, or ``None`` when ``person`` may.

    Admin only: a stdio toolset on either side (a command on the server host), an internal-address URL (SSRF), a URL or
    OAuth endpoint change that would carry stored secrets, new OAuth sign-in settings, and the python writes of
    :func:`_python_admin_reason`. A delete is not gated.
    """
    if launches_a_command(entity) or (existing is not None and launches_a_command(existing)):
        return _STDIO_REASON
    if runs_python(entity):
        return _python_admin_reason(person)
    if targets_an_internal_address(entity):
        return _INTERNAL_URL_REASON
    if existing is not None and repoints_stored_secrets(entity, existing):
        return _REPOINT_REASON
    if existing is not None and oauth_settings_changed(entity, existing):
        return _OAUTH_REASON
    return None


#: The body path of the OAuth resource indicator; a refusal names it.
RESOURCE_URI_FIELD = "config.config.oauth.resource_uri"
RESOURCE_URI_PROBLEM = (
    "oauth.resource_uri must be the MCP server's url or a parent of it on the same origin (scheme, host and port), such as the origin itself: "
    "the authorization server mints the token for this resource, and the token is sent to the MCP server, so a resource elsewhere (another "
    "origin, or another path of this one) would ask for another server's token"
)


def check_oauth_resource_uri(entity: Toolset) -> None:
    """Refuse an ``oauth.resource_uri`` that is not the MCP server's URL or a parent of it on its origin.

    The token is minted for the resource and sent to the MCP URL, so any other resource would ask for another server's
    token. Raises ``EntityCheckError`` (``validation``, field :data:`RESOURCE_URI_FIELD`).
    """
    from primer.toolset.oauth.protocol import is_resource_of  # noqa: PLC0415 - the OAuth client pulls in the MCP SDK

    config = getattr(entity.config, "config", None)
    if entity.provider != ToolsetProviderType.MCP or not isinstance(config, HttpConfig) or config.oauth is None:
        return
    resource = config.oauth.resource_uri
    if resource is None:
        return
    if origin_of(resource)[0] != "url" or not is_resource_of(resource, str(config.url)):
        raise EntityCheckError("validation", RESOURCE_URI_PROBLEM, code="invalid_resource_uri", field=RESOURCE_URI_FIELD)


# A tool goes out as ``<toolset_id>__<tool>`` and providers refuse names outside [a-zA-Z0-9_-]{1,64}: 48 leaves 14 for
# the rest. Existing toolsets keep their ids.
TOOLSET_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}")


def check_new_toolset_id(entity: Toolset) -> None:
    """Refuse a NEW toolset whose id would make a tool name the model providers reject. Create doors only."""
    if not TOOLSET_ID_PATTERN.fullmatch(entity.id or ""):
        shown = entity.id if len(entity.id or "") <= 64 else f"{entity.id[:61]}..."
        raise EntityCheckError(
            "validation",
            f"{shown!r} is not a valid toolset id: use 1 to 48 letters, digits, '_' or '-', starting with a letter or digit "
            "(the id is part of every tool name sent to the model)",
            field="id",
        )


def check_toolset_on_create(entity: Toolset, person: Person | None) -> None:
    """The create-time checks a tool can run: id shape, OAuth resource indicator and python source."""
    check_new_toolset_id(entity)
    check_oauth_resource_uri(entity)
    if entity.provider == ToolsetProviderType.PYTHON:
        check_python_toolset(entity)
        own_python_fields(entity, None, person)


def check_toolset_on_update(entity: Toolset, existing: Toolset, person: Person | None) -> None:
    """The update-time checks in the router's order; a python source registers, then the server sets its own fields."""
    check_oauth_resource_uri(entity)
    if entity.provider != ToolsetProviderType.PYTHON:
        return
    check_python_toolset(entity)
    own_python_fields(entity, existing, person)


__all__ = [
    "RESOURCE_URI_FIELD",
    "TOOLSET_ID_PATTERN",
    "check_mcp_url_resolves_public",
    "check_new_toolset_id",
    "check_oauth_resource_uri",
    "check_python_toolset",
    "check_toolset_on_create",
    "check_toolset_on_update",
    "launches_a_command",
    "targets_an_internal_address",
    "oauth_settings_changed",
    "own_python_fields",
    "repoints_stored_secrets",
    "runs_python",
    "toolset_admin_reason",
]
