"""Concrete VectorStore implementations: each subclasses :class:`primer.int.VectorStoreProvider` and exposes a single
:class:`primer.int.VectorStore` handle managing per-collection vector tables.
"""

from primer.vector.factory import VectorStoreProviderFactory
from primer.vector.pgvector import PgVectorStore, PgVectorStoreProvider
from primer.vector.pgvectorscale import (
    PgVectorScaleStore,
    PgVectorScaleStoreProvider,
)


__all__ = [
    "PgVectorScaleStore",
    "PgVectorScaleStoreProvider",
    "PgVectorStore",
    "PgVectorStoreProvider",
    "VectorStoreProviderFactory",
]
