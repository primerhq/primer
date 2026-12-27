"""Who may USE a collection's search providers (embedding, vector store and, optionally, cross-encoder). The owner who
enables search must be able to use all of them, and so must every person who searches. A provider the person holds no
use grant on, and that is not public, is unusable; admins use any. The owner's check covers indexing.
"""

from __future__ import annotations

from typing import Any

from primer.access.person import Person
from primer.access.policy import level_of
from primer.model.collection import Collection, CollectionSearchConfig
from primer.model.providers.cross_encoder import CrossEncoderProvider
from primer.model.providers.embedding import EmbeddingProvider
from primer.model.providers.vector import SemanticSearchProvider
from primer.model.user import User


def search_providers(cfg: CollectionSearchConfig) -> list[tuple[type, str]]:
    """The providers ``cfg`` names, as (model class, id)."""
    refs: list[tuple[type, str]] = [
        (EmbeddingProvider, cfg.embedder.provider_id),
        (SemanticSearchProvider, cfg.vector_store_provider_id),
    ]
    if cfg.cross_encoder is not None:
        refs.append((CrossEncoderProvider, cfg.cross_encoder.provider_id))
    return refs


async def unusable_search_provider(storage_provider: Any, person: Person, cfg: CollectionSearchConfig) -> tuple[type, str] | None:
    """The first provider of ``cfg`` (model class and id) that exists but that ``person`` may not use, else ``None``. A
    missing provider is not this check's: the existing not-registered answers cover it.
    """
    for model, provider_id in search_providers(cfg):
        row = await storage_provider.get_storage(model).get(provider_id)
        if row is not None and level_of(person, row.access) is None:
            return model, provider_id
    return None


async def owners_may_use(storage_provider: Any, collection: Collection) -> bool:
    """Whether some owner of ``collection`` may use every provider its search names: indexing spends them on the owners'
    behalf. A defence behind the check made when search is enabled. A collection with no owner passes.
    """
    if collection.search is None or not collection.access.owners:
        return True
    users = storage_provider.get_storage(User)
    for user_id in collection.access.owners:
        user = await users.get(user_id)
        if user is not None and await unusable_search_provider(storage_provider, Person(user_id, user.role), collection.search) is None:
            return True
    return False


__all__ = ["owners_may_use", "search_providers", "unusable_search_provider"]
