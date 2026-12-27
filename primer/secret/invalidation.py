"""A secret change drops every cached build that names it, so the next build resolves again and fails closed.

A rename drops the old and new names; a referrer who is disabled, deleted or demoted drops what recorded them. Each
registry's own invalidation is used, so every process drops it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from primer.secret.usage import rows_referencing, rows_with_referrer

__all__ = ["drop_builds", "invalidate_referrer_builds", "invalidate_secret_builds", "registries_of"]

#: Row kind -> (the registry's ``app.state`` name, the method that drops one row). Every other kind (templates, OIDC
#: providers, triggers, a workspace's env) resolves per use or per attach, so nothing is cached to drop.
_BUILDS: dict[str, tuple[str, str]] = {
    "llm_providers": ("provider_registry", "invalidate_llm"),
    "embedding_providers": ("provider_registry", "invalidate_embedder"),
    "cross_encoder_providers": ("provider_registry", "invalidate_cross_encoder"),
    "toolsets": ("provider_registry", "invalidate_toolset"),
    "channels": ("channel_registry", "changed"),
    "channel_providers": ("channel_registry", "changed"),
    "web_search_providers": ("web_search_registry", "invalidate"),
    "web_fetch_providers": ("web_fetch_registry", "invalidate"),
    "artifact_storage_providers": ("artifact_storage_registry", "invalidate"),
    "workspace_providers": ("workspace_registry", "invalidate"),
    "semantic_search_providers": ("semantic_search_registry", "invalidate"),
    "stt_providers": ("stt_registry", "invalidate"),
    "tts_providers": ("tts_registry", "invalidate"),
}


def registries_of(state: Any) -> dict[str, Any]:
    """The registries a secret change evicts from, by their ``app.state`` names; ``None`` where one is not built."""
    return {name: getattr(state, name, None) for name, _method in _BUILDS.values()}


async def invalidate_secret_builds(names: Iterable[str], *, storage_provider: Any, **registries: Any) -> None:
    """Drop the cached build of every row naming one of ``names`` (a rename passes both). A missing registry drops
    nothing.
    """
    usages = []
    for name in dict.fromkeys(names):
        usages.extend(await rows_referencing(name, storage_provider=storage_provider, person=None))
    by_kind: dict[str, set[str]] = {}
    for u in usages:
        by_kind.setdefault(u.kind, set()).add(u.id)
    await drop_builds(by_kind, **registries)


async def invalidate_referrer_builds(user_id: str, *, storage_provider: Any, **registries: Any) -> None:
    """Drop the cached builds that recorded ``user_id`` as their ``secret_referrer``."""
    await drop_builds(await rows_with_referrer(user_id, storage_provider=storage_provider), **registries)


async def drop_builds(by_kind: Mapping[str, Iterable[str]], **registries: Any) -> None:
    """One registry call per kind per row, the same invalidation the row's own write cascade runs."""
    from primer.int.coordinator import InvalidationTopic

    topics = {"channels": InvalidationTopic.CHANNEL, "channel_providers": InvalidationTopic.CHANNEL_PROVIDER}
    for kind, ids in by_kind.items():
        if kind not in _BUILDS:
            continue
        name, method = _BUILDS[kind]
        registry = registries.get(name)
        if registry is None:
            continue
        for eid in sorted(ids):
            args = (topics[kind], eid) if kind in topics else (eid,)
            await getattr(registry, method)(*args)
