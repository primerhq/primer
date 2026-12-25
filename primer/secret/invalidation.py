"""A secret change drops every cached build that names it, so the next build resolves again and fails closed.

A rename drops the old and new names; a referrer who is disabled, deleted or demoted drops what recorded them. Each
registry's own invalidation is used, so every process drops it.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from primer.secret.usage import rows_referencing, rows_with_referrer

__all__ = ["invalidate_referrer_builds", "invalidate_secret_builds"]


async def invalidate_secret_builds(
    names: Iterable[str],
    *,
    storage_provider: Any,
    provider_registry: Any | None = None,
    channel_registry: Any | None = None,
    web_search_registry: Any | None = None,
    web_fetch_registry: Any | None = None,
    artifact_storage_registry: Any | None = None,
    workspace_registry: Any | None = None,
) -> None:
    """Drop the cached build of every row naming one of ``names`` (a rename passes both). A ``None`` registry drops
    nothing, and kinds that resolve per use have nothing to drop.
    """
    usages = []
    for name in dict.fromkeys(names):
        usages.extend(await rows_referencing(name, storage_provider=storage_provider, person=None))
    by_kind: dict[str, set[str]] = {}
    for u in usages:
        by_kind.setdefault(u.kind, set()).add(u.id)
    await _drop(by_kind, provider_registry=provider_registry, channel_registry=channel_registry,
                web_search_registry=web_search_registry, web_fetch_registry=web_fetch_registry,
                artifact_storage_registry=artifact_storage_registry, workspace_registry=workspace_registry)


async def invalidate_referrer_builds(
    user_id: str,
    *,
    storage_provider: Any,
    provider_registry: Any | None = None,
    channel_registry: Any | None = None,
    web_search_registry: Any | None = None,
    web_fetch_registry: Any | None = None,
    artifact_storage_registry: Any | None = None,
    workspace_registry: Any | None = None,
) -> None:
    """Drop the cached builds that recorded ``user_id`` as their ``secret_referrer``."""
    await _drop(await rows_with_referrer(user_id, storage_provider=storage_provider),
                provider_registry=provider_registry, channel_registry=channel_registry,
                web_search_registry=web_search_registry, web_fetch_registry=web_fetch_registry,
                artifact_storage_registry=artifact_storage_registry, workspace_registry=workspace_registry)


async def _drop(
    by_kind: dict[str, set[str]],
    *,
    provider_registry: Any | None,
    channel_registry: Any | None,
    web_search_registry: Any | None,
    web_fetch_registry: Any | None,
    artifact_storage_registry: Any | None,
    workspace_registry: Any | None,
) -> None:
    """One registry call per kind per row, the same invalidation the row's own write cascade runs."""
    from primer.int.coordinator import InvalidationTopic

    for kind, ids in by_kind.items():
        for eid in sorted(ids):
            if kind == "llm_providers" and provider_registry is not None:
                await provider_registry.invalidate_llm(eid)
            elif kind == "embedding_providers" and provider_registry is not None:
                await provider_registry.invalidate_embedder(eid)
            elif kind == "cross_encoder_providers" and provider_registry is not None:
                await provider_registry.invalidate_cross_encoder(eid)
            elif kind == "toolsets" and provider_registry is not None:
                await provider_registry.invalidate_toolset(eid)
            elif kind == "channels" and channel_registry is not None:
                await channel_registry.changed(InvalidationTopic.CHANNEL, eid)
            elif kind == "channel_providers" and channel_registry is not None:
                await channel_registry.changed(InvalidationTopic.CHANNEL_PROVIDER, eid)
            elif kind == "web_search_providers" and web_search_registry is not None:
                await web_search_registry.invalidate(eid)
            elif kind == "web_fetch_providers" and web_fetch_registry is not None:
                await web_fetch_registry.invalidate(eid)
            elif kind == "artifact_storage_providers" and artifact_storage_registry is not None:
                await artifact_storage_registry.invalidate(eid)
            elif kind == "workspace_providers" and workspace_registry is not None:
                await workspace_registry.invalidate(eid)
            # Templates, OIDC providers and triggers resolve per use, and a workspace's env lives in its instance (a
            # re-attach resolves it again), so there is nothing to evict for them.
