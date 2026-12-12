"""Ordered, idempotent, backend-agnostic data migrations.

Primer's entity storage is schemaless JSONB with per-model tables created
lazily on first handle use, so there is no DDL to version. What does need
versioning is the SHAPE of the data inside those tables: renaming a field,
splitting one entity into two, moving a value from one row to another.

Three properties make this safe without a heavyweight migration framework:

* **Backend-agnostic.** Migrations operate through ``Storage[T]`` handles,
  never raw SQL, so Postgres and SQLite behave identically with no
  duplicated statements. The cost is paged reads plus per-row updates,
  which is irrelevant at the scale of providers, agents, and collections.
* **Idempotent.** Every migration is get-then-create, so a process death
  mid-run re-runs harmlessly on the next boot.
* **Forward-only.** ``schema_version`` is stamped after each migration
  commits, so a crash resumes from the last completed version. Downgrades
  are not attempted; see :func:`run_migrations`.

``SystemState.schema_version = N`` means migrations 1..N have been applied.
The field defaults to ``1``, which correctly describes every install that
predates this module (see :mod:`~primer.storage.migrations.m001_document_content`).

To add a migration: create ``mNNN_<slug>.py`` exposing a class satisfying
:class:`Migration`, then append an instance to :data:`MIGRATIONS`. The
contract test in ``tests/storage/test_migrations.py`` pins that versions
stay contiguous and unique.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable

from primer.int.storage_provider import StorageProvider
from primer.storage.migrations.m001_document_content import M001DocumentContent
from primer.storage.migrations.m002_model_profiles import M002ModelProfiles
from primer.storage.migrations.m003_session_cutover import M003SessionCutover
from primer.storage.migrations.m004_document_slugs import M004DocumentSlugs
from primer.storage.migrations.m005_document_directories import (
    M005DocumentDirectories,
)
from primer.storage.migrations.m006_unified_search_grants import (
    M006UnifiedSearchGrants,
)
from primer.storage.migrations.m007_aggregated_model_profiles import (
    M007AggregatedModelProfiles,
)
from primer.storage.migrations.m008_embedding_provider_repair import (
    M008EmbeddingProviderRepair,
)
from primer.storage.migrations.m009_docker_template_runtime_image import (
    M009DockerTemplateRuntimeImage,
)
from primer.storage.migrations.m010_default_workspace import M010DefaultWorkspace
from primer.storage.migrations.m011_seeded_agents_core_kit import (
    M011SeededAgentsCoreKit,
)
from primer.storage.migrations.m012_workspace_template_snapshots import (
    M012WorkspaceTemplateSnapshots,
)
from primer.storage.migrations.m013_hnsw_ef_search_default import (
    M013HnswEfSearchDefault,
)
from primer.storage.migrations.m014_approval_twin_policies import (
    M014ApprovalTwinPolicies,
)
from primer.storage.migrations.m015_seeded_agents_v3 import M015SeededAgentsV3
from primer.storage.migrations.m016_admin_run_gates import M016AdminRunGates
from primer.storage.migrations.m017_orphan_mcp_oauth_rows import (
    M017OrphanMcpOAuthRows,
)
from primer.storage.migrations.m018_ungate_list_python_tools import (
    M018UngateListPythonTools,
)
from primer.storage.migrations.m019_drop_chat_relay_mode import M019DropChatRelayMode
from primer.storage.migrations.m020_harness_policy_rekey import (
    M020HarnessPolicyRekey,
)
from primer.storage.migrations.m021_entity_ownership import M021EntityOwnership
from primer.storage.migrations.m022_workspace_ownership import (
    M022WorkspaceOwnership,
)
from primer.storage.migrations.m023_admin_default_workspace import (
    M023AdminDefaultWorkspace,
)
from primer.storage.migrations.m024_cross_workspace_list_field import (
    M024CrossWorkspaceListField,
)
from primer.storage.migrations.m025_collection_ownership import (
    M025CollectionOwnership,
)
from primer.storage.migrations.m026_trigger_ownership import M026TriggerOwnership
from primer.storage.migrations.m027_harness_ownership import (
    M027HarnessOwnership,
)
from primer.storage.migrations.m028_infrastructure_public import (
    M028InfrastructurePublic,
)
from primer.storage.migrations.m029_mcp_oauth_per_user import M029McpOAuthPerUser
from primer.storage.migrations.m030_seeded_agents_v4 import M030SeededAgentsV4
from primer.storage.migrations.m031_webhook_delivery_timestamps import (
    M031WebhookDeliveryTimestamps,
)
from primer.storage.migrations.m032_mcp_exposure_mode import M032McpExposureMode
from primer.storage.migrations.m033_internal_collections_admin_gates import (
    M033InternalCollectionsAdminGates,
)
from primer.storage.migrations.m034_seeded_agents_v5 import M034SeededAgentsV5
from primer.storage.migrations.m035_workspace_publish_gate import M035WorkspacePublishGate
from primer.storage.migrations.m036_default_gates_disabled import M036DefaultGatesDisabled
from primer.storage.migrations.m037_drop_read_doc_content import M037DropReadDocContent
from primer.storage.migrations.m038_rename_operator_to_primer import M038RenameOperatorToPrimer
from primer.storage.migrations.m039_primer_carry_forward import M039PrimerCarryForward
from primer.storage.migrations.m040_seeded_agents_soft_compaction import (
    M040SeededAgentsSoftCompaction,
)
from primer.storage.migrations.m041_primer_diagnose_and_repair import (
    M041PrimerDiagnoseAndRepair,
)
from primer.storage.migrations.m042_retire_specialist_agents import (
    M042RetireSpecialistAgents,
)
from primer.storage.migrations.m043_primer_long_horizon import (
    M043PrimerLongHorizon,
)
from primer.storage.migrations.m044_primer_prompt_rewrite import (
    M044PrimerPromptRewrite,
)
from primer.storage.migrations.m045_primer_report_back import (
    M045PrimerReportBack,
)
from primer.storage.migrations.m046_primer_concise import (
    M046PrimerConcise,
)
from primer.storage.migrations.m047_primer_waits import (
    M047PrimerWaits,
)
from primer.storage.migrations.m048_primer_principles import (
    M048PrimerPrinciples,
)
from primer.storage.migrations.m049_primer_kept_workspaces import (
    M049PrimerKeptWorkspaces,
)

logger = logging.getLogger(__name__)


@runtime_checkable
class Migration(Protocol):
    """One versioned, idempotent transformation of stored data."""

    version: int
    description: str

    async def apply(self, sp: StorageProvider) -> None:
        """Transform stored rows. Must be safe to run more than once."""
        ...


#: Ordered registry. Index position is not significant; ``version`` is.
MIGRATIONS: tuple[Migration, ...] = (
    M001DocumentContent(),
    M002ModelProfiles(),
    M003SessionCutover(),
    M004DocumentSlugs(),
    M005DocumentDirectories(),
    M006UnifiedSearchGrants(),
    M007AggregatedModelProfiles(),
    M008EmbeddingProviderRepair(),
    M009DockerTemplateRuntimeImage(),
    M010DefaultWorkspace(),
    M011SeededAgentsCoreKit(),
    M012WorkspaceTemplateSnapshots(),
    M013HnswEfSearchDefault(),
    M014ApprovalTwinPolicies(),
    M015SeededAgentsV3(),
    M016AdminRunGates(),
    M017OrphanMcpOAuthRows(),
    M018UngateListPythonTools(),
    M019DropChatRelayMode(),
    M020HarnessPolicyRekey(),
    M021EntityOwnership(),
    M022WorkspaceOwnership(),
    M023AdminDefaultWorkspace(),
    M024CrossWorkspaceListField(),
    M025CollectionOwnership(),
    M026TriggerOwnership(),
    M027HarnessOwnership(),
    M028InfrastructurePublic(),
    M029McpOAuthPerUser(),
    M030SeededAgentsV4(),
    M031WebhookDeliveryTimestamps(),
    M032McpExposureMode(),
    M033InternalCollectionsAdminGates(),
    M034SeededAgentsV5(),
    M035WorkspacePublishGate(),
    M036DefaultGatesDisabled(),
    M037DropReadDocContent(),
    M038RenameOperatorToPrimer(),
    M039PrimerCarryForward(),
    M040SeededAgentsSoftCompaction(),
    M041PrimerDiagnoseAndRepair(),
    M042RetireSpecialistAgents(),
    M043PrimerLongHorizon(),
    M044PrimerPromptRewrite(),
    M045PrimerReportBack(),
    M046PrimerConcise(),
    M047PrimerWaits(),
    M048PrimerPrinciples(),
    M049PrimerKeptWorkspaces(),
)

#: Highest version this build knows how to apply.
LATEST_VERSION: int = len(MIGRATIONS)


async def is_fresh_install(sp: StorageProvider) -> bool:
    """Whether the database is a new install with nothing to migrate, decided from what it holds.

    The bootstrap marker alone cannot say: it stays empty on an install booted with ``auto_bootstrap: false`` and on one whose first bootstrap had errors,
    and treating those as fresh stamped the latest version over migrations they had never run (core review finding 5). An install is fresh only when
    no boot ever stamped a migration (``last_migration_at``), the bootstrap never completed, and none of the user-reachable entity tables holds a row.
    """
    from primer.model.api_token import ApiToken
    from primer.model.agent import Agent
    from primer.model.channel import Channel
    from primer.model.collection import Collection, Document
    from primer.model.graph import Graph
    from primer.model.providers.toolset import Toolset
    from primer.model.storage import CursorPage
    from primer.model.trigger import Trigger
    from primer.model.user import User
    from primer.model.webhook_delivery import WebhookDelivery
    from primer.model.workspace import Workspace, WorkspaceTemplate
    from primer.model.workspace_session import WorkspaceSession

    state = await sp.get_system_state()
    if state.bootstrap_completed_at is not None or state.last_migration_at is not None:
        return False
    for model in (
        User,
        Agent,
        Graph,
        Toolset,
        Collection,
        Document,
        Workspace,
        WorkspaceSession,
        WorkspaceTemplate,
        Channel,
        Trigger,
        WebhookDelivery,
        ApiToken,
    ):
        # find, not list: boot recovery pins that session reads go through find (index-friendly), and a cursor page needs no COUNT.
        page = await sp.get_storage(model).find(None, CursorPage(length=1))
        if page.items:
            return False
    return True


async def run_migrations(
    sp: StorageProvider, *, is_fresh_install: bool,
) -> int:
    """Apply every migration newer than the stored ``schema_version``.

    A fresh install has no rows to transform, so it baselines straight to
    :data:`LATEST_VERSION` rather than running the chain against an empty
    database. ``is_fresh_install`` is decided by the caller with
    :func:`is_fresh_install` (from the data, not the bootstrap marker alone).

    When the database reports a version NEWER than this build understands,
    the runner logs a warning and returns without touching anything. Primer
    has no down-migration story, and guessing at one would be worse than
    refusing: the operator is running old code against a newer database and
    needs to know that, not have it silently half-handled.

    The chain runs under :meth:`StorageProvider.migration_lock`, and the
    version is read inside it: a process that waited while another applied
    the chain finds nothing left to do (GR-1).

    Returns the resulting schema version.
    """
    async with sp.migration_lock():
        return await _run_locked(sp, is_fresh_install=is_fresh_install)


async def _run_locked(sp: StorageProvider, *, is_fresh_install: bool) -> int:
    state = await sp.get_system_state()
    current = state.schema_version or 0

    if is_fresh_install:
        await sp.set_schema_version(LATEST_VERSION, migrated_at=datetime.now(UTC))
        logger.info(
            "fresh install; baselined schema version",
            extra={"schema_version": LATEST_VERSION},
        )
        return LATEST_VERSION

    if current > LATEST_VERSION:
        logger.warning(
            "database schema version is newer than this build; "
            "refusing to downgrade",
            extra={"db_version": current, "build_version": LATEST_VERSION},
        )
        return current

    for migration in MIGRATIONS:
        if migration.version <= current:
            continue
        logger.info(
            "applying migration",
            extra={
                "version": migration.version,
                "description": migration.description,
            },
        )
        await migration.apply(sp)
        await sp.set_schema_version(
            migration.version, migrated_at=datetime.now(UTC),
        )
        current = migration.version

    return current


async def prepare_storage(sp: StorageProvider) -> int:
    """The storage preamble of every boot, ``primer api`` and ``primer init`` alike (GR-8).

    Ensures the content and event stores' schemas, then applies the pending
    migrations, or baselines a fresh install to :data:`LATEST_VERSION`.
    Returns the resulting schema version.
    """
    await sp.get_content_store().ensure_schema()
    await sp.get_event_store().ensure_schema()
    return await run_migrations(sp, is_fresh_install=await is_fresh_install(sp))


__all__ = ["LATEST_VERSION", "MIGRATIONS", "Migration", "is_fresh_install", "prepare_storage", "run_migrations"]
