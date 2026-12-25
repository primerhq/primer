"""Factory that builds the :class:`ClaimEngine` matching the bus type: an in-memory bus gets ``InMemoryClaimEngine``,
any other bus ``PostgresClaimEngine``, as :class:`primer.coordinator.factory.CoordinatorFactory` selects.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from primer.bus.in_memory import InMemoryEventBus
from primer.claim.adapters.sessions import SessionClaimAdapter
from primer.claim.adapters.tool_calls import ToolCallClaimAdapter
from primer.claim.adapters.triggers import TriggerClaimAdapter
from primer.claim.in_memory import InMemoryClaimEngine
from primer.int.claim import ClaimKind
from primer.int.event_bus import EventBus

if TYPE_CHECKING:
    from primer.api.registries.workspace_registry import WorkspaceRegistry
    from primer.int.claim import ClaimEngine
    from primer.int.storage_provider import StorageProvider


class ClaimEngineFactory:
    @staticmethod
    def create(
        *,
        storage_provider: "StorageProvider",
        event_bus: EventBus,
        workspace_registry: "WorkspaceRegistry | None" = None,
    ) -> "ClaimEngine":
        """Build a ClaimEngine and the four standard adapters.

        :class:`~primer.bus.in_memory.InMemoryEventBus` selects the in-memory engine (no pool needed); any other bus
        selects :class:`~primer.claim.postgres.PostgresClaimEngine`, which requires ``storage_provider.pool`` and
        ``storage_provider.leases_table``. ``workspace_registry`` turns on :class:`SessionClaimAdapter`'s terminal-error
        write (pass the registry turns run with); ``None`` writes none.
        """
        from primer.claim.adapters.collection_sync import CollectionSyncClaimAdapter
        from primer.model.workspace_session import WorkspaceSession
        from primer.model.tool_call_task import ToolCallTask
        from primer.model.trigger import Trigger
        from primer.model.collection import Collection

        adapters = {
            ClaimKind.SESSION: SessionClaimAdapter(
                session_storage=storage_provider.get_storage(WorkspaceSession),
                workspace_registry=workspace_registry,
                event_bus=event_bus,
                task_storage=storage_provider.get_storage(ToolCallTask),
            ),
            ClaimKind.TRIGGER: TriggerClaimAdapter(
                storage=storage_provider.get_storage(Trigger),
            ),
            ClaimKind.TOOL_CALL: ToolCallClaimAdapter(
                task_storage=storage_provider.get_storage(ToolCallTask),
                session_storage=storage_provider.get_storage(WorkspaceSession),
            ),
            ClaimKind.COLLECTION_SYNC: CollectionSyncClaimAdapter(
                storage=storage_provider.get_storage(Collection),
            ),
        }

        if isinstance(event_bus, InMemoryEventBus):
            engine: "ClaimEngine" = InMemoryClaimEngine(adapters=adapters)
        else:
            from primer.claim.postgres import PostgresClaimEngine

            engine = PostgresClaimEngine(
                storage_provider=storage_provider,
                adapters=adapters,
            )

        # The engine imports no worker code (``durably_mark_session_resumable`` is in primer.session.yields): the
        # factory closes over the session storage and this SAME engine and hands it a plain callable, invoked strictly
        # AFTER a release's transaction commits (see PostReleaseWake).
        session_storage = storage_provider.get_storage(WorkspaceSession)
        task_storage = storage_provider.get_storage(ToolCallTask)

        async def _wake_session_on_tool_wait_ready(signal) -> None:
            from primer.claim.tool_wait_reconcile import (
                verify_and_mark_batch_resumable,
            )

            await verify_and_mark_batch_resumable(
                session_id=signal.session_id,
                session_storage=session_storage,
                task_storage=task_storage,
                engine=engine,
                source="hook",
                signal=signal,
            )

        engine.bind_post_release_hook(_wake_session_on_tool_wait_ready)
        return engine
