"""Spec 5.7: a secret change refreshes every build that references it.

Updating, deleting or changing the access of a secret drops every cached build of every row whose
credential field names it, so the next build resolves again (and fails closed when the secret is
gone or no longer usable); on a rename, the old and the new name both drop the builds. A referrer
user who is disabled, deleted or demoted drops the builds that recorded them as ``secret_referrer``
(spec 5.3's fail-closed must not wait for a cache to expire). The scan is the shared
:func:`~primer.secret.usage.rows_referencing` / :func:`~primer.secret.usage.rows_with_referrer`,
and the drop is each registry's own invalidation (the bus-publishing one when the lifespan bound
the bus, the local evict otherwise), so the cache is dropped in every process.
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
    """Drop the cached build of every row whose credential field names one of ``names`` (spec 5.7).

    ``names`` are the secret's name as stored (a rename passes the old and the new). A registry of
    ``None`` (an unwired install or a test that mounted only some of them) drops nothing for its
    kinds, and a kind whose builds are not cached (a template, an OIDC provider, a trigger,
    a workspace) resolves per use and has nothing to drop.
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
    """Drop the cached build of every row that recorded ``user_id`` as its ``secret_referrer`` (spec 5.3)."""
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
            # workspace_templates, oidc_providers, triggers and workspaces cache nothing a drop
            # could reach. The first three resolve per use. A workspace's resolved env lives only
            # in the live instance it was created with (a container or a pod keeps its own env),
            # and the re-attach (get_workspace) re-resolves it on every call, so the next attach
            # picks up the change and a drop has nothing to evict.
