"""Storage providers: own the shared backend state and hand out model-bound :class:`Storage` handles, cached per model
class.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import TYPE_CHECKING, TypeVar

from primer.int.storage import Storage
from primer.model.common import Identifiable
from primer.model.system_state import SystemState


if TYPE_CHECKING:
    from primer.int.document_content import DocumentContentStore
    from primer.int.event_store import EventStore


ModelT = TypeVar("ModelT", bound=Identifiable)


class StorageProvider(ABC):
    """Backend-agnostic factory for :class:`Storage` handles; ``initialize`` opens the pool and migrates, ``aclose``
    tears it down.
    """

    def locking_transaction(self, *, models: tuple[type[Identifiable], ...]):
        """An opt-in atomic model transaction yielding a ``conn`` token; declare every touched model and pass the token
        to every read and write.

        Under it call no external service or other connection, never nest, never blindly retry a failed commit
        (docs/dev/architecture/storage.md).
        """
        raise NotImplementedError("transactional row locking is unsupported")

    @abstractmethod
    async def initialize(self) -> None:
        """Open the pool and run schema setup; idempotent, and awaited before a handle is used."""

    @abstractmethod
    async def aclose(self) -> None:
        """Release backend resources; idempotent, a no-op if never initialised."""

    @abstractmethod
    def get_storage(self, model_class: type[ModelT]) -> Storage[ModelT]:
        """The cached handle for ``model_class``; tables are created on first write, so force setup from ``initialize``
        if needed.
        """

    @abstractmethod
    def get_content_store(self) -> "DocumentContentStore":
        """Return the document content-store handle, sharing this provider's
        backend connection/pool. Holds document bodies in the primary DB."""

    @abstractmethod
    def get_event_store(self) -> "EventStore":
        """The platform event log store, sharing this provider's connection pool."""

    @abstractmethod
    async def get_system_state(self) -> SystemState:
        """The singleton row, inserted by :meth:`initialize`, so it never raises ``NotFoundError``."""

    async def ping(self) -> None:
        """Round-trip the database, raising if it cannot answer (override with ``SELECT 1``; the default reads
        ``system_state``).
        """
        await self.get_system_state()

    @abstractmethod
    async def set_default_agent_id(self, agent_id: str | None) -> None:
        """The agent a binding-less session create resolves to; ``None`` means such a create is rejected."""

    @abstractmethod
    async def set_default_workspace_id(self, workspace_id: str | None) -> None:
        """The default workspace (prime); readers go through ``resolve_default_workspace_id``, never this column."""

    @abstractmethod
    async def set_bootstrap_completed(self, ts: datetime) -> None:
        """Stamp ``bootstrap_completed_at``; calling again overwrites it."""

    @abstractmethod
    def migration_lock(self) -> AbstractAsyncContextManager[None]:
        """The cross-process lock the migration chain runs under: waiters then re-read ``schema_version``. Released on
        every exit path.
        """

    @abstractmethod
    async def set_schema_version(
        self, version: int, *, migrated_at: datetime | None = None,
    ) -> None:
        """Stamp ``schema_version`` (migrations 1..N applied) after each commit, so a crashed chain resumes; it never
        lowers the stored version.
        """

    @abstractmethod
    async def set_session_secret(self, secret: str) -> None:
        """Persist the cookie-signing secret only when none is stored, so processes booting together keep the first."""

    @abstractmethod
    async def set_sso_jit_enabled(self, enabled: bool) -> None:
        """Persist the SSO JIT-provisioning master switch on the singleton row."""

    @abstractmethod
    async def set_sso_default_access(self, access: str | None) -> None:
        """Persist the default role for JIT-provisioned SSO users on the singleton row."""
