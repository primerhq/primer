"""BootstrapRunner — idempotent first-boot provider creation.

Creates the four reserved-id providers on first boot so a fresh
``primer api`` install is immediately usable. Each ``_ensure_*``
method is independent: a failure in one records the error and
continues so the other providers are still attempted.

The bootstrap marker (``system_state.bootstrap_completed_at``) is only
stamped when ALL four ensure-steps succeed. If any step errored the
marker stays NULL so a subsequent run (or ``primer init --force``) can
retry.

Usage example (from the lifespan)::

    runner = BootstrapRunner(
        storage=storage_provider,
        embedder_storage=storage_provider.get_storage(EmbeddingProvider),
        ssp_storage=storage_provider.get_storage(SemanticSearchProvider),
        cross_encoder_storage=storage_provider.get_storage(CrossEncoderProvider),
        workspace_provider_storage=storage_provider.get_storage(WorkspaceProvider),
        workspace_template_storage=storage_provider.get_storage(WorkspaceTemplate),
        root_dir=Path(config.home_dir).expanduser(),
    )
    if await runner.needs_bootstrap():
        result = await runner.run()
"""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from primer.common.optional import has_extra
from primer.model.access import Access
from primer.model.except_ import ConfigError, ConflictError
from primer.bootstrap.defaults import (
    RESERVED_CROSS_ENCODERS,
    RESERVED_EMBEDDERS,
    RESERVED_HUGGINGFACE_CROSS_ENCODER,
    RESERVED_HUGGINGFACE_EMBEDDER,
    RESERVED_LANCE_SSP,
    RESERVED_LOCAL_WORKSPACE_PROVIDER,
    RESERVED_LOCAL_WORKSPACE_TEMPLATE,
    RESERVED_PGVECTOR_SSP,
    RESERVED_SSPS,
    RESERVED_WORKSPACE_PROVIDERS,
    RESERVED_WORKSPACE_TEMPLATES,
)
from primer.model.provider import (
    CrossEncoderProvider,
    EmbeddingProvider,
    SemanticSearchProvider,
    StorageProviderType,
)
from primer.model.providers.storage import PostgresConfig, StorageProviderConfig
from primer.model.providers.vector import PgVectorConfig
from primer.model.workspace import WorkspaceProvider, WorkspaceTemplate

if TYPE_CHECKING:
    from primer.int.storage import Storage
    from primer.int.storage_provider import StorageProvider


logger = logging.getLogger(__name__)


@dataclass
class BootstrapResult:
    """Outcome of a single :meth:`BootstrapRunner.run` call.

    Attributes
    ----------
    created:
        Reserved ids that were absent and were created successfully.
    skipped:
        Reserved ids that were already present and were left unchanged.
    errors:
        ``(reserved_id, repr(exception))`` pairs for any step that raised.
        If this list is non-empty the bootstrap marker is NOT stamped,
        and a subsequent run will retry the failed steps.
    """

    created: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)


class BootstrapRunner:
    """Idempotently creates the four reserved providers on first boot.

    Parameters
    ----------
    storage:
        The top-level :class:`~primer.int.storage_provider.StorageProvider`.
        Used for ``get_system_state`` / ``set_bootstrap_completed`` only.
    embedder_storage:
        :class:`~primer.int.storage.Storage` bound to
        :class:`~primer.model.provider.EmbeddingProvider`.
    ssp_storage:
        :class:`~primer.int.storage.Storage` bound to
        :class:`~primer.model.provider.SemanticSearchProvider`.
    cross_encoder_storage:
        :class:`~primer.int.storage.Storage` bound to
        :class:`~primer.model.provider.CrossEncoderProvider`.
    workspace_provider_storage:
        :class:`~primer.int.storage.Storage` bound to
        :class:`~primer.model.workspace.WorkspaceProvider`.
    workspace_template_storage:
        :class:`~primer.int.storage.Storage` bound to
        :class:`~primer.model.workspace.WorkspaceTemplate`.
    root_dir:
        Filesystem root used for resolving tilde paths in the factory
        specs (e.g. ``~/.primer/workspaces`` → ``root_dir / "workspaces"``).
        The directory is NOT created here; providers create sub-dirs on
        first use.
    db_config:
        The app's storage backend config (``AppConfig.db``). When the app
        runs against Postgres, the reserved pgvector SSP is seeded from
        the app's own connection settings (the deterministic default
        vector backend in Postgres mode, C2 ruling A); on embedded
        SQLite there is no Postgres to point at and the step is a no-op.
    legacy_vector_store:
        The legacy top-level ``vector_store`` config block, if the config
        file still carries one (``AppConfig.legacy_vector_store``). When
        present it is migrated into the reserved pgvector SSP and a
        deprecation WARNING is logged.
    """

    def __init__(
        self,
        *,
        storage: "StorageProvider",
        embedder_storage: "Storage[EmbeddingProvider]",
        ssp_storage: "Storage[SemanticSearchProvider]",
        cross_encoder_storage: "Storage[CrossEncoderProvider]",
        workspace_provider_storage: "Storage[WorkspaceProvider]",
        workspace_template_storage: "Storage[WorkspaceTemplate]",
        root_dir: Path,
        db_config: StorageProviderConfig | None = None,
        legacy_vector_store: dict[str, Any] | None = None,
    ) -> None:
        self._storage = storage
        self._embedder_storage = embedder_storage
        self._ssp_storage = ssp_storage
        self._cross_encoder_storage = cross_encoder_storage
        self._wp_storage = workspace_provider_storage
        self._wt_storage = workspace_template_storage
        self._root_dir = root_dir
        self._db_config = db_config
        self._legacy_vector_store = legacy_vector_store
        self._skip_log = logger.info      # a marked boot repeats the skips every restart: it lowers this to DEBUG

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def needs_bootstrap(self) -> bool:
        """Return ``True`` iff ``system_state.bootstrap_completed_at IS NULL``."""
        state = await self._storage.get_system_state()
        return state.bootstrap_completed_at is None

    async def run(self, *, force: bool = False) -> BootstrapResult:
        """Idempotently create the four reserved providers.

        Parameters
        ----------
        force:
            When *True*, ignore the completion marker and re-attempt all
            ensure-steps.  Still skips rows that already exist.

        Returns
        -------
        BootstrapResult
            Contains the ids that were created, skipped, or errored.
        """
        if not force and not await self.needs_bootstrap():
            # Marker is set and caller did not ask for force. The rows that do
            # not depend on an optional extra were settled on the first boot
            # and are reported as skipped without a read. The extra-gated rows
            # are re-checked on every boot (a cheap get-then-create), so
            # installing an extra and restarting creates its default rows. The
            # API refuses to delete a reserved row, so this never resurrects a
            # row an operator removed.
            result = BootstrapResult()
            await self._skip_all_present(result)
            self._skip_log = logger.debug
            try:
                await self._ensure_huggingface_embedder(result)
                await self._ensure_lance_ssp(result)
                await self._ensure_huggingface_cross_encoder(result)
            finally:
                self._skip_log = logger.info
            await self._follow_app_settings()
            return result

        result = BootstrapResult()
        await self._ensure_local_workspace_provider(result)
        await self._ensure_local_workspace_template(result)
        await self._ensure_huggingface_embedder(result)
        await self._ensure_pgvector_ssp(result)
        await self._ensure_lance_ssp(result)
        await self._ensure_huggingface_cross_encoder(result)
        await self._follow_app_settings()

        if not result.errors:
            await self._storage.set_bootstrap_completed(datetime.now(UTC))
            logger.info(
                "bootstrap complete — created=%r skipped=%r",
                result.created,
                result.skipped,
            )
        else:
            logger.warning(
                "bootstrap finished with errors — marker NOT stamped; "
                "retry with 'primer init --force'. errors=%r",
                result.errors,
            )

        return result

    # ------------------------------------------------------------------
    # Private: ensure-* steps
    # ------------------------------------------------------------------

    async def _ensure_local_workspace_provider(
        self, result: BootstrapResult
    ) -> None:
        reserved_id = RESERVED_LOCAL_WORKSPACE_PROVIDER
        try:
            existing = await self._wp_storage.get(reserved_id)
            if existing is not None:
                result.skipped.append(reserved_id)
                return

            raw_spec = RESERVED_WORKSPACE_PROVIDERS[reserved_id]
            spec = self._resolve_wp_paths(copy.deepcopy(raw_spec))
            entity = WorkspaceProvider(**spec)
            entity.access = Access(public=True)  # platform-written infrastructure is public (access-control P4)
            await self._wp_storage.create(entity)
            result.created.append(reserved_id)
            logger.debug("bootstrap: created workspace provider %r", reserved_id)
        except ConflictError:
            # Another pod won the create between the miss above and here.
            # A fresh install boots the API and every worker together and
            # they all bootstrap, so this is the normal outcome for all but
            # one of them, not a failure: recording it as an error is what
            # stops the marker being stamped.
            result.skipped.append(reserved_id)
            logger.debug(
                "bootstrap: %r created concurrently by another boot",
                reserved_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "bootstrap: _ensure_local_workspace_provider failed: %s", exc
            )
            result.errors.append((reserved_id, repr(exc)))

    async def _ensure_local_workspace_template(
        self, result: BootstrapResult
    ) -> None:
        reserved_id = RESERVED_LOCAL_WORKSPACE_TEMPLATE
        try:
            existing = await self._wt_storage.get(reserved_id)
            if existing is not None:
                result.skipped.append(reserved_id)
                return

            spec = copy.deepcopy(RESERVED_WORKSPACE_TEMPLATES[reserved_id])
            entity = WorkspaceTemplate(**spec)
            await self._wt_storage.create(entity)
            result.created.append(reserved_id)
            logger.debug("bootstrap: created workspace template %r", reserved_id)
        except ConflictError:
            # Another pod won the create between the miss above and here.
            # A fresh install boots the API and every worker together and
            # they all bootstrap, so this is the normal outcome for all but
            # one of them, not a failure: recording it as an error is what
            # stops the marker being stamped.
            result.skipped.append(reserved_id)
            logger.debug(
                "bootstrap: %r created concurrently by another boot",
                reserved_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "bootstrap: _ensure_local_workspace_template failed: %s", exc
            )
            result.errors.append((reserved_id, repr(exc)))

    async def _ensure_huggingface_embedder(
        self, result: BootstrapResult
    ) -> None:
        reserved_id = RESERVED_HUGGINGFACE_EMBEDDER
        try:
            existing = await self._embedder_storage.get(reserved_id)
            if existing is not None:
                result.skipped.append(reserved_id)
                return

            # Only register the default HuggingFace embedder when its backing
            # dependency is installed. The slim image ships without the
            # 'huggingface' extra (sentence-transformers), so registering the
            # row here would create a default provider that fails at use time.
            if not has_extra("huggingface"):
                result.skipped.append(reserved_id)
                self._skip_log(
                    "bootstrap: skipping default embedder %r — the "
                    "'huggingface' extra (sentence-transformers) is not "
                    "installed",
                    reserved_id,
                )
                return

            spec = copy.deepcopy(RESERVED_EMBEDDERS[reserved_id])
            entity = EmbeddingProvider(**spec)
            entity.access = Access(public=True)  # platform-written infrastructure is public (access-control P4)
            await self._embedder_storage.create(entity)
            result.created.append(reserved_id)
            logger.debug("bootstrap: created embedder %r", reserved_id)
        except ConflictError:
            # Another pod won the create between the miss above and here.
            # A fresh install boots the API and every worker together and
            # they all bootstrap, so this is the normal outcome for all but
            # one of them, not a failure: recording it as an error is what
            # stops the marker being stamped.
            result.skipped.append(reserved_id)
            logger.debug(
                "bootstrap: %r created concurrently by another boot",
                reserved_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "bootstrap: _ensure_huggingface_embedder failed: %s", exc
            )
            result.errors.append((reserved_id, repr(exc)))

    async def _ensure_pgvector_ssp(
        self, result: BootstrapResult
    ) -> None:
        """Seed the reserved pgvector SSP (the authoritative vector default).

        Deterministic selection (C2 ruling A): when the app runs against
        Postgres, the reserved pgvector provider is created from the app's
        own connection settings, so a fresh Postgres-mode install has a
        working pgvector semantic backend out of the box. A legacy
        top-level ``vector_store`` config block (if the config file still
        carries one) is migrated into the same row and a deprecation
        WARNING is logged. Embedded-SQLite mode has no Postgres to point a
        pgvector provider at, so the step is a no-op there and Lance
        (extra-gated) remains the default. When the selected pgvector
        backend is unavailable the step raises an actionable error --
        there is no silent fallback to Lance.
        """
        reserved_id = RESERVED_PGVECTOR_SSP
        legacy = self._legacy_vector_store
        migrated = legacy is not None

        if migrated:
            provider = legacy.get("provider")
            if provider != "pgvector":
                raise ConfigError(
                    "legacy 'vector_store' config block: the migration "
                    f"supports only provider 'pgvector', got "
                    f"{provider!r}. Register the backend via POST /v1/ssp "
                    "and remove the 'vector_store' block from your config."
                )
            from pydantic import ValidationError

            try:
                cfg = PgVectorConfig(**(legacy.get("config") or {}))
            except ValidationError as exc:
                raise ConfigError(
                    "legacy 'vector_store' config block: the nested "
                    f"'config' is not a valid pgvector connection config: "
                    f"{exc}"
                ) from exc
            source = "the legacy 'vector_store' config block"
        elif (
            self._db_config is not None
            and self._db_config.provider == StorageProviderType.POSTGRES
            and isinstance(self._db_config.config, PostgresConfig)
        ):
            pg = self._db_config.config
            cfg = PgVectorConfig(
                hostname=pg.hostname,
                port=pg.port,
                database=pg.database,
                username=pg.username,
                password=pg.password,
                db_schema=pg.db_schema,      # two installs on one database keep to a schema each (GI-1)
                pool=pg.pool,
            )
            source = "the app's Postgres storage settings"
        else:
            # Embedded-SQLite mode: no Postgres to point a pgvector
            # provider at; Lance (extra-gated) is the default there.
            result.skipped.append(reserved_id)
            return

        try:
            existing = await self._ssp_storage.get(reserved_id)
            if existing is not None:
                result.skipped.append(reserved_id)
            else:
                # No silent fallback: if the selected pgvector backend is
                # unreachable, fail loudly with an actionable error.
                from primer.vector.pgvector import probe_postgres_reachable

                await probe_postgres_reachable(cfg)
                entity = SemanticSearchProvider(
                    id=reserved_id,
                    provider="pgvector",
                    config=cfg,
                )
                entity.access = Access(public=True)  # platform-written infrastructure is public (access-control P4)
                await self._ssp_storage.create(entity)
                result.created.append(reserved_id)
                logger.debug("bootstrap: created SSP %r", reserved_id)
        except ConfigError:
            raise
        except ConflictError:
            # Another boot won the create between the miss above and here.
            result.skipped.append(reserved_id)
        except Exception as exc:  # noqa: BLE001 - re-raised with detail
            raise ConfigError(
                f"pgvector bootstrap: the selected pgvector backend "
                f"({source}) is unreachable (host={cfg.hostname}, "
                f"port={cfg.port}, database={cfg.database}): check the "
                "connection settings and make sure the 'vector' extension "
                "can be created on that database "
                "(CREATE EXTENSION IF NOT EXISTS vector). No silent "
                f"fallback to Lance is performed. ({exc})"
            ) from exc

        if migrated:
            logger.warning(
                "DEPRECATION: legacy top-level 'vector_store' config key: "
                "translated into the pgvector semantic-search provider "
                "row %r (the replacement is a persisted provider, "
                "registered via POST /v1/ssp); remove the 'vector_store' "
                "block from your config.",
                reserved_id,
            )

    async def _follow_app_settings(self) -> None:
        """Every boot, marker or not: bring the reserved pgvector provider's connection in step with the app's Postgres settings (GI-1).

        Nothing here may fail the boot: a row that cannot be converged stays as it was.
        """
        db = self._db_config
        if self._legacy_vector_store is not None or db is None or db.provider != StorageProviderType.POSTGRES or not isinstance(db.config, PostgresConfig):
            return
        pg = db.config
        app_cfg = PgVectorConfig(
            hostname=pg.hostname, port=pg.port, database=pg.database, username=pg.username, password=pg.password,
            db_schema=pg.db_schema, pool=pg.pool,
        )
        try:
            existing = await self._ssp_storage.get(RESERVED_PGVECTOR_SSP)
            if existing is not None:
                await self._converge_pgvector_ssp(existing, app_cfg)
        except Exception:  # noqa: BLE001 - a failed convergence leaves the row as it was
            logger.warning("bootstrap: could not bring the reserved pgvector provider in step with the app", exc_info=True)

    async def _converge_pgvector_ssp(self, existing: Any, app_cfg: PgVectorConfig) -> None:
        """Keep the reserved row's connection in step with the app's Postgres settings (GI-1).

        A row created at first boot is a snapshot: a rotated app password, new pool settings or a schema the first boot did not copy never reached it. While
        the row still points at the app's own server (host, port, database and user the same: an operator who pointed it elsewhere is left alone) its
        password and pool follow the app, and so does its schema, but only while the schema it is on holds no vector collections, so a move never orphans a
        vector table. The operator's tuning (distance metric, HNSW and the rest) is never touched.
        """
        old = existing.config
        if not isinstance(old, PgVectorConfig) or (old.hostname, old.port, old.database, old.username) != (
            app_cfg.hostname, app_cfg.port, app_cfg.database, app_cfg.username,
        ):
            return
        changes: dict[str, Any] = {}
        if old.password.get_secret_value() != app_cfg.password.get_secret_value():
            changes["password"] = app_cfg.password
        if old.pool != app_cfg.pool:
            changes["pool"] = app_cfg.pool
        if old.db_schema != app_cfg.db_schema:
            from primer.vector import pgvector

            try:
                occupied = await pgvector.catalogue_has_collections(old)
            except Exception as exc:  # noqa: BLE001 - cannot tell: keep the schema the tables may be in
                logger.warning("bootstrap: could not read the vector catalogue of schema %r (%s); the pgvector provider keeps it", old.db_schema, exc)
                occupied = True
            if occupied:
                logger.warning(
                    "bootstrap: the app's database schema is %r but the reserved pgvector provider is on %r, which holds vector collections; it is left "
                    "there (move the collections or edit the provider to change it)", app_cfg.db_schema, old.db_schema,
                )
            else:
                changes["db_schema"] = app_cfg.db_schema
        if changes:
            await self._ssp_storage.update(existing.model_copy(update={"config": old.model_copy(update=changes)}))
            logger.info("bootstrap: reserved pgvector provider follows the app's settings (%s)", ", ".join(sorted(changes)))

    async def _ensure_lance_ssp(
        self, result: BootstrapResult
    ) -> None:
        reserved_id = RESERVED_LANCE_SSP
        try:
            existing = await self._ssp_storage.get(reserved_id)
            if existing is not None:
                result.skipped.append(reserved_id)
                return

            # Only register the default Lance SSP when lancedb is installed
            # (the 'lance' extra). A build without it shouldn't carry a
            # default provider that can't open a store.
            if not has_extra("lance"):
                result.skipped.append(reserved_id)
                self._skip_log(
                    "bootstrap: skipping default Lance SSP %r — the 'lance' "
                    "extra (lancedb) is not installed",
                    reserved_id,
                )
                return

            raw_spec = RESERVED_SSPS[reserved_id]
            spec = self._resolve_ssp_paths(copy.deepcopy(raw_spec))
            entity = SemanticSearchProvider(**spec)
            entity.access = Access(public=True)  # platform-written infrastructure is public (access-control P4)
            await self._ssp_storage.create(entity)
            result.created.append(reserved_id)
            logger.debug("bootstrap: created SSP %r", reserved_id)
        except ConflictError:
            # Another pod won the create between the miss above and here.
            # A fresh install boots the API and every worker together and
            # they all bootstrap, so this is the normal outcome for all but
            # one of them, not a failure: recording it as an error is what
            # stops the marker being stamped.
            result.skipped.append(reserved_id)
            logger.debug(
                "bootstrap: %r created concurrently by another boot",
                reserved_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "bootstrap: _ensure_lance_ssp failed: %s", exc
            )
            result.errors.append((reserved_id, repr(exc)))

    async def _ensure_huggingface_cross_encoder(
        self, result: BootstrapResult
    ) -> None:
        reserved_id = RESERVED_HUGGINGFACE_CROSS_ENCODER
        try:
            existing = await self._cross_encoder_storage.get(reserved_id)
            if existing is not None:
                result.skipped.append(reserved_id)
                return

            # Slim image ships without the 'huggingface' extra; don't register
            # a default cross-encoder that can't import at rerank time.
            if not has_extra("huggingface"):
                result.skipped.append(reserved_id)
                self._skip_log(
                    "bootstrap: skipping default cross-encoder %r — the "
                    "'huggingface' extra (sentence-transformers) is not "
                    "installed",
                    reserved_id,
                )
                return

            spec = copy.deepcopy(RESERVED_CROSS_ENCODERS[reserved_id])
            entity = CrossEncoderProvider(**spec)
            entity.access = Access(public=True)  # platform-written infrastructure is public (access-control P4)
            await self._cross_encoder_storage.create(entity)
            result.created.append(reserved_id)
            logger.debug("bootstrap: created cross-encoder %r", reserved_id)
        except ConflictError:
            # Another pod won the create between the miss above and here.
            # A fresh install boots the API and every worker together and
            # they all bootstrap, so this is the normal outcome for all but
            # one of them, not a failure: recording it as an error is what
            # stops the marker being stamped.
            result.skipped.append(reserved_id)
            logger.debug(
                "bootstrap: %r created concurrently by another boot",
                reserved_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "bootstrap: _ensure_huggingface_cross_encoder failed: %s", exc
            )
            result.errors.append((reserved_id, repr(exc)))

    # ------------------------------------------------------------------
    # Private: path resolution helpers
    # ------------------------------------------------------------------

    def _resolve_wp_paths(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Replace tilde paths in the workspace-provider config dict.

        ``spec["config"]["root_path"]`` may be ``"~/.primer/workspaces"`` —
        replace the ``~/.primer`` prefix with ``self._root_dir``.
        """
        cfg = spec.get("config", {})
        if isinstance(cfg, dict) and "root_path" in cfg:
            cfg["root_path"] = str(self._resolve_path(str(cfg["root_path"])))
            spec["config"] = cfg
        return spec

    def _resolve_ssp_paths(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Replace tilde paths in the SSP config dict.

        ``spec["config"]["path"]`` may be ``"~/.primer/vector"``.
        """
        cfg = spec.get("config", {})
        if isinstance(cfg, dict) and "path" in cfg:
            cfg["path"] = self._resolve_path(str(cfg["path"]))
            spec["config"] = cfg
        return spec

    def _resolve_path(self, raw: str) -> Path:
        """Resolve a ``~/.primer/...`` template against ``root_dir``.

        If the path starts with ``~/.primer/`` the ``~/.primer`` prefix
        is replaced with ``self._root_dir``.  Any remaining ``~``-only
        path is expanded via :func:`Path.expanduser`.  Absolute or
        relative paths without ``~`` are returned unchanged.
        """
        _tilde_primer = "~/.primer"
        if raw.startswith(_tilde_primer):
            suffix = raw[len(_tilde_primer):]  # e.g. "/workspaces"
            return self._root_dir / suffix.lstrip("/")
        return Path(raw).expanduser()

    # ------------------------------------------------------------------
    # Private: helpers
    # ------------------------------------------------------------------

    async def _skip_all_present(self, result: BootstrapResult) -> None:
        """Fill ``result.skipped`` with the extra-independent reserved ids.

        Used when the marker is already set (force=False, early exit).
        We don't query storage: the marker is only stamped once these
        succeeded. The extra-gated ids (embedder, Lance, cross-encoder)
        are not listed here; the caller re-runs their ensure steps.
        """
        result.skipped.extend([
            RESERVED_LOCAL_WORKSPACE_PROVIDER,
            RESERVED_LOCAL_WORKSPACE_TEMPLATE,
        ])


__all__ = ["BootstrapResult", "BootstrapRunner"]
