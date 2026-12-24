"""Vector-store providers: own the shared vector-DB state and hand out ONE :class:`VectorStore`, which dispatches to a
table per ``collection_id``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from primer.int.vector_store import VectorStore


# ---------- Maintenance report ---------------------------------------------


MaintenanceAction = Literal[
    "none",
    "analyze",
    "vacuum_analyze",
    "reindex",
]
"""Actions :meth:`VectorStoreProvider.maintain_indexes` may take per table.

* ``"none"`` -- table is healthy, no work performed.
* ``"analyze"`` -- table needed a planner statistics refresh; cheap,
  non-blocking.
* ``"vacuum_analyze"`` -- table had significant dead-tuple bloat; reclaims
  space and refreshes statistics.
* ``"reindex"`` -- index bloat or large modification volume crossed the
  threshold; backend ran ``REINDEX INDEX CONCURRENTLY`` (non-blocking
  to readers and writers).
"""


class MaintenanceReport(BaseModel):
    """Per-table outcome from one :meth:`VectorStoreProvider.maintain_indexes` run."""

    collection_id: str = Field(
        ...,
        description="Collection whose vector table was inspected.",
    )
    table_name: str = Field(
        ...,
        description="Backend-side table name (sanitised form of the collection id).",
    )
    action: MaintenanceAction = Field(
        ...,
        description="Action that was taken (``'none'`` if no maintenance was needed).",
    )
    n_live_tup: int | None = Field(
        default=None,
        description="Live tuple count observed at analysis time (may be approximate).",
    )
    n_dead_tup: int | None = Field(
        default=None,
        description="Dead tuple count observed at analysis time.",
    )
    n_mod_since_analyze: int | None = Field(
        default=None,
        description="Tuples modified since the last ANALYZE.",
    )
    duration_seconds: float = Field(
        ...,
        ge=0,
        description="Wall-clock time the maintenance action took (0 for ``'none'``).",
    )
    started_at: datetime = Field(
        ...,
        description="UTC instant the analysis began.",
    )
    detail: str | None = Field(
        default=None,
        description=(
            "Free-form note. Populated when an action was skipped or had "
            "an unusual outcome (e.g. 'no HNSW index found')."
        ),
    )


# ---------- Provider ABC --------------------------------------------------


class VectorStoreProvider(ABC):
    """Backend-agnostic lifecycle owner of a :class:`VectorStore`; ``initialize`` opens the pool and installs
    extensions, ``aclose`` closes it.
    """

    @abstractmethod
    async def initialize(self) -> None:
        """Open the pool, install extensions and prepare the schema; idempotent, awaited before the store is used."""

    @abstractmethod
    async def aclose(self) -> None:
        """Release backend resources; idempotent."""

    @abstractmethod
    def get_vector_store(self) -> VectorStore:
        """The provider's single cached :class:`VectorStore`."""

    @abstractmethod
    async def maintain_indexes(self) -> list[MaintenanceReport]:
        """Vacuum, analyze or reindex the managed vector tables as their dead tuples, changes and index growth call for;
        one report per table.

        A failing table is reported and does not abort the run. Run by hand or on ``reindex_cron``.
        """
