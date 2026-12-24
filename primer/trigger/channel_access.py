"""Read on the channel a channel trigger fires from, required of whoever saves the trigger or binds a subscription to it.

A channel the person holds no level on answers as a missing one; a provider-wide config (no ``channel_id``) is admin-only.
Every save door calls this: the bind-time check is the only gate, the event dispatcher checks nothing.
"""

from __future__ import annotations

from typing import Any

from primer.access.person import Person
from primer.access.policy import require
from primer.model.access import AccessLevel
from primer.model.channel import Channel
from primer.model.except_ import AccessDeniedError, NotFoundError
from primer.model.trigger import ChannelTriggerConfig


async def require_channel_trigger_access(sp: Any, person: Person, config: Any) -> None:
    """Refuse a channel trigger the person may not save (P3 Decision 5); a no-op for every other config kind."""
    if not isinstance(config, ChannelTriggerConfig):
        return
    if config.channel_id is None:
        # Provider-wide: it would listen to every channel the provider has, so only an admin may save it.
        if not person.is_admin:
            raise AccessDeniedError(
                "a channel trigger without a channel_id is admin-only"
            )
        return
    channel = await sp.get_storage(Channel).get(config.channel_id)
    if channel is None:
        raise NotFoundError(f"Channel {config.channel_id!r} does not exist")
    require(person, channel.access, AccessLevel.READ, what=f"Channel {config.channel_id!r}")
    # The saver must also be able to use the channel's provider, else the channel reads as missing.
    from primer.channel.checks import channel_for_binding

    if await channel_for_binding(sp, person, config.channel_id) is None:
        raise NotFoundError(f"Channel {config.channel_id!r} does not exist")
