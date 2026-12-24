"""Pre-write checks for Channel and ChannelProvider, shared by the REST router and the system tools.

A channel's provider must exist with the same platform, and ``(provider_id, external_id)`` belongs to one channel:
each adapter registers its route by external id, so a second row would take it over and closing either drops it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from primer.access.person import Person
from primer.access.policy import level_of
from primer.common.entity_checks import EntityCheckError
from primer.model.channel import Channel, ChannelProvider, channel_token_problem
from primer.model.common import refuse_served_masks
from primer.model.except_ import ValidationError
from primer.model.storage import OffsetPage
from primer.storage.q import Q

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider


def _platform(value: object) -> object:
    """A platform as the text a message shows (the enum's value, not its repr)."""
    return getattr(value, "value", value)


async def _stored_provider(
    entity: Channel, storage_provider: "StorageProvider", person: Person | None = None,
) -> ChannelProvider:
    """The provider the channel names; for a ``person`` without a use grant on it, it reads as missing."""
    provider = await storage_provider.get_storage(ChannelProvider).get(entity.provider_id)
    if provider is not None and person is not None and level_of(person, provider.access) is None:
        provider = None
    if provider is None:
        raise EntityCheckError("validation", f"ChannelProvider {entity.provider_id!r} does not exist")
    return provider


def _check_platform_matches(entity: Channel, provider: ChannelProvider) -> None:
    """The channel's declared platform must be the platform of the provider row it names."""
    if entity.provider != provider.provider:
        raise EntityCheckError(
            "validation",
            f"platform {_platform(entity.provider)!r} does not match ChannelProvider {entity.provider_id!r}, "
            f"which is a {_platform(provider.provider)!r} provider",
            field="provider",
        )


async def channel_for_binding(storage_provider: "StorageProvider", person: Person, channel_id: str) -> Channel | None:
    """The channel ``person`` may bind (reply binding, channel trigger), else ``None``.

    It needs a level on the channel and use of its provider; without that it reads as missing. Admins bind any channel.
    """
    channel = await storage_provider.get_storage(Channel).get(channel_id)
    if channel is None or level_of(person, channel.access) is None:
        return None
    provider = await storage_provider.get_storage(ChannelProvider).get(channel.provider_id)
    if provider is not None and level_of(person, provider.access) is None:
        return None
    return channel


async def check_channel_on_create(
    entity: Channel, *, storage_provider: "StorageProvider", person: Person | None = None,
) -> None:
    """Check provider existence, platform match and pair uniqueness, in that order; defaults ``entity.provider`` in place."""
    provider = await _stored_provider(entity, storage_provider, person)
    if entity.provider is None:
        object.__setattr__(entity, "provider", provider.provider)
    _check_platform_matches(entity, provider)
    await _refuse_if_pair_taken(entity, storage_provider)


async def _refuse_if_pair_taken(
    entity: Channel, storage_provider: "StorageProvider", *, ignore_id: str | None = None,
) -> None:
    """``(provider_id, external_id)`` belongs to one channel; ``ignore_id`` (the row being replaced) may keep its pair.

    Two rows are fetched so that row cannot hide another holder.
    """
    page = await storage_provider.get_storage(Channel).find(
        Q(Channel)
        .where("provider_id", entity.provider_id)
        .where("external_id", entity.external_id)
        .build(),
        OffsetPage(offset=0, length=2),
    )
    holder = next((row for row in page.items if row.id != ignore_id), None)
    if holder is not None:
        raise EntityCheckError(
            "conflict",
            f"Channel with provider_id={entity.provider_id!r}, "
            f"external_id={entity.external_id!r} already exists "
            f"(id={holder.id!r})",
        )


async def check_channel_on_update(
    entity: Channel, *, storage_provider: "StorageProvider", person: Person | None = None, existing: Channel | None = None,
) -> None:
    """The create checks for a replace: the row is rewritten whole and never conflicts with itself."""
    # A provider the channel already names is not re-checked for use (the binder was checked when it was bound; the run-time checks protect
    # every user): only a provider the update ADDS is asked as the saver.
    asked = None if existing is not None and existing.provider_id == entity.provider_id else person
    provider = await _stored_provider(entity, storage_provider, asked)
    _check_platform_matches(entity, provider)
    await _refuse_if_pair_taken(entity, storage_provider, ignore_id=entity.id)


def check_channel_provider_secrets(entity: ChannelProvider) -> None:
    """Refuse secrets that may not be stored; on an update, run it AFTER the served masks were restored.

    Whatever is still a mask then would be stored as the secret, and each token must pass its platform's rule. Each
    refusal names its field (``config.<name>``).
    """
    config = entity.config
    for name in type(config).model_fields:
        try:
            # A one-key mapping, so that the refusal's message names the field (a bare secret would be called "secret").
            refuse_served_masks({name: getattr(config, name, None)})
        except ValidationError as exc:
            raise EntityCheckError("validation", exc.message, field=f"config.{name}") from None
    try:
        refuse_served_masks(entity)  # anything outside the config (nothing today)
    except ValidationError as exc:
        raise EntityCheckError("validation", exc.message) from None
    found = channel_token_problem(config)
    if found is not None:
        name, message = found
        raise EntityCheckError("validation", message, field=f"config.{name}")


__all__ = ["channel_for_binding", "check_channel_on_create", "check_channel_on_update", "check_channel_provider_secrets"]
